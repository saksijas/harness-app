"""INFRA-558: a terminal issue's Reviewer-held lease becomes reclaimable.

Live cases: 1ALL-3546 (merged review under CircleCI custody whose own
merge was later ``corrected`` by a successful successor, while the
lineage's terminal merge -- another issue's -- failed) and INFRA-469
(review parked ``reconciliation_required``; the issue was completed by
the operator). Both leases stayed ``writer_role='sol'`` and every
``worktree-cleanup`` pass deferred them ``sol_writer:sol`` (13 and 12
attempts on the live db) because ``return_reviewer_writers_in`` counted
those reviews as owners.

Every test drives the real ``worktree-cleanup`` CLI entry point against
a real git checkout and schema-shaped rows, with a real terminal
transition through ``QueueService`` and distinct issue, lease and
worktree ids. A bystander issue that is NOT terminal holds the same
shape and must be left exactly as it was.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest, IssueState
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases
from hermes_orchestrator.writer_roles import (
    BUILDER_WRITER,
    REVIEWER_WRITER,
    canonical_writer_role,
)
from tests.test_cli import base_arguments, invoke

DONE_ISSUE = "ENG-3546"
OPEN_ISSUE = "ENG-900"
MERGE_SHA = "e" * 40
SUCCESSOR_SHA = "f" * 40
STAMP = "2026-09-24T21:15:14+00:00"


def _env(root: Path) -> dict[str, str]:
    return {
        **os.environ,
        "HOME": str(root),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }


def _git(root: Path, *args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=_env(root),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


class Harness:
    """A configured repo, a pushed ``main`` and one detached checkout per
    issue, registered as that issue's lease."""

    def __init__(self, configured_repo: tuple[Path, Path]) -> None:
        self.configured = configured_repo
        self.root, self.state_dir = configured_repo
        assert (
            invoke([*base_arguments(configured_repo), "init", "--json"]).exit_code == 0
        )
        self.repo = self.root / "demo-repo"
        self.repo.mkdir()
        origin = self.root / "origin.git"
        origin.mkdir()
        _git(self.root, "init", "--bare", cwd=origin)
        _git(self.root, "init", "-q", "-b", "main", cwd=self.repo)
        _git(self.root, "remote", "add", "origin", str(origin), cwd=self.repo)
        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        _git(self.root, "add", "-A", cwd=self.repo)
        _git(self.root, "commit", "-q", "-m", "initial", cwd=self.repo)
        _git(self.root, "push", "-q", "origin", "main", cwd=self.repo)
        self.head = _git(self.root, "rev-parse", "HEAD", cwd=self.repo)
        self.database = Database.open(self.state_dir / "state.db")
        self.events = EventStore(self.database)
        self.leases = WorktreeLeases(self.database, self.events)
        self.queue = QueueService(
            database=self.database,
            events=self.events,
            registered_projects={"demo"},
        )
        self.queue.worktree_leases = self.leases

    def close(self) -> None:
        self.database.close()

    def issue_with_sol_lease(self, issue_id: str, slug: str) -> tuple[str, Path]:
        """Admit ``issue_id`` into development, register its checkout and
        hand its writer to the Reviewer at the checkout's HEAD -- the
        ordinary fable -> sol candidate hand-over."""

        self.queue.admit(
            AdmissionRequest(
                issue_id=issue_id,
                project_key="demo",
                linear_priority=2,
                admitted_by="operator",
                instruction_id=f"chat-{slug}",
                dependency_ready=True,
            )
        )
        self.queue.transition(
            issue_id, IssueState.IN_DEVELOPMENT, actor="operator", reason="started"
        )
        path = self.root / "worktrees" / slug
        _git(self.root, "worktree", "add", "--detach", str(path), "main", cwd=self.repo)
        lease = self.leases.register(
            WorktreeLeaseInput(
                project_key="demo",
                issue_id=issue_id,
                repo_path=str(self.repo),
                path=str(path),
                branch=f"feature/{slug}",
                remote="origin",
            )
        )
        self.leases.transfer_writer(
            lease.lease_id,
            expected_writer_role="fable",
            expected_writer_ref=None,
            to_writer_role="sol",
            to_writer_ref=f"reviewer-seat:demo:{slug}",
            observed_head=self.head,
            tree_clean=True,
            submitted_candidate_sha=self.head,
        )
        return lease.lease_id, path

    def review(
        self, issue_id: str, slug: str, *, state: str, merge_sha: str | None
    ) -> str:
        review_id = f"review:demo:candidate_ready-{slug}"
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
                "repository, branch, pr_number, reviewed_sha, state, merge_sha, "
                "reason, projection_json, created_at, updated_at) VALUES "
                "(?, 'demo', ?, ?, 'owner/demo', ?, 14, ?, ?, ?, NULL, NULL, ?, ?)",
                (
                    review_id,
                    issue_id,
                    f"wake-{slug}",
                    f"feature/{slug}",
                    self.head,
                    state,
                    merge_sha,
                    STAMP,
                    STAMP,
                ),
            )
        return review_id

    def ledger(
        self,
        merge_sha: str,
        slug: str,
        *,
        state: str,
        correction: dict | None = None,
    ) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO ci_merge_ledger(project_key, merge_sha, repository, "
                "pr_number, integration_branch, candidate_sha, candidate_branch, "
                "state, reason, packet_json, recorded_at, updated_at, "
                "correction_json) VALUES ('demo', ?, 'owner/demo', 14, 'main', "
                "?, ?, ?, NULL, NULL, ?, ?, ?)",
                (
                    merge_sha,
                    self.head,
                    f"feature/{slug}",
                    state,
                    STAMP,
                    STAMP,
                    None if correction is None else json.dumps(correction),
                ),
            )

    def set_ledger(self, merge_sha: str, *, state: str, correction: dict) -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE ci_merge_ledger SET state = ?, correction_json = ? "
                "WHERE project_key = 'demo' AND merge_sha = ?",
                (state, json.dumps(correction), merge_sha),
            )

    def lease(self, lease_id: str) -> dict:
        row = dict(
            self.database.execute(
                "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
            ).fetchone()
        )
        row["writer_role"] = canonical_writer_role(row["writer_role"])
        return row

    def transfers(self, lease_id: str) -> list[dict]:
        return [
            json.loads(str(row["payload_json"]))
            for row in self.database.execute(
                "SELECT payload_json FROM events WHERE aggregate_id = ? "
                "AND event_type = 'worktree.writer_transferred' ORDER BY sequence",
                (lease_id,),
            ).fetchall()
        ]

    def event_count(self) -> int:
        return int(self.database.scalar("SELECT count(*) FROM events"))

    def cleanup(self) -> dict:
        result = invoke(
            [
                *base_arguments(self.configured),
                "worktree-cleanup",
                "--project",
                "demo",
                "--json",
            ]
        )
        assert result.exit_code == 0, result.stderr
        return json.loads(result.stdout)


