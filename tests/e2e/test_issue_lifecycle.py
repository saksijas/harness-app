"""INFRA-580 scenario (a): one issue from queue admission to settlement.

queue-add -> target-issue -> target-issue-ack -> candidate submit ->
submit-review (the approved verdict merges the pull request) ->
merge-settle -> ci-settle -> settle, every step a real
``hermes-orchestrator`` invocation through :meth:`E2EHarness.run_cli`.

Two preconditions no one-shot CLI command produces are ARRANGED (and
recorded as ``arrange`` transcript entries), each documented on its
helper: the live lead seat the daemon's cmux/Claude launch leaves behind
(``seed_live_lead_seat``), and the daemon-only Fable/Sol pair
reconciliation (``converge_project_team``). The lead's own work is a real
commit pushed to the real bare ``origin``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from tests.e2e.harness import (
    GITHUB_REPO,
    LEAD_CELL,
    LEAD_SESSION,
    PROJECT,
    E2EHarness,
    git,
)

ISSUE = "ENG-7"
BRANCH = "feature/eng-7"


def drive_issue_lifecycle(e2e: E2EHarness) -> dict[str, Any]:
    """Drive scenario (a), asserting every step; return key identities."""

    # 1. queue-add: the issue is durably admitted, queued.
    added = e2e.run_cli(
        "queue-add", ISSUE, "--project", PROJECT, "--priority", "2",
        "--operator-instruction", "chat-7", "--json",
    )  # fmt: skip
    assert added.exit_code == 0, added.output
    assert added.json["state"] == "queued"
    assert [row["state"] for row in added.diff.inserted("admitted_issues")] == [
        "queued"
    ]

    e2e.seed_live_lead_seat()

    # 2. target-issue: an assignment is published to the live seat, with a
    #    real git worktree leased on the issue branch.
    targeted = e2e.run_cli(
        "target-issue", ISSUE, "--project", PROJECT, "--cell", LEAD_CELL,
        "--session", LEAD_SESSION, "--instruction", "implement ENG-7", "--json",
    )  # fmt: skip
    assert targeted.exit_code == 0, targeted.output
    assert targeted.refusal_code is None
    assert targeted.json["state"] == "published"
    assert targeted.json["branch"] == BRANCH
    assert targeted.json["queue_transition"] == "queued->in_development"
    assert len(targeted.diff.inserted("lead_assignments")) == 1
    assert len(targeted.diff.inserted("work_claims")) == 1
    assert len(targeted.diff.inserted("worktree_leases")) == 1
    assert "assignment.published" in targeted.diff.event_types()
    lane = e2e.root / "project-issue-ENG-7"
    assert git(lane, "branch", "--show-current") == BRANCH

    # 3. target-issue-ack: the seat acknowledges; the issue starts and is
    #    projected to Linear's In Development.
    acked = e2e.run_cli(
        "target-issue-ack", e2e.alias(targeted.json["assignment_id"], "<assignment>"),
        "--session", LEAD_SESSION, "--json",
    )  # fmt: skip
    assert acked.exit_code == 0, acked.output
    assert acked.json["activated"] is True
    assert acked.diff.event_types() == ["issue.started", "assignment.acknowledged"]
    assert e2e.fakes.linear_graphql.projected_states() == ["state-development"]

    candidate = e2e.lead_commit_and_push(lane, "lane.py", "value = 1\n")

    # 4. candidate submit: the pull request is published at the pushed head
    #    and the candidate is admitted by the Codex merger's queue.
    submitted = e2e.run_cli(
        "candidate", "submit", ISSUE, "--json", step="candidate-submit"
    )
    assert submitted.exit_code == 0, submitted.output
    assert submitted.json["candidate_sha"] == candidate
    assert submitted.json["delivered"] is True
    assert submitted.json["handoff_verified"] is True
    assert submitted.json["publication"]["state"] == "published"
    pr_number = submitted.json["publication"]["pr_number"]
    pull = e2e.fakes.github.pulls[0]
    assert (pull["number"], pull["head"]["ref"], pull["head"]["sha"]) == (
        pr_number, BRANCH, candidate,
    )  # fmt: skip
    assert len(submitted.diff.inserted("wake_deliveries")) == 1
    assert "candidate.pull_request_published" in submitted.diff.event_types()
    assert submitted.diff.event_types()[-1] == "wake_admission.committed"
    assert e2e.fakes.codex_queue.thread_targets() == ["thr_demo"]
    event_id = e2e.alias(submitted.json["event_id"], "<candidate-event>")
    channel = e2e.query(
        "SELECT thread_id, generation, state FROM reviewer_channels "
        "WHERE project_key = ?",
        (PROJECT,),
    )
    assert channel == [{"thread_id": "thr_demo", "generation": 1, "state": "ready"}]

    e2e.converge_project_team()
    assert (
        e2e.scalar("SELECT state FROM project_teams WHERE project_key = ?", (PROJECT,))
        == "ready"
    )

    # 5. submit-review: Sol's approved verdict settles the wake and merges
    #    the pull request (a real merge commit on origin's main).
    verdict = {
        "verdict": "ACCEPT",
        "repository": GITHUB_REPO,
        "branch": BRANCH,
        "reviewed_sha": candidate,
        "packets": [],
    }
    reviewed = e2e.run_cli(
        "submit-review", "--project", PROJECT, "--issue", ISSUE,
        "--event", event_id, "--candidate-sha", candidate,
        "--thread", "thr_demo", "--generation", "1", "--verdict", "-",
        stdin=json.dumps(verdict),
    )  # fmt: skip
    assert reviewed.exit_code == 0, reviewed.output
    assert reviewed.json["merger_turn"] == "merged"
    assert [row["state"] for row in reviewed.diff.inserted("reviews")] == ["merged"]
    for event_type in ("review.merged", "merge.proven", "settlement.settled"):
        assert event_type in reviewed.diff.event_types()
    assert ("PUT", f"/repos/{GITHUB_REPO}/pulls/{pr_number}/merge") in (
        (method, path) for method, path, _q, _b in e2e.fakes.github.requests
    )
    merge_sha = git(e2e.origin, "rev-parse", "refs/heads/main")
    git(e2e.origin, "merge-base", "--is-ancestor", candidate, merge_sha)
    assert (
        e2e.scalar("SELECT state FROM admitted_issues WHERE issue_id = ?", (ISSUE,))
        == "done"
    )
    review_id = e2e.scalar(
        "SELECT review_id FROM reviews WHERE event_id = ?", (event_id,)
    )

    # 6. merge-settle: the merged review re-reads as settled; nothing moves.
    merge_settled = e2e.run_cli(
        "merge-settle", "--project", PROJECT, "--review", review_id, "--json"
    )
    assert merge_settled.exit_code == 0, merge_settled.output
    assert [
        (entry["review_id"], entry["state"], entry["merge_sha"])
        for entry in merge_settled.json
    ] == [(review_id, "merged", merge_sha)]
    assert not merge_settled.diff["reviews"]
    assert not merge_settled.diff["merge_settlements"]

    # 7. ci-settle: CircleCI reports the merge green; the review settles.
    ci_settled = e2e.run_cli("ci-settle", "--project", PROJECT, "--json")
    assert ci_settled.exit_code == 0, ci_settled.output
    assert ci_settled.json["reason"] is None
    assert ci_settled.json["settled_reviews"] == [review_id]
    assert ci_settled.json["resolved"] == [merge_sha]
    assert ci_settled.json["failed"] == []
    assert "review.ci_settled" in ci_settled.diff.event_types()
    assert e2e.fakes.circleci.calls

    # 8. settle: no blocking residuals; the issue is complete.
    dry = e2e.run_cli(
        "settle",
        ISSUE,
        "--evidence",
        f"merged PR {pr_number}",
        "--dry-run",
        "--json",
        step="settle-dry-run",
    )
    assert dry.exit_code == 0, dry.output
    assert dry.json["residuals"] == []
    assert dry.diff.empty
    settled = e2e.run_cli(
        "settle", ISSUE, "--evidence", f"merged PR {pr_number}", "--json"
    )
    assert settled.exit_code == 0, settled.output
    assert (settled.json["state"], settled.json["disposed"]) == ("done", [])

    return {"review_id": review_id, "merge_sha": merge_sha, "pr_number": pr_number}


def test_issue_lifecycle_from_queue_to_settlement(e2e: E2EHarness) -> None:
    drive_issue_lifecycle(e2e)

    path = e2e.write_artifact("issue-lifecycle")
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written == json.loads(json.dumps(e2e.artifact(), default=str))
    steps = [(entry["step"], entry["kind"]) for entry in written["steps"]]
    assert steps == [
        ("queue-add", "cli"),
        ("seed-live-lead-seat", "arrange"),
        ("target-issue", "cli"),
        ("target-issue-ack", "cli"),
        ("lead-work", "arrange"),
        ("candidate-submit", "cli"),
        ("converge-project-team", "arrange"),
        ("submit-review", "cli"),
        ("merge-settle", "cli"),
        ("ci-settle", "cli"),
        ("settle-dry-run", "cli"),
        ("settle", "cli"),
    ]
    assert all(
        entry["exit_code"] == 0 and entry["refusal_code"] is None
        for entry in written["steps"]
        if entry["kind"] == "cli"
    )


def test_issue_lifecycle_artifact_is_deterministic(
    e2e_factory: Callable[[str], E2EHarness],
) -> None:
    first = e2e_factory("first")
    drive_issue_lifecycle(first)
    first_path = first.write_artifact("issue-lifecycle")

    second = e2e_factory("second")
    drive_issue_lifecycle(second)
    second_path = second.write_artifact("issue-lifecycle")

    assert first.artifact()["digest"] == second.artifact()["digest"]
    assert first_path.read_bytes() == second_path.read_bytes()
