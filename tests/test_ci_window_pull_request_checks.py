"""INFRA-550: a merged pull request's own checks count after the merge.

jo-loans runs its real tests (``ci.yml``: Checks, Type Check, FTS
Integration Tests, Lender Portal Browser Suite) only ``on: pull_request``. After a
merge the integration branch carries nothing but preview deployments, so
reading the merge sha alone reported "all workflows succeeded" while the
merged PR's own checks were red, and every newer head "superseded" the
older failure without passing the failing check.

Every test drives the real daemon entry point (``CiSettlementTick.
tick_project`` -> ``CiWindow.reconcile_at_intake``) over the real
migrated database from ``Acceptance``, with the real
``GitHubPullRequestChecksAdapter``/``GitHubActionsClient`` parsing
GitHub-shaped check-run payloads from a scripted transport (no network).
The CircleCI branch authority is the ``Acceptance`` fake port, scripted
green: the branch workflows pass in every scenario here.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.ci_settlement import CiSettlementTick
from hermes_orchestrator.ci_window import PULL_REQUEST_NO_RUNS_GRACE
from hermes_orchestrator.circleci import CiCheck
from hermes_orchestrator.github import (
    GitHubActionsClient,
    GitHubPullRequestChecksAdapter,
    GitHubResponse,
)
from hermes_orchestrator.merge import ProvenMerge
from tests.integration.test_codex_merge_acceptance import (
    NOW,
    PROJECTS,
    REPOSITORY,
    Acceptance,
)
from tests.test_ci_settlement import FakeCiRepairPort, FakeDeliveryPort

AUTHORITIES = ("circleci", "github_pull_request")
# The pr2-reboot non-blocking set: the CircleCI Mission Control workflow
# (INFRA-509) plus the two jo-loans GitHub Actions preview jobs that land
# on a PR head (``cleanup.yml`` on ``pull_request: closed``,
# ``auto-approve-preview.yml`` on ``pull_request: labeled``).
MISSION_CONTROL = "Preview Deployment (Mission Control)"
DESTROY_PREVIEWS = "Destroy Preview Environments"
AUTO_APPROVE_PREVIEWS = "Auto-Approve Previews"
NON_BLOCKING = frozenset({MISSION_CONTROL, DESTROY_PREVIEWS, AUTO_APPROVE_PREVIEWS})

# Distinct merge shas and PR head shas: the PR checks must be read on the
# HEAD sha, never on the merge sha.
MERGE_3818 = "3818a1".ljust(40, "0")
HEAD_3818 = "3818be".ljust(40, "1")
MERGE_3824 = "3824a2".ljust(40, "2")
HEAD_3824 = "3824be".ljust(40, "3")

GITHUB_ACTIONS_APP = {"id": 15368, "slug": "github-actions"}
CIRCLECI_APP = {"id": 18001, "slug": "circleci-checks"}


def _runs_path(sha: str) -> str:
    return f"/repos/{REPOSITORY}/commits/{sha}/check-runs"


def _compare_path(ancestor: str, head: str) -> str:
    return f"/repos/{REPOSITORY}/compare/{ancestor}...{head}"


def _compare(status: str) -> GitHubResponse:
    """GitHub's compare payload: ``ahead`` means the head contains the
    base commit; ``diverged``/``behind`` mean it does not."""

    ahead_by = 0 if status in {"identical", "behind"} else 2
    behind_by = 0 if status in {"identical", "ahead"} else 1
    return GitHubResponse(
        200,
        {
            "status": status,
            "ahead_by": ahead_by,
            "behind_by": behind_by,
            "total_commits": ahead_by,
            "commits": [],
        },
    )


def _run(
    run_id: int,
    name: str,
    head_sha: str,
    conclusion: str | None,
    *,
    status: str = "completed",
    suite: int = 9100,
    app: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One check run in GitHub's REST ``check_runs[]`` shape."""

    return {
        "id": run_id,
        "name": name,
        "head_sha": head_sha,
        "status": status,
        "conclusion": conclusion,
        "html_url": (
            f"https://github.com/{REPOSITORY}/actions/runs/{run_id}/job/{run_id}"
        ),
        "check_suite": {"id": suite},
        "app": app if app is not None else GITHUB_ACTIONS_APP,
    }


def _pr_checks(head_sha: str, **conclusions: str | None) -> GitHubResponse:
    """The jo-loans ``ci.yml`` job set on one PR head, plus the preview
    runs failing: the two declared non-blocking GitHub Actions preview
    jobs and a CircleCI app run (another authority's)."""

    names = {
        "checks": "Checks",
        "typecheck": "Type Check",
        "integration": "FTS Integration Tests",
        "browser": "Lender Portal Browser Suite (shard 1/2)",
    }
    base = int(head_sha[:4], 16) * 10
    runs = [
        _run(base + index, names[key], head_sha, conclusions.get(key, "success"))
        for index, key in enumerate(names)
    ]
    runs.append(_run(base + 6, DESTROY_PREVIEWS, head_sha, "failure", suite=9200))
    runs.append(_run(base + 7, AUTO_APPROVE_PREVIEWS, head_sha, "failure", suite=9250))
    runs.append(
        _run(
            base + 8,
            "deploy-mission-control-preview",
            head_sha,
            "failure",
            suite=9300,
            app=CIRCLECI_APP,
        )
    )
    return GitHubResponse(200, {"total_count": len(runs), "check_runs": runs})


