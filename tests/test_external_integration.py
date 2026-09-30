"""INFRA-347 settlement half: ``ReviewService.reconcile_external_integration``.

The exact PR2 incident this method exists for: a candidate is
independently reviewed (two D1 docs accepted, evidence on disk) and a
real commit with the reviewed candidate's exact tree lands on the
project's own configured integration branch -- with no exact-head pull
request, no formal review row, no guarded merge, and no CI custody.
``reconcile_external_merge`` cannot help (it requires a real merged
PR); this is the recovery path for that gap.

Every test here uses a real ``Database``, a real ``ReviewService``
composed the way ``tests/test_reviews.py`` composes it, a real
``CodexMerger`` for the wake-completion primitive, and a real local git
repository (via plumbing commands -- ``commit-tree``/``update-index``/
``update-ref``) for the tree/ancestry proofs, exactly as the design
requires: disposable state only, nothing fabricated.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.ci_window import CiWindow
from hermes_orchestrator.codex_merger import CodexMerger
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest, IssueState
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.git import GitVerifier
from hermes_orchestrator.lead_assignments import (
    LeadAssignments,
    resolve_originating_seat,
)
from hermes_orchestrator.linear import LinearProjection
from hermes_orchestrator.manifests import MANIFEST_VERSION, CandidateManifest
from hermes_orchestrator.qa import QaRouter
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.reviews import EXTERNALLY_INTEGRATED, ReviewService
from hermes_orchestrator.settlement import MergeSettlements
from tests.test_review_intake import NullRpc

NOW = datetime(2026, 9, 15, 12, tzinfo=UTC)
PROJECT_KEY = "demo"
ISSUE_ID = "ENG-9"
EVENT_ID = "evt-eng-9-a"
GITHUB_REPO = "acme/demo"
# INFRA-347 Sol correction 9e0c5a72 packet 3: the wake's own frozen
# reviewer identity -- ``seed_wake`` binds this to the wake row by
# default, and every happy-path reconciliation call below asserts this
# exact identity, matching what a real delivered wake would carry.
REVIEWER_THREAD_ID = "thr_reviewer"
REVIEWER_GENERATION = 3
PROMPT_FILE = Path(__file__).resolve().parents[1] / "prompts" / "codex-merger.md"
PLACEHOLDER_DIGEST = "deadbeef" * 8
_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        env=_GIT_ENV,
        check=True,
    )
    return result.stdout.strip()


def _git_stdin(repo: Path, args: list[str], data: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        input=data,
        capture_output=True,
        text=True,
        env=_GIT_ENV,
        check=True,
    )
    return result.stdout.strip()


def _tree(repo: Path, files: dict[str, str]) -> str:
    """Build a tree object from ``files`` alone, independent of whatever
    (if anything) happens to be checked out on disk -- so distinct
    trees for distinct scenarios never interfere with each other."""

    _git(repo, "read-tree", "--empty")
    for path, content in files.items():
        blob = _git_stdin(repo, ["hash-object", "-w", "--stdin"], content)
        _git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}")
    return _git(repo, "write-tree")


def _commit(
    repo: Path,
    tree: str,
    *,
    parents: list[str] | None = None,
    message: str = "test commit",
) -> str:
    args = ["commit-tree", tree, "-m", message]
    for parent in parents or ():
        args += ["-p", parent]
    return _git(repo, *args)


def _update_ref(repo: Path, ref: str, sha: str) -> None:
    _git(repo, "update-ref", ref, sha)


@dataclass
class _RecordingLinear:
    calls: list[tuple[str, str | None, str | None, str]] = field(default_factory=list)

    async def project(
        self, issue_id: str, target: LinearProjection, effect_id: str
    ) -> object:
        self.calls.append((issue_id, target.status, target.assignee_alias, effect_id))
        return object()


class _UnusedCiStatus:
    """Satisfies ``CiWindow``'s constructor; never actually called since
    this method touches no CI custody at all."""

    def check(self, project_slug: str, branch: str, merge_sha: str) -> Any:
        raise AssertionError("CI status should never be consulted here")


class Harness:
    """Local composition mirroring ``tests/test_reviews.py``'s own
    ``ReviewService`` construction, but with a REAL local git repository
    at ``project.repo_path`` for INFRA-347's tree/ancestry proofs."""

    def __init__(self, tmp_path: Path) -> None:
        self.root = tmp_path
        # INFRA-347 Sol correction 7e3f2b6c packet 1: the exact PR2
        # production shape is a real remote -- a bare "origin" repo a
        # push actually landed on, resolved through this issue's own
        # worktree lease -- never a local-only repository with no
        # remote at all. ``self.origin_path`` is that bare remote;
        # ``self.repo_path`` is the operator-shaped local checkout that
        # fetches from it.
        self.origin_path = tmp_path / "origin.git"
        subprocess.run(
            ["git", "init", "--bare", "-q", str(self.origin_path)],
            check=True,
            env=_GIT_ENV,
        )
        self.repo_path = tmp_path / "repo"
        self.repo_path.mkdir()
        _git(self.repo_path, "init", "-q")
        _git(self.repo_path, "remote", "add", "origin", str(self.origin_path))
        self.project = ProjectConfig(
            linear_team="ENG",
            repo_path=self.repo_path,
            integration_branch="main",
            github_repo=GITHUB_REPO,
        )
        self.database = Database.open(tmp_path / "state.db")
        self.events = EventStore(self.database)
        self.queue = QueueService(
            self.database, self.events, {PROJECT_KEY}, now=lambda: NOW
        )
        self.qa = QaRouter(database=self.database, events=self.events)
        self.settlements = MergeSettlements(self.database, self.events, now=lambda: NOW)
        self.assignments = LeadAssignments(
            self.database, events=self.events, now=lambda: NOW
        )
        self.linear = _RecordingLinear()
        self.merger = CodexMerger(
            rpc=NullRpc(),
            database=self.database,
            projects={PROJECT_KEY: self.project},
            prompt_file=PROMPT_FILE,
            now=lambda: NOW,
        )
        self.service = ReviewService(
            database=self.database,
            events=self.events,
            projects={PROJECT_KEY: self.project},
            queue=self.queue,
            github=object(),
            merge=object(),
            window=CiWindow(
                database=self.database, status=_UnusedCiStatus(), max_unresolved=2,
                now=lambda: NOW,
            ),
            linear=self.linear,
            qa=self.qa,
            lead=object(),
            settlements=self.settlements,
            now=lambda: NOW,
        )

    def close(self) -> None:
        self.database.close()

    def wire_terminal_outcomes(self) -> ControlOperations:
        """Attach a durable ``ControlOperations`` store and the shared
        originating-seat resolver -- exactly as ``merge_flow.
        build_merge_flow`` wires the live ``ReviewService``, and the
        same post-construction public-attribute idiom ``tests/
        test_reviews.py``'s ``_wire_terminal_outcomes`` uses -- so a
        test can assert the exact receipt an INFRA-347 settlement
        records."""

        control_operations = ControlOperations(
            self.database, events=self.events, now=lambda: NOW
        )
        self.service.control_operations = control_operations

        def originating_seat(
            project_key: str, issue_id: str, candidate_sha: str
        ) -> Any:
            return resolve_originating_seat(
                self.database, self.assignments, project_key, issue_id, candidate_sha
            )

        self.service.originating_seat = originating_seat
        return control_operations

    def admit(self, issue_id: str = ISSUE_ID) -> None:
        self.queue.admit(
            AdmissionRequest(
                issue_id=issue_id,
                project_key=PROJECT_KEY,
                linear_priority=1,
                admitted_by="operator",
                instruction_id=f"chat-{issue_id}",
            )
        )

    def admit_in_development(self, issue_id: str = ISSUE_ID) -> None:
        """Admit ``issue_id`` and dispatch it into ``in_development`` --
        the ordinary in-flight state a real reviewed candidate's issue
        sits in (INFRA-347 Sol correction 9e0c5a72 packet 1 fences
        ``reconcile_external_integration``'s not-yet-done path away
        from ``queued``, so a fixture standing up a genuine
        not-already-done settlement must dispatch first, exactly like
        the real queue would before a candidate is ever produced)."""

        self.admit(issue_id)
        self.queue.transition(
            issue_id,
            IssueState.IN_DEVELOPMENT,
            actor="operator",
            reason="dispatched",
        )

    def seed_wake(
        self,
        *,
        event_id: str = EVENT_ID,
        issue_id: str = ISSUE_ID,
        candidate_sha: str,
        base_sha: str,
        branch: str = "feature/eng-9",
        state: str = "delivered",
        thread_id: str | None = REVIEWER_THREAD_ID,
        generation: int | None = REVIEWER_GENERATION,
    ) -> None:
        stamp = NOW.isoformat()
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO wake_deliveries("
                "project_key, event_id, status, issue_id, candidate_sha, "
                "base_sha, branch, manifest_path, manifest_digest, "
                "manifest_device, manifest_inode, manifest_size, "
                "manifest_mtime_ns, manifest_mode, state, thread_id, "
                "generation, claim_token, claim_expires_at, attempts, "
                "created_at, updated_at"
                ") VALUES (?, ?, 'FABLE_READY', ?, ?, ?, ?, 'manifest.json', "
                "?, 0, 0, 0, 0, 0, ?, ?, ?, NULL, NULL, 0, ?, ?)",
                (
                    PROJECT_KEY,
                    event_id,
                    issue_id,
                    candidate_sha,
                    base_sha,
                    branch,
                    PLACEHOLDER_DIGEST,
                    state,
                    thread_id,
                    generation,
                    stamp,
                    stamp,
                ),
            )

    def seed_claim_and_assignment(
        self,
        issue_id: str = ISSUE_ID,
        *,
        claim_state: str = "active",
        assignment_state: str = "published",
    ) -> None:
        stamp = NOW.isoformat()
        acknowledged_at = stamp if assignment_state == "acknowledged" else None
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_claims("
                "claim_id, project_key, issue_id, cell_id, role, "
                "child_lane, state, opened_at, updated_at"
                ") VALUES ('claim-d1', ?, ?, 'cell-1', 'development', '', "
                "?, ?, ?)",
                (PROJECT_KEY, issue_id, claim_state, stamp, stamp),
            )
            connection.execute(
                "INSERT INTO lead_assignments("
                "assignment_id, schema_version, project_key, issue_id, "
                "cell_id, session_id, profile_alias, instruction_id, "
                "queue_transition, state, created_at, updated_at, "
                "acknowledged_at"
                ") VALUES ('assign-d1', 1, ?, ?, 'cell-1', 'sess-1', "
                "'implementer', 'chat-1', 'in_development->review', "
                "?, ?, ?, ?)",
                (
                    PROJECT_KEY,
                    issue_id,
                    assignment_state,
                    stamp,
                    stamp,
                    acknowledged_at,
                ),
            )

    def seed_worktree_lease(
        self,
        issue_id: str = ISSUE_ID,
        *,
        remote: str = "origin",
        branch: str = "feature/eng-9",
        state: str = "active",
    ) -> None:
        """The worktree lease this issue's own candidate was produced
        in -- INFRA-347 Sol correction 7e3f2b6c packet 1: this row's
        ``remote`` column is the ONLY accepted source for the
        authoritative remote reconciliation resolves ancestry against
        (``ProjectConfig`` has no remote field). Seeded regardless of
        whether the scenario still needs a "live" lease -- an
        already-reclaimed lease's remote is just as authoritative for
        this historical fact."""

        stamp = NOW.isoformat()
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO worktree_leases("
                "lease_id, project_key, issue_id, repo_path, path, "
                "branch, remote, state, acquired_at, updated_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    f"lease-{issue_id}",
                    PROJECT_KEY,
                    issue_id,
                    str(self.repo_path),
                    # A unique ``path`` per issue -- the live-path
                    # index is unique across active leases, and only
                    # ``remote`` is ever read by production code here.
                    f"{self.repo_path}#{issue_id}",
                    branch,
                    remote,
                    state,
                    stamp,
                    stamp,
                ),
            )

    def seed_graph_node_done(
        self, issue_id: str = ISSUE_ID, *, reason: str | None = None
    ) -> None:
        """A linked roadmap work-graph node already ``done`` for
        ``issue_id`` -- the PR2 fixture's "graph node is Done" half of
        durable completion provenance (migration 0070's ``work_nodes``,
        ``kind`` pinned to ``'roadmap'``).

        INFRA-347 Sol correction 7e3f2b6c packet 2: the bare table row
        is no longer sufficient provenance on its own -- the journaled
        ``work_graph.node_state`` transition-to-``done`` event's own
        ``reason`` is what proof reads. ``reason`` -- when given --
        must itself name the exact candidate/integration shas a real
        completion would bind to; left ``None``, this models an
        UNRELATED graph completion (the table reads ``done``, but
        nothing ties it to this candidate) that exact-evidence proof
        must refuse."""

        stamp = NOW.isoformat()
        node_id = f"roadmap:{issue_id}"
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO work_nodes("
                "node_id, schema_version, project_key, kind, issue_id, "
                "title, deliverable, authorized, optional, state, "
                "owner_role, claims_json, parked_reason, created_at, "
                "updated_at"
                ") VALUES (?, 1, ?, 'roadmap', ?, 'graph node for "
                "issue', NULL, 1, 0, 'done', NULL, '[]', NULL, ?, ?)",
                (node_id, PROJECT_KEY, issue_id, stamp, stamp),
            )
            self.events.append(
                connection,
                EventInput(
                    event_type="work_graph.node_state",
                    aggregate_type="work_node",
                    aggregate_id=node_id,
                    payload={"node_id": node_id, "state": "done", "reason": reason},
                ),
            )

    def force_done_without_provenance(self, issue_id: str = ISSUE_ID) -> None:
        """Force ``admitted_issues.state`` straight to ``done`` with NO
        event and NO linked graph node -- an unprovable, unrelated
        completion (a corrupted row, or Done recorded by something
        entirely outside the event-sourced queue) that durable-
        provenance proof must refuse rather than silently claim."""

        stamp = NOW.isoformat()
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE admitted_issues SET state = 'done', updated_at = ? "
                "WHERE issue_id = ?",
                (stamp, issue_id),
            )

    def wake_state(self, event_id: str = EVENT_ID) -> str | None:
        row = self.database.execute(
            "SELECT state FROM wake_deliveries WHERE project_key = ? "
            "AND event_id = ?",
            (PROJECT_KEY, event_id),
        ).fetchone()
        return None if row is None else str(row["state"])

    def review_row(self, event_id: str = EVENT_ID) -> Any:
        return self.database.execute(
            "SELECT * FROM reviews WHERE review_id = ?",
            (f"review:{PROJECT_KEY}:{event_id}",),
        ).fetchone()

    def event_count(self, event_type: str) -> int:
        return int(
            self.database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = ?",
                (event_type,),
            )
        )

    def settled_receipts(self, dedup_key: str) -> list[Any]:
        return self.database.execute(
            "SELECT * FROM control_operations WHERE dedup_key = ? "
            "ORDER BY created_at ASC, rowid ASC",
            (dedup_key,),
        ).fetchall()

    def assignment_state(self, assignment_id: str = "assign-d1") -> str | None:
        row = self.database.execute(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (assignment_id,),
        ).fetchone()
        return None if row is None else str(row["state"])

    def claim_state(self, claim_id: str = "claim-d1") -> str | None:
        row = self.database.execute(
            "SELECT state FROM work_claims WHERE claim_id = ?", (claim_id,)
        ).fetchone()
        return None if row is None else str(row["state"])