@pytest.fixture
def harness(configured_repo: tuple[Path, Path]):
    value = Harness(configured_repo)
    try:
        yield value
    finally:
        value.close()


def _bystander(harness: Harness) -> tuple[str, Path]:
    """A NON-terminal issue in the INFRA-469 shape, with its own ids and a
    cleanup request: nothing in these tests may move it."""

    lease_id, path = harness.issue_with_sol_lease(OPEN_ISSUE, "eng-900")
    harness.review(
        OPEN_ISSUE, "eng-900", state="reconciliation_required", merge_sha=None
    )
    harness.leases.request_cleanup("demo", OPEN_ISSUE, reason="operator")
    return lease_id, path


def _assert_bystander_untouched(
    harness: Harness, lease_id: str, path: Path, deferred: list[dict]
) -> None:
    row = harness.lease(lease_id)
    assert row["state"] == "active"
    assert row["writer_role"] == REVIEWER_WRITER
    assert row["submitted_candidate_sha"] == harness.head
    assert len(harness.transfers(lease_id)) == 1  # only the hand-over
    assert path.exists()
    assert any(item["lease_id"] == lease_id for item in deferred)


def test_a_merged_review_whose_own_ci_moved_on_frees_the_done_lease(
    harness: Harness,
) -> None:
    """The live 1ALL-3546 shape. At the Done write the review is merged
    and its CI is still pending, so CI custody legitimately keeps the
    Sol writer: the pass defers ``sol_writer:sol``. Once the ledger
    corrects that merge through a successful successor (whose own CI
    failed -- another issue's review owns that failure), the next pass
    returns the writer and reclaims the lease; a replay writes nothing."""

    bystander, bystander_path = _bystander(harness)
    lease_id, path = harness.issue_with_sol_lease(DONE_ISSUE, "eng-3546")
    harness.review(DONE_ISSUE, "eng-3546", state="merged", merge_sha=MERGE_SHA)
    harness.ledger(MERGE_SHA, "eng-3546", state="unresolved")
    harness.queue.transition(
        DONE_ISSUE, IssueState.DONE, actor="reviewer", reason=f"merged {MERGE_SHA}"
    )

    first = harness.cleanup()
    assert first["reclaimed"] == []
    assert [
        item["reason"] for item in first["deferred"] if item["lease_id"] == lease_id
    ] == [f"sol_writer:{REVIEWER_WRITER}"]
    assert harness.lease(lease_id)["writer_role"] == REVIEWER_WRITER

    harness.set_ledger(
        MERGE_SHA,
        state="corrected",
        correction={"kind": "successful_successor", "merge_sha": SUCCESSOR_SHA},
    )
    harness.ledger(SUCCESSOR_SHA, "eng-other", state="failed")
    # The first pass's backoff has not elapsed; clear it as time would.
    with harness.database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET cleanup_next_after = NULL "
            "WHERE lease_id IN (?, ?)",
            (lease_id, bystander),
        )

    second = harness.cleanup()

    assert [item["lease_id"] for item in second["reclaimed"]] == [lease_id]
    row = harness.lease(lease_id)
    assert row["state"] == "reclaimed"
    assert row["writer_role"] == BUILDER_WRITER
    assert row["submitted_candidate_sha"] is None
    returned = harness.transfers(lease_id)[-1]
    assert canonical_writer_role(returned["from_writer_role"]) == REVIEWER_WRITER
    assert canonical_writer_role(returned["to_writer_role"]) == BUILDER_WRITER
    assert not path.exists()
    _assert_bystander_untouched(harness, bystander, bystander_path, second["deferred"])

    before = harness.event_count()
    replay = harness.cleanup()
    assert replay["reclaimed"] == []
    assert [item["lease_id"] for item in replay["deferred"]] in ([], [bystander])
    assert harness.event_count() - before == len(replay["deferred"])
    assert len(harness.transfers(lease_id)) == 2