@dataclass
class ScriptedGitHub:
    """A ``GitHubTransport`` double: one scripted response per exact path,
    re-served on every read, and every request recorded."""

    responses: dict[str, GitHubResponse] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)
    #: One-shot callbacks run on the FIRST read of a path, before it is
    #: answered: a competing reconciliation interleaving with this one.
    hooks: dict[str, Callable[[], None]] = field(default_factory=dict)

    def request(
        self, method: str, path: str, *, query: Any = None, body: Any = None
    ) -> GitHubResponse:
        assert method == "GET"
        self.calls.append(path)
        hook = self.hooks.pop(path, None)
        if hook is not None:
            hook()
        response = self.responses.get(path)
        if response is None:
            raise AssertionError(f"unexpected GitHub read {path}")
        return response


@pytest.fixture
def acceptance(tmp_path: Path) -> Any:
    harness = Acceptance(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


def _wire(
    acceptance: Acceptance, github: ScriptedGitHub
) -> tuple[CiSettlementTick, FakeCiRepairPort]:
    acceptance.window._pull_request_status = GitHubPullRequestChecksAdapter(
        GitHubActionsClient(transport=github),
        non_blocking_checks=lambda repository: (
            NON_BLOCKING if repository == REPOSITORY else frozenset()
        ),
    )
    acceptance.window._ci_policy = lambda _project_key: AUTHORITIES
    acceptance.service.ci_policy = lambda _project_key: AUTHORITIES
    repairs = FakeCiRepairPort()
    tick = CiSettlementTick(
        projects=PROJECTS,
        window=acceptance.window,
        reviews=acceptance.service,
        repairs=repairs,
        delivery=FakeDeliveryPort(),
        ci_policy=lambda _project_key: AUTHORITIES,
        now=lambda: NOW,
    )
    return tick, repairs


def _merge(merge_sha: str, head_sha: str, pr_number: int) -> ProvenMerge:
    return ProvenMerge(
        project_key="demo",
        repository=REPOSITORY,
        pr_number=pr_number,
        candidate_sha=head_sha,
        candidate_branch=f"feature/pr-{pr_number}",
        merge_sha=merge_sha,
        integration_branch="main",
        relation="reviewed_tree_equivalent",
    )


def _green_branch(acceptance: Acceptance, *merge_shas: str) -> None:
    for merge_sha in merge_shas:
        acceptance.ci.results[merge_sha] = CiCheck(
            outcome="success", reason="all workflows succeeded"
        )


def _row(acceptance: Acceptance, merge_sha: str) -> Any:
    return acceptance.database.execute(
        "SELECT state, reason, packet_json, correction_json, updated_at "
        "FROM ci_merge_ledger WHERE project_key = 'demo' AND merge_sha = ?",
        (merge_sha,),
    ).fetchone()


def _snapshot(acceptance: Acceptance) -> tuple[int, list[tuple[Any, ...]]]:
    events = acceptance.database.scalar("SELECT COUNT(*) FROM events")
    rows = acceptance.database.execute(
        "SELECT * FROM ci_merge_ledger ORDER BY rowid"
    ).fetchall()
    return int(events), [tuple(row) for row in rows]


async def _fail_3818(
    acceptance: Acceptance, github: ScriptedGitHub
) -> tuple[CiSettlementTick, FakeCiRepairPort]:
    """#3818 merged with a green branch and red PR checks: recorded."""

    tick, repairs = _wire(acceptance, github)
    github.responses[_runs_path(HEAD_3818)] = _pr_checks(
        HEAD_3818,
        typecheck="failure",
        integration="failure",
        browser="failure",
    )
    _green_branch(acceptance, MERGE_3818)
    acceptance.window.record_merge(_merge(MERGE_3818, HEAD_3818, 3818))
    report = await tick.tick_project("demo")
    assert report.failed == (MERGE_3818,)
    assert report.registered_repairs == (MERGE_3818,)
    return tick, repairs


@pytest.mark.asyncio
async def test_pr_check_failure_with_green_branch_is_recorded_and_routed(
    acceptance: Acceptance,
) -> None:
    github = ScriptedGitHub()
    tick, repairs = await _fail_3818(acceptance, github)

    # The PR checks were read on the PR's HEAD, never on the merge sha.
    assert github.calls == [_runs_path(HEAD_3818)]
    assert acceptance.ci.calls == [MERGE_3818]
    row = _row(acceptance, MERGE_3818)
    assert row["state"] == "failed"
    assert row["reason"] == "check Type Check failure"
    packet = json.loads(row["packet_json"])
    jobs = sorted(
        group["failure_signature"]["job"] for group in packet["failure_groups"]
    )
    assert jobs == [
        "FTS Integration Tests",
        "Lender Portal Browser Suite",
        "Type Check",
    ]
    assert {
        group["failure_signature"]["authority"] for group in packet["failure_groups"]
    } == {"github_pull_request"}
    # The preview runs never became part of the failure.
    assert DESTROY_PREVIEWS not in row["packet_json"]
    assert AUTO_APPROVE_PREVIEWS not in row["packet_json"]
    assert "deploy-mission-control-preview" not in row["packet_json"]
    wake = repairs.ci_repair_wake("demo", MERGE_3818)
    assert wake is not None
    assert wake.candidate_sha == HEAD_3818
    assert wake.pr_number == 3818
    assert "GitHub pull-request checks" in wake.packet.evidence

    # Replay: a second tick reads nothing, writes nothing, registers nothing.
    before = _snapshot(acceptance)
    replay = await tick.tick_project("demo")
    assert replay.registered_repairs == ()
    assert _snapshot(acceptance) == before
    assert github.calls == [_runs_path(HEAD_3818)]
    assert repairs.register_calls == [("demo", MERGE_3818)]


@pytest.mark.asyncio
async def test_newer_head_passing_the_same_checks_supersedes(
    acceptance: Acceptance,
) -> None:
    github = ScriptedGitHub()
    tick, _repairs = await _fail_3818(acceptance, github)

    github.responses[_runs_path(HEAD_3824)] = _pr_checks(HEAD_3824)
    # Correction ce026a94 packet 3: the head's tested commit contains
    # the failed merge.
    github.responses[_compare_path(MERGE_3818, HEAD_3824)] = _compare("ahead")
    _green_branch(acceptance, MERGE_3824)
    acceptance.window.record_merge(_merge(MERGE_3824, HEAD_3824, 3824))
    report = await tick.tick_project("demo")

    row = _row(acceptance, MERGE_3818)
    assert row["state"] == "corrected"
    assert row["reason"] == f"superseded by newer integration head {MERGE_3824}"
    assert json.loads(row["correction_json"]) == {
        "kind": "successful_successor",
        "merge_sha": MERGE_3824,
    }
    assert report.resolved == (MERGE_3824,)
    assert _row(acceptance, MERGE_3824)["state"] == "resolved"
    # The newer head's checks were read on ITS PR head.
    assert _runs_path(HEAD_3824) in github.calls
    assert _runs_path(MERGE_3824) not in github.calls


@pytest.mark.parametrize(
    "newer",
    [
        pytest.param({"typecheck": "failure"}, id="same-check-still-fails"),
        pytest.param({"typecheck": None}, id="same-check-still-running"),
        pytest.param({"browser": "cancelled"}, id="matrix-leg-cancelled"),
        pytest.param({"typecheck": "neutral"}, id="same-check-neutral"),
    ],
)
@pytest.mark.asyncio
async def test_newer_head_not_passing_the_same_check_never_supersedes(
    acceptance: Acceptance, newer: dict[str, str | None]
) -> None:
    github = ScriptedGitHub()
    tick, repairs = await _fail_3818(acceptance, github)
    failed_before = tuple(_row(acceptance, MERGE_3818))

    response = _pr_checks(HEAD_3824, **newer)
    if newer.get("typecheck", "x") is None:
        for run in response.payload["check_runs"]:
            if run["name"] == "Type Check":
                run["status"] = "in_progress"
    github.responses[_runs_path(HEAD_3824)] = response
    _green_branch(acceptance, MERGE_3824)
    acceptance.window.record_merge(_merge(MERGE_3824, HEAD_3824, 3824))
    report = await tick.tick_project("demo")

    # Carried forward: the failed row is byte-for-byte unchanged, still
    # blocks, and is still the one routed CI repair.
    assert tuple(_row(acceptance, MERGE_3818)) == failed_before
    assert _row(acceptance, MERGE_3824)["state"] == "unresolved"
    assert report.failed == (MERGE_3818,)
    assert report.resolved == ()
    assert repairs.ci_repair_wake("demo", MERGE_3818) is not None
    assert repairs.register_calls == [("demo", MERGE_3818)]

    # Replay: another tick changes nothing durable.
    before = _snapshot(acceptance)
    await tick.tick_project("demo")
    assert _snapshot(acceptance) == before


@pytest.mark.asyncio
async def test_supersede_read_error_journals_a_diagnostic_and_never_supersedes(
    acceptance: Acceptance,
) -> None:
    github = ScriptedGitHub()
    tick, _repairs = await _fail_3818(acceptance, github)
    failed_before = tuple(_row(acceptance, MERGE_3818))

    github.responses[_runs_path(HEAD_3824)] = GitHubResponse(502, {})
    _green_branch(acceptance, MERGE_3824)
    acceptance.window.record_merge(_merge(MERGE_3824, HEAD_3824, 3824))
    await tick.tick_project("demo")

    assert tuple(_row(acceptance, MERGE_3818)) == failed_before
    assert _row(acceptance, MERGE_3824)["state"] == "unresolved"
    error = acceptance.window.last_observation_error("demo", MERGE_3824)
    assert error is not None
    assert error[0] == "github_pull_request"
    assert "502" in error[1]
    assert MERGE_3818 in error[1]

    # The identical repeated error journals nothing new.
    before = _snapshot(acceptance)
    await tick.tick_project("demo")
    assert _snapshot(acceptance) == before


@pytest.mark.asyncio
async def test_pr_check_read_error_leaves_the_merge_unresolved(
    acceptance: Acceptance,
) -> None:
    github = ScriptedGitHub()
    tick, repairs = _wire(acceptance, github)
    github.responses[_runs_path(HEAD_3818)] = GitHubResponse(502, {})
    _green_branch(acceptance, MERGE_3818)
    acceptance.window.record_merge(_merge(MERGE_3818, HEAD_3818, 3818))

    report = await tick.tick_project("demo")

    assert report.resolved == ()
    assert _row(acceptance, MERGE_3818)["state"] == "unresolved"
    assert [entry[:2] for entry in report.observation_errors] == [
        (MERGE_3818, "github_pull_request")
    ]
    assert repairs.register_calls == []


@pytest.mark.asyncio
async def test_mission_control_preview_failure_stays_non_blocking(
    acceptance: Acceptance,
) -> None:
    github = ScriptedGitHub()
    tick, repairs = _wire(acceptance, github)
    # Every ci.yml job green; only the previews (the two declared GitHub
    # Actions preview jobs, one CircleCI app run) failed.
    github.responses[_runs_path(HEAD_3818)] = _pr_checks(HEAD_3818)
    _green_branch(acceptance, MERGE_3818)
    acceptance.window.record_merge(_merge(MERGE_3818, HEAD_3818, 3818))

    report = await tick.tick_project("demo")

    assert report.resolved == (MERGE_3818,)
    row = _row(acceptance, MERGE_3818)
    assert row["state"] == "resolved"
    assert row["packet_json"] is None
    assert repairs.register_calls == []


def test_adapter_counts_only_github_actions_runs_that_are_not_non_blocking() -> None:
    github = ScriptedGitHub()
    github.responses[_runs_path(HEAD_3818)] = _pr_checks(HEAD_3818, browser="failure")
    adapter = GitHubPullRequestChecksAdapter(
        GitHubActionsClient(transport=github),
        non_blocking_checks=lambda _repository: NON_BLOCKING,
    )

    assert adapter.check_outcomes(REPOSITORY, HEAD_3818) == (
        ("Checks", "success"),
        ("Type Check", "success"),
        ("FTS Integration Tests", "success"),
        ("Lender Portal Browser Suite (shard 1/2)", "failure"),
    )
    check = adapter.check(REPOSITORY, "main", HEAD_3818)
    assert check.outcome == "failure"
    assert check.reason == "check Lender Portal Browser Suite (shard 1/2) failure"


@pytest.mark.asyncio
async def test_skipped_checks_on_the_newer_head_never_supersede(
    acceptance: Acceptance,
) -> None:
    """A job skipped because an upstream ``needs:`` job failed never ran:
    ``FTS Integration Tests`` has ``needs: [checks, lint, typecheck]``, so
    a red ``Checks`` skips it. A skipped (or neutral) run is not a pass,
    even though the commit-level classification treats it as passing."""

    github = ScriptedGitHub()
    tick, repairs = await _fail_3818(acceptance, github)
    failed_before = tuple(_row(acceptance, MERGE_3818))

    github.responses[_runs_path(HEAD_3824)] = _pr_checks(
        HEAD_3824,
        checks="failure",
        typecheck="skipped",
        integration="skipped",
        browser="skipped",
    )
    _green_branch(acceptance, MERGE_3824)
    acceptance.window.record_merge(_merge(MERGE_3824, HEAD_3824, 3824))
    report = await tick.tick_project("demo")

    assert tuple(_row(acceptance, MERGE_3818)) == failed_before
    assert _row(acceptance, MERGE_3824)["state"] == "unresolved"
    assert report.failed == (MERGE_3818,)
    assert repairs.register_calls == [("demo", MERGE_3818)]


@pytest.mark.asyncio
async def test_a_repair_bound_to_one_red_merge_also_supersedes_the_next(
    acceptance: Acceptance,
) -> None:
    """Two red merges share the window and fail the same checks: #3818
    fails, #3824 is carried behind it. A Reviewer repair (#3830) is bound
    to #3818 and passes those checks. #3824 then fails on its own
    reconciliation, and the SAME pass supersedes it with the repair --
    proven by named-check evidence, despite the repair's INFRA-249
    binding to #3818 -- so exactly one repair is ever routed."""

    github = ScriptedGitHub()
    tick, repairs = await _fail_3818(acceptance, github)
    github.responses[_runs_path(HEAD_3824)] = _pr_checks(
        HEAD_3824, integration="failure", browser="failure"
    )
    _green_branch(acceptance, MERGE_3824)
    acceptance.window.record_merge(_merge(MERGE_3824, HEAD_3824, 3824))
    await tick.tick_project("demo")
    assert _row(acceptance, MERGE_3818)["state"] == "failed"
    assert _row(acceptance, MERGE_3824)["state"] == "unresolved"

    merge_3830, head_3830 = "3830a3".ljust(40, "4"), "3830be".ljust(40, "5")
    github.responses[_runs_path(head_3830)] = _pr_checks(head_3830)
    # The repair's tested head contains #3824 (correction ce026a94
    # packet 3).
    github.responses[_compare_path(MERGE_3824, head_3830)] = _compare("ahead")
    _green_branch(acceptance, merge_3830)
    with acceptance.database.transaction() as connection:
        acceptance.window.bind_reviewer_repair_in(
            connection,
            "demo",
            failed_merge_sha=MERGE_3818,
            corrective=_merge(merge_3830, head_3830, 3830),
        )
    report = await tick.tick_project("demo")

    assert json.loads(_row(acceptance, MERGE_3818)["correction_json"]) == {
        "kind": "reviewer_ci_repair",
        "corrective_merge_sha": merge_3830,
        "pr_number": 3830,
    }
    row = _row(acceptance, MERGE_3824)
    assert row["state"] == "corrected"
    assert json.loads(row["correction_json"]) == {
        "kind": "successful_successor",
        "merge_sha": merge_3830,
    }
    assert report.registered_repairs == ()
    assert repairs.register_calls == [("demo", MERGE_3818)]

    await tick.tick_project("demo")
    assert _row(acceptance, merge_3830)["state"] == "resolved"
    assert repairs.register_calls == [("demo", MERGE_3818)]


@pytest.mark.asyncio
async def test_a_bound_repair_without_named_check_evidence_is_never_double_booked(
    acceptance: Acceptance,
) -> None:
    """INFRA-249's guard still holds for a failure that names no GitHub
    check (a CircleCI branch failure): a head already bound to another
    failure never supersedes it."""

    github = ScriptedGitHub()
    tick, _repairs = await _fail_3818(acceptance, github)
    github.responses[_runs_path(HEAD_3824)] = _pr_checks(HEAD_3824)
    acceptance.ci.results[MERGE_3824] = CiCheck(
        outcome="failure", reason="workflow build failed"
    )
    acceptance.window.record_merge(_merge(MERGE_3824, HEAD_3824, 3824))

    merge_3830, head_3830 = "3830a3".ljust(40, "4"), "3830be".ljust(40, "5")
    github.responses[_runs_path(head_3830)] = _pr_checks(head_3830)
    _green_branch(acceptance, merge_3830)
    with acceptance.database.transaction() as connection:
        acceptance.window.bind_reviewer_repair_in(
            connection,
            "demo",
            failed_merge_sha=MERGE_3818,
            corrective=_merge(merge_3830, head_3830, 3830),
        )
    await tick.tick_project("demo")
    await tick.tick_project("demo")

    row = _row(acceptance, MERGE_3824)
    assert row["state"] == "failed"
    assert row["correction_json"] is None


def test_build_merge_flow_wires_the_pull_request_checks_port(tmp_path: Path) -> None:
    """The production composition: a project declaring
    ``github_pull_request`` gets the real adapter on the built window,
    composed lazily (no credential read while wiring), with the
    non-blocking names of every project on that repository that declares
    the authority merged -- never last-one-wins."""

    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.db import Database
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.merge_flow import DeferredCollaborator, build_merge_flow
    from hermes_orchestrator.queue import QueueService
    from tests.test_merge_flow import _NullLinear

    class _CountingKeychain:
        reads = 0

        def read(self, service: str, account: str) -> str:
            _CountingKeychain.reads += 1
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
        "    ci_authorities: [circleci, github_pull_request]\n"
        "    ci_non_blocking_workflows:\n"
        f'      - "{MISSION_CONTROL}"\n'
        f'      - "{DESTROY_PREVIEWS}"\n'
        f"  sibling:\n{base}"
        "    ci_authorities: [circleci, github_pull_request]\n"
        "    ci_non_blocking_workflows:\n"
        f'      - "{AUTO_APPROVE_PREVIEWS}"\n'
        f"  unrelated:\n{base}"
        "    ci_non_blocking_workflows:\n"
        '      - "Checks"\n',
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
            keychain=_CountingKeychain(),
            base_env={},
        )
        port = flow.window._pull_request_status
        assert isinstance(port, DeferredCollaborator)
        assert flow.window._ci_policy("demo") == AUTHORITIES
        reads_before = _CountingKeychain.reads

        adapter = port._resolve()
        assert isinstance(adapter, GitHubPullRequestChecksAdapter)
        assert _CountingKeychain.reads == reads_before + 1
        # ``unrelated`` does not declare the authority, so its names
        # never loosen the shared repository's PR checks.
        assert adapter._non_blocking_checks(REPOSITORY) == NON_BLOCKING
        assert adapter._non_blocking_checks("owner/other") == frozenset()

        # The built adapter, fed a scripted transport, counts exactly the
        # ci.yml jobs.
        github = ScriptedGitHub()
        github.responses[_runs_path(HEAD_3818)] = _pr_checks(
            HEAD_3818, typecheck="failure"
        )
        adapter._client._transport = github
        assert port.check_outcomes(REPOSITORY, HEAD_3818) == (
            ("Checks", "success"),
            ("Type Check", "failure"),
            ("FTS Integration Tests", "success"),
            ("Lender Portal Browser Suite (shard 1/2)", "success"),
        )
    finally:
        database.close()