@pytest.fixture
def harness(tmp_path: Path) -> Any:
    instance = Harness(tmp_path)
    try:
        yield instance
    finally:
        instance.close()


def _manifest(
    *,
    event_id: str = EVENT_ID,
    issue_id: str = ISSUE_ID,
    candidate_sha: str,
    base_sha: str,
    branch: str = "feature/eng-9",
) -> CandidateManifest:
    return CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=event_id,
        status="FABLE_READY",
        candidate_sha=candidate_sha,
        base_sha=base_sha,
        branch=branch,
        linear_issues=(issue_id,),
        changed_files=("feature.py",),
        verification=(("pytest", "passed"),),
        blockers=(),
        created_at=NOW.isoformat(),
    )


def _evidence(
    tmp_path: Path, text: str = "D1 formal review: accepted.\n"
) -> tuple[Path, str]:
    path = tmp_path / "evidence.md"
    path.write_text(text, encoding="utf-8")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return path, digest


def _fixture_commits(
    harness: Harness, salt: str = "", *, remote_branch: str = "main"
) -> dict[str, str]:
    """Build the base/candidate/integration commits the exact PR2
    fixture shape needs -- and, crucially (INFRA-347 Sol correction
    7e3f2b6c packet 1), the exact PRODUCTION topology around them: the
    real integration commit is PUSHED to ``origin``'s ``remote_branch``
    (and fetched, so ``refs/remotes/origin/<remote_branch>`` advances)
    while the LOCAL ``refs/heads/<remote_branch>`` is deliberately left
    stale at the prior base commit -- exactly like the live PR2
    checkout's local ``polysizer-refactor-2`` sitting 137 commits
    behind ``origin/polysizer-refactor-2``. A production-shaped proof
    must resolve ancestry against the authoritative remote-tracking
    ref, never a shortcut that moves the local branch itself, so this
    fixture never takes that shortcut either.

    ``salt``, when a test calls this more than once against the same
    repo (e.g. one round per case in a loop), keeps every round's
    trees -- and so every round's commit shas -- distinct: two
    ``commit-tree`` calls with an identical tree/parent/message can
    otherwise hash identically at whole-second timestamp resolution,
    which would collide against ``wake_deliveries``'s ``(project_key,
    status, candidate_sha)`` uniqueness.
    """

    base_tree = _tree(harness.repo_path, {"README.md": f"base{salt}\n"})
    base_sha = _commit(harness.repo_path, base_tree, message=f"base{salt}")
    _update_ref(harness.repo_path, f"refs/heads/{remote_branch}", base_sha)
    _git(
        harness.repo_path, "push", "-f", "-q", "origin",
        f"{base_sha}:refs/heads/{remote_branch}",
    )
    _git(harness.repo_path, "fetch", "-q", "origin", remote_branch)

    candidate_tree = _tree(
        harness.repo_path,
        {"README.md": f"base{salt}\n", "feature.py": f"print('x{salt}')\n"},
    )
    candidate_sha = _commit(
        harness.repo_path,
        candidate_tree,
        parents=[base_sha],
        message=f"candidate{salt}",
    )

    integration_sha = _commit(
        harness.repo_path,
        candidate_tree,
        parents=[base_sha],
        message=f"integration{salt}",
    )
    # The real push: ORIGIN's branch advances. ``refs/heads/
    # {remote_branch}`` locally is deliberately left exactly where it
    # was above (stale at ``base_sha``).
    _git(
        harness.repo_path, "push", "-f", "-q", "origin",
        f"{integration_sha}:refs/heads/{remote_branch}",
    )
    _git(harness.repo_path, "fetch", "-q", "origin", remote_branch)

    return {
        "base_sha": base_sha,
        "candidate_sha": candidate_sha,
        "integration_sha": integration_sha,
        "candidate_tree": candidate_tree,
    }


