"""INFRA-580 scenario (e): a red integration branch gets ONE repair and
approved merges are held until it is green (the INFRA-578 acceptance).

With ``ci_pre_merge_gate: true`` for the project, every step is a real
``hermes-orchestrator`` invocation through :meth:`E2EHarness.run_cli`:

1. ENG-1 merges (the scenario (a) path) and CircleCI reports its merge
   red. ``ci-settle`` registers exactly one repair and wakes the bound
   Sol merger with it; a second ``ci-settle`` registers nothing new.
2. ENG-2 is approved while the branch is red: ``review submit`` defers it
   with ``integration_head_red`` and GitHub sees no merge call.
3. Sol merges its own corrective pull request (arranged at the GitHub
   boundary, as Sol does it with ``gh``) and reports it with
   ``merge ci-repair merged``. The corrective merge's CI is green, so
   ``ci-settle`` resolves the red run and ``merge settle`` releases and
   merges ENG-2.

The Builder route (Sol escalates the failure to the lead as a
``ci_failure`` correction) is pinned as a strict xfail: the lead's fix
candidate is refused ``provenance_partial`` because escalation leaves the
already-merged issue with no producing work claim (see
``ESCALATED_FIX_PROVENANCE_DEFECT``).
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.e2e.harness import (
    GITHUB_REPO,
    LEAD_CELL,
    LEAD_SESSION,
    PROJECT,
    E2EHarness,
    git,
)

FIRST = "ENG-1"
SECOND = "ENG-2"
CORRECTIVE_PR = 4100
CORRECTIVE_BRANCH = "ci-repair/eng-1"
HOLD = "integration_head_red"

ESCALATED_FIX_PROVENANCE_DEFECT = (
    "INFRA-661: after `merge ci-repair escalate` the merged issue is "
    "in_development with its development work claim closed, and "
    "`issue claim` refuses it as not admitted, so the lead's fix for the "
    "ci_failure correction captures partial provenance and `issue submit "
    "--correction` is refused provenance_partial"
)


class EscalatedFixProvenanceDefect(Exception):
    """Raised only at the defect: the fix's candidate submit refused
    ``provenance_partial``. The xfail expects exactly this, so a setup
    failure or any other refusal fails the test."""


def enable_pre_merge_gate(e2e: E2EHarness) -> None:
    """Opt the project in: ``ci_pre_merge_gate`` is a per-project key."""

    projects = e2e.repo_root / "config" / "projects.yaml"
    projects.write_text(
        projects.read_text(encoding="utf-8") + "    ci_pre_merge_gate: true\n",
        encoding="utf-8",
    )
    e2e.mark("enable-ci-pre-merge-gate", detail="projects.yaml")


def merge_pulls(e2e: E2EHarness) -> list[str]:
    return [
        path
        for method, path, _query, _body in e2e.fakes.github.requests
        if method == "PUT" and path.endswith("/merge")
    ]


def claim_and_submit(e2e: E2EHarness, issue: str, filename: str) -> dict[str, Any]:
    """issue claim -> target-issue-ack -> the lead's commit -> issue submit."""

    slug = issue.lower()
    claimed = e2e.run_cli(
        "issue", "claim", issue, "--project", PROJECT, "--cell", LEAD_CELL,
        "--session", LEAD_SESSION, "--instruction", f"implement {issue}",
        "--json", step=f"issue-claim-{slug}",
    )  # fmt: skip
    assert claimed.exit_code == 0, claimed.output
    acked = e2e.run_cli(
        "target-issue-ack", claimed.json["assignment_id"],
        "--session", LEAD_SESSION, "--json", step=f"target-issue-ack-{slug}",
    )  # fmt: skip
    assert acked.exit_code == 0, acked.output
    lane = e2e.root / f"project-issue-{issue}"
    candidate = e2e.lead_commit_and_push(lane, filename, f"{issue}\n")
    submitted = e2e.run_cli(
        "issue", "submit", issue, "--json", step=f"issue-submit-{slug}"
    )
    assert submitted.exit_code == 0, submitted.output
    assert submitted.json["delivered"] is True
    return {"lane": lane, "sha": candidate, "event_id": submitted.json["event_id"]}


def review_accept(
    e2e: E2EHarness, issue: str, submitted: dict[str, Any], *, step: str
) -> Any:
    verdict = {
        "verdict": "ACCEPT",
        "repository": GITHUB_REPO,
        "branch": f"feature/{issue.lower()}",
        "reviewed_sha": submitted["sha"],
        "packets": [],
    }
    return e2e.run_cli(
        "review", "submit", "--project", PROJECT, "--issue", issue,
        "--event", submitted["event_id"], "--candidate-sha", submitted["sha"],
        "--thread", "thr_demo", "--generation", "1", "--verdict", "-",
        stdin=json.dumps(verdict), step=step,
    )  # fmt: skip