# --- INFRA-550 correction ce026a94 --------------------------------------

MERGE_3830 = "3830a3".ljust(40, "4")
HEAD_3830 = "3830be".ljust(40, "5")


def _in_progress(response: GitHubResponse, name: str) -> GitHubResponse:
    for run in response.payload["check_runs"]:
        if run["name"] == name:
            run["status"] = "in_progress"
            run["conclusion"] = None
    return response


async def _repair_bound_to_3818_and_3824_red(
    acceptance: Acceptance, github: ScriptedGitHub, compare: GitHubResponse
) -> tuple[CiSettlementTick, FakeCiRepairPort]:
    """The packet 3 scenario: #3818 (A) fails Type Check; #3824 (B)
    merges with a different Type Check error and is carried behind it;
    the Reviewer repair #3830 (C), bound to A, passes every check -- on
    a tested head scripted by ``compare`` against B's merge."""

    tick, repairs = await _fail_3818(acceptance, github)
    github.responses[_runs_path(HEAD_3824)] = _pr_checks(
        HEAD_3824, typecheck="failure"
    )
    _green_branch(acceptance, MERGE_3824)
    acceptance.window.record_merge(_merge(MERGE_3824, HEAD_3824, 3824))
    await tick.tick_project("demo")
    assert _row(acceptance, MERGE_3818)["state"] == "failed"
    assert _row(acceptance, MERGE_3824)["state"] == "unresolved"

    github.responses[_runs_path(HEAD_3830)] = _pr_checks(HEAD_3830)
    github.responses[_compare_path(MERGE_3824, HEAD_3830)] = compare
    _green_branch(acceptance, MERGE_3830)
    with acceptance.database.transaction() as connection:
        acceptance.window.bind_reviewer_repair_in(
            connection,
            "demo",
            failed_merge_sha=MERGE_3818,
            corrective=_merge(MERGE_3830, HEAD_3830, 3830),
        )
    return tick, repairs