def test_a_merged_review_whose_own_ci_resolved_frees_the_done_lease(
    harness: Harness,
) -> None:
    """The ``l.state = 'resolved'`` arm: the merged review's own merge
    has a resolved CI outcome, so the review no longer owns the writer.
    One pass returns the writer and reclaims the done issue's lease; the
    non-terminal bystander is untouched and a replay writes no transfer."""

    bystander, bystander_path = _bystander(harness)
    lease_id, path = harness.issue_with_sol_lease(DONE_ISSUE, "eng-3546")
    harness.review(DONE_ISSUE, "eng-3546", state="merged", merge_sha=MERGE_SHA)
    harness.ledger(MERGE_SHA, "eng-3546", state="resolved")
    harness.queue.transition(
        DONE_ISSUE, IssueState.DONE, actor="reviewer", reason=f"merged {MERGE_SHA}"
    )

    result = harness.cleanup()

    assert [item["lease_id"] for item in result["reclaimed"]] == [lease_id]
    row = harness.lease(lease_id)
    assert (row["state"], row["writer_role"], row["submitted_candidate_sha"]) == (
        "reclaimed",
        BUILDER_WRITER,
        None,
    )
    returned = harness.transfers(lease_id)[-1]
    assert canonical_writer_role(returned["from_writer_role"]) == REVIEWER_WRITER
    assert canonical_writer_role(returned["to_writer_role"]) == BUILDER_WRITER
    assert not path.exists()
    _assert_bystander_untouched(harness, bystander, bystander_path, result["deferred"])
    before = harness.event_count()
    replay = harness.cleanup()
    assert replay["reclaimed"] == []
    assert harness.event_count() - before == len(replay["deferred"])
    assert len(harness.transfers(lease_id)) == 2