def _advance_origin(
    harness: Harness, parent_sha: str, *, branch: str = "main", salt: str = "-adv"
) -> str:
    """Advance ORIGIN's ``branch`` one further commit past ``parent_sha``
    -- INFRA-347 Sol correction 7e3f2b6c packet 1, test (2): the
    authoritative remote branch may advance arbitrarily far past the
    integration commit; it is never required to be the exact tip."""

    tree = _tree(harness.repo_path, {"README.md": f"advanced{salt}\n"})
    sha = _commit(
        harness.repo_path, tree, parents=[parent_sha], message=f"advance{salt}"
    )
    _git(harness.repo_path, "push", "-f", "-q", "origin", f"{sha}:refs/heads/{branch}")
    _git(harness.repo_path, "fetch", "-q", "origin", branch)
    return sha


def test_settles_the_exact_delivered_no_review_no_pr_fixture(
    harness: Harness, tmp_path: Path
) -> None:
    """The exact PR2 incident shape: a delivered wake, no review row, no
    PR, an independently reviewed candidate whose tree landed on the
    real configured integration branch. Settles the review, wake,
    reviewer slot, claim/assignment, and issue Done in one pass.

    INFRA-347 Sol correction 7e3f2b6c packet 1, test (1): the LOCAL
    ``refs/heads/main`` is left genuinely stale (behind the real
    integration commit) by ``_fixture_commits`` -- the exact live PR2
    topology -- and the exact configured branch argument (``main``)
    still succeeds, because ancestry is proven against the
    authoritative ``origin/main`` remote-tracking ref, never the stale
    local branch.
    """

    commits = _fixture_commits(harness)
    harness.admit_in_development()
    harness.seed_worktree_lease()
    harness.seed_wake(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )
    harness.seed_claim_and_assignment()
    evidence_path, digest = _evidence(tmp_path)
    manifest = _manifest(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )

    # Prove the fixture is genuinely stale locally, never a shortcut:
    # the local branch never advanced to the integration commit.
    local_main = _git(harness.repo_path, "rev-parse", "refs/heads/main")
    assert local_main == commits["base_sha"]
    assert local_main != commits["integration_sha"]

    outcome = asyncio.run(
        harness.service.reconcile_external_integration(
            project_key=PROJECT_KEY,
            issue_id=ISSUE_ID,
            manifest=manifest,
            integration_sha=commits["integration_sha"],
            integration_branch="main",
            review_evidence_path=evidence_path,
            review_evidence_sha256=digest,
            reviewer_thread_id=REVIEWER_THREAD_ID,
            reviewer_generation=REVIEWER_GENERATION,
            git=GitVerifier(),
            merger=harness.merger,
        )
    )

    assert outcome.state == EXTERNALLY_INTEGRATED
    assert outcome.merge_sha == commits["integration_sha"]
    assert outcome.issue_id == ISSUE_ID

    row = harness.review_row()
    assert row is not None
    assert str(row["state"]) == EXTERNALLY_INTEGRATED
    assert int(row["pr_number"]) == 0
    assert str(row["merge_sha"]) == commits["integration_sha"]
    assert str(row["reviewed_sha"]) == commits["candidate_sha"]
    assert "external integration" in str(row["reason"])
    assert "thr_reviewer:3" in str(row["reason"])

    assert harness.wake_state() == "completed"
    assert harness.event_count("review.externally_integrated") == 1

    assert harness.queue.get(ISSUE_ID).state is IssueState.DONE

    claim = harness.database.execute(
        "SELECT state FROM work_claims WHERE claim_id = 'claim-d1'"
    ).fetchone()
    assert str(claim["state"]) == "closed"
    assignment = harness.database.execute(
        "SELECT state FROM lead_assignments WHERE assignment_id = 'assign-d1'"
    ).fetchone()
    assert str(assignment["state"]) == "superseded"

    # Post-commit projection applied: the Done target reached Linear.
    assert harness.linear.calls
    applied_issue, status, alias, _ = harness.linear.calls[-1]
    assert applied_issue == ISSUE_ID
    assert status == "Done"
    assert alias == "operator"


def test_replay_is_a_stable_no_op_with_zero_further_writes(
    harness: Harness, tmp_path: Path
) -> None:
    commits = _fixture_commits(harness)
    harness.admit_in_development()
    harness.seed_worktree_lease()
    harness.seed_wake(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )
    evidence_path, digest = _evidence(tmp_path)
    manifest = _manifest(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )
    kwargs = dict(
        project_key=PROJECT_KEY,
        issue_id=ISSUE_ID,
        manifest=manifest,
        integration_sha=commits["integration_sha"],
        integration_branch="main",
        review_evidence_path=evidence_path,
        review_evidence_sha256=digest,
        reviewer_thread_id=REVIEWER_THREAD_ID,
        reviewer_generation=REVIEWER_GENERATION,
        git=GitVerifier(),
        merger=harness.merger,
    )

    first = asyncio.run(harness.service.reconcile_external_integration(**kwargs))
    assert harness.event_count("review.externally_integrated") == 1

    replay = asyncio.run(harness.service.reconcile_external_integration(**kwargs))

    assert replay.state == first.state == EXTERNALLY_INTEGRATED
    assert replay.merge_sha == first.merge_sha
    assert replay.reason == first.reason
    # No further writes: still exactly one review row and one event.
    assert harness.event_count("review.externally_integrated") == 1
    count = harness.database.scalar(
        "SELECT COUNT(*) FROM reviews WHERE review_id = ?",
        (f"review:{PROJECT_KEY}:{EVENT_ID}",),
    )
    assert int(count) == 1