@pytest.mark.parametrize(
    "compare",
    [
        pytest.param(_compare("diverged"), id="ran-before-b-merged"),
        pytest.param(_compare("behind"), id="behind-b"),
        pytest.param(GitHubResponse(502, {}), id="compare-read-error"),
    ],
)
@pytest.mark.asyncio
async def test_repair_checks_that_never_saw_the_failed_merge_never_supersede_it(
    acceptance: Acceptance, compare: GitHubResponse
) -> None:
    """Correction ce026a94 packet 3: C's checks ran before B merged, so
    they never tested B's code. B is not superseded, stays failed, and is
    routed to its own repair -- even though C is green and bound to A."""

    github = ScriptedGitHub()
    tick, repairs = await _repair_bound_to_3818_and_3824_red(
        acceptance, github, compare
    )

    report = await tick.tick_project("demo")

    row = _row(acceptance, MERGE_3824)
    assert row["state"] == "failed"
    assert row["correction_json"] is None
    assert json.loads(_row(acceptance, MERGE_3818)["correction_json"]) == {
        "kind": "reviewer_ci_repair",
        "corrective_merge_sha": MERGE_3830,
        "pr_number": 3830,
    }
    assert _compare_path(MERGE_3824, HEAD_3830) in github.calls
    assert report.registered_repairs == (MERGE_3824,)
    assert repairs.register_calls == [("demo", MERGE_3818), ("demo", MERGE_3824)]
    if compare.status != 200:
        error = acceptance.window.last_observation_error("demo", MERGE_3830)
        assert error is not None
        assert error[0] == "github_pull_request"
        assert MERGE_3824 in error[1]
        assert "502" in error[1]

    before = _snapshot(acceptance)
    await tick.tick_project("demo")
    assert _snapshot(acceptance) == before


