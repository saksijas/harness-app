"""INFRA-384 S1: collect every failing CI check and group by root cause.

Pure unit tests for :mod:`hermes_orchestrator.ci_failure_groups`, then the
same behavior through the real reconcile entry points: ``CiWindow.
reconcile_at_intake`` and the periodic ``CiSettlementTick.tick_project``
over the real ``Database``-backed ledger.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.ci_failure_groups import (
    FailureSignature,
    failure_signature,
    group_failures,
)
from hermes_orchestrator.ci_window import (
    CiWindow,
    UnresolvedMerge,
    _failure_packet,
    _packet_to_dict,
)
from hermes_orchestrator.circleci import CiCheck
from hermes_orchestrator.db import Database
from hermes_orchestrator.github import (
    GitHubActionsClient,
    GitHubActionsStatusAdapter,
    GitHubResponse,
)
from tests.test_ci_settlement import (
    MULTI_MERGE_A,
    FakeCiRepairPort,
    FakeDeliveryPort,
    ScriptedStatusPort,
    _FakeGitHubTransport,
    _multi_authority_tick,
    _proven_merge,
    acceptance,  # noqa: F401 - pytest fixture
)
from tests.test_ci_window import (
    CANDIDATE,
    MERGE_A,
    NOW,
    REPOSITORY,
    FakeStatusPort,
    proven,
)

LABELS = {"circleci": "CircleCI", "github_actions": "GitHub Actions"}
WORKFLOW_1 = "pipeline 42 (p-1) workflow build-test (w-1) failed"
WORKFLOW_2 = "pipeline 42 (p-1) workflow nightly (w-2) failed"


def circle(*evidence: str, reason: str = "workflow build-test failed") -> CiCheck:
    return CiCheck(outcome="failure", reason=reason, evidence=evidence)


def gh_check(*evidence: str, reason: str = "check Lint failure") -> CiCheck:
    return CiCheck(outcome="failure", reason=reason, evidence=evidence)


def lint_line(run_id: int = 99, name: str = "Lint") -> str:
    return (
        f"check {name} run {run_id} "
        f"https://github.com/j-paterson/demo/actions/runs/{run_id} failure"
    )


# --- pure signatures and grouping ------------------------------------------


def test_signature_prefers_test_module_and_error_class_from_evidence() -> None:
    line = "job pytest (7) failed tests/test_app.py AssertionError"
    signature = failure_signature("circleci", "pytest", line)
    assert signature == FailureSignature(
        "circleci", "pytest", "tests/test_app.py", "AssertionError"
    )
    # Fallback: authority + job only.
    assert failure_signature("circleci", "pytest", "job pytest (7) failed") == (
        FailureSignature("circleci", "pytest")
    )


def test_group_key_is_a_stable_short_hash_of_the_signature() -> None:
    signature = FailureSignature("circleci", "pytest", "tests/test_app.py")
    canonical = json.dumps(signature.as_dict(), sort_keys=True, separators=(",", ":"))
    expected = hashlib.sha256(canonical.encode()).hexdigest()[:12]
    assert signature.group_key == expected
    assert FailureSignature("circleci", "pytest").group_key != expected
    assert FailureSignature("github_actions", "pytest").group_key != (
        FailureSignature("circleci", "pytest").group_key
    )


def test_same_job_in_two_workflows_coalesces_into_one_group() -> None:
    check = circle(
        WORKFLOW_1, "job pytest (1) failed", WORKFLOW_2, "job pytest (2) failed"
    )
    [group] = group_failures([("circleci", check)], merge_sha=MERGE_A)
    assert group.signature == FailureSignature("circleci", "pytest")
    # A check whose failures share one signature keeps its evidence verbatim.
    assert group.evidence == check.evidence
    assert group.reason == check.reason


def test_matrix_legs_of_one_github_job_coalesce() -> None:
    check = gh_check(
        lint_line(1, "test (ubuntu, 3.12)"), lint_line(2, "test (macos, 3.12)")
    )
    [group] = group_failures([("github_actions", check)], merge_sha=MERGE_A)
    assert group.signature == FailureSignature("github_actions", "test")


def test_distinct_jobs_split_with_their_workflow_context() -> None:
    check = circle(
        WORKFLOW_1,
        "job pytest (1) failed",
        "job lint (2) failed",
        "job deploy (3) canceled",
    )
    groups = group_failures([("circleci", check)], merge_sha=MERGE_A, labels=LABELS)
    assert [g.signature.job for g in groups] == ["lint", "pytest"]
    assert groups[0].evidence == (WORKFLOW_1, "job lint (2) failed")
    assert groups[1].evidence == (WORKFLOW_1, "job pytest (1) failed")
    assert groups[0].required_tests == (
        f"CircleCI: {WORKFLOW_1}",
        "CircleCI: job lint (2) failed",
    )
    assert groups[0].reproduction == (f"re-run CircleCI lint for merge {MERGE_A}")


def test_distinct_test_modules_in_one_job_split() -> None:
    check = circle(
        WORKFLOW_1,
        "job pytest (1) failed tests/test_a.py",
        "job pytest (1) failed tests/test_b.py",
    )
    groups = group_failures([("circleci", check)], merge_sha=MERGE_A)
    assert [g.signature.test_module for g in groups] == [
        "tests/test_a.py",
        "tests/test_b.py",
    ]
    assert groups[0].reproduction == "python -m pytest tests/test_a.py"


def test_ordering_is_authority_order_then_signature_and_is_deterministic() -> None:
    circle_check = circle(WORKFLOW_1, "job zeta (1) failed", "job alpha (2) failed")
    github = gh_check(lint_line())
    forward = group_failures(
        [("circleci", circle_check), ("github_actions", github)],
        merge_sha=MERGE_A,
    )
    assert [(g.signature.authority, g.signature.job) for g in forward] == [
        ("circleci", "alpha"),
        ("circleci", "zeta"),
        ("github_actions", "Lint"),
    ]
    again = group_failures(
        [("circleci", circle_check), ("github_actions", github)],
        merge_sha=MERGE_A,
    )
    assert again == forward


def test_unparseable_evidence_falls_back_to_authority_and_reason() -> None:
    check = circle("something unexpected", reason="workflow odd failed")
    [group] = group_failures([("circleci", check)], merge_sha=MERGE_A)
    assert group.signature == FailureSignature("circleci", "workflow odd failed")
    assert group.evidence == ("something unexpected",)


def _errored_pipeline(number: int, pipeline_id: str) -> CiCheck:
    # circleci.py's check(): the fallback shape a terminally errored
    # pipeline produces, with no workflow/job evidence line at all.
    return circle(
        f"pipeline {number} ({pipeline_id}) state errored "
        "(configuration or setup error)",
        reason=f"pipeline {number} errored before workflows ran",
    )


def test_circleci_errored_pipeline_recurrences_share_one_group_key() -> None:
    # INFRA-384 correction 804a4112 packet 4: the reason embeds the
    # pipeline number, so without normalising it every recurrence of the
    # same root cause would get a fresh fallback signature.
    first = _errored_pipeline(42, "aaaaaaaa-0000-0000-0000-000000000000")
    second = _errored_pipeline(99, "bbbbbbbb-1111-1111-1111-111111111111")

    [group_a] = group_failures([("circleci", first)], merge_sha=MERGE_A)
    [group_b] = group_failures([("circleci", second)], merge_sha=MERGE_A)

    assert group_a.group_key == group_b.group_key
    assert group_a.signature.job == group_b.signature.job
    # The original (unnormalised) reason is still kept for display.
    assert group_a.reason == first.reason
    assert group_b.reason == second.reason


# --- through CiWindow.reconcile_at_intake ----------------------------------


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def make_window(database: Database, circle_port: Any, github_port: Any) -> CiWindow:
    return CiWindow(
        database=database,
        status=circle_port,
        github_status=github_port,
        max_unresolved=2,
        now=lambda: NOW,
        ci_policy=lambda _: ("circleci", "github_actions"),
    )


def stored_packet(database: Database, merge_sha: str) -> dict[str, Any]:
    row = database.execute(
        "SELECT packet_json FROM ci_merge_ledger WHERE merge_sha = ?",
        (merge_sha,),
    ).fetchone()
    return json.loads(row["packet_json"])


def item_for(merge_sha: str = MERGE_A) -> UnresolvedMerge:
    return UnresolvedMerge(
        project_key="demo",
        merge_sha=merge_sha,
        repository=REPOSITORY,
        pr_number=14,
        candidate_sha=CANDIDATE,
        candidate_branch="feature/eng-9",
        integration_branch="main",
        recorded_at=NOW.isoformat(),
    )


def test_two_failing_authorities_produce_two_groups(database: Database) -> None:
    circle_port, github_port = FakeStatusPort(), FakeStatusPort()
    window = make_window(database, circle_port, github_port)
    window.record_merge(proven())
    circle_check = circle(WORKFLOW_1, "job pytest (1) failed")
    circle_port.results[MERGE_A] = circle_check
    github_port.results[MERGE_A] = gh_check(lint_line())

    decision = window.reconcile_at_intake("demo")

    assert decision.kind == "blocked_prior_failure"
    # Both authorities were read for the exact merge sha.
    assert len(circle_port.calls) == 1 and len(github_port.calls) == 1
    stored = stored_packet(database, MERGE_A)
    today = _packet_to_dict(_failure_packet(item_for(), circle_check))
    # Existing single-packet readers see exactly the first authority's
    # pre-INFRA-384 packet.
    assert {k: v for k, v in stored.items() if k != "failure_groups"} == today
    assert decision.packet == window.failure_packet("demo", MERGE_A)
    groups = window.failure_groups("demo", MERGE_A)
    assert [g["failure_signature"]["authority"] for g in groups] == [
        "circleci",
        "github_actions",
    ]
    assert groups[0]["group_key"] != groups[1]["group_key"]
    assert "GitHub Actions" in groups[1]["evidence"]
    assert groups[1]["required_tests"] == [f"GitHub Actions: {lint_line()}"]
    assert groups[1]["reviewed_sha"] == CANDIDATE


def test_single_failure_is_todays_packet_plus_group_fields(
    database: Database,
) -> None:
    circle_port, github_port = FakeStatusPort(), FakeStatusPort()
    window = make_window(database, circle_port, github_port)
    window.record_merge(proven())
    circle_port.results[MERGE_A] = CiCheck(
        outcome="success", reason="all workflows succeeded"
    )
    check = gh_check(lint_line())
    github_port.results[MERGE_A] = check

    window.reconcile_at_intake("demo")

    stored = stored_packet(database, MERGE_A)
    signature = FailureSignature("github_actions", "Lint")
    assert stored == {
        **_packet_to_dict(
            _failure_packet(item_for(), check, provider="github_actions")
        ),
        "group_key": signature.group_key,
        "failure_signature": signature.as_dict(),
    }
    assert window.failure_groups("demo", MERGE_A) == (stored,)


def test_related_failures_in_one_authority_coalesce(database: Database) -> None:
    circle_port, github_port = FakeStatusPort(), FakeStatusPort()
    window = make_window(database, circle_port, github_port)
    window.record_merge(proven())
    circle_port.results[MERGE_A] = circle(
        WORKFLOW_1, "job pytest (1) failed", WORKFLOW_2, "job pytest (2) failed"
    )
    github_port.results[MERGE_A] = CiCheck(
        outcome="success", reason="all check runs succeeded"
    )

    window.reconcile_at_intake("demo")

    [group] = window.failure_groups("demo", MERGE_A)
    assert group["failure_signature"]["job"] == "pytest"
    assert "failure_groups" not in stored_packet(database, MERGE_A)


def test_replayed_reconcile_writes_nothing_and_rereads_nothing(
    database: Database,
) -> None:
    circle_port, github_port = FakeStatusPort(), FakeStatusPort()
    window = make_window(database, circle_port, github_port)
    window.record_merge(proven())
    circle_port.results[MERGE_A] = circle(WORKFLOW_1, "job pytest (1) failed")
    github_port.results[MERGE_A] = gh_check(lint_line())

    window.reconcile_at_intake("demo")
    before = [
        dict(row)
        for row in database.execute(
            "SELECT * FROM ci_merge_ledger ORDER BY rowid"
        ).fetchall()
    ]
    events = database.scalar("SELECT COUNT(*) FROM events")
    groups = window.failure_groups("demo", MERGE_A)

    replay = CiWindow(
        database=database,
        status=circle_port,
        github_status=github_port,
        max_unresolved=2,
        now=lambda: NOW,
        ci_policy=lambda _: ("circleci", "github_actions"),
    ).reconcile_at_intake("demo")

    assert replay.kind == "blocked_prior_failure"
    after = [
        dict(row)
        for row in database.execute(
            "SELECT * FROM ci_merge_ledger ORDER BY rowid"
        ).fetchall()
    ]
    assert after == before
    assert database.scalar("SELECT COUNT(*) FROM events") == events
    assert window.failure_groups("demo", MERGE_A) == groups
    assert len(circle_port.calls) == 1 and len(github_port.calls) == 1


# --- through CiSettlementTick.tick_project ---------------------------------


def _check_run(run_id: int, name: str, conclusion: str) -> dict[str, Any]:
    return {
        "id": run_id,
        "name": name,
        "status": "completed",
        "conclusion": conclusion,
        "html_url": f"https://github.com/j-paterson/demo/actions/runs/{run_id}",
        "head_sha": MULTI_MERGE_A,
        "check_suite": {"id": 900},
        "app": {"id": 15368, "slug": "github-actions"},
    }


@pytest.mark.asyncio
async def test_tick_groups_independent_failures_and_skips_a_superseded_run(
    acceptance: Any,  # noqa: F811 - pytest fixture
) -> None:
    """Two independent groups (CircleCI pytest, GitHub Types); the GitHub
    ``Lint`` failure of run 50 was superseded by its green rerun 51 and is
    never grouped. One repair wake per merge sha (S3 routing needs a
    merged review, which this ledger-only merge lacks, so it refuses with
    zero writes). A replayed tick writes nothing new and yields
    byte-identical groups."""

    transport = _FakeGitHubTransport(
        GitHubResponse(
            200,
            {
                "total_count": 3,
                "check_runs": [
                    _check_run(50, "Lint", "failure"),
                    _check_run(51, "Lint", "success"),
                    _check_run(60, "Types", "failure"),
                ],
            },
        )
    )
    github_port = GitHubActionsStatusAdapter(GitHubActionsClient(transport=transport))
    repairs, delivery = FakeCiRepairPort(), FakeDeliveryPort()
    tick = _multi_authority_tick(acceptance, github_port, repairs, delivery)
    acceptance.window.record_merge(_proven_merge(MULTI_MERGE_A))
    acceptance.ci.results[MULTI_MERGE_A] = circle(WORKFLOW_1, "job pytest (1) failed")

    report = await tick.tick_project("demo")

    assert report.failed == (MULTI_MERGE_A,)
    assert report.registered_repairs == (MULTI_MERGE_A,)
    assert len(repairs.wakes) == 1
    groups = acceptance.window.failure_groups("demo", MULTI_MERGE_A)
    assert [
        (g["failure_signature"]["authority"], g["failure_signature"]["job"])
        for g in groups
    ] == [("circleci", "pytest"), ("github_actions", "Types")]
    assert all("run 50" not in g["evidence"] for g in groups)

    def snapshot() -> tuple[Any, ...]:
        ledger = acceptance.database.execute(
            "SELECT packet_json, state, reason, updated_at FROM ci_merge_ledger "
            "ORDER BY rowid"
        ).fetchall()
        return (
            [tuple(row) for row in ledger],
            acceptance.database.scalar("SELECT COUNT(*) FROM events"),
        )

    before = snapshot()
    report2 = await tick.tick_project("demo")
    assert report2.registered_repairs == ()
    assert snapshot() == before
    assert acceptance.window.failure_groups("demo", MULTI_MERGE_A) == groups


@pytest.mark.asyncio
async def test_tick_single_failure_registers_todays_packet(
    acceptance: Any,  # noqa: F811 - pytest fixture
) -> None:
    github_port = ScriptedStatusPort()
    repairs, delivery = FakeCiRepairPort(), FakeDeliveryPort()
    tick = _multi_authority_tick(acceptance, github_port, repairs, delivery)
    acceptance.window.record_merge(_proven_merge(MULTI_MERGE_A))
    acceptance.ci.results[MULTI_MERGE_A] = CiCheck(
        outcome="success", reason="all workflows succeeded"
    )
    check = gh_check(lint_line())
    github_port.results[MULTI_MERGE_A] = check

    await tick.tick_project("demo")

    [item] = acceptance.window.failed_items("demo")
    expected = _failure_packet(item, check, provider="github_actions")
    assert repairs.wakes[("demo", MULTI_MERGE_A)].packet == expected
    [group] = acceptance.window.failure_groups("demo", MULTI_MERGE_A)
    assert group["group_key"] == FailureSignature("github_actions", "Lint").group_key