def test_authoritative_remote_branch_may_advance_beyond_integration_commit(
    harness: Harness, tmp_path: Path
) -> None:
    """INFRA-347 Sol correction 7e3f2b6c packet 1, test (2): the
    authoritative remote branch is allowed to advance arbitrarily far
    PAST the integration commit before reconciliation runs -- it is
    never required to be the exact tip, only an ancestor."""

    commits = _fixture_commits(harness)
    _advance_origin(harness, commits["integration_sha"])

    harness.admit_in_development()
    harness.seed_worktree_lease()
    harness.seed_wake(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )
    harness.seed_claim_and_assignment()
    evidence_path, digest = _evidence(tmp_path)
    manifest = _manifest(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )

    outcome = asyncio.run(
        harness.service.reconcile_external_integration(
            project_key=PROJECT_KEY,
            issue_id=ISSUE_ID,
            manifest=manifest,
            integration_sha=commits["integration_sha"],
            integration_branch="main",
            review_evidence_path=evidence_path,
            review_evidence_sha256=digest,
            reviewer_thread_id=REVIEWER_THREAD_ID,
            reviewer_generation=REVIEWER_GENERATION,
            git=GitVerifier(),
            merger=harness.merger,
        )
    )

    assert outcome.state == EXTERNALLY_INTEGRATED
    assert outcome.merge_sha == commits["integration_sha"]


def test_missing_remote_ref_refuses_with_zero_writes(
    harness: Harness, tmp_path: Path
) -> None:
    """INFRA-347 Sol correction 7e3f2b6c packet 1, test (3a): the
    remote branch was genuinely deleted (or never existed) -- a
    missing remote ref is never read as ancestry, and refuses with
    zero writes."""

    commits = _fixture_commits(harness)
    _git(harness.repo_path, "push", "-q", "origin", "--delete", "main")

    harness.admit()
    harness.seed_worktree_lease()
    harness.seed_wake(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )
    evidence_path, digest = _evidence(tmp_path)
    manifest = _manifest(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )

    with pytest.raises(ValueError, match="reports no"):
        asyncio.run(
            harness.service.reconcile_external_integration(
                project_key=PROJECT_KEY,
                issue_id=ISSUE_ID,
                manifest=manifest,
                integration_sha=commits["integration_sha"],
                integration_branch="main",
                review_evidence_path=evidence_path,
                review_evidence_sha256=digest,
                reviewer_thread_id=REVIEWER_THREAD_ID,
                reviewer_generation=REVIEWER_GENERATION,
                git=GitVerifier(),
                merger=harness.merger,
            )
        )
    assert harness.review_row() is None
    assert harness.wake_state() == "delivered"
    assert harness.event_count("review.externally_integrated") == 0


def test_misconfigured_remote_refuses_with_zero_writes(
    harness: Harness, tmp_path: Path
) -> None:
    """INFRA-347 Sol correction 7e3f2b6c packet 1, test (3b): the
    worktree lease names a remote that was never configured in the
    repository -- a failed remote query is never read as ancestry, and
    refuses with zero writes."""

    commits = _fixture_commits(harness)
    harness.admit()
    harness.seed_worktree_lease(remote="bogus-remote")
    harness.seed_wake(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )
    evidence_path, digest = _evidence(tmp_path)
    manifest = _manifest(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )

    with pytest.raises(ValueError, match="remote ref query"):
        asyncio.run(
            harness.service.reconcile_external_integration(
                project_key=PROJECT_KEY,
                issue_id=ISSUE_ID,
                manifest=manifest,
                integration_sha=commits["integration_sha"],
                integration_branch="main",
                review_evidence_path=evidence_path,
                review_evidence_sha256=digest,
                reviewer_thread_id=REVIEWER_THREAD_ID,
                reviewer_generation=REVIEWER_GENERATION,
                git=GitVerifier(),
                merger=harness.merger,
            )
        )
    assert harness.review_row() is None
    assert harness.wake_state() == "delivered"
    assert harness.event_count("review.externally_integrated") == 0


def test_no_worktree_lease_refuses_with_zero_writes(
    harness: Harness, tmp_path: Path
) -> None:
    """INFRA-347 Sol correction 7e3f2b6c packet 1: an issue with no
    worktree lease at all has no authoritative remote to resolve --
    ``ProjectConfig`` carries no remote field to fall back to -- so
    this refuses rather than guessing a conventional name."""

    commits = _fixture_commits(harness)
    harness.admit()
    harness.seed_wake(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )
    evidence_path, digest = _evidence(tmp_path)
    manifest = _manifest(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )

    with pytest.raises(ValueError, match="no worktree lease recorded a remote"):
        asyncio.run(
            harness.service.reconcile_external_integration(
                project_key=PROJECT_KEY,
                issue_id=ISSUE_ID,
                manifest=manifest,
                integration_sha=commits["integration_sha"],
                integration_branch="main",
                review_evidence_path=evidence_path,
                review_evidence_sha256=digest,
                reviewer_thread_id=REVIEWER_THREAD_ID,
                reviewer_generation=REVIEWER_GENERATION,
                git=GitVerifier(),
                merger=harness.merger,
            )
        )
    assert harness.review_row() is None
    assert harness.wake_state() == "delivered"
    assert harness.event_count("review.externally_integrated") == 0


def _seed_pr2_done_fixture(harness: Harness, tmp_path: Path) -> dict[str, Any]:
    """The exact live PR2 shape: the admitted issue AND its linked
    work-graph node are already Done, a claim is already closed, an
    assignment is still ``acknowledged`` (never retired), and the
    delivered wake -- reviewed, evidenced, with a real commit sharing
    its tree already landed on the real integration branch -- has no
    review row at all.

    INFRA-347 Sol correction 7e3f2b6c packet 2: the issue reaches Done
    through the REAL ``QueueService.complete`` path, with journaled
    evidence naming BOTH this exact candidate sha and this exact
    integration sha -- never a generic ``"closed elsewhere"`` reason
    with no identity binding at all -- so exact-evidence provenance
    proof has something genuine to bind to."""

    commits = _fixture_commits(harness)
    harness.admit()
    harness.seed_worktree_lease()
    harness.seed_claim_and_assignment(
        claim_state="closed", assignment_state="acknowledged"
    )
    harness.queue.complete(
        ISSUE_ID,
        reason="closed elsewhere",
        evidence=(
            f"external completion; candidate {commits['candidate_sha']} "
            f"landed as integration {commits['integration_sha']}"
        ),
    )
    harness.seed_graph_node_done(
        reason=(
            f"candidate {commits['candidate_sha']} integration "
            f"{commits['integration_sha']}"
        )
    )
    harness.seed_wake(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )
    evidence_path, digest = _evidence(tmp_path)
    manifest = _manifest(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )
    return {
        "commits": commits,
        "evidence_path": evidence_path,
        "digest": digest,
        "manifest": manifest,
    }


def _reconcile_pr2_fixture(harness: Harness, fixture: dict[str, Any]) -> Any:
    return asyncio.run(
        harness.service.reconcile_external_integration(
            project_key=PROJECT_KEY,
            issue_id=ISSUE_ID,
            manifest=fixture["manifest"],
            integration_sha=fixture["commits"]["integration_sha"],
            integration_branch="main",
            review_evidence_path=fixture["evidence_path"],
            review_evidence_sha256=fixture["digest"],
            reviewer_thread_id=REVIEWER_THREAD_ID,
            reviewer_generation=REVIEWER_GENERATION,
            git=GitVerifier(),
            merger=harness.merger,
        )
    )