@pytest.mark.asyncio
async def test_repair_rerun_on_a_head_containing_the_failed_merge_supersedes_it(
    acceptance: Acceptance,
) -> None:
    """Correction ce026a94 packet 3: C was brought up to date with B
    (its tested head now contains B's merge) and its checks re-ran green:
    B is superseded by C in the same pass and no second repair is
    routed."""

    github = ScriptedGitHub()
    tick, repairs = await _repair_bound_to_3818_and_3824_red(
        acceptance, github, _compare("ahead")
    )

    report = await tick.tick_project("demo")

    row = _row(acceptance, MERGE_3824)
    assert row["state"] == "corrected"
    assert json.loads(row["correction_json"]) == {
        "kind": "successful_successor",
        "merge_sha": MERGE_3830,
    }
    assert report.registered_repairs == ()
    assert repairs.register_calls == [("demo", MERGE_3818)]


@pytest.mark.asyncio
async def test_same_pass_supersede_selects_exactly_the_just_recorded_failure(
    acceptance: Acceptance,
) -> None:
    """Correction ce026a94 packet 4. A' (#3818) is still running when
    this pass reads it; a competing reconciliation records it failed
    (Type Check) while this pass reads B (#3824). This pass then records
    B (FTS Integration Tests). The newest head C (#3830) fails A''s Type
    Check but passes B's check on a head containing B: B is superseded in
    the same pass, and exactly one repair -- A''s -- is registered."""

    github = ScriptedGitHub()
    tick, repairs = _wire(acceptance, github)
    github.responses[_runs_path(HEAD_3818)] = _in_progress(
        _pr_checks(HEAD_3818), "Type Check"
    )
    github.responses[_runs_path(HEAD_3824)] = _pr_checks(
        HEAD_3824, integration="failure"
    )
    github.responses[_runs_path(HEAD_3830)] = _pr_checks(
        HEAD_3830, typecheck="failure"
    )
    github.responses[_compare_path(MERGE_3818, HEAD_3824)] = _compare("diverged")
    github.responses[_compare_path(MERGE_3824, HEAD_3830)] = _compare("ahead")
    _green_branch(acceptance, MERGE_3818, MERGE_3824, MERGE_3830)
    acceptance.window.record_merge(_merge(MERGE_3818, HEAD_3818, 3818))
    acceptance.window.record_merge(_merge(MERGE_3824, HEAD_3824, 3824))
    acceptance.window.record_merge(_merge(MERGE_3830, HEAD_3830, 3830))

    def competing_reconciliation() -> None:
        github.responses[_runs_path(HEAD_3818)] = _pr_checks(
            HEAD_3818, typecheck="failure"
        )
        decision = acceptance.window.reconcile_at_intake("demo")
        assert decision.kind == "blocked_prior_failure"

    github.hooks[_runs_path(HEAD_3824)] = competing_reconciliation

    report = await tick.tick_project("demo")

    assert _row(acceptance, MERGE_3818)["state"] == "failed"
    assert _row(acceptance, MERGE_3818)["correction_json"] is None
    row = _row(acceptance, MERGE_3824)
    assert row["state"] == "corrected"
    assert json.loads(row["correction_json"]) == {
        "kind": "successful_successor",
        "merge_sha": MERGE_3830,
    }
    assert report.registered_repairs == (MERGE_3818,)
    assert repairs.register_calls == [("demo", MERGE_3818)]


