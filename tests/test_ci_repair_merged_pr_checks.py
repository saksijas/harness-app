"""INFRA-550 correction ce026a94 packet 1: the repair lands first.

A Reviewer's corrective PR merged before the ledger ever recorded the
origin merge ``failed`` (the origin row is still ``unresolved``, or was
``resolved`` under the old merge-sha-only rule while its own PR checks
were red). ``ci-repair-merged`` re-reads the origin's own pull-request
checks through the ``github_pull_request`` authority and, only on a
proven ``failure``, records the origin failed and binds the corrective
merge as its repair in one transaction.

Every test drives the real entry point the CLI delegates to
(``MergeFlow.record_ci_repair_merged``) over a real migrated database,
with the real ``GitHubPullRequestChecksAdapter``/``GitHubActionsClient``
parsing GitHub-shaped check-run payloads from a scripted transport.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.ci_window import CiRepairLedgerStateRefused
from hermes_orchestrator.github import (
    GitHubActionsClient,
    GitHubPullRequestChecksAdapter,
    GitHubResponse,
)
from tests.test_ci_window_pull_request_checks import (
    NON_BLOCKING,
    ScriptedGitHub,
    _pr_checks,
)
from tests.test_merge_flow import (
    REPAIR_PROJECT,
    REPAIR_REPOSITORY,
    _FakeKeychain,
    _flow_over,
    _prove_corrective_merged,
    _repair_dump,
    _RepairFakeGithub,
    _seed_ci_ledger_row,
    _sha40,
)

AUTHORITIES = ("circleci", "github_pull_request")


def _runs_path(sha: str) -> str:
    return f"/repos/{REPAIR_REPOSITORY}/commits/{sha}/check-runs"


def _origin_flow(
    tmp_path: Path,
    *,
    label: str,
    origin_pr: int,
    corrective_pr: int,
    origin_state: str,
    origin_checks: dict[str, str],
) -> dict[str, Any]:
    flow: Any = _flow_over(tmp_path, _FakeKeychain())
    database = flow.database
    assert database is not None
    checks = ScriptedGitHub()
    flow.window._pull_request_status = GitHubPullRequestChecksAdapter(
        GitHubActionsClient(transport=checks),
        non_blocking_checks=lambda _repository: NON_BLOCKING,
    )
    flow.window._ci_policy = lambda _project_key: AUTHORITIES

    origin_sha = _sha40(f"{label}-origin-merge-{origin_pr}")
    origin_head = _sha40(f"{label}-origin-head-{origin_pr}")
    _seed_ci_ledger_row(
        database,
        merge_sha=origin_sha,
        pr_number=origin_pr,
        candidate_sha=origin_head,
        candidate_branch=f"feature/origin-{origin_pr}",
        state=origin_state,
    )
    checks.responses[_runs_path(origin_head)] = _pr_checks(origin_head, **origin_checks)

    corrective = {
        "pr_number": corrective_pr,
        "branch": f"feature/corrective-{corrective_pr}",
        "corrective_head": _sha40(f"{label}-corrective-head-{corrective_pr}"),
        "corrective_merge_sha": _sha40(f"{label}-corrective-merge-{corrective_pr}"),
    }
    github = _RepairFakeGithub()
    flow.reviews._github = github
    _prove_corrective_merged(
        flow,
        github,
        pr_number=corrective_pr,
        branch=corrective["branch"],
        head_sha=corrective["corrective_head"],
        merge_sha=corrective["corrective_merge_sha"],
    )
    return {
        "flow": flow,
        "database": database,
        "checks": checks,
        "origin_sha": origin_sha,
        "origin_head": origin_head,
        "corrective": corrective,
    }


def _merged(case: dict[str, Any]) -> Any:
    return case["flow"].record_ci_repair_merged(
        REPAIR_PROJECT, failed_merge_sha=case["origin_sha"], **case["corrective"]
    )


def _origin_row(case: dict[str, Any]) -> Any:
    return (
        case["database"]
        .execute(
            "SELECT state, reason, packet_json, correction_json FROM "
            "ci_merge_ledger WHERE project_key = ? AND merge_sha = ?",
            (REPAIR_PROJECT, case["origin_sha"]),
        )
        .fetchone()
    )


def _events(case: dict[str, Any], event_type: str) -> list[dict[str, Any]]:
    return [
        json.loads(row["payload_json"])
        for row in case["database"]
        .execute(
            "SELECT payload_json FROM events WHERE event_type = ? ORDER BY rowid",
            (event_type,),
        )
        .fetchall()
    ]


@pytest.mark.parametrize(
    ("origin_state", "origin_pr", "corrective_pr"),
    [
        pytest.param("unresolved", 3818, 3827, id="origin-unresolved"),
        pytest.param("resolved", 3819, 3828, id="origin-resolved-by-old-rule"),
    ],
)
def test_repair_landing_first_records_the_origin_failed_and_binds_it(
    tmp_path: Path, origin_state: str, origin_pr: int, corrective_pr: int
) -> None:
    case = _origin_flow(
        tmp_path,
        label=origin_state,
        origin_pr=origin_pr,
        corrective_pr=corrective_pr,
        origin_state=origin_state,
        origin_checks={"typecheck": "failure"},
    )
    receipt = _merged(case)

    assert receipt.path == "failed_wake"
    assert receipt.origin_failure_recorded is True
    assert receipt.custody_record is None
    row = _origin_row(case)
    assert row["state"] == "corrected"
    assert row["reason"] == "check Type Check failure"
    packet = json.loads(row["packet_json"])
    assert packet["reviewed_sha"] == case["origin_head"]
    assert "Type Check" in packet["evidence"]
    if origin_state == "unresolved":
        assert packet["pending_authorities"] == ["circleci"]
    else:
        assert "pending_authorities" not in packet
    assert json.loads(row["correction_json"]) == {
        "kind": "reviewer_ci_repair",
        "corrective_merge_sha": case["corrective"]["corrective_merge_sha"],
        "pr_number": corrective_pr,
    }
    recorded = _events(case, "ci_window.origin_failure_recorded")
    assert recorded == [
        {
            "project_key": REPAIR_PROJECT,
            "merge_sha": case["origin_sha"],
            "provider": "github_pull_request",
            "prior_state": origin_state,
            "reason": "check Type Check failure",
        }
    ]
    # No repair wake was ever registered for this origin, and none
    # is created now: the corrective merge IS its repair.
    merger = case["flow"].merger
    assert merger.ci_repair_wake(REPAIR_PROJECT, case["origin_sha"]) is None
    assert case["checks"].calls == [_runs_path(case["origin_head"])]

    before = _repair_dump(case["database"])
    replay = _merged(case)

    assert replay.path == "failed_wake"
    assert replay.origin_failure_recorded is False
    assert _repair_dump(case["database"]) == before
    assert case["checks"].calls == [_runs_path(case["origin_head"])]


@pytest.mark.parametrize(
    ("origin_state", "origin_pr", "corrective_pr", "origin_checks"),
    [
        pytest.param("unresolved", 3830, 3831, {}, id="unresolved-passing"),
        pytest.param("resolved", 3832, 3833, {}, id="resolved-passing"),
        pytest.param(
            "unresolved",
            3834,
            3835,
            {"typecheck": None},
            id="unresolved-still-running",
        ),
    ],
)
def test_origin_whose_pr_checks_did_not_fail_still_refuses_with_zero_writes(
    tmp_path: Path,
    origin_state: str,
    origin_pr: int,
    corrective_pr: int,
    origin_checks: dict[str, Any],
) -> None:
    case = _origin_flow(
        tmp_path,
        label=f"{origin_state}-{origin_pr}",
        origin_pr=origin_pr,
        corrective_pr=corrective_pr,
        origin_state=origin_state,
        origin_checks=origin_checks,
    )
    if origin_checks:
        response = case["checks"].responses[_runs_path(case["origin_head"])]
        for run in response.payload["check_runs"]:
            if run["name"] == "Type Check":
                run["status"] = "in_progress"
    before = _repair_dump(case["database"])

    with pytest.raises(CiRepairLedgerStateRefused) as refused:
        _merged(case)

    assert refused.value.code == "stale_origin_ledger_state"
    assert _repair_dump(case["database"]) == before
    assert _origin_row(case)["state"] == origin_state
    assert case["checks"].calls == [_runs_path(case["origin_head"])]


def test_unreadable_origin_pr_checks_refuse_with_zero_writes(
    tmp_path: Path,
) -> None:
    case = _origin_flow(
        tmp_path,
        label="unreadable",
        origin_pr=3836,
        corrective_pr=3837,
        origin_state="unresolved",
        origin_checks={"typecheck": "failure"},
    )
    case["checks"].responses[_runs_path(case["origin_head"])] = GitHubResponse(502, {})
    before = _repair_dump(case["database"])

    with pytest.raises(CiRepairLedgerStateRefused) as refused:
        _merged(case)

    assert refused.value.code == "stale_origin_ledger_state"
    assert _repair_dump(case["database"]) == before