def test_a_reconciliation_required_review_no_longer_holds_a_completed_issues_lease(
    harness: Harness,
) -> None:
    """The live INFRA-469 shape: the review parked
    ``reconciliation_required`` and the operator completed the issue.
    The completion's own settle returns the writer, and one cleanup
    pass reclaims the lease (no ``review_open`` deferral either)."""

    bystander, bystander_path = _bystander(harness)
    lease_id, path = harness.issue_with_sol_lease("ENG-469", "eng-469")
    harness.review(
        "ENG-469", "eng-469", state="reconciliation_required", merge_sha=None
    )

    harness.queue.complete(
        "ENG-469", reason="superseded by ENG-532", evidence="https://x/ENG-469"
    )
    assert harness.lease(lease_id)["writer_role"] == BUILDER_WRITER

    result = harness.cleanup()

    assert [item["lease_id"] for item in result["reclaimed"]] == [lease_id]
    assert harness.lease(lease_id)["state"] == "reclaimed"
    assert not path.exists()
    _assert_bystander_untouched(harness, bystander, bystander_path, result["deferred"])
    before = harness.event_count()
    replay = harness.cleanup()
    assert replay["reclaimed"] == []
    assert harness.event_count() - before == len(replay["deferred"])
    assert len(harness.transfers(lease_id)) == 2


@pytest.mark.parametrize(
    ("ledger_state", "correction"),
    [
        ("failed", None),
        ("unresolved", None),
        (
            "corrected",
            {"kind": "reviewer_ci_repair", "corrective_merge_sha": SUCCESSOR_SHA},
        ),
        # A Fable-rework binding (``ci_window._binding_rework``): no
        # ``kind`` key, so the rework still owes this merge's CI.
        (
            "corrected",
            {"event_id": "evt-rework-3546", "rework_sha": SUCCESSOR_SHA},
        ),
        ("corrected", "not json"),
    ],
)
def test_a_merged_review_still_under_its_own_ci_keeps_the_writer(
    harness: Harness, ledger_state: str, correction: object
) -> None:
    """Refusal, zero writer writes: a done issue's merged review whose own
    merge has not moved past its CI (failed, pending, or corrected by a
    reviewer repair or a Fable rework, either of which can still route a
    failure back here) keeps the
    Sol writer, and the lease keeps deferring ``sol_writer:sol``. An
    unparseable binding is treated as owning."""

    lease_id, path = harness.issue_with_sol_lease(DONE_ISSUE, "eng-3546")
    harness.review(DONE_ISSUE, "eng-3546", state="merged", merge_sha=MERGE_SHA)
    harness.ledger(MERGE_SHA, "eng-3546", state=ledger_state)
    if correction is not None:
        with harness.database.transaction() as connection:
            connection.execute(
                "UPDATE ci_merge_ledger SET correction_json = ? WHERE merge_sha = ?",
                (
                    correction
                    if isinstance(correction, str)
                    else json.dumps(correction),
                    MERGE_SHA,
                ),
            )
    harness.queue.transition(
        DONE_ISSUE, IssueState.DONE, actor="reviewer", reason=f"merged {MERGE_SHA}"
    )

    result = harness.cleanup()

    assert result["reclaimed"] == []
    assert [
        item["reason"] for item in result["deferred"] if item["lease_id"] == lease_id
    ] == [f"sol_writer:{REVIEWER_WRITER}"]
    row = harness.lease(lease_id)
    assert (row["state"], row["writer_role"], row["submitted_candidate_sha"]) == (
        "active",
        REVIEWER_WRITER,
        harness.head,
    )
    assert len(harness.transfers(lease_id)) == 1
    assert path.exists()