def repairs_registered(e2e: E2EHarness) -> int:
    return int(
        e2e.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'ci_repair.registered'"
        )
    )


def red_branch_with_a_held_merge(e2e: E2EHarness) -> dict[str, Any]:
    """Steps 1 and 2: ENG-1 merges red, one repair, ENG-2 is held."""

    enable_pre_merge_gate(e2e)
    for issue in (FIRST, SECOND):
        added = e2e.run_cli(
            "queue-add", issue, "--project", PROJECT, "--priority", "2",
            "--operator-instruction", f"chat-{issue}", "--json",
            step=f"queue-add-{issue.lower()}",
        )  # fmt: skip
        assert added.exit_code == 0, added.output
    e2e.seed_live_lead_seat()

    first = claim_and_submit(e2e, FIRST, "first.py")
    e2e.converge_project_team()
    merged = review_accept(e2e, FIRST, first, step="review-submit-eng-1")
    assert merged.exit_code == 0, merged.output
    assert merged.json["merger_turn"] == "merged"
    red_sha = git(e2e.origin, "rev-parse", "refs/heads/main")
    git(e2e.origin, "merge-base", "--is-ancestor", first["sha"], red_sha)

    # CircleCI reports ENG-1's merge red: exactly one repair is registered
    # and delivered to the bound Sol merger.
    e2e.fakes.circleci.status_by_sha[red_sha] = "failed"
    e2e.mark("circleci-reports-merge-red", detail=red_sha)
    settled = e2e.run_cli("ci-settle", "--project", PROJECT, "--json")
    assert settled.exit_code == 0, settled.output
    assert settled.json["failed"] == [red_sha]
    assert settled.json["registered_repairs"] == [red_sha]
    events = settled.diff.event_types()
    assert events.count("ci_repair.registered") == 1
    assert "ci_repair.delivered" in events
    assert repairs_registered(e2e) == 1

    # Another tick sees the same red head and registers nothing new.
    again = e2e.run_cli(
        "ci-settle", "--project", PROJECT, "--json", step="ci-settle-again"
    )
    assert again.exit_code == 0, again.output
    assert again.json["failed"] == [red_sha]
    assert again.json["registered_repairs"] == []
    assert "ci_repair.registered" not in again.diff.event_types()
    assert repairs_registered(e2e) == 1

    # ENG-2 is approved while the branch is red: held, never merged.
    second = claim_and_submit(e2e, SECOND, "second.py")
    merges_before = merge_pulls(e2e)
    held = review_accept(e2e, SECOND, second, step="review-submit-eng-2-held")
    assert held.exit_code == 0, held.output
    assert held.json["merger_turn"] == "deferred"
    assert (
        f"integration_head evidence {HOLD} (merge {red_sha} " in (held.json["reason"])
    )
    assert merge_pulls(e2e) == merges_before
    assert git(e2e.origin, "rev-parse", "refs/heads/main") == red_sha
    assert (
        e2e.scalar("SELECT state FROM admitted_issues WHERE issue_id = ?", (SECOND,))
        == "review"
    )
    return {"first": first, "second": second, "red_sha": red_sha}