@pytest.mark.parametrize(
    "payload",
    [
        pytest.param({"total_count": 0, "check_runs": []}, id="no-runs-at-all"),
        pytest.param(
            {
                "total_count": 2,
                "check_runs": [
                    _run(38001, DESTROY_PREVIEWS, HEAD_3818, "failure"),
                    _run(
                        38002,
                        "deploy-mission-control-preview",
                        HEAD_3818,
                        "failure",
                        app=CIRCLECI_APP,
                    ),
                ],
            },
            id="only-uncounted-runs",
        ),
    ],
)
@pytest.mark.asyncio
async def test_merged_pr_without_github_actions_runs_resolves(
    acceptance: Acceptance, payload: dict[str, Any]
) -> None:
    """Correction ce026a94 packet 5: a ``paths-ignore``/``[skip ci]``
    pull request has nothing for this authority to observe; the merge
    resolves (the CircleCI branch authority still judged it) instead of
    holding an unresolved slot forever.

    Critic S3: only once the merge is older than
    ``PULL_REQUEST_NO_RUNS_GRACE``. Before that an empty read may just be
    a pull request merged before GitHub created its runs, so the merge
    stays unresolved -- one second short of the window as well."""

    github = ScriptedGitHub()
    tick, repairs = _wire(acceptance, github)
    github.responses[_runs_path(HEAD_3818)] = GitHubResponse(200, payload)
    _green_branch(acceptance, MERGE_3818)
    acceptance.window.record_merge(_merge(MERGE_3818, HEAD_3818, 3818))

    for elapsed in (timedelta(0), PULL_REQUEST_NO_RUNS_GRACE - timedelta(seconds=1)):
        acceptance.window._now = lambda elapsed=elapsed: NOW + elapsed
        early = await tick.tick_project("demo")
        assert early.resolved == ()
        assert _row(acceptance, MERGE_3818)["state"] == "unresolved"

    acceptance.window._now = lambda: NOW + PULL_REQUEST_NO_RUNS_GRACE
    report = await tick.tick_project("demo")

    assert report.resolved == (MERGE_3818,)
    row = _row(acceptance, MERGE_3818)
    assert row["state"] == "resolved"
    assert f"no GitHub Actions check runs for {HEAD_3818}" in row["reason"]
    assert repairs.register_calls == []