def test_a_live_ci_repair_custody_on_the_branch_still_owns_the_writer(
    harness: Harness,
) -> None:
    """Competing owner: CI repair custody bound to the candidate branch
    after the merge's ledger row corrected keeps the writer even though
    the review alone would no longer own it."""

    lease_id, path = harness.issue_with_sol_lease(DONE_ISSUE, "eng-3546")
    harness.review(DONE_ISSUE, "eng-3546", state="merged", merge_sha=MERGE_SHA)
    harness.ledger(
        MERGE_SHA,
        "eng-3546",
        state="corrected",
        correction={"kind": "successful_successor", "merge_sha": SUCCESSOR_SHA},
    )
    with harness.database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_repair_custody(project_key, custody_id, "
            "repository, pr_number, branch, base_branch, head_sha, "
            "aggregate_pr_number, aggregate_designation_revision, "
            "origin_merge_sha, unresolved_merge_sha, lineage_chain_json, "
            "state, merger_thread_id, merger_generation, bound_at, "
            "bound_by, updated_at) VALUES "
            "('demo', 'cust-3546', 'owner/demo', 14, 'feature/eng-3546', "
            "'main', ?, 8, 1, ?, ?, '[]', 'accepting', 'thread-sol', 1, ?, "
            "'merger', ?)",
            (harness.head, MERGE_SHA, MERGE_SHA, STAMP, STAMP),
        )
    harness.queue.transition(
        DONE_ISSUE, IssueState.DONE, actor="reviewer", reason=f"merged {MERGE_SHA}"
    )

    result = harness.cleanup()

    assert result["reclaimed"] == []
    assert harness.lease(lease_id)["writer_role"] == REVIEWER_WRITER
    assert len(harness.transfers(lease_id)) == 1
    assert path.exists()


def test_a_pending_ci_repair_wake_on_the_branch_still_owns_the_writer(
    harness: Harness,
) -> None:
    """Competing owner: a pending CI repair wake addressed to the
    candidate branch keeps the writer even though the review alone would
    no longer own it."""

    lease_id, path = harness.issue_with_sol_lease(DONE_ISSUE, "eng-3546")
    harness.review(DONE_ISSUE, "eng-3546", state="merged", merge_sha=MERGE_SHA)
    harness.ledger(
        MERGE_SHA,
        "eng-3546",
        state="corrected",
        correction={"kind": "successful_successor", "merge_sha": SUCCESSOR_SHA},
    )
    with harness.database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_repair_wakes(project_key, merge_sha, repository, "
            "pr_number, candidate_branch, candidate_sha, packet_json, state, "
            "attempts, created_at, updated_at) VALUES "
            "('demo', ?, 'owner/demo', 14, 'feature/eng-3546', ?, '{}', "
            "'pending', 0, ?, ?)",
            (SUCCESSOR_SHA, harness.head, STAMP, STAMP),
        )
    harness.queue.transition(
        DONE_ISSUE, IssueState.DONE, actor="reviewer", reason=f"merged {MERGE_SHA}"
    )

    result = harness.cleanup()

    assert result["reclaimed"] == []
    assert [
        item["reason"] for item in result["deferred"] if item["lease_id"] == lease_id
    ] == [f"sol_writer:{REVIEWER_WRITER}"]
    assert harness.lease(lease_id)["writer_role"] == REVIEWER_WRITER
    assert len(harness.transfers(lease_id)) == 1
    assert path.exists()