def test_already_done_pr2_fixture_settles_missing_obligations_and_releases_next(
    harness: Harness, tmp_path: Path
) -> None:
    """INFRA-347 Sol correction 9e0c5a72 packet 1, test (1): the exact
    live PR2 shape settles -- the already-Done issue/graph are
    preserved as-is (no queue CAS, no duplicate completion projection),
    only the missing review/wake/ownership/writer/receipt obligations
    are settled, and the next actual queued candidate is released."""

    fixture = _seed_pr2_done_fixture(harness, tmp_path)

    other_issue = "ENG-10"
    harness.admit(other_issue)
    harness.seed_wake(
        event_id="evt-eng-10-b",
        issue_id=other_issue,
        candidate_sha="b" * 40,
        base_sha=fixture["commits"]["base_sha"],
        branch="feature/eng-10",
        state="pending",
    )
    assert harness.merger.next_releasable_candidate(PROJECT_KEY) is None

    outcome = _reconcile_pr2_fixture(harness, fixture)

    assert outcome.state == EXTERNALLY_INTEGRATED
    assert outcome.merge_sha == fixture["commits"]["integration_sha"]

    row = harness.review_row()
    assert row is not None
    assert str(row["state"]) == EXTERNALLY_INTEGRATED

    assert harness.wake_state() == "completed"
    assert harness.event_count("review.externally_integrated") == 1

    # The already-Done issue and graph are preserved exactly as found.
    assert harness.queue.get(ISSUE_ID).state is IssueState.DONE

    # Missing obligations settled: the assignment (still live at
    # "acknowledged") is retired; the claim (already "closed" by
    # whatever completed the issue) is untouched -- a no-op, not a
    # second close.
    assert harness.assignment_state() == "superseded"
    assert harness.claim_state() == "closed"

    # No duplicate completion projection: the queue transition and the
    # Linear projection intent are both skipped for an already-Done
    # recovery, so no Linear apply is ever attempted.
    assert harness.linear.calls == []

    # The reviewer slot is freed for the next actual queued candidate.
    released = harness.merger.next_releasable_candidate(PROJECT_KEY)
    assert released is not None
    assert released.event_id == "evt-eng-10-b"
    assert released.issue_id == other_issue


def test_already_done_pr2_fixture_replay_writes_nothing_further(
    harness: Harness, tmp_path: Path
) -> None:
    """INFRA-347 Sol correction 9e0c5a72 packet 1, test (2): replaying
    the exact settled PR2 shape after a restart is a stable no-op --
    zero duplicate review/event/ownership/projection writes."""

    fixture = _seed_pr2_done_fixture(harness, tmp_path)

    first = _reconcile_pr2_fixture(harness, fixture)
    assert harness.event_count("review.externally_integrated") == 1
    assert harness.assignment_state() == "superseded"

    replay = _reconcile_pr2_fixture(harness, fixture)

    assert replay.state == first.state == EXTERNALLY_INTEGRATED
    assert replay.merge_sha == first.merge_sha
    assert harness.event_count("review.externally_integrated") == 1
    count = harness.database.scalar(
        "SELECT COUNT(*) FROM reviews WHERE review_id = ?",
        (f"review:{PROJECT_KEY}:{EVENT_ID}",),
    )
    assert int(count) == 1
    assert harness.queue.get(ISSUE_ID).state is IssueState.DONE
    assert harness.assignment_state() == "superseded"
    assert harness.linear.calls == []


def test_durable_event_naming_unrelated_work_refuses_with_zero_writes(
    harness: Harness, tmp_path: Path
) -> None:
    """INFRA-347 Sol correction 7e3f2b6c packet 2, test (2): a REAL
    ``issue.transitioned``-to-``done`` event exists -- not merely a row
    forced to done with no event at all -- but its reason names
    unrelated work, never this candidate or integration commit.
    Provenance proof refuses exactly like no event at all."""

    commits = _fixture_commits(harness)
    harness.admit()
    harness.seed_worktree_lease()
    harness.queue.transition(
        ISSUE_ID, IssueState.DONE, actor="operator", reason="closed elsewhere"
    )
    harness.seed_wake(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )
    evidence_path, digest = _evidence(tmp_path)
    manifest = _manifest(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )

    with pytest.raises(ValueError, match="durable"):
        asyncio.run(
            harness.service.reconcile_external_integration(
                project_key=PROJECT_KEY,
                issue_id=ISSUE_ID,
                manifest=manifest,
                integration_sha=commits["integration_sha"],
                integration_branch="main",
                review_evidence_path=evidence_path,
                review_evidence_sha256=digest,
                reviewer_thread_id=REVIEWER_THREAD_ID,
                reviewer_generation=REVIEWER_GENERATION,
                git=GitVerifier(),
                merger=harness.merger,
            )
        )
    assert harness.review_row() is None
    assert harness.wake_state() == "delivered"
    assert harness.event_count("review.externally_integrated") == 0


def test_mismatched_candidate_or_integration_identity_refuses_with_zero_writes(
    harness: Harness, tmp_path: Path
) -> None:
    """INFRA-347 Sol correction 7e3f2b6c packet 2, test (3): completion
    evidence naming the WRONG candidate sha (a well-formed
    ``issue.completed`` event, otherwise real, naming the RIGHT
    integration sha but a foreign candidate) refuses exactly like no
    evidence at all -- an issue id and a partial match are never
    enough."""

    commits = _fixture_commits(harness)
    harness.admit()
    harness.seed_worktree_lease()
    harness.queue.complete(
        ISSUE_ID,
        reason="closed elsewhere",
        evidence=(
            f"external completion; candidate {'f' * 40} "
            f"landed as integration {commits['integration_sha']}"
        ),
    )
    harness.seed_wake(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )
    evidence_path, digest = _evidence(tmp_path)
    manifest = _manifest(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )

    with pytest.raises(ValueError, match="durable"):
        asyncio.run(
            harness.service.reconcile_external_integration(
                project_key=PROJECT_KEY,
                issue_id=ISSUE_ID,
                manifest=manifest,
                integration_sha=commits["integration_sha"],
                integration_branch="main",
                review_evidence_path=evidence_path,
                review_evidence_sha256=digest,
                reviewer_thread_id=REVIEWER_THREAD_ID,
                reviewer_generation=REVIEWER_GENERATION,
                git=GitVerifier(),
                merger=harness.merger,
            )
        )
    assert harness.review_row() is None
    assert harness.wake_state() == "delivered"
    assert harness.event_count("review.externally_integrated") == 0