def test_red_integration_branch_gets_one_repair_and_holds_merges(
    e2e: E2EHarness,
) -> None:
    story = red_branch_with_a_held_merge(e2e)
    red_sha = story["red_sha"]

    # Sol opens and merges its own corrective pull request on GitHub.
    lane = story["first"]["lane"]
    git(lane, "fetch", "origin", "main")
    git(lane, "checkout", "-b", CORRECTIVE_BRANCH, "origin/main")
    corrective_head = e2e.lead_commit_and_push(lane, "repair.py", "green\n")
    github = e2e.fakes.github
    github.add_pull(
        number=CORRECTIVE_PR, head_ref=CORRECTIVE_BRANCH, head_sha=corrective_head
    )
    corrective_merge = github.request(
        "PUT",
        f"/repos/{GITHUB_REPO}/pulls/{CORRECTIVE_PR}/merge",
        body={"sha": corrective_head},
    ).payload["sha"]
    assert git(e2e.origin, "rev-parse", "refs/heads/main") == corrective_merge
    e2e.mark("sol-merges-corrective-pr", detail=f"#{CORRECTIVE_PR}")

    repaired = e2e.run_cli(
        "merge", "ci-repair", "merged", "--project", PROJECT,
        "--merge-sha", red_sha, "--corrective-merge-sha", corrective_merge,
        "--corrective-head", corrective_head, "--pr", str(CORRECTIVE_PR),
        "--branch", CORRECTIVE_BRANCH, "--json", step="ci-repair-merged",
    )  # fmt: skip
    assert repaired.exit_code == 0, repaired.output
    assert repaired.json["state"] == "repaired"
    assert repaired.diff.event_types() == ["ci_repair.repaired"]

    # The corrective merge's CI is green: the red run is over.
    green = e2e.run_cli(
        "ci-settle", "--project", PROJECT, "--json", step="ci-settle-green"
    )
    assert green.exit_code == 0, green.output
    assert green.json["failed"] == []
    assert green.json["resolved"] == [corrective_merge]
    ledger = e2e.query("SELECT merge_sha, state FROM ci_merge_ledger ORDER BY rowid")
    assert ledger == [
        {"merge_sha": red_sha, "state": "corrected"},
        {"merge_sha": corrective_merge, "state": "resolved"},
    ]

    # The held approval is released and merges on top of the repair.
    released = e2e.run_cli("merge", "settle", "--project", PROJECT, "--json")
    assert released.exit_code == 0, released.output
    assert [(each["issue_id"], each["state"]) for each in released.json] == [
        (SECOND, "merged")
    ]
    assert "review.merged" in released.diff.event_types()
    final = git(e2e.origin, "rev-parse", "refs/heads/main")
    git(e2e.origin, "merge-base", "--is-ancestor", corrective_merge, final)
    git(e2e.origin, "merge-base", "--is-ancestor", story["second"]["sha"], final)
    assert e2e.query(
        "SELECT issue_id, state FROM admitted_issues ORDER BY issue_id"
    ) == [{"issue_id": FIRST, "state": "done"}, {"issue_id": SECOND, "state": "done"}]
    assert repairs_registered(e2e) == 1

    written = json.loads(
        e2e.write_artifact("red-integration-branch").read_text(encoding="utf-8")
    )
    assert all(
        entry["exit_code"] == 0 and entry["refusal_code"] is None
        for entry in written["steps"]
        if entry["kind"] == "cli"
    )


@pytest.mark.xfail(
    reason=ESCALATED_FIX_PROVENANCE_DEFECT,
    strict=True,
    raises=EscalatedFixProvenanceDefect,
)
def test_red_integration_branch_repaired_by_the_builder(e2e: E2EHarness) -> None:
    story = red_branch_with_a_held_merge(e2e)
    red_sha = story["red_sha"]

    # Sol hands the failure to the lead as a ci_failure correction.
    escalated = e2e.run_cli(
        "merge", "ci-repair", "escalate", "--project", PROJECT,
        "--merge-sha", red_sha, "--reason", "needs the Builder's judgment",
        "--json", step="ci-repair-escalate",
    )  # fmt: skip
    assert escalated.exit_code == 0, escalated.output
    correction_id = escalated.json["correction_id"]

    def hermes(payload: dict[str, Any], step: str) -> Any:
        ran = e2e.run_cli("hermes-command", "--json", json.dumps(payload), step=step)
        assert ran.exit_code == 0, ran.output
        assert ran.json["code"] == "accepted", ran.json
        return ran.json["state"]

    fetched = hermes(
        {"intent": "fetch_correction", "correction_id": correction_id},
        "fetch-correction",
    )
    hermes(
        {
            "intent": "ack_correction",
            "correction_id": correction_id,
            "observed_count": fetched["declared_count"],
            "payload_sha256": fetched["payload_sha256"],
        },
        "ack-correction",
    )

    # The lead's fix on the failed branch, bound to the correction.
    lane = story["first"]["lane"]
    fix = e2e.lead_commit_and_push(lane, "fix.py", "green\n")
    submitted = e2e.run_cli(
        "issue", "submit", FIRST, "--correction", correction_id, "--json",
        step="issue-submit-fix",
    )  # fmt: skip
    if submitted.exit_code != 0:
        refusal_code = (submitted.json or {}).get("blocker", {}).get("reason_code")
        assert refusal_code == "provenance_partial", submitted.output
        raise EscalatedFixProvenanceDefect(submitted.output)
    assert submitted.json["delivered"] is True

    # The fix merges through the hold's repair exemption.
    fixed = review_accept(
        e2e,
        FIRST,
        {"sha": fix, "event_id": submitted.json["event_id"]},
        step="review-submit-fix",
    )
    assert fixed.exit_code == 0, fixed.output
    assert fixed.json["merger_turn"] == "merged"
    assert repairs_registered(e2e) == 1