@pytest.mark.asyncio
async def test_action_required_pr_check_is_a_failure_routed_to_repair(
    acceptance: Acceptance,
) -> None:
    """Correction ce026a94 packet 5: the pull request is already merged,
    so a check still waiting on approval can never run for it; it is a
    failure routed to CI repair, never an unresolved row forever."""

    github = ScriptedGitHub()
    tick, repairs = _wire(acceptance, github)
    github.responses[_runs_path(HEAD_3818)] = _pr_checks(
        HEAD_3818, typecheck="action_required"
    )
    _green_branch(acceptance, MERGE_3818)
    acceptance.window.record_merge(_merge(MERGE_3818, HEAD_3818, 3818))

    report = await tick.tick_project("demo")

    assert report.failed == (MERGE_3818,)
    row = _row(acceptance, MERGE_3818)
    assert row["state"] == "failed"
    assert row["reason"] == "check Type Check action_required"
    assert repairs.register_calls == [("demo", MERGE_3818)]
    wake = repairs.ci_repair_wake("demo", MERGE_3818)
    assert wake is not None
    assert "action_required" in wake.packet.evidence


@pytest.mark.asyncio
async def test_a_stuck_newest_head_never_blocks_an_older_proven_head(
    acceptance: Acceptance,
) -> None:
    """Correction ce026a94 packet 5: #3830, the newest head, is stuck
    (Type Check still running). #3824, older, passes #3818's checks on a
    head containing #3818, so it supersedes #3818 anyway."""

    github = ScriptedGitHub()
    tick, repairs = await _fail_3818(acceptance, github)
    github.responses[_runs_path(HEAD_3824)] = _pr_checks(HEAD_3824)
    github.responses[_compare_path(MERGE_3818, HEAD_3824)] = _compare("ahead")
    github.responses[_runs_path(HEAD_3830)] = _in_progress(
        _pr_checks(HEAD_3830), "Type Check"
    )
    _green_branch(acceptance, MERGE_3824, MERGE_3830)
    acceptance.window.record_merge(_merge(MERGE_3824, HEAD_3824, 3824))
    acceptance.window.record_merge(_merge(MERGE_3830, HEAD_3830, 3830))

    report = await tick.tick_project("demo")

    row = _row(acceptance, MERGE_3818)
    assert row["state"] == "corrected"
    assert json.loads(row["correction_json"]) == {
        "kind": "successful_successor",
        "merge_sha": MERGE_3824,
    }
    assert report.resolved == (MERGE_3824,)
    assert _row(acceptance, MERGE_3830)["state"] == "unresolved"
    assert repairs.register_calls == [("demo", MERGE_3818)]