def test_race_flips_done_to_paused_before_settlement_reproof_is_refused(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-347 Sol correction 7e3f2b6c packet 2, test (4): a
    concurrent writer (a separate process/connection against the SAME
    database file) flips the issue from Done to Paused in the gap
    right before this settlement's own ``BEGIN IMMEDIATE`` -- landed
    via a monkeypatched ``Database.transaction`` that performs the
    race exactly at that boundary. Because the fresh state (and, for
    Done, the exact provenance) is re-read INSIDE this transaction on
    its own connection, the settlement observes ``paused`` and refuses
    -- the wake, ownership, review, and receipt are all left
    untouched, never settled under the stale ``done`` decision this
    method observed before the transaction opened."""

    fixture = _seed_pr2_done_fixture(harness, tmp_path)
    db_path = harness.database.path
    original_transaction = harness.database.transaction

    @contextmanager
    def racing_transaction():
        race_connection = sqlite3.connect(db_path, isolation_level=None)
        try:
            race_connection.execute("BEGIN IMMEDIATE")
            race_connection.execute(
                "UPDATE admitted_issues SET state = 'paused', "
                "updated_at = ? WHERE issue_id = ?",
                (NOW.isoformat(), ISSUE_ID),
            )
            race_connection.execute("COMMIT")
        finally:
            race_connection.close()
        with original_transaction() as connection:
            yield connection

    monkeypatch.setattr(harness.database, "transaction", racing_transaction)

    with pytest.raises(ValueError, match="not allowed to advance"):
        _reconcile_pr2_fixture(harness, fixture)

    assert harness.review_row() is None
    assert harness.wake_state() == "delivered"
    assert harness.event_count("review.externally_integrated") == 0
    assert harness.claim_state() == "closed"
    assert harness.assignment_state() == "acknowledged"
    assert harness.queue.get(ISSUE_ID).state is IssueState.PAUSED


def test_unrelated_done_paused_and_blocked_all_refuse_with_zero_writes(
    harness: Harness, tmp_path: Path
) -> None:
    """INFRA-347 Sol correction 9e0c5a72 packet 1, test (3): an
    unrelated Done completion with no durable provenance, and an issue
    held Paused or Blocked, must all refuse -- zero review, wake,
    ownership, or event writes."""

    # (a) An unrelated/unprovable Done: the row reads ``done`` but no
    # issue.completed/issue.transitioned event and no done work-graph
    # node back it -- refused as unproven, never silently claimed.
    commits = _fixture_commits(harness)
    harness.admit()
    harness.seed_worktree_lease()
    harness.force_done_without_provenance()
    harness.seed_wake(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )
    evidence_path, digest = _evidence(tmp_path)
    manifest = _manifest(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )
    with pytest.raises(ValueError, match="durable"):
        _reconcile_pr2_fixture(
            harness,
            {
                "commits": commits,
                "evidence_path": evidence_path,
                "digest": digest,
                "manifest": manifest,
            },
        )
    assert harness.review_row() is None
    assert harness.wake_state() == "delivered"
    assert harness.event_count("review.externally_integrated") == 0

    # (b)/(c) Paused and Blocked: an operator or the system explicitly
    # held this issue -- this recovery must never overwrite that.
    for held_state, other_issue, other_event in (
        (IssueState.PAUSED, "ENG-11", "evt-eng-11-a"),
        (IssueState.BLOCKED, "ENG-12", "evt-eng-12-a"),
    ):
        held_commits = _fixture_commits(harness, salt=f"-{other_issue}")
        harness.admit(other_issue)
        harness.seed_worktree_lease(other_issue)
        harness.queue.transition(
            other_issue, held_state, actor="operator", reason="held"
        )
        harness.seed_wake(
            event_id=other_event,
            issue_id=other_issue,
            candidate_sha=held_commits["candidate_sha"],
            base_sha=held_commits["base_sha"],
        )
        held_evidence_path, held_digest = _evidence(tmp_path, f"{held_state}\n")
        held_manifest = _manifest(
            event_id=other_event,
            issue_id=other_issue,
            candidate_sha=held_commits["candidate_sha"],
            base_sha=held_commits["base_sha"],
        )
        with pytest.raises(ValueError, match="not allowed to advance"):
            asyncio.run(
                harness.service.reconcile_external_integration(
                    project_key=PROJECT_KEY,
                    issue_id=other_issue,
                    manifest=held_manifest,
                    integration_sha=held_commits["integration_sha"],
                    integration_branch="main",
                    review_evidence_path=held_evidence_path,
                    review_evidence_sha256=held_digest,
                    reviewer_thread_id=REVIEWER_THREAD_ID,
                    reviewer_generation=REVIEWER_GENERATION,
                    git=GitVerifier(),
                    merger=harness.merger,
                )
            )
        assert harness.review_row(other_event) is None
        assert harness.wake_state(other_event) == "delivered"
        assert harness.queue.get(other_issue).state is held_state


def test_nonmatching_tree_refuses_with_zero_writes(
    harness: Harness, tmp_path: Path
) -> None:
    commits = _fixture_commits(harness)
    # A DIFFERENT integration commit with a different tree, still a real
    # ancestor of the real integration branch.
    wrong_tree = _tree(harness.repo_path, {"README.md": "different\n"})
    wrong_integration_sha = _commit(
        harness.repo_path, wrong_tree, parents=[commits["base_sha"]]
    )
    _update_ref(harness.repo_path, "refs/heads/main", wrong_integration_sha)

    harness.admit()
    harness.seed_wake(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )
    evidence_path, digest = _evidence(tmp_path)
    manifest = _manifest(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )

    with pytest.raises(ValueError, match="tree"):
        asyncio.run(
            harness.service.reconcile_external_integration(
                project_key=PROJECT_KEY,
                issue_id=ISSUE_ID,
                manifest=manifest,
                integration_sha=wrong_integration_sha,
                integration_branch="main",
                review_evidence_path=evidence_path,
                review_evidence_sha256=digest,
                reviewer_thread_id=REVIEWER_THREAD_ID,
                reviewer_generation=REVIEWER_GENERATION,
                git=GitVerifier(),
                merger=harness.merger,
            )
        )
    assert harness.review_row() is None
    assert harness.wake_state() == "delivered"
    assert harness.event_count("review.externally_integrated") == 0


def test_nonmatching_branch_refuses_with_zero_writes(
    harness: Harness, tmp_path: Path
) -> None:
    commits = _fixture_commits(harness)
    harness.admit()
    harness.seed_wake(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )
    evidence_path, digest = _evidence(tmp_path)
    manifest = _manifest(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )

    with pytest.raises(ValueError, match="integration branch"):
        asyncio.run(
            harness.service.reconcile_external_integration(
                project_key=PROJECT_KEY,
                issue_id=ISSUE_ID,
                manifest=manifest,
                integration_sha=commits["integration_sha"],
                integration_branch="not-the-configured-branch",
                review_evidence_path=evidence_path,
                review_evidence_sha256=digest,
                reviewer_thread_id=REVIEWER_THREAD_ID,
                reviewer_generation=REVIEWER_GENERATION,
                git=GitVerifier(),
                merger=harness.merger,
            )
        )
    assert harness.review_row() is None
    assert harness.wake_state() == "delivered"


def test_non_ancestor_integration_commit_refuses_with_zero_writes(
    harness: Harness, tmp_path: Path
) -> None:
    commits = _fixture_commits(harness)
    # Same tree as the candidate, but never attached to main. A distinct
    # commit message keeps its sha from colliding with the real
    # integration commit, which shares the same tree and parent.
    stray_sha = _commit(
        harness.repo_path,
        commits["candidate_tree"],
        parents=[commits["base_sha"]],
        message="stray, never integrated",
    )

    harness.admit()
    harness.seed_worktree_lease()
    harness.seed_wake(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )
    evidence_path, digest = _evidence(tmp_path)
    manifest = _manifest(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )

    with pytest.raises(ValueError, match="ancestor"):
        asyncio.run(
            harness.service.reconcile_external_integration(
                project_key=PROJECT_KEY,
                issue_id=ISSUE_ID,
                manifest=manifest,
                integration_sha=stray_sha,
                integration_branch="main",
                review_evidence_path=evidence_path,
                review_evidence_sha256=digest,
                reviewer_thread_id=REVIEWER_THREAD_ID,
                reviewer_generation=REVIEWER_GENERATION,
                git=GitVerifier(),
                merger=harness.merger,
            )
        )
    assert harness.review_row() is None
    assert harness.wake_state() == "delivered"


def test_bad_evidence_digest_refuses_with_zero_writes(
    harness: Harness, tmp_path: Path
) -> None:
    commits = _fixture_commits(harness)
    harness.admit()
    harness.seed_worktree_lease()
    harness.seed_wake(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )
    evidence_path, _real_digest = _evidence(tmp_path)
    manifest = _manifest(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )

    with pytest.raises(ValueError, match="sha256"):
        asyncio.run(
            harness.service.reconcile_external_integration(
                project_key=PROJECT_KEY,
                issue_id=ISSUE_ID,
                manifest=manifest,
                integration_sha=commits["integration_sha"],
                integration_branch="main",
                review_evidence_path=evidence_path,
                review_evidence_sha256="0" * 64,
                reviewer_thread_id=REVIEWER_THREAD_ID,
                reviewer_generation=REVIEWER_GENERATION,
                git=GitVerifier(),
                merger=harness.merger,
            )
        )
    assert harness.review_row() is None
    assert harness.wake_state() == "delivered"


def test_completing_the_wake_releases_the_reviewer_for_the_next_candidate(
    harness: Harness, tmp_path: Path
) -> None:
    """INFRA-221: while candidate A holds the reviewer (its wake
    ``delivered``), candidate B's wake cannot be released. Settling A
    through external integration must free the slot for B."""

    commits = _fixture_commits(harness)
    harness.admit_in_development(ISSUE_ID)
    harness.seed_worktree_lease()
    harness.seed_wake(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )
    other_issue = "ENG-10"
    harness.admit(other_issue)
    harness.seed_wake(
        event_id="evt-eng-10-b",
        issue_id=other_issue,
        candidate_sha="b" * 40,
        base_sha=commits["base_sha"],
        branch="feature/eng-10",
        state="pending",
    )

    assert harness.merger.next_releasable_candidate(PROJECT_KEY) is None

    evidence_path, digest = _evidence(tmp_path)
    manifest = _manifest(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )
    asyncio.run(
        harness.service.reconcile_external_integration(
            project_key=PROJECT_KEY,
            issue_id=ISSUE_ID,
            manifest=manifest,
            integration_sha=commits["integration_sha"],
            integration_branch="main",
            review_evidence_path=evidence_path,
            review_evidence_sha256=digest,
            reviewer_thread_id=REVIEWER_THREAD_ID,
            reviewer_generation=REVIEWER_GENERATION,
            git=GitVerifier(),
            merger=harness.merger,
        )
    )

    released = harness.merger.next_releasable_candidate(PROJECT_KEY)
    assert released is not None
    assert released.event_id == "evt-eng-10-b"
    assert released.issue_id == other_issue


def test_crash_before_projection_apply_is_recovered_by_the_sweep(
    harness: Harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash between the settlement transaction committing and the
    post-commit Linear apply must not lose the projection: the durable
    pending effect the transaction already journaled is replayed by the
    existing recovery sweep."""

    commits = _fixture_commits(harness)
    harness.admit_in_development()
    harness.seed_worktree_lease()
    harness.seed_wake(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )
    evidence_path, digest = _evidence(tmp_path)
    manifest = _manifest(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )

    calls = {"n": 0}
    original = ReviewService._apply_after_merge_target

    async def _simulated_crash(
        self: ReviewService, issue_id: str, target: Any, effect_id: str
    ) -> None:
        calls["n"] += 1
        raise RuntimeError("simulated crash before the Linear apply")

    monkeypatch.setattr(ReviewService, "_apply_after_merge_target", _simulated_crash)

    outcome = asyncio.run(
        harness.service.reconcile_external_integration(
            project_key=PROJECT_KEY,
            issue_id=ISSUE_ID,
            manifest=manifest,
            integration_sha=commits["integration_sha"],
            integration_branch="main",
            review_evidence_path=evidence_path,
            review_evidence_sha256=digest,
            reviewer_thread_id=REVIEWER_THREAD_ID,
            reviewer_generation=REVIEWER_GENERATION,
            git=GitVerifier(),
            merger=harness.merger,
        )
    )

    # The reconciliation itself never raised (fail-soft): the durable
    # settlement (review row, wake, ownership, queue Done) is already
    # committed even though the Linear apply "crashed".
    assert outcome.state == EXTERNALLY_INTEGRATED
    assert calls["n"] == 1
    assert harness.linear.calls == []
    assert harness.queue.get(ISSUE_ID).state is IssueState.DONE

    monkeypatch.setattr(ReviewService, "_apply_after_merge_target", original)

    replayed = asyncio.run(
        harness.service.reconcile_post_merge_projections(PROJECT_KEY)
    )

    assert harness.linear.calls
    applied_issue, status, alias, _ = harness.linear.calls[-1]
    assert applied_issue == ISSUE_ID
    assert status == "Done"
    assert alias == "operator"
    assert replayed


# --- INFRA-347 Sol correction 9e0c5a72 packet 2: a truthful, distinct --
# --- externally-integrated settlement receipt --------------------------


def test_external_integration_receipt_is_truthful_and_separates_provenance(
    harness: Harness, tmp_path: Path
) -> None:
    """Packet 2, test (1): production-style ``control_operations``/
    ``originating_seat`` wiring, then the exact receipt reports
    ``externally_integrated``, no PR, no pending activation, and keeps
    the candidate's own branch/sha separate from the integration
    branch/sha it actually landed on."""

    harness.wire_terminal_outcomes()
    commits = _fixture_commits(harness)
    harness.admit_in_development()
    harness.seed_worktree_lease()
    harness.seed_claim_and_assignment()
    harness.seed_wake(
        candidate_sha=commits["candidate_sha"],
        base_sha=commits["base_sha"],
        branch="feature/eng-9",
    )
    evidence_path, digest = _evidence(tmp_path)
    manifest = _manifest(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )

    outcome = asyncio.run(
        harness.service.reconcile_external_integration(
            project_key=PROJECT_KEY,
            issue_id=ISSUE_ID,
            manifest=manifest,
            integration_sha=commits["integration_sha"],
            integration_branch="main",
            review_evidence_path=evidence_path,
            review_evidence_sha256=digest,
            reviewer_thread_id=REVIEWER_THREAD_ID,
            reviewer_generation=REVIEWER_GENERATION,
            git=GitVerifier(),
            merger=harness.merger,
        )
    )
    assert outcome.state == EXTERNALLY_INTEGRATED

    review_id = f"review:{PROJECT_KEY}:{EVENT_ID}"
    rows = harness.settled_receipts(f"review.externally_integrated:{review_id}")
    assert len(rows) == 1
    result = json.loads(rows[0]["result_json"])
    assert result["outcome"] == "externally_integrated"
    assert result["pr_number"] is None
    assert result["activation"] == {
        "state": "not_applicable",
        "reason": "externally integrated; no merge pull request",
    }
    assert result["candidate_sha"] == commits["candidate_sha"]
    assert result["candidate_branch"] == "feature/eng-9"
    assert result["integration_sha"] == commits["integration_sha"]
    assert result["integration_branch"] == "main"

    # No guarded-merge-shaped receipt was ever recorded under this event.
    assert harness.settled_receipts(f"review.settled:{review_id}") == []


def test_external_integration_receipt_recovers_exactly_once_after_initial_failure(
    harness: Harness, tmp_path: Path
) -> None:
    """Packet 2, test (2): the initial receipt delivery is unavailable
    (no originating seat resolves yet) -- the settlement itself still
    succeeds, fail-soft, with no receipt. Once the collaborator is
    restored, restart recovery (``reconcile_missing_outcomes``) run
    TWICE records exactly one truthful receipt."""

    harness.wire_terminal_outcomes()
    harness.service.originating_seat = lambda *_args: None  # proof unavailable

    commits = _fixture_commits(harness)
    harness.admit_in_development()
    harness.seed_worktree_lease()
    harness.seed_claim_and_assignment()
    harness.seed_wake(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )
    evidence_path, digest = _evidence(tmp_path)
    manifest = _manifest(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )

    outcome = asyncio.run(
        harness.service.reconcile_external_integration(
            project_key=PROJECT_KEY,
            issue_id=ISSUE_ID,
            manifest=manifest,
            integration_sha=commits["integration_sha"],
            integration_branch="main",
            review_evidence_path=evidence_path,
            review_evidence_sha256=digest,
            reviewer_thread_id=REVIEWER_THREAD_ID,
            reviewer_generation=REVIEWER_GENERATION,
            git=GitVerifier(),
            merger=harness.merger,
        )
    )
    assert outcome.state == EXTERNALLY_INTEGRATED

    review_id = f"review:{PROJECT_KEY}:{EVENT_ID}"
    dedup_key = f"review.externally_integrated:{review_id}"
    assert harness.settled_receipts(dedup_key) == []

    def originating_seat(project_key: str, issue_id: str, candidate_sha: str) -> Any:
        return resolve_originating_seat(
            harness.database,
            harness.assignments,
            project_key,
            issue_id,
            candidate_sha,
        )

    harness.service.originating_seat = originating_seat

    assert harness.service.reconcile_missing_outcomes(PROJECT_KEY) == 1
    rows = harness.settled_receipts(dedup_key)
    assert len(rows) == 1

    assert harness.service.reconcile_missing_outcomes(PROJECT_KEY) == 0
    assert harness.settled_receipts(dedup_key) == rows


def test_ordinary_merged_review_receipt_is_unchanged_by_packet_two(
    harness: Harness, tmp_path: Path
) -> None:
    """Packet 2, test (3): a genuine guarded-merge review's receipt --
    routed through the SAME ``reconcile_missing_outcomes`` repair this
    packet extends -- stays byte-identical: ``outcome`` ``merged``,
    ``activation`` ``pending``, dedup key ``review.settled:...``,
    never the externally-integrated shape or key."""

    harness.wire_terminal_outcomes()
    # Reviewer correction efca6e5e packet 2 pins policy 'none' here
    # (mirroring ``tests/test_reviews.py``'s ``_wire_terminal_outcomes``)
    # -- ``CiWindow``'s own default policy is 'circleci', under which a
    # 'merged' review owes no receipt from this repair pass at all.
    harness.service.ci_policy = lambda _project_key: "none"
    harness.admit()
    harness.seed_claim_and_assignment()

    stamp = NOW.isoformat()
    review_id = f"review:{PROJECT_KEY}:{EVENT_ID}"
    merge_sha = "c" * 40
    with harness.database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviews("
            "review_id, project_key, issue_id, event_id, repository, "
            "branch, pr_number, reviewed_sha, state, merge_sha, "
            "reason, projection_json, created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, 'main', 42, ?, 'merged', ?, "
            "'guarded merge', NULL, ?, ?)",
            (
                review_id,
                PROJECT_KEY,
                ISSUE_ID,
                EVENT_ID,
                GITHUB_REPO,
                "d" * 40,
                merge_sha,
                stamp,
                stamp,
            ),
        )

    assert harness.service.reconcile_missing_outcomes(PROJECT_KEY) == 1

    dedup_key = f"review.settled:{review_id}"
    rows = harness.settled_receipts(dedup_key)
    assert len(rows) == 1
    result = json.loads(rows[0]["result_json"])
    assert result["outcome"] == "merged"
    assert result["activation"] == {"state": "pending"}
    assert result["pr_number"] == 42
    assert result["merge_sha"] == merge_sha
    assert harness.settled_receipts(f"review.externally_integrated:{review_id}") == []


# --- INFRA-347 Sol correction 9e0c5a72 packet 3: binding the exact -----
# --- reviewer identity that reviewed this event/candidate --------------


def test_reconciliation_requires_the_exact_delivered_wake_reviewer_identity(
    harness: Harness, tmp_path: Path
) -> None:
    """Packet 3, test (1): a real delivered wake with a real thread/
    generation -- only matching CLI assertions succeed."""

    commits = _fixture_commits(harness)
    harness.admit_in_development()
    harness.seed_worktree_lease()
    harness.seed_wake(
        candidate_sha=commits["candidate_sha"],
        base_sha=commits["base_sha"],
        thread_id="thr_original",
        generation=7,
    )
    evidence_path, digest = _evidence(tmp_path)
    manifest = _manifest(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )

    outcome = asyncio.run(
        harness.service.reconcile_external_integration(
            project_key=PROJECT_KEY,
            issue_id=ISSUE_ID,
            manifest=manifest,
            integration_sha=commits["integration_sha"],
            integration_branch="main",
            review_evidence_path=evidence_path,
            review_evidence_sha256=digest,
            reviewer_thread_id="thr_original",
            reviewer_generation=7,
            git=GitVerifier(),
            merger=harness.merger,
        )
    )
    assert outcome.state == EXTERNALLY_INTEGRATED
    row = harness.review_row()
    assert row is not None
    assert "thr_original:7" in str(row["reason"])


def test_null_stale_and_foreign_reviewer_identity_all_refuse_with_zero_writes(
    harness: Harness, tmp_path: Path
) -> None:
    """Packet 3, test (2): a NULL wake identity, a stale generation, and
    a foreign thread id all refuse -- zero review/wake/ownership/audit
    writes."""

    cases: list[tuple[str | None, int | None, str, int, str]] = [
        # NULL wake identity: never bound to a reviewer channel at all.
        (None, None, "thr_reviewer", 3, "no recorded reviewer thread"),
        # Stale generation: right thread, wrong (older) generation.
        ("thr_reviewer", 2, "thr_reviewer", 3, "reviewer identity mismatch"),
        # Foreign thread: right generation, wrong thread id entirely.
        ("thr_reviewer", 3, "thr_foreign", 3, "reviewer identity mismatch"),
    ]
    for index, (
        wake_thread,
        wake_generation,
        asserted_thread,
        asserted_generation,
        expected_match,
    ) in enumerate(cases):
        issue_id = f"ENG-{20 + index}"
        event_id = f"evt-eng-{20 + index}-a"
        commits = _fixture_commits(harness, salt=f"-{issue_id}")
        harness.admit(issue_id)
        harness.seed_worktree_lease(issue_id)
        harness.seed_wake(
            event_id=event_id,
            issue_id=issue_id,
            candidate_sha=commits["candidate_sha"],
            base_sha=commits["base_sha"],
            thread_id=wake_thread,
            generation=wake_generation,
        )
        evidence_path, digest = _evidence(tmp_path, f"case {index}\n")
        manifest = _manifest(
            event_id=event_id,
            issue_id=issue_id,
            candidate_sha=commits["candidate_sha"],
            base_sha=commits["base_sha"],
        )

        with pytest.raises(ValueError, match=expected_match):
            asyncio.run(
                harness.service.reconcile_external_integration(
                    project_key=PROJECT_KEY,
                    issue_id=issue_id,
                    manifest=manifest,
                    integration_sha=commits["integration_sha"],
                    integration_branch="main",
                    review_evidence_path=evidence_path,
                    review_evidence_sha256=digest,
                    reviewer_thread_id=asserted_thread,
                    reviewer_generation=asserted_generation,
                    git=GitVerifier(),
                    merger=harness.merger,
                )
            )
        assert harness.review_row(event_id) is None
        assert harness.wake_state(event_id) == "delivered"
        assert harness.event_count("review.externally_integrated") == 0


def test_reviewer_channel_replacement_never_relabels_original_provenance(
    harness: Harness, tmp_path: Path
) -> None:
    """Packet 3, test (3): after the CURRENT reviewer channel is
    replaced, reconciliation still retains the wake's ORIGINAL reviewer
    provenance -- never the replacement's identity -- while still
    releasing the current lane (the next queued candidate) correctly."""

    commits = _fixture_commits(harness)
    harness.admit_in_development()
    harness.seed_worktree_lease()
    harness.seed_wake(
        candidate_sha=commits["candidate_sha"],
        base_sha=commits["base_sha"],
        thread_id="thr_original",
        generation=1,
    )

    # The reviewer channel is replaced AFTER delivery -- a live
    # ``reviewer_channels`` row now names a different thread/generation
    # than the one that actually reviewed this candidate. Reconciliation
    # must never consult this table for provenance.
    stamp = NOW.isoformat()
    with harness.database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, "
            "integration_branch, prior_thread_id, created_at, updated_at"
            ") VALUES (?, 'thr_replacement', 99, 'ready', 'main', "
            "'thr_original', ?, ?)",
            (PROJECT_KEY, stamp, stamp),
        )

    other_issue = "ENG-13"
    harness.admit(other_issue)
    harness.seed_wake(
        event_id="evt-eng-13-a",
        issue_id=other_issue,
        candidate_sha="e" * 40,
        base_sha=commits["base_sha"],
        branch="feature/eng-13",
        state="pending",
    )
    assert harness.merger.next_releasable_candidate(PROJECT_KEY) is None

    evidence_path, digest = _evidence(tmp_path)
    manifest = _manifest(
        candidate_sha=commits["candidate_sha"], base_sha=commits["base_sha"]
    )

    outcome = asyncio.run(
        harness.service.reconcile_external_integration(
            project_key=PROJECT_KEY,
            issue_id=ISSUE_ID,
            manifest=manifest,
            integration_sha=commits["integration_sha"],
            integration_branch="main",
            review_evidence_path=evidence_path,
            review_evidence_sha256=digest,
            reviewer_thread_id="thr_original",
            reviewer_generation=1,
            git=GitVerifier(),
            merger=harness.merger,
        )
    )
    assert outcome.state == EXTERNALLY_INTEGRATED

    row = harness.review_row()
    assert row is not None
    assert "thr_original:1" in str(row["reason"])
    assert "thr_replacement" not in str(row["reason"])

    released = harness.merger.next_releasable_candidate(PROJECT_KEY)
    assert released is not None
    assert released.event_id == "evt-eng-13-a"
    assert released.issue_id == other_issue