# --- INFRA-578 packet 2(b): a failure recorded behind a resolved head ----


@pytest.mark.parametrize(
    ("compare", "superseded"),
    [
        pytest.param("ahead", True, id="head-contains-the-failure"),
        pytest.param("diverged", False, id="head-does-not-contain-the-failure"),
    ],
)
@pytest.mark.asyncio
async def test_a_resolved_head_supersedes_a_later_failure_only_when_it_contains_it(
    acceptance: Acceptance, compare: str, superseded: bool
) -> None:
    """#3818's PR checks are still running when #3824 merges and goes
    green. #3818 then fails Type Check behind the resolved head: the
    same-pass supersede tries that resolved head, and it clears #3818
    only when its tested head contains #3818 (``compare``); otherwise
    #3818 stays red and keeps its one routed repair."""

    github = ScriptedGitHub()
    tick, repairs = _wire(acceptance, github)
    github.responses[_runs_path(HEAD_3818)] = _in_progress(
        _pr_checks(HEAD_3818), "Type Check"
    )
    github.responses[_runs_path(HEAD_3824)] = _pr_checks(HEAD_3824)
    _green_branch(acceptance, MERGE_3818, MERGE_3824)
    acceptance.window.record_merge(_merge(MERGE_3818, HEAD_3818, 3818))
    acceptance.window.record_merge(_merge(MERGE_3824, HEAD_3824, 3824))
    first = await tick.tick_project("demo")
    assert first.resolved == (MERGE_3824,)
    assert _row(acceptance, MERGE_3818)["state"] == "unresolved"

    github.responses[_runs_path(HEAD_3818)] = _pr_checks(HEAD_3818, typecheck="failure")
    github.responses[_compare_path(MERGE_3818, HEAD_3824)] = _compare(compare)
    await tick.tick_project("demo")

    row = _row(acceptance, MERGE_3818)
    if superseded:
        assert row["state"] == "corrected"
        assert json.loads(row["correction_json"]) == {
            "kind": "successful_successor",
            "merge_sha": MERGE_3824,
        }
    else:
        assert row["state"] == "failed"
        assert row["correction_json"] is None
        assert repairs.ci_repair_wake("demo", MERGE_3818) is not None
    assert _row(acceptance, MERGE_3824)["state"] == "resolved"

    # Replay: nothing durable changes.
    before = _snapshot(acceptance)
    await tick.tick_project("demo")
    assert _snapshot(acceptance) == before
