"""Verify checkpoint-then-reclaim safety for leased worktrees (INFRA-171)."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hermes_orchestrator import worktrees as worktrees_module
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.git import GitError, WorktreeDirt, WorktreeGit, WorktreeStatus
from hermes_orchestrator.graph_lifecycle import (
    WorktreeIdentityOperationalRefusal,
    backfill_worktree_identities,
    compute_git_worktree_identity,
    compute_worktree_identity,
    parse_worktree_identity,
)
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.merge_flow import _worktree_head_reader
from hermes_orchestrator.merger_turns import (
    _default_observe_head as _turns_observe_head,
)
from hermes_orchestrator.native_intent import record_prompt_submitted
from hermes_orchestrator.processes import StopResult
from hermes_orchestrator.review_custody import active_review_custody_in
from hermes_orchestrator.reviews import (
    _default_observe_head as _reviews_observe_head,
)
from hermes_orchestrator.worktrees import (
    LIVE_PROCESS_CLEARING_ACTION,
    LIVE_PROCESS_LISTING_COMMAND,
    LIVE_PROCESS_REASON,
    RELOCATION_OWNER_PREFIX,
    ArchiveReceipt,
    ArtifactObservation,
    CleanupBlocked,
    GitEvidenceResult,
    KeepDecision,
    Obligation,
    RemoteProof,
    RemoteVerificationFailed,
    Retention,
    SeatHolder,
    WorktreeCustodian,
    WorktreeLeaseInput,
    WorktreeLeases,
    _default_process_candidates,
    _git_show_toplevel,
    _measure_worktree_size,
    _untracked_sweep_excluded,
    channel_registration_seats,
    keep_set_decision,
    processes_using_checkout,
    protected_worktree_paths,
)
from tests.test_project_work_graph import text_worktree_identity

NOW = datetime(2026, 8, 28, 12, tzinfo=UTC)
SHA_A = "a" * 40
SHA_B = "b" * 40
WORKTREE = "/repo/.worktrees/eng-431"
REPO = "/repo"
OWNER_SESSION = "11111111-1111-4111-8111-111111111111"
OWNER_CELL = "cell-1"


@dataclass
class FakeGit:
    """In-memory git port recording every mutating command in order."""

    status: WorktreeStatus = field(
        default_factory=lambda: WorktreeStatus(modified=(), untracked=())
    )
    head: str = SHA_A
    current_branch: str | None = "feature/eng-431"
    ahead_count: int | None = 0
    remote_contains_result: bool = True
    fetch_error: GitError | None = None
    remove_error: GitError | None = None
    push_error: Exception | None = None
    prune_error: GitError | None = None
    status_error: Exception | None = None
    head_message_value: str = "initial"
    worktree_paths: list[str] = field(default_factory=lambda: [REPO, WORKTREE])
    commands: list[tuple[str, ...]] = field(default_factory=list)
    commit_messages: list[str] = field(default_factory=list)
    # Per-path overrides for the strict-cleanup tests, which register more
    # than one lease at once: a path absent from these maps falls back to
    # the single shared attribute above, so every existing single-lease
    # test is unaffected.
    status_by_path: dict[str, WorktreeStatus] = field(default_factory=dict)
    head_by_path: dict[str, str] = field(default_factory=dict)
    remote_contains_by_path: dict[str, bool] = field(default_factory=dict)
    # INFRA-386: per-BRANCH overrides, so a test can make the deleted
    # feature branch fail to fetch while the integration branch fetches
    # and answers ancestry independently of the feature branch.
    fetch_error_by_branch: dict[str, GitError] = field(default_factory=dict)
    remote_contains_by_branch: dict[str, bool] = field(default_factory=dict)
    # INFRA-592: these tests model lost-work reconciliation purely in
    # terms of recorded heads, never a surviving local branch, so the
    # default (no local branch) leaves every existing assertion
    # unchanged; a test can still set these to cover the local-branch
    # paths.
    local_branch_head_value: str | None = None
    merge_base_result: str | None = None

    def status_of(self, path: Path) -> WorktreeStatus:
        if self.status_error is not None:
            raise self.status_error
        return self.status_by_path.get(str(path), self.status)

    def head_sha(self, path: Path) -> str:
        return self.head_by_path.get(str(path), self.head)

    def branch(self, path: Path) -> str | None:
        return self.current_branch

    def ahead(self, path: Path) -> int | None:
        return self.ahead_count

    def add_all(self, path: Path) -> None:
        self.commands.append(("add", "-A"))

    def commit(self, path: Path, message: str) -> str:
        self.commands.append(("commit", message))
        self.commit_messages.append(message)
        self.status = WorktreeStatus(modified=(), untracked=())
        self.head = SHA_B
        self.head_message_value = message
        return self.head

    def head_message(self, path: Path) -> str:
        return self.head_message_value

    def push(self, path: Path, remote: str, branch: str) -> None:
        if self.push_error is not None:
            error = self.push_error
            self.push_error = None
            raise error
        self.commands.append(("push", remote, branch))

    def fetch(self, path: Path, remote: str, branch: str) -> None:
        if self.fetch_error is not None:
            raise self.fetch_error
        branch_error = self.fetch_error_by_branch.get(branch)
        if branch_error is not None:
            raise branch_error
        self.commands.append(("fetch", remote, branch))

    def remote_contains(
        self, path: Path, sha: str, remote: str, branch: str
    ) -> bool:
        if branch in self.remote_contains_by_branch:
            return self.remote_contains_by_branch[branch]
        return self.remote_contains_by_path.get(
            str(path), self.remote_contains_result
        )

    def worktree_remove(self, repo_path: Path, path: Path) -> None:
        if self.remove_error is not None:
            raise self.remove_error
        self.commands.append(("worktree", "remove", str(path)))
        self.worktree_paths = [p for p in self.worktree_paths if p != str(path)]

    def worktree_remove_force(self, repo_path: Path, path: Path) -> None:
        # INFRA-386 F3: the receipt-gated forced removal; the same
        # ``remove_error`` knob refuses it so a test can simulate a
        # refusal on either path.
        if self.remove_error is not None:
            raise self.remove_error
        self.commands.append(("worktree", "remove", "--force", str(path)))
        self.worktree_paths = [p for p in self.worktree_paths if p != str(path)]
    def worktree_move(self, repo_path: Path, old: Path, new: Path) -> None:
        self.commands.append(("worktree", "move", str(old), str(new)))
        self.worktree_paths = [
            str(new) if p == str(old) else p for p in self.worktree_paths
        ]

    def worktree_prune(self, repo_path: Path) -> None:
        if self.prune_error is not None:
            raise self.prune_error
        self.commands.append(("worktree", "prune"))

    def worktree_list(self, repo_path: Path) -> tuple[str, ...]:
        self.commands.append(("worktree", "list"))
        return tuple(self.worktree_paths)

    def local_branch_head(self, repo_path: Path, branch: str) -> str | None:
        return self.local_branch_head_value

    # INFRA-610: the GitPort's half-deleted-checkout primitives. The fake
    # never proves anything regenerable or repairable, so every existing
    # dirty-lease test keeps its archive path.
    def classify_dirt(self, path: Path) -> WorktreeDirt:
        status = self.status_of(path)
        return WorktreeDirt((), (), (*status.modified, *status.untracked))

    def repair_worktree_link(self, repo_path: Path, path: Path) -> bool:
        return False

    def classify_unlinked_dirt(
        self, repo_path: Path, path: Path, head_sha: str
    ) -> WorktreeDirt:
        raise GitError("the fake cannot read an unlinked checkout")

    def remove_unlinked_checkout(self, repo_path: Path, path: Path) -> None:
        raise GitError("the fake cannot remove an unlinked checkout")

    def merge_base(self, path: Path, ref_a: str, ref_b: str) -> str | None:
        return self.merge_base_result


@dataclass
class FakeProcessLease:
    lease_id: str
    cwd: str | None
    project_key: str = "demo"
    state: str = "active"
    # Shaped like ``processes.ProcessLease``, which carries both
    # (INFRA-432 correction 4f3c7412 reads them by pid).
    pid: int | None = None
    kind: str = "claude_lead"


@dataclass
class FakeRegistry:
    leases: list[FakeProcessLease] = field(default_factory=list)
    stop_results: dict[str, StopResult] = field(default_factory=dict)
    stop_calls: list[tuple[str, str]] = field(default_factory=list)
    active_error: Exception | None = None
    #: INFRA-432 folded into INFRA-386: the OS process listing the
    #: live-process obligation reads. Empty by default, so the automatic
    #: reclaim's tests never touch the REAL process table of the host
    #: they run on; ``_seed_live_process`` appends to it.
    processes: list = field(default_factory=list)
    process_error: Exception | None = None

    def scan(self) -> tuple:
        if self.process_error is not None:
            raise self.process_error
        return tuple(self.processes)

    def active(self, project_key: str | None = None) -> tuple[FakeProcessLease, ...]:
        if self.active_error is not None:
            raise self.active_error
        return tuple(
            lease
            for lease in self.leases
            if lease.state in ("active", "stopping")
            and (project_key is None or lease.project_key == project_key)
        )

    def request_stop(self, lease_id: str, checkpoint_id: str) -> StopResult:
        self.stop_calls.append((lease_id, checkpoint_id))
        result = self.stop_results.get(
            lease_id,
            StopResult(lease_id, 15, False, True, "terminated"),
        )
        if result.exited:
            for lease in self.leases:
                if lease.lease_id == lease_id:
                    lease.state = "stopped"
        return result


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture(autouse=True)
def _text_identity_seam(monkeypatch: pytest.MonkeyPatch) -> None:
    """INFRA-371 correction 18656c91 (P0, the minted physical identity):
    the pre-existing tests of this module register leases at fake paths
    (``WORKTREE``) or through ``FakeGit``, whose ``worktree_add_*``
    never materializes a git checkout. Since the production
    write-boundary default (:func:`hermes_orchestrator.graph_lifecycle.
    compute_worktree_identity`) now REFUSES typed
    (``WorktreeIdentityUnprovable``) for a path that does not exist at
    all -- it no longer falls back to any kind of identity for that
    case -- those tests would now raise at registration instead of
    getting the deterministic text-derived test double they assert on,
    so the module-level default (``WorktreeLeases`` reads it at
    construction) is patched to the double here. Tests that need the
    REAL write-boundary behavior (this module's write-boundary,
    compatibility and refusal tests) opt out explicitly by constructing
    their own ``WorktreeLeases(worktree_identity=...)``."""

    monkeypatch.setattr(
        worktrees_module, "compute_worktree_identity", text_worktree_identity
    )


@pytest.fixture
def leases(database: Database) -> WorktreeLeases:
    ids = iter(f"wt-{n}" for n in range(1, 20))
    return WorktreeLeases(
        database,
        EventStore(database),
        now=lambda: NOW,
        ids=lambda: next(ids),
    )


@pytest.fixture
def fake_git() -> FakeGit:
    return FakeGit()


@pytest.fixture
def registry() -> FakeRegistry:
    return FakeRegistry()


@pytest.fixture
def custodian(
    leases: WorktreeLeases, fake_git: FakeGit, registry: FakeRegistry
) -> WorktreeCustodian:
    return WorktreeCustodian(
        leases,
        registry,
        fake_git,
        now=lambda: NOW,
        max_proof_age_seconds=900.0,
    )


def register(
    leases: WorktreeLeases,
    *,
    issue_id: str = "ENG-431",
    path: str = WORKTREE,
    branch: str = "feature/eng-431",
) -> str:
    lease = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id=issue_id,
            repo_path=REPO,
            path=path,
            branch=branch,
            remote="origin",
        )
    )
    return lease.lease_id


def checkpointed_proof(custodian: WorktreeCustodian, lease_id: str):
    checkpoint = custodian.checkpoint(lease_id, "ENG-431")
    return custodian.verify_remote(checkpoint)


def _admit_and_bind(
    database: Database,
    *,
    issue_id: str = "ENG-431",
    project_key: str = "demo",
    cell_id: str = OWNER_CELL,
    session_id: str = OWNER_SESSION,
) -> None:
    """An admitted issue plus the ``project_cells`` binding
    ``native_intent.record_prompt_submitted`` requires to journal a
    human prompt for ``session_id``."""

    stamp = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES (?, ?, 1, 'in_development', 'instr-1', 1, 0, ?, ?)",
            (issue_id, project_key, stamp, stamp),
        )
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at) VALUES (?, ?, 'active', 'max-a', ?, ?, ?)",
            (cell_id, project_key, session_id, stamp, stamp),
        )


def _seed_live_development_seat(
    database: Database,
    *,
    issue_id: str,
    project_key: str = "demo",
    cell_id: str,
    session_id: str,
    profile_alias: str = "max-a",
    cell_state: str = "active",
) -> None:
    """Seed the ``work_claims -> project_cells -> worker_bindings``
    chain (INFRA-375 correction 558fe7f6, packet 4): an active
    development claim on ``issue_id``, a development project cell in
    ``cell_state`` (any of ``LIVE_DEVELOPMENT_CELL_STATES`` by default
    ``'active'``), and an active generation-1 worker binding naming
    ``session_id`` -- the durable proof
    ``WorktreeLeases.relinquish_writer_in`` accepts that a caller-named
    session is the live development seat owner (finding F1: a
    ``'paused'``/``'handoff_required'`` cell is just as live as
    ``'active'``/``'starting'``)."""

    stamp = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'development', ?, ?)",
            (cell_id, project_key, cell_state, profile_alias, session_id, stamp, stamp),
        )
        connection.execute(
            "INSERT INTO work_claims("
            "claim_id, project_key, issue_id, cell_id, role, child_lane, "
            "state, opened_at, closed_at, closed_reason, updated_at) "
            "VALUES (?, ?, ?, ?, 'development', '', 'active', ?, NULL, "
            "NULL, ?)",
            (f"wc-{cell_id}-{issue_id}", project_key, issue_id, cell_id, stamp, stamp),
        )
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, profile_alias, "
            "cmux_surface_uuid, state, bound_at, retired_at, "
            "retired_reason) "
            "VALUES (?, ?, 1, ?, ?, NULL, 'active', ?, NULL, NULL)",
            (f"wb-{cell_id}", cell_id, session_id, profile_alias, stamp),
        )


def _publish_assignment(
    database: Database,
    assignment_id: str,
    issue_id: str,
    *,
    project_key: str = "demo",
    cell_id: str = OWNER_CELL,
    session_id: str = OWNER_SESSION,
    instruction_id: str = "instr-1",
    instruction_body: str | None = "Do the first thing.",
) -> None:
    stamp = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments("
            "assignment_id, schema_version, project_key, issue_id, cell_id, "
            "session_id, profile_alias, instruction_id, queue_transition, "
            "state, created_at, updated_at, acknowledged_at, "
            "instruction_body) VALUES "
            "(?, 1, ?, ?, ?, ?, 'max-a', ?, 'queued->in_development', "
            "'published', ?, ?, ?, ?)",
            (
                assignment_id,
                project_key,
                issue_id,
                cell_id,
                session_id,
                instruction_id,
                stamp,
                stamp,
                stamp,
                instruction_body,
            ),
        )


def _latest_checkpoint_payload(database: Database, lease_id: str) -> dict:
    row = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'worktree.checkpointed' AND aggregate_id = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (lease_id,),
    ).fetchone()
    assert row is not None
    return json.loads(str(row["payload_json"]))


def test_reclaim_completed_removes_clean_pushed_issue(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)
    # The checkout may track main while its exact leased feature branch is
    # already pushed; cleanup proves the lease remote directly.
    fake_git.ahead_count = 1

    result = custodian.reclaim_completed("demo", {"ENG-431"})

    assert result == {
        "reclaimed": [
            {
                "issue_id": "ENG-431",
                "lease_id": lease_id,
                "path": WORKTREE,
            }
        ],
        "skipped": [],
    }
    assert leases.get(lease_id).state == "reclaimed"
    assert WORKTREE not in fake_git.worktree_paths


def test_reclaim_completed_leaves_unfinished_issue_untouched(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)

    result = custodian.reclaim_completed("demo", set())

    assert result["reclaimed"] == []
    assert result["skipped"] == [
        {
            "issue_id": "ENG-431",
            "lease_id": lease_id,
            "path": WORKTREE,
            "reason": "issue_not_done",
        }
    ]
    assert leases.get(lease_id).state == "active"
    assert fake_git.commands == []


def test_reclaim_completed_leaves_dirty_completed_issue_untouched(
    custodian: WorktreeCustodian,
    leases: WorktreeLeases,
    fake_git: FakeGit,
) -> None:
    lease_id = register(leases)
    fake_git.status = WorktreeStatus(modified=("src/a.py",), untracked=())

    result = custodian.reclaim_completed("demo", {"ENG-431"})

    assert result["reclaimed"] == []
    assert result["skipped"][0]["reason"] == "dirty"
    assert leases.get(lease_id).state == "active"
    assert not any(command[0] == "worktree" for command in fake_git.commands)


def test_reclaim_completed_leaves_head_absent_from_lease_remote_untouched(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)
    fake_git.remote_contains_result = False

    result = custodian.reclaim_completed("demo", {"ENG-431"})

    assert result["reclaimed"] == []
    assert result["skipped"][0]["reason"] == "unpushed"
    assert leases.get(lease_id).state == "active"
    assert not any(command[0] in {"push", "worktree"} for command in fake_git.commands)


# -- strict, fail-closed reclaim (INFRA-234 correction bcea7d11) -----------
#
# ``reclaim_completed_strict`` no longer trusts a fresh fetch as proof: a
# target is safe to reclaim only when it already carries a durable,
# current ``RemoteProof`` on its own lease row (recorded by an earlier
# ``checkpoint`` + ``verify_remote``). These tests drive the strict
# boundary through that real durable state, never through a live
# fetch/remote_contains read.

OTHER_WORKTREE = "/repo/.worktrees/eng-432"

_MUTATING_COMMANDS = {"push", "commit", "add", "worktree"}


def test_reclaim_completed_strict_refuses_lease_without_remote_proof(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    # A clean, pushed lease that was never checkpointed/verified has no
    # durable proof at all -- the strict boundary must not fetch or
    # inspect the remote to decide that for itself.
    lease_id = register(leases)

    with pytest.raises(CleanupBlocked, match=f"{lease_id}:no_remote_proof"):
        custodian.reclaim_completed_strict("demo", {"ENG-431"})

    assert leases.get(lease_id).state == "active"
    assert fake_git.commands == []


def test_reclaim_completed_strict_refuses_all_when_one_lease_lacks_proof(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    # The proven lease is registered FIRST, so it sorts first in
    # WorktreeLeases.active() (acquired_at ASC, rowid ASC). A fail-open
    # implementation would reclaim it before ever reaching the unproven
    # one.
    proven_id = register(leases, issue_id="ENG-431", path=WORKTREE)
    unproven_id = register(
        leases, issue_id="ENG-432", path=OTHER_WORKTREE, branch="feature/eng-432"
    )
    checkpointed_proof(custodian, proven_id)
    before = list(fake_git.commands)

    with pytest.raises(CleanupBlocked, match=f"{unproven_id}:no_remote_proof"):
        custodian.reclaim_completed_strict("demo", {"ENG-431", "ENG-432"})

    assert leases.get(proven_id).state == "checkpointed"
    assert leases.get(unproven_id).state == "active"
    assert WORKTREE in fake_git.worktree_paths
    assert fake_git.commands[len(before) :] == []


@pytest.mark.parametrize(
    ("column", "value"),
    [("verified_branch", "feature/other"), ("verified_remote", "upstream")],
)
def test_reclaim_completed_strict_refuses_all_when_a_later_proof_names_another_lane(
    custodian: WorktreeCustodian,
    leases: WorktreeLeases,
    fake_git: FakeGit,
    column: str,
    value: str,
) -> None:
    """Sol correction 9ec56c76: a durable proof whose recorded remote or
    branch differs from the lease's own is stale or malformed and must
    refuse at resolution, before the eligible earlier lease is reclaimed."""

    proven_id = register(leases, issue_id="ENG-431", path=WORKTREE)
    later_id = register(
        leases, issue_id="ENG-432", path=OTHER_WORKTREE, branch="feature/eng-432"
    )
    checkpointed_proof(custodian, proven_id)
    custodian.verify_remote(custodian.checkpoint(later_id, "ENG-432"))
    leases._database.execute(
        f"UPDATE worktree_leases SET {column} = ? WHERE lease_id = ?",
        (value, later_id),
    )
    before = list(fake_git.commands)

    with pytest.raises(CleanupBlocked, match=f"{later_id}:no_remote_proof"):
        custodian.reclaim_completed_strict("demo", {"ENG-431", "ENG-432"})

    assert leases.get(proven_id).state == "checkpointed"
    assert leases.get(later_id).state == "checkpointed"
    assert WORKTREE in fake_git.worktree_paths
    assert fake_git.commands[len(before) :] == []


def test_reclaim_completed_strict_reclaims_all_proven_leases(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    first_id = register(leases, issue_id="ENG-431", path=WORKTREE)
    second_id = register(
        leases, issue_id="ENG-432", path=OTHER_WORKTREE, branch="feature/eng-432"
    )
    checkpointed_proof(custodian, first_id)
    custodian.verify_remote(custodian.checkpoint(second_id, "ENG-432"))

    result = custodian.reclaim_completed_strict("demo", {"ENG-431", "ENG-432"})

    assert {item["lease_id"] for item in result["reclaimed"]} == {
        first_id,
        second_id,
    }
    assert result["skipped"] == []
    assert leases.get(first_id).state == "reclaimed"
    assert leases.get(second_id).state == "reclaimed"
    assert WORKTREE not in fake_git.worktree_paths
    assert OTHER_WORKTREE not in fake_git.worktree_paths


def test_reclaim_completed_strict_second_call_never_reexecutes(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)
    checkpointed_proof(custodian, lease_id)
    custodian.reclaim_completed_strict("demo", {"ENG-431"})
    before = list(fake_git.commands)

    # A reclaimed lease is no longer 'active', so a replay of the same
    # command finds nothing left to target and mutates nothing further.
    result = custodian.reclaim_completed_strict("demo", {"ENG-431"})

    assert result == {"reclaimed": [], "skipped": []}
    assert fake_git.commands == before


def test_reclaim_completed_strict_refuses_when_head_moved_since_proof(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)
    checkpointed_proof(custodian, lease_id)
    # A new commit lands on the worktree after the durable proof was
    # recorded but before the strict command ever runs.
    fake_git.head = SHA_B
    before = list(fake_git.commands)

    with pytest.raises(CleanupBlocked, match=f"{lease_id}:head_moved"):
        custodian.reclaim_completed_strict("demo", {"ENG-431"})

    assert leases.get(lease_id).state == "checkpointed"
    assert fake_git.commands == before


def test_reclaim_completed_strict_refuses_when_dirty_since_proof(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)
    checkpointed_proof(custodian, lease_id)
    fake_git.status = WorktreeStatus(modified=("src/a.py",), untracked=())
    before = list(fake_git.commands)

    with pytest.raises(CleanupBlocked, match=f"{lease_id}:dirty"):
        custodian.reclaim_completed_strict("demo", {"ENG-431"})

    assert leases.get(lease_id).state == "checkpointed"
    assert fake_git.commands == before


def test_reclaim_completed_strict_refuses_when_process_registry_unavailable(
    custodian: WorktreeCustodian,
    leases: WorktreeLeases,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    lease_id = register(leases)
    checkpointed_proof(custodian, lease_id)
    before = list(fake_git.commands)
    registry.active_error = RuntimeError("registry offline")

    with pytest.raises(CleanupBlocked, match=f"{lease_id}:ports_unavailable"):
        custodian.reclaim_completed_strict("demo", {"ENG-431"})

    assert leases.get(lease_id).state == "checkpointed"
    assert fake_git.commands == before


def test_reclaim_completed_strict_refuses_when_git_port_unavailable(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)
    checkpointed_proof(custodian, lease_id)
    before = list(fake_git.commands)
    fake_git.status_error = GitError("git binary not found")

    with pytest.raises(CleanupBlocked, match=f"{lease_id}:git_unavailable"):
        custodian.reclaim_completed_strict("demo", {"ENG-431"})

    assert leases.get(lease_id).state == "checkpointed"
    assert fake_git.commands == before


def test_reclaim_completed_strict_releases_all_when_a_target_changes_after_reservation(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    # Both leases are proven and pass pre-reservation validation, so both
    # are claimed atomically. The instant after that claim succeeds --
    # inside the reserved window, before either lease is touched -- the
    # second lease's tree goes dirty. Re-validation must catch this and
    # release BOTH reservations; the first lease must not be reclaimed
    # just because it was still fine.
    first_id = register(leases, issue_id="ENG-431", path=WORKTREE)
    second_id = register(
        leases, issue_id="ENG-432", path=OTHER_WORKTREE, branch="feature/eng-432"
    )
    checkpointed_proof(custodian, first_id)
    custodian.verify_remote(custodian.checkpoint(second_id, "ENG-432"))
    before = list(fake_git.commands)

    real_claim_set = leases.claim_cleanup_set

    def claim_then_dirty_second(lease_ids: list[str], owner: str) -> None:
        real_claim_set(lease_ids, owner)
        fake_git.status_by_path[OTHER_WORKTREE] = WorktreeStatus(
            modified=("src/a.py",), untracked=()
        )

    leases.claim_cleanup_set = claim_then_dirty_second  # type: ignore[method-assign]

    with pytest.raises(CleanupBlocked, match=f"{second_id}:revalidation_failed"):
        custodian.reclaim_completed_strict("demo", {"ENG-431", "ENG-432"})

    assert leases.get(first_id).state == "checkpointed"
    assert leases.get(second_id).state == "checkpointed"
    assert leases.get(first_id).cleanup_owner is None
    assert leases.get(second_id).cleanup_owner is None
    assert WORKTREE in fake_git.worktree_paths
    assert not any(
        command[0] in {"worktree"} for command in fake_git.commands[len(before) :]
    )


# -- lease registration ----------------------------------------------------


def test_register_and_get_roundtrip(leases: WorktreeLeases) -> None:
    lease_id = register(leases)
    lease = leases.get(lease_id)
    assert lease.state == "active"
    assert lease.path == WORKTREE
    assert lease.branch == "feature/eng-431"
    assert lease.remote == "origin"


def test_register_rejects_duplicate_path(leases: WorktreeLeases) -> None:
    register(leases)
    with pytest.raises(ValueError, match="already leased"):
        register(leases)


def test_unknown_lease_raises_key_error(leases: WorktreeLeases) -> None:
    with pytest.raises(KeyError):
        leases.get("missing")


# -- checkpoint ------------------------------------------------------------


def test_wip_checkpoint_uses_clear_commit_message(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)
    fake_git.status = WorktreeStatus(modified=("src/a.py",), untracked=())
    checkpoint = custodian.checkpoint(lease_id, "ENG-431")
    assert checkpoint.commit_message == (
        "wip(ENG-431): checkpoint before resource cleanup"
    )
    assert fake_git.commit_messages == [checkpoint.commit_message]
    assert checkpoint.sha == SHA_B
    assert ("push", "origin", "feature/eng-431") in fake_git.commands


def test_checkpoint_of_clean_worktree_pushes_without_commit(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)
    checkpoint = custodian.checkpoint(lease_id, "ENG-431")
    assert checkpoint.commit_message is None
    assert checkpoint.sha == SHA_A
    assert fake_git.commit_messages == []
    assert ("push", "origin", "feature/eng-431") in fake_git.commands


def test_checkpoint_records_durable_lease_state(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)
    fake_git.status = WorktreeStatus(modified=("src/a.py",), untracked=())
    checkpoint = custodian.checkpoint(lease_id, "ENG-431")
    lease = leases.get(lease_id)
    assert lease.state == "checkpointed"
    assert lease.checkpoint_sha == checkpoint.sha
    assert lease.checkpoint_id == checkpoint.checkpoint_id


def test_checkpoint_intent_revision_is_none_when_issue_not_admitted(
    custodian: WorktreeCustodian, leases: WorktreeLeases
) -> None:
    """INFRA-327: a leased issue with no ``admitted_issues`` row (this
    fixture's default) carries no intent yet -- the checkpoint's
    receipt and its durable event both report ``None``."""

    lease_id = register(leases)
    checkpoint = custodian.checkpoint(lease_id, "ENG-431")
    assert checkpoint.intent_revision is None


def test_checkpoint_intent_revision_matches_issue_intent_when_admitted(
    custodian: WorktreeCustodian, leases: WorktreeLeases, database: Database
) -> None:
    """INFRA-327: an admitted issue's checkpoint carries the CURRENT
    :func:`~hermes_orchestrator.intent_revision.issue_intent` revision,
    in both the returned ``Checkpoint`` and the durable
    ``worktree.checkpointed`` event payload."""

    from hermes_orchestrator.intent_revision import issue_intent

    stamp = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at"
            ") VALUES ('ENG-431', 'demo', 1, 'in_development', 'instr-1', "
            "1, 0, ?, ?)",
            (stamp, stamp),
        )
    lease_id = register(leases)
    checkpoint = custodian.checkpoint(lease_id, "ENG-431")

    expected = issue_intent(
        database, project_key="demo", issue_id="ENG-431", session_id=None
    )
    assert expected is not None
    assert checkpoint.intent_revision == expected.revision

    rows = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'worktree.checkpointed' AND aggregate_id = ?",
        (lease_id,),
    ).fetchall()
    assert len(rows) == 1
    payload = json.loads(rows[0]["payload_json"])
    assert payload["intent_revision"] == expected.revision


def test_checkpoint_owner_keys_none_when_no_live_assignment(
    custodian: WorktreeCustodian, leases: WorktreeLeases, database: Database
) -> None:
    """INFRA-327 (correction 86cf9b6c C05): ``owner_session_id``,
    ``assignment_id`` and ``seat_revision`` are ``None`` when no live
    (non-superseded) assignment exists for the issue -- only
    ``intent_revision`` (the admitted-issue-level digest) is set."""

    _admit_and_bind(database)
    lease_id = register(leases)
    custodian.checkpoint(lease_id, "ENG-431")

    payload = _latest_checkpoint_payload(database, lease_id)
    assert set(payload) >= {
        "intent_revision",
        "seat_revision",
        "owner_session_id",
        "assignment_id",
    }
    assert payload["intent_revision"] is not None
    assert payload["seat_revision"] is None
    assert payload["owner_session_id"] is None
    assert payload["assignment_id"] is None


def test_checkpoint_payload_carries_the_owner_keys_when_assigned(
    leases: WorktreeLeases, database: Database
) -> None:
    """The checkpoint owner is the seat holding the issue's live
    assignment: the receipt carries that owner's session id and
    assignment id alongside the issue and seat revisions."""

    _admit_and_bind(database)
    _publish_assignment(database, "asn-1", "ENG-431")
    lease_id = register(leases)

    leases.record_checkpoint(lease_id, checkpoint_id="ckpt-1", sha=SHA_A, message=None)
    payload = _latest_checkpoint_payload(database, lease_id)
    assert payload["owner_session_id"] == OWNER_SESSION
    assert payload["assignment_id"] == "asn-1"
    assert payload["intent_revision"] is not None
    assert payload["seat_revision"] is not None


def test_checkpoint_stamp_moves_when_a_human_prompt_is_recorded_for_the_owner(
    leases: WorktreeLeases, database: Database
) -> None:
    """INFRA-327 (correction 86cf9b6c C05): a native human prompt in the
    OWNER session's own pane moves the checkpoint's ``seat_revision`` --
    the seat-wide digest that folds in the newest authenticated human
    input (``intent_revision.seat_intent``). The per-issue
    ``intent_revision`` (``issue_intent``) has no human-input input at
    all, so it is untouched by a prompt alone, exactly like the fully
    session-less admitted-issue digest (``session_id=None``)."""

    from hermes_orchestrator.intent_revision import issue_intent

    _admit_and_bind(database)
    _publish_assignment(database, "asn-1", "ENG-431")
    lease_id = register(leases)

    leases.record_checkpoint(lease_id, checkpoint_id="ckpt-1", sha=SHA_A, message=None)
    before = _latest_checkpoint_payload(database, lease_id)
    sessionless_before = issue_intent(
        database, project_key="demo", issue_id="ENG-431", session_id=None
    )
    assert sessionless_before is not None

    record_prompt_submitted(
        database, session_id=OWNER_SESSION, prompt="use a different approach"
    )

    leases.record_checkpoint(lease_id, checkpoint_id="ckpt-2", sha=SHA_B, message="wip")
    after = _latest_checkpoint_payload(database, lease_id)
    sessionless_after = issue_intent(
        database, project_key="demo", issue_id="ENG-431", session_id=None
    )
    assert sessionless_after is not None

    assert after["intent_revision"] == before["intent_revision"]
    assert after["seat_revision"] != before["seat_revision"]
    assert after["owner_session_id"] == OWNER_SESSION
    assert after["assignment_id"] == "asn-1"
    # A human prompt is never an input of the session-less digest either.
    assert sessionless_after.revision == sessionless_before.revision


def test_checkpoint_stamp_moves_when_the_assignment_is_superseded(
    leases: WorktreeLeases, database: Database
) -> None:
    """The checkpoint stamp moves when the live epoch itself is
    superseded and replaced -- the owner keeps the same session, but a
    fresh assignment id and instruction move both revisions."""

    from hermes_orchestrator.intent_revision import issue_intent

    _admit_and_bind(database)
    _publish_assignment(database, "asn-1", "ENG-431")
    lease_id = register(leases)

    leases.record_checkpoint(lease_id, checkpoint_id="ckpt-1", sha=SHA_A, message=None)
    before = _latest_checkpoint_payload(database, lease_id)
    sessionless_before = issue_intent(
        database, project_key="demo", issue_id="ENG-431", session_id=None
    )
    assert sessionless_before is not None

    assignments = LeadAssignments(
        database, events=EventStore(database), ids=lambda: "asn-2"
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_assignments SET state = 'superseded', updated_at = ? "
            "WHERE assignment_id = 'asn-1'",
            (NOW.isoformat(),),
        )
        published = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id="ENG-431",
            cell_id=OWNER_CELL,
            session_id=OWNER_SESSION,
            profile_alias="max-a",
            instruction_id="instr-2",
            queue_transition="in_development->in_development",
            instruction_body="Do the corrected thing.",
            instruction_provenance="human",
        )
    assert published is not None
    assert published.assignment_id == "asn-2"

    leases.record_checkpoint(lease_id, checkpoint_id="ckpt-2", sha=SHA_B, message="wip")
    after = _latest_checkpoint_payload(database, lease_id)
    sessionless_after = issue_intent(
        database, project_key="demo", issue_id="ENG-431", session_id=None
    )
    assert sessionless_after is not None

    assert after["intent_revision"] != before["intent_revision"]
    assert after["seat_revision"] != before["seat_revision"]
    assert after["assignment_id"] == "asn-2"
    assert after["owner_session_id"] == OWNER_SESSION
    # A superseded/republished assignment never moves the session-less
    # admitted-issue digest -- it has no epoch to see move.
    assert sessionless_after.revision == sessionless_before.revision


def test_checkpoint_rejects_malformed_issue_id(
    custodian: WorktreeCustodian, leases: WorktreeLeases
) -> None:
    lease_id = register(leases)
    with pytest.raises(ValueError, match="issue id"):
        custodian.checkpoint(lease_id, "eng 431; rm -rf /")


def test_checkpoint_of_reclaimed_lease_is_blocked(
    custodian: WorktreeCustodian, leases: WorktreeLeases
) -> None:
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    custodian.reclaim(lease_id, proof)
    with pytest.raises(CleanupBlocked, match="reclaimed"):
        custodian.checkpoint(lease_id, "ENG-431")


# -- remote proof ----------------------------------------------------------


def test_remote_proof_requires_branch_contains_sha(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)
    checkpoint = custodian.checkpoint(lease_id, "ENG-431")
    fake_git.remote_contains_result = False
    with pytest.raises(RemoteVerificationFailed):
        custodian.verify_remote(checkpoint)


def test_remote_proof_fails_closed_when_fetch_fails(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)
    checkpoint = custodian.checkpoint(lease_id, "ENG-431")
    fake_git.fetch_error = GitError("network down")
    with pytest.raises(RemoteVerificationFailed):
        custodian.verify_remote(checkpoint)


def test_remote_proof_rejects_superseded_checkpoint(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)
    stale = custodian.checkpoint(lease_id, "ENG-431")
    fake_git.status = WorktreeStatus(modified=("src/a.py",), untracked=())
    custodian.checkpoint(lease_id, "ENG-431")
    with pytest.raises(RemoteVerificationFailed, match="not the recorded"):
        custodian.verify_remote(stale)


def test_remote_proof_records_remote_branch_and_sha(
    custodian: WorktreeCustodian, leases: WorktreeLeases
) -> None:
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    assert proof.lease_id == lease_id
    assert proof.remote == "origin"
    assert proof.branch == "feature/eng-431"
    assert proof.sha == SHA_A
    assert proof.fetched_at == NOW.isoformat()


# -- reclaim ---------------------------------------------------------------


def test_dirty_worktree_blocks_direct_reclaim(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)
    fake_git.status = WorktreeStatus(modified=("src/a.py",), untracked=())
    with pytest.raises(CleanupBlocked, match="dirty"):
        custodian.reclaim(lease_id, None)


def test_untracked_files_block_direct_reclaim(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    fake_git.status = WorktreeStatus(modified=(), untracked=("notes.txt",))
    with pytest.raises(CleanupBlocked, match="dirty"):
        custodian.reclaim(lease_id, proof)


def test_reclaim_without_proof_is_blocked(
    custodian: WorktreeCustodian, leases: WorktreeLeases
) -> None:
    lease_id = register(leases)
    with pytest.raises(CleanupBlocked, match="remote proof"):
        custodian.reclaim(lease_id, None)


def test_reclaim_uses_git_worktree_remove_then_prune(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    result = custodian.reclaim(lease_id, proof)
    assert result.removed is True
    ordered = [c for c in fake_git.commands if c[0] == "worktree"]
    assert ordered == [
        ("worktree", "remove", WORKTREE),
        ("worktree", "prune"),
        ("worktree", "list"),
    ]
    assert leases.get(lease_id).state == "reclaimed"


def test_reclaim_blocked_when_head_moved_after_proof(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    fake_git.head = SHA_B
    with pytest.raises(CleanupBlocked, match="HEAD"):
        custodian.reclaim(lease_id, proof)


def test_reclaim_blocked_when_proof_is_stale(
    leases: WorktreeLeases, fake_git: FakeGit, registry: FakeRegistry
) -> None:
    clock = {"now": NOW}
    custodian = WorktreeCustodian(
        leases,
        registry,
        fake_git,
        now=lambda: clock["now"],
        max_proof_age_seconds=900.0,
    )
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    clock["now"] = datetime(2026, 8, 28, 13, tzinfo=UTC)
    with pytest.raises(CleanupBlocked, match="stale"):
        custodian.reclaim(lease_id, proof)


def test_reclaim_blocked_for_mismatched_lease_proof(
    custodian: WorktreeCustodian, leases: WorktreeLeases
) -> None:
    lease_id = register(leases)
    other = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="ENG-432",
            repo_path=REPO,
            path="/repo/.worktrees/eng-432",
            branch="feature/eng-432",
            remote="origin",
        )
    )
    proof = checkpointed_proof(custodian, other.lease_id)
    with pytest.raises(CleanupBlocked, match="lease"):
        custodian.reclaim(lease_id, proof)


def test_active_process_lease_is_stopped_through_claimed_path(
    custodian: WorktreeCustodian,
    leases: WorktreeLeases,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    lease_id = register(leases)
    registry.leases.append(
        FakeProcessLease("proc-1", cwd=f"{WORKTREE}/src")
    )
    proof = checkpointed_proof(custodian, lease_id)
    result = custodian.reclaim(lease_id, proof)
    assert registry.stop_calls == [("proc-1", proof.checkpoint_id)]
    assert result.stopped_process_leases == ("proc-1",)


def test_unconfirmed_process_stop_blocks_reclaim(
    custodian: WorktreeCustodian,
    leases: WorktreeLeases,
    registry: FakeRegistry,
) -> None:
    lease_id = register(leases)
    registry.leases.append(FakeProcessLease("proc-1", cwd=WORKTREE))
    registry.stop_results["proc-1"] = StopResult(
        "proc-1", 9, True, False, "kill_unconfirmed"
    )
    proof = checkpointed_proof(custodian, lease_id)
    with pytest.raises(CleanupBlocked, match="proc-1"):
        custodian.reclaim(lease_id, proof)
    assert leases.get(lease_id).state == "checkpointed"


def test_unrelated_process_leases_are_never_stopped(
    custodian: WorktreeCustodian,
    leases: WorktreeLeases,
    registry: FakeRegistry,
) -> None:
    lease_id = register(leases)
    registry.leases.append(FakeProcessLease("proc-9", cwd="/elsewhere/repo"))
    registry.leases.append(FakeProcessLease("proc-8", cwd=None))
    proof = checkpointed_proof(custodian, lease_id)
    result = custodian.reclaim(lease_id, proof)
    assert registry.stop_calls == []
    assert result.stopped_process_leases == ()


def test_failed_worktree_remove_blocks_and_keeps_lease(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    fake_git.remove_error = GitError("worktree is locked")
    with pytest.raises(CleanupBlocked, match="remove"):
        custodian.reclaim(lease_id, proof)
    assert leases.get(lease_id).state == "checkpointed"
    assert ("worktree", "prune") not in fake_git.commands


def test_reclaim_keeps_claim_when_path_survives_prune(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    """Past an apparently-successful remove, the claim is never released:
    the worktree may be half-removed, so only reconciliation may proceed."""

    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)

    def keep_path(repo_path: Path, path: Path) -> None:
        fake_git.commands.append(("worktree", "remove", str(path)))

    fake_git.worktree_remove = keep_path  # type: ignore[method-assign]
    with pytest.raises(CleanupBlocked, match="still registered"):
        custodian.reclaim(lease_id, proof)
    assert leases.get(lease_id).state == "reclaiming"


def test_reclaim_of_reclaimed_lease_is_blocked(
    custodian: WorktreeCustodian, leases: WorktreeLeases
) -> None:
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    custodian.reclaim(lease_id, proof)
    with pytest.raises(CleanupBlocked, match="reclaimed"):
        custodian.reclaim(lease_id, proof)


def test_lifecycle_events_are_journaled(
    custodian: WorktreeCustodian, leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    custodian.reclaim(lease_id, proof)
    rows = database.execute(
        "SELECT event_type FROM events WHERE aggregate_id = ? ORDER BY sequence",
        (lease_id,),
    ).fetchall()
    assert [row["event_type"] for row in rows] == [
        "worktree.registered",
        "worktree.checkpointed",
        "worktree.remote_verified",
        "worktree.cleanup_claimed",
        "worktree.reclaimed",
    ]


# -- durable remote proof (correction e17c9a84, packet 1) ------------------


def hand_built_proof(leases: WorktreeLeases, lease_id: str) -> RemoteProof:
    """A proof forged from the recorded checkpoint, never verified."""

    lease = leases.get(lease_id)
    assert lease.checkpoint_id is not None
    assert lease.checkpoint_sha is not None
    return RemoteProof(
        lease_id=lease_id,
        checkpoint_id=lease.checkpoint_id,
        remote=lease.remote,
        branch=lease.branch,
        sha=lease.checkpoint_sha,
        fetched_at=NOW.isoformat(),
    )


def test_hand_built_proof_without_verify_remote_is_blocked(
    custodian: WorktreeCustodian, leases: WorktreeLeases
) -> None:
    lease_id = register(leases)
    custodian.checkpoint(lease_id, "ENG-431")
    forged = hand_built_proof(leases, lease_id)
    with pytest.raises(CleanupBlocked, match="durable remote verification"):
        custodian.reclaim(lease_id, forged)


def test_proof_remote_mismatch_is_blocked(
    custodian: WorktreeCustodian, leases: WorktreeLeases
) -> None:
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    with pytest.raises(CleanupBlocked, match="remote"):
        custodian.reclaim(lease_id, replace(proof, remote="fork"))


def test_proof_branch_mismatch_is_blocked(
    custodian: WorktreeCustodian, leases: WorktreeLeases
) -> None:
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    with pytest.raises(CleanupBlocked, match="branch"):
        custodian.reclaim(lease_id, replace(proof, branch="main"))


def test_future_durable_verification_is_blocked(
    leases: WorktreeLeases, fake_git: FakeGit, registry: FakeRegistry
) -> None:
    clock = {"now": NOW}
    custodian = WorktreeCustodian(
        leases, registry, fake_git, now=lambda: clock["now"]
    )
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    clock["now"] = datetime(2026, 8, 28, 11, tzinfo=UTC)
    with pytest.raises(CleanupBlocked, match="future"):
        custodian.reclaim(lease_id, proof)


def test_recheckpoint_clears_durable_verification(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)
    checkpointed_proof(custodian, lease_id)
    fake_git.status = WorktreeStatus(modified=("src/a.py",), untracked=())
    custodian.checkpoint(lease_id, "ENG-431")
    lease = leases.get(lease_id)
    assert lease.remote_verified_at is None
    assert lease.verified_sha is None
    assert lease.verified_checkpoint_id is None
    forged = hand_built_proof(leases, lease_id)
    with pytest.raises(CleanupBlocked, match="durable remote verification"):
        custodian.reclaim(lease_id, forged)


def test_fresh_caller_timestamp_cannot_mask_stale_durable_proof(
    database: Database, fake_git: FakeGit, registry: FakeRegistry
) -> None:
    clock = {"now": NOW}
    ids = iter(f"wt-{n}" for n in range(1, 20))
    leases = WorktreeLeases(
        database,
        EventStore(database),
        now=lambda: clock["now"],
        ids=lambda: next(ids),
    )
    custodian = WorktreeCustodian(
        leases, registry, fake_git, now=lambda: clock["now"]
    )
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    clock["now"] = datetime(2026, 8, 28, 14, tzinfo=UTC)
    freshened = replace(proof, fetched_at=clock["now"].isoformat())
    with pytest.raises(CleanupBlocked, match="stale"):
        custodian.reclaim(lease_id, freshened)


def test_durable_proof_survives_restart_within_age_limit(
    tmp_path: Path, fake_git: FakeGit, registry: FakeRegistry
) -> None:
    db_path = tmp_path / "restart.db"
    first = Database.open(db_path)
    ids = iter(f"wt-{n}" for n in range(1, 20))
    leases = WorktreeLeases(
        first, EventStore(first), now=lambda: NOW, ids=lambda: next(ids)
    )
    custodian = WorktreeCustodian(leases, registry, fake_git, now=lambda: NOW)
    lease_id = register(leases)
    custodian.verify_remote(custodian.checkpoint(lease_id, "ENG-431"))
    first.close()

    reopened = Database.open(db_path)
    try:
        leases2 = WorktreeLeases(reopened, EventStore(reopened), now=lambda: NOW)
        custodian2 = WorktreeCustodian(
            leases2, registry, fake_git, now=lambda: NOW
        )
        lease = leases2.get(lease_id)
        assert lease.remote_verified_at == NOW.isoformat()
        assert lease.verified_remote == "origin"
        assert lease.verified_branch == "feature/eng-431"
        proof = RemoteProof(
            lease_id=lease_id,
            checkpoint_id=lease.verified_checkpoint_id,
            remote=lease.verified_remote,
            branch=lease.verified_branch,
            sha=lease.verified_sha,
            fetched_at=lease.remote_verified_at,
        )
        result = custodian2.reclaim(lease_id, proof)
        assert result.removed is True
        assert leases2.get(lease_id).state == "reclaimed"
    finally:
        reopened.close()


# -- atomic cleanup claim (correction e17c9a84, packet 2) ------------------


def test_late_binding_process_blocks_removal(
    custodian: WorktreeCustodian,
    leases: WorktreeLeases,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    lease_id = register(leases)
    registry.leases.append(FakeProcessLease("proc-1", cwd=WORKTREE))
    original = registry.request_stop

    def stop_and_attach(process_lease_id: str, checkpoint_id: str) -> StopResult:
        result = original(process_lease_id, checkpoint_id)
        registry.leases.append(
            FakeProcessLease("proc-late", cwd=f"{WORKTREE}/src")
        )
        return result

    registry.request_stop = stop_and_attach  # type: ignore[method-assign]
    proof = checkpointed_proof(custodian, lease_id)
    with pytest.raises(CleanupBlocked, match="proc-late"):
        custodian.reclaim(lease_id, proof)
    assert ("worktree", "remove", WORKTREE) not in fake_git.commands
    assert leases.get(lease_id).state == "checkpointed"


def test_worktree_is_claimed_reclaiming_during_cleanup(
    custodian: WorktreeCustodian,
    leases: WorktreeLeases,
    registry: FakeRegistry,
) -> None:
    lease_id = register(leases)
    registry.leases.append(FakeProcessLease("proc-1", cwd=WORKTREE))
    observed: list[str] = []
    original = registry.request_stop

    def observe(process_lease_id: str, checkpoint_id: str) -> StopResult:
        observed.append(leases.get(lease_id).state)
        return original(process_lease_id, checkpoint_id)

    registry.request_stop = observe  # type: ignore[method-assign]
    proof = checkpointed_proof(custodian, lease_id)
    custodian.reclaim(lease_id, proof)
    assert observed == ["reclaiming"]
    assert leases.get(lease_id).state == "reclaimed"


def test_existing_cleanup_claim_blocks_concurrent_reclaim(
    custodian: WorktreeCustodian, leases: WorktreeLeases
) -> None:
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    leases.claim_cleanup(lease_id, owner="other-custodian")
    with pytest.raises(CleanupBlocked, match="claimed"):
        custodian.reclaim(lease_id, proof)
    leases.release_cleanup(
        lease_id, owner="other-custodian", reason="test handback"
    )
    assert custodian.reclaim(lease_id, proof).removed is True


def test_failed_stop_releases_cleanup_claim(
    custodian: WorktreeCustodian,
    leases: WorktreeLeases,
    registry: FakeRegistry,
    database: Database,
) -> None:
    lease_id = register(leases)
    registry.leases.append(FakeProcessLease("proc-1", cwd=WORKTREE))
    registry.stop_results["proc-1"] = StopResult(
        "proc-1", 9, True, False, "kill_unconfirmed"
    )
    proof = checkpointed_proof(custodian, lease_id)
    with pytest.raises(CleanupBlocked, match="proc-1"):
        custodian.reclaim(lease_id, proof)
    lease = leases.get(lease_id)
    assert lease.state == "checkpointed"
    assert lease.cleanup_owner is None
    rows = database.execute(
        "SELECT event_type FROM events WHERE aggregate_id = ? ORDER BY sequence",
        (lease_id,),
    ).fetchall()
    assert [row["event_type"] for row in rows][-2:] == [
        "worktree.cleanup_claimed",
        "worktree.cleanup_released",
    ]
    registry.stop_results.pop("proc-1")
    assert custodian.reclaim(lease_id, proof).removed is True


def test_failed_remove_releases_cleanup_claim(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    fake_git.remove_error = GitError("worktree is locked")
    with pytest.raises(CleanupBlocked, match="remove"):
        custodian.reclaim(lease_id, proof)
    lease = leases.get(lease_id)
    assert lease.state == "checkpointed"
    assert lease.cleanup_owner is None
    fake_git.remove_error = None
    assert custodian.reclaim(lease_id, proof).removed is True


def test_stale_cleanup_claim_is_reconciled_after_restart(
    database: Database, fake_git: FakeGit, registry: FakeRegistry
) -> None:
    clock = {"now": NOW}
    ids = iter(f"wt-{n}" for n in range(1, 20))
    leases = WorktreeLeases(
        database,
        EventStore(database),
        now=lambda: clock["now"],
        ids=lambda: next(ids),
    )
    custodian = WorktreeCustodian(
        leases, registry, fake_git, now=lambda: clock["now"]
    )
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    # A custodian that crashed mid-cleanup left its claim behind.
    leases.claim_cleanup(lease_id, owner="crashed-custodian")
    clock["now"] = datetime(2026, 8, 28, 14, tzinfo=UTC)
    # The stale claim is reconciled; the stale durable proof still blocks.
    with pytest.raises(CleanupBlocked, match="stale"):
        custodian.reclaim(lease_id, proof)
    lease = leases.get(lease_id)
    assert lease.state == "checkpointed"
    assert lease.cleanup_owner is None
    # Recovery: prove the checkpoint on the remote again, then reclaim.
    fresh = custodian.verify_remote(custodian.checkpoint(lease_id, "ENG-431"))
    assert custodian.reclaim(lease_id, fresh).removed is True


# -- crash reconciliation (INFRA-172) --------------------------------------


class FakeCrash(RuntimeError):
    """Simulates the process dying mid-pipeline; nothing may handle it."""


WIP_MESSAGE = "wip(ENG-431): checkpoint before resource cleanup"


def _never(path: Path) -> WorktreeStatus:
    raise AssertionError("a removed worktree path must never be inspected")


def make_stack(
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
    clock: dict[str, datetime],
    **custodian_options: float,
) -> tuple[WorktreeLeases, WorktreeCustodian]:
    ids = iter(f"wt-{n}" for n in range(1, 20))
    leases = WorktreeLeases(
        database,
        EventStore(database),
        now=lambda: clock["now"],
        ids=lambda: next(ids),
    )
    custodian = WorktreeCustodian(
        leases, registry, fake_git, now=lambda: clock["now"], **custodian_options
    )
    return leases, custodian


def test_crash_between_commit_and_push_resumes_without_second_commit(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)
    fake_git.status = WorktreeStatus(modified=("src/a.py",), untracked=())
    fake_git.push_error = FakeCrash("crashed before push")
    with pytest.raises(FakeCrash):
        custodian.checkpoint(lease_id, "ENG-431")
    assert leases.get(lease_id).state == "active"
    assert fake_git.commit_messages == [WIP_MESSAGE]

    checkpoint = custodian.checkpoint(lease_id, "ENG-431")
    # The already-committed WIP is recognized, never committed twice.
    assert fake_git.commit_messages == [WIP_MESSAGE]
    assert checkpoint.commit_message == WIP_MESSAGE
    assert checkpoint.sha == SHA_B
    lease = leases.get(lease_id)
    assert lease.state == "checkpointed"
    assert lease.checkpoint_message == WIP_MESSAGE


def test_crash_between_push_and_record_mints_identity_exactly_once(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)
    fake_git.status = WorktreeStatus(modified=("src/a.py",), untracked=())
    original = leases.record_checkpoint
    crashes = iter([FakeCrash("crashed before the durable record")])

    def crash_once(*args: object, **kwargs: object) -> None:
        crash = next(crashes, None)
        if crash is not None:
            raise crash
        original(*args, **kwargs)  # type: ignore[arg-type]

    leases.record_checkpoint = crash_once  # type: ignore[method-assign]
    with pytest.raises(FakeCrash):
        custodian.checkpoint(lease_id, "ENG-431")
    assert leases.get(lease_id).state == "active"

    checkpoint = custodian.checkpoint(lease_id, "ENG-431")
    assert fake_git.commit_messages == [WIP_MESSAGE]
    # The push is repeat-safe and repeated; the identity is minted once.
    pushes = [c for c in fake_git.commands if c[0] == "push"]
    assert pushes == [("push", "origin", "feature/eng-431")] * 2
    lease = leases.get(lease_id)
    assert lease.state == "checkpointed"
    assert lease.checkpoint_id == checkpoint.checkpoint_id
    assert lease.checkpoint_sha == SHA_B
    assert lease.checkpoint_message == WIP_MESSAGE


def test_checkpoint_reuses_recorded_identity_when_nothing_changed(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    lease_id = register(leases)
    first = custodian.checkpoint(lease_id, "ENG-431")
    proof = custodian.verify_remote(first)

    again = custodian.checkpoint(lease_id, "ENG-431")
    assert again.checkpoint_id == first.checkpoint_id
    assert again.sha == first.sha
    # No second push, no re-record: the durable verification survives.
    assert [c for c in fake_git.commands if c[0] == "push"] == [
        ("push", "origin", "feature/eng-431")
    ]
    assert leases.get(lease_id).remote_verified_at == NOW.isoformat()
    assert custodian.reclaim(lease_id, proof).removed is True


def test_checkpoint_on_cleanup_claimed_lease_is_blocked(
    custodian: WorktreeCustodian, leases: WorktreeLeases
) -> None:
    lease_id = register(leases)
    checkpointed_proof(custodian, lease_id)
    leases.claim_cleanup(lease_id, owner="cleanup-1")
    with pytest.raises(CleanupBlocked, match="cleanup"):
        custodian.checkpoint(lease_id, "ENG-431")


# -- checkpoint fenced against a concurrent writer transfer (Sol INFRA-180
# packet 1) -----------------------------------------------------------------


def test_checkpoint_claim_fences_a_writer_transfer_between_validation_and_mutation(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    """A caller (cli.py's ``_capped_lane_checkpoint``) has already
    validated ``expected_writer`` and released whatever boundary it read
    it under. Before this correction, a writer transfer landing right
    here -- after that validation, before any git mutation -- would let
    the checkpoint add/commit/push a lane that has become Sol-owned.
    The checkpoint claim, taken before the first git call, must make
    that transfer lose instead.
    """

    lease_id = register(leases)
    fake_git.status = WorktreeStatus(modified=("src/a.py",), untracked=())

    def hostile_status_of(path: Path) -> WorktreeStatus:
        # Simulates the interleaving: a writer transfer attempts to land
        # right after the caller's own validation, in what used to be
        # an unfenced window before the custodian's first git call.
        with pytest.raises(CleanupBlocked, match="claimed by checkpoint"):
            leases.transfer_writer(
                lease_id,
                expected_writer_role="fable",
                expected_writer_ref=None,
                to_writer_role="sol",
                to_writer_ref="sol-1",
                observed_head=SHA_A,
                tree_clean=True,
                submitted_candidate_sha=SHA_A,
            )
        return fake_git.status

    fake_git.status_of = hostile_status_of  # type: ignore[method-assign]

    checkpoint = custodian.checkpoint(
        lease_id, "ENG-431", expected_writer=("fable", 1)
    )

    assert checkpoint.sha == SHA_B
    assert ("push", "origin", "feature/eng-431") in fake_git.commands
    lease = leases.get(lease_id)
    assert lease.writer_role == "builder"
    assert lease.writer_generation == 1
    assert lease.cleanup_owner is None


def test_checkpoint_refuses_when_writer_transferred_before_the_claim_is_taken(
    custodian: WorktreeCustodian, leases: WorktreeLeases, fake_git: FakeGit
) -> None:
    """The mirror case: the transfer wins the race entirely, landing
    before ``checkpoint`` even takes its claim. The claim's own CAS
    re-proves the writer identity and must refuse -- no git mutation
    may run against what is now a Sol-owned lane.
    """

    lease_id = register(leases)
    leases.transfer_writer(
        lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref="sol-1",
        observed_head=SHA_A,
        tree_clean=True,
        submitted_candidate_sha=SHA_A,
    )

    with pytest.raises(CleanupBlocked, match="writer changed"):
        custodian.checkpoint(lease_id, "ENG-431", expected_writer=("fable", 1))

    assert fake_git.commands == []
    lease = leases.get(lease_id)
    assert lease.writer_role == "reviewer"
    assert lease.cleanup_owner is None


def test_checkpoint_releases_its_claim_on_push_failure(
    custodian: WorktreeCustodian,
    leases: WorktreeLeases,
    fake_git: FakeGit,
    database: Database,
) -> None:
    lease_id = register(leases)
    fake_git.status = WorktreeStatus(modified=("src/a.py",), untracked=())
    fake_git.push_error = FakeCrash("push failed")

    with pytest.raises(FakeCrash):
        custodian.checkpoint(lease_id, "ENG-431", expected_writer=("fable", 1))

    lease = leases.get(lease_id)
    assert lease.state == "active"
    assert lease.checkpoint_id is None
    assert lease.cleanup_owner is None
    assert lease.cleanup_claimed_at is None
    events = [
        row["event_type"]
        for row in database.execute(
            "SELECT event_type FROM events WHERE aggregate_id = ? "
            "ORDER BY sequence",
            (lease_id,),
        ).fetchall()
    ]
    assert events.count("worktree.checkpoint_claimed") == 1
    assert events.count("worktree.checkpoint_released") == 1
    assert "worktree.checkpointed" not in events


def test_checkpoint_with_expected_writer_records_and_clears_the_claim(
    custodian: WorktreeCustodian,
    leases: WorktreeLeases,
    fake_git: FakeGit,
    database: Database,
) -> None:
    lease_id = register(leases)
    fake_git.status = WorktreeStatus(modified=("src/a.py",), untracked=())

    checkpoint = custodian.checkpoint(
        lease_id, "ENG-431", expected_writer=("fable", 1)
    )

    lease = leases.get(lease_id)
    assert lease.state == "checkpointed"
    assert lease.checkpoint_sha == checkpoint.sha
    assert lease.cleanup_owner is None
    assert lease.cleanup_claimed_at is None
    events = [
        row["event_type"]
        for row in database.execute(
            "SELECT event_type FROM events WHERE aggregate_id = ? "
            "ORDER BY sequence",
            (lease_id,),
        ).fetchall()
    ]
    assert events.count("worktree.checkpoint_claimed") == 1
    assert events.count("worktree.checkpointed") == 1


def test_checkpoint_without_expected_writer_is_unchanged(
    custodian: WorktreeCustodian,
    leases: WorktreeLeases,
    fake_git: FakeGit,
    database: Database,
) -> None:
    lease_id = register(leases)
    fake_git.status = WorktreeStatus(modified=("src/a.py",), untracked=())

    checkpoint = custodian.checkpoint(lease_id, "ENG-431")

    lease = leases.get(lease_id)
    assert lease.state == "checkpointed"
    assert lease.checkpoint_sha == checkpoint.sha
    assert lease.cleanup_owner is None
    events = [
        row["event_type"]
        for row in database.execute(
            "SELECT event_type FROM events WHERE aggregate_id = ? "
            "ORDER BY sequence",
            (lease_id,),
        ).fetchall()
    ]
    assert "worktree.checkpoint_claimed" not in events
    assert "worktree.checkpoint_released" not in events


def test_crash_after_removal_is_converged_without_second_removal(
    database: Database, fake_git: FakeGit, registry: FakeRegistry
) -> None:
    clock = {"now": NOW}
    leases, custodian = make_stack(
        database, fake_git, registry, clock, cleanup_claim_ttl_seconds=60.0
    )
    lease_id = register(leases)
    checkpointed_proof(custodian, lease_id)
    # The crashed custodian removed the worktree but never recorded it.
    leases.claim_cleanup(lease_id, owner="crashed-custodian")
    fake_git.worktree_paths = [REPO]
    fake_git.status_of = _never  # type: ignore[method-assign]
    fake_git.head_sha = _never  # type: ignore[method-assign]

    clock["now"] = NOW + timedelta(seconds=120)
    result = custodian.reconcile(lease_id)
    assert result.removed is True
    assert result.stopped_process_leases == ()
    assert leases.get(lease_id).state == "reclaimed"
    assert all(c[:2] != ("worktree", "remove") for c in fake_git.commands)
    assert ("worktree", "prune") in fake_git.commands


def test_reconcile_resumes_expired_claim_and_finishes_cleanup(
    database: Database, fake_git: FakeGit, registry: FakeRegistry
) -> None:
    clock = {"now": NOW}
    leases, custodian = make_stack(
        database, fake_git, registry, clock, cleanup_claim_ttl_seconds=60.0
    )
    lease_id = register(leases)
    registry.leases.append(FakeProcessLease("proc-1", cwd=WORKTREE))
    checkpointed_proof(custodian, lease_id)
    recorded = leases.get(lease_id).checkpoint_id
    assert recorded is not None
    leases.claim_cleanup(lease_id, owner="crashed-custodian")

    clock["now"] = NOW + timedelta(seconds=120)
    result = custodian.reconcile(lease_id)
    # The stop reuses the recorded checkpoint id; nothing is re-derived.
    assert registry.stop_calls == [("proc-1", recorded)]
    assert result.removed is True
    assert leases.get(lease_id).state == "reclaimed"
    events = [
        row["event_type"]
        for row in database.execute(
            "SELECT event_type FROM events WHERE aggregate_id = ? "
            "ORDER BY sequence",
            (lease_id,),
        ).fetchall()
    ]
    # The claim is taken over, never released to 'checkpointed' mid-resume,
    # so the registry's attachment refusal holds throughout.
    assert "worktree.cleanup_recovered" in events
    assert "worktree.cleanup_released" not in events
    assert events[-1] == "worktree.reclaimed"


def test_reconcile_blocked_while_claim_is_live(
    custodian: WorktreeCustodian, leases: WorktreeLeases
) -> None:
    lease_id = register(leases)
    checkpointed_proof(custodian, lease_id)
    leases.claim_cleanup(lease_id, owner="live-custodian")
    with pytest.raises(CleanupBlocked, match="claimed"):
        custodian.reconcile(lease_id)
    lease = leases.get(lease_id)
    assert lease.state == "reclaiming"
    assert lease.cleanup_owner == "live-custodian"


def test_reconcile_of_unclaimed_lease_is_blocked(
    custodian: WorktreeCustodian, leases: WorktreeLeases
) -> None:
    lease_id = register(leases)
    with pytest.raises(CleanupBlocked, match="not claimed"):
        custodian.reconcile(lease_id)


def test_reconcile_releases_claim_when_durable_proof_is_stale(
    database: Database, fake_git: FakeGit, registry: FakeRegistry
) -> None:
    clock = {"now": NOW}
    leases, custodian = make_stack(
        database, fake_git, registry, clock, cleanup_claim_ttl_seconds=60.0
    )
    lease_id = register(leases)
    checkpointed_proof(custodian, lease_id)
    leases.claim_cleanup(lease_id, owner="crashed-custodian")

    clock["now"] = NOW + timedelta(seconds=2000)
    # Stale proof is never grandfathered: the resume releases and demands
    # a fresh verification.
    with pytest.raises(CleanupBlocked, match="stale"):
        custodian.reconcile(lease_id)
    lease = leases.get(lease_id)
    assert lease.state == "checkpointed"
    assert lease.cleanup_owner is None
    fresh = custodian.verify_remote(custodian.checkpoint(lease_id, "ENG-431"))
    assert custodian.reclaim(lease_id, fresh).removed is True


def test_reconcile_releases_claim_when_new_work_appeared(
    database: Database, fake_git: FakeGit, registry: FakeRegistry
) -> None:
    clock = {"now": NOW}
    leases, custodian = make_stack(
        database, fake_git, registry, clock, cleanup_claim_ttl_seconds=60.0
    )
    lease_id = register(leases)
    checkpointed_proof(custodian, lease_id)
    leases.claim_cleanup(lease_id, owner="crashed-custodian")
    fake_git.status = WorktreeStatus(modified=("src/a.py",), untracked=())

    clock["now"] = NOW + timedelta(seconds=120)
    with pytest.raises(CleanupBlocked, match="dirty"):
        custodian.reconcile(lease_id)
    lease = leases.get(lease_id)
    assert lease.state == "checkpointed"
    assert lease.cleanup_owner is None


def test_prune_failure_after_removal_keeps_claim_for_reconciliation(
    database: Database, fake_git: FakeGit, registry: FakeRegistry
) -> None:
    clock = {"now": NOW}
    leases, custodian = make_stack(
        database, fake_git, registry, clock, cleanup_claim_ttl_seconds=60.0
    )
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    fake_git.prune_error = GitError("disk went away")
    with pytest.raises(CleanupBlocked, match="halted after removal"):
        custodian.reclaim(lease_id, proof)
    lease = leases.get(lease_id)
    assert lease.state == "reclaiming"
    assert WORKTREE not in fake_git.worktree_paths

    fake_git.prune_error = None
    clock["now"] = NOW + timedelta(seconds=120)
    result = custodian.reconcile(lease_id)
    assert result.removed is True
    assert leases.get(lease_id).state == "reclaimed"
    removes = [c for c in fake_git.commands if c[:2] == ("worktree", "remove")]
    assert removes == [("worktree", "remove", WORKTREE)]


def test_reclaim_on_crashed_claim_with_removed_path_converges(
    database: Database, fake_git: FakeGit, registry: FakeRegistry
) -> None:
    clock = {"now": NOW}
    leases, custodian = make_stack(
        database, fake_git, registry, clock, cleanup_claim_ttl_seconds=60.0
    )
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    leases.claim_cleanup(lease_id, owner="crashed-custodian")
    fake_git.worktree_paths = [REPO]

    clock["now"] = NOW + timedelta(seconds=120)
    result = custodian.reclaim(lease_id, proof)
    assert result.removed is True
    assert leases.get(lease_id).state == "reclaimed"
    assert all(c[:2] != ("worktree", "remove") for c in fake_git.commands)


def test_crash_after_removal_survives_restart_and_reconciles(
    tmp_path: Path, fake_git: FakeGit, registry: FakeRegistry
) -> None:
    db_path = tmp_path / "restart.db"
    first = Database.open(db_path)
    clock = {"now": NOW}
    leases, custodian = make_stack(
        first, fake_git, registry, clock, cleanup_claim_ttl_seconds=60.0
    )
    lease_id = register(leases)
    checkpointed_proof(custodian, lease_id)
    leases.claim_cleanup(lease_id, owner="crashed-custodian")
    fake_git.worktree_paths = [REPO]
    first.close()

    reopened = Database.open(db_path)
    try:
        clock2 = {"now": NOW + timedelta(seconds=120)}
        leases2, custodian2 = make_stack(
            reopened, fake_git, registry, clock2, cleanup_claim_ttl_seconds=60.0
        )
        result = custodian2.reconcile(lease_id)
        assert result.removed is True
        assert leases2.get(lease_id).state == "reclaimed"
        assert all(c[:2] != ("worktree", "remove") for c in fake_git.commands)
    finally:
        reopened.close()


# -- inspection ------------------------------------------------------------


def test_inspect_reports_status_head_and_bound_processes(
    custodian: WorktreeCustodian,
    leases: WorktreeLeases,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    register(leases)
    fake_git.status = WorktreeStatus(modified=("src/a.py",), untracked=("n.txt",))
    fake_git.ahead_count = 2
    registry.leases.append(FakeProcessLease("proc-1", cwd=WORKTREE))
    inspection = custodian.inspect(Path(WORKTREE))
    assert inspection.clean is False
    assert inspection.modified == ("src/a.py",)
    assert inspection.untracked == ("n.txt",)
    assert inspection.head_sha == SHA_A
    assert inspection.branch == "feature/eng-431"
    assert inspection.ahead == 2
    assert inspection.process_lease_ids == ("proc-1",)


class _RecordingWorktreeGit:
    """Records dedicated-worktree creation without touching a real repo."""

    def __init__(self) -> None:
        self.added: list[tuple[Path, Path, str]] = []
        self.created: list[tuple[Path, str, str]] = []
        self.fetched: list[tuple[str, str]] = []
        self.existing_branches: set[str] = set()
        # INFRA-294: tracks every path this double has materialized, so
        # `worktree_list`/`branch` can answer a SECOND, direct call to
        # `prepare_issue_worktree` for an already-materialized path —
        # `bind_issue_worktree`'s own idempotency shortcut (an existing
        # live lease) never reaches this double a second time, so a test
        # calling `prepare_issue_worktree` directly needs these to work.
        self._branch_of: dict[Path, str] = {}

    def worktree_add_branch(
        self, repo_path: Path, path: Path, branch: str
    ) -> None:
        self.added.append((repo_path, path, branch))
        path.mkdir(parents=True, exist_ok=True)
        self._branch_of[path] = branch

    def local_branch_exists(self, repo_path: Path, branch: str) -> bool:
        return branch in self.existing_branches

    def fetch(self, repo_path: Path, remote: str, branch: str) -> None:
        self.fetched.append((remote, branch))

    def worktree_add_new_branch(
        self, repo_path: Path, path: Path, branch: str, start_point: str
    ) -> None:
        self.created.append((path, branch, start_point))
        path.mkdir(parents=True, exist_ok=True)
        self._branch_of[path] = branch

    def branch(self, path: Path) -> str | None:
        return self._branch_of.get(path)

    def worktree_list(self, repo_path: Path) -> tuple[str, ...]:
        return tuple(str(path.resolve()) for path in self._branch_of)


def test_two_admitted_issues_resolve_distinct_bound_paths(
    leases: WorktreeLeases, tmp_path: Path
) -> None:
    """The decisive regression for reopened INFRA-219.

    Publication resolves ONE exact issue checkout per admitted lane. A
    shared checkout could not: ``worktree_leases_live_path_idx`` is
    UNIQUE on live ``path``, so two issues sharing one path is not even
    representable, and every lane that did resolve would return the same
    checkout — the wrong-head hazard the guard exists to prevent.
    """

    from hermes_orchestrator.emission import resolve_lane
    from hermes_orchestrator.worktrees import bind_issue_worktree

    repo = tmp_path / "project"
    repo.mkdir()
    git = _RecordingWorktreeGit()
    for issue, branch in (("INFRA-1", "feature/one"), ("INFRA-2", "feature/two")):
        bind_issue_worktree(
            leases,
            git,
            project_key="demo",
            issue_id=issue,
            repo_path=repo,
            branch=branch,
        )

    first = resolve_lane(leases, "demo", "INFRA-1")
    second = resolve_lane(leases, "demo", "INFRA-2")

    assert first.path != second.path
    assert first.branch == "feature/one"
    assert second.branch == "feature/two"
    # First assignment: no local branch, so each lane is CREATED from
    # the fetched integration head rather than reusing a stale branch.
    assert len(git.created) == 2
    assert git.fetched == [("origin", "main"), ("origin", "main")]


def test_bind_issue_worktree_is_idempotent(
    leases: WorktreeLeases, tmp_path: Path
) -> None:
    """``resolve_lane`` refuses zero live leases AND refuses more than
    one, so a repeated bind must add neither a second lease nor a second
    worktree — otherwise publication breaks exactly as hard as before."""

    from hermes_orchestrator.emission import resolve_lane
    from hermes_orchestrator.worktrees import bind_issue_worktree

    repo = tmp_path / "project"
    repo.mkdir()
    git = _RecordingWorktreeGit()
    first = bind_issue_worktree(
        leases, git, project_key="demo", issue_id="INFRA-1",
        repo_path=repo, branch="feature/one",
    )
    again = bind_issue_worktree(
        leases, git, project_key="demo", issue_id="INFRA-1",
        repo_path=repo, branch="feature/one",
    )

    assert again.lease_id == first.lease_id
    assert len(git.created) == 1
    assert str(resolve_lane(leases, "demo", "INFRA-1").path) == first.path


def test_forbidden_checkouts_are_refused_fail_closed(
    leases: WorktreeLeases, tmp_path: Path
) -> None:
    """The coordinator CWD, the harness checkout and the primary
    checkout are never leaseable, and a branchless checkout is refused
    before any git call — refusals write nothing (INFRA-214)."""

    from hermes_orchestrator.worktrees import (
        IssueWorktreeRefused,
        bind_issue_worktree,
        dedicated_issue_path,
    )

    repo = tmp_path / "project"
    repo.mkdir()
    git = _RecordingWorktreeGit()

    with pytest.raises(IssueWorktreeRefused, match="no branch"):
        bind_issue_worktree(
            leases, git, project_key="demo", issue_id="INFRA-1",
            repo_path=repo, branch="   ",
        )

    # The derived path can never equal a forbidden checkout, so the
    # explicit refusal is belt-and-braces: prove it still fires.
    derived = dedicated_issue_path(repo, "INFRA-1")
    with pytest.raises(IssueWorktreeRefused, match="not leaseable"):
        bind_issue_worktree(
            leases, git, project_key="demo", issue_id="INFRA-1",
            repo_path=repo, branch="feature/one", forbidden=(derived,),
        )

    assert git.added == [] and git.created == []
    assert leases.active("demo") == ()


def test_first_assignment_creates_the_branch_from_the_fetched_head(
    leases: WorktreeLeases, tmp_path: Path
) -> None:
    """INFRA-214 live-path requirement: a newly admitted issue has NO
    local feature branch, so a worktree add that assumes one fails. The
    lane's branch is created from the project's FETCHED
    ``origin/<integration_branch>`` — never a stale local main, which
    may lag the remote by many merges and would silently base the lane
    on an old head."""

    from hermes_orchestrator.worktrees import bind_issue_worktree

    repo = tmp_path / "project"
    repo.mkdir()
    git = _RecordingWorktreeGit()

    bind_issue_worktree(
        leases, git, project_key="demo", issue_id="INFRA-1",
        repo_path=repo, branch="feature/infra-1",
        integration_branch="release",
    )

    assert git.added == []
    assert git.fetched == [("origin", "release")]
    [(path, branch, start_point)] = git.created
    assert branch == "feature/infra-1"
    assert start_point == "origin/release"
    assert path.name == "project-issue-INFRA-1"


def test_an_existing_issue_branch_is_reused_not_recreated(
    leases: WorktreeLeases, tmp_path: Path
) -> None:
    """Only a validated EXISTING issue branch is reused; reuse must not
    fetch or re-create it (INFRA-214)."""

    from hermes_orchestrator.worktrees import bind_issue_worktree

    repo = tmp_path / "project"
    repo.mkdir()
    git = _RecordingWorktreeGit()
    git.existing_branches.add("feature/infra-1")

    bind_issue_worktree(
        leases, git, project_key="demo", issue_id="INFRA-1",
        repo_path=repo, branch="feature/infra-1",
    )

    assert git.created == []
    assert git.fetched == []
    [(_repo, _path, branch)] = git.added
    assert branch == "feature/infra-1"


def test_batch_cleanup_claim_refuses_a_live_checkpoint_claim(
    custodian: WorktreeCustodian, leases: WorktreeLeases
) -> None:
    """INFRA-180: the batch cleanup claim honours a live checkpoint claim
    exactly as the single-lease claim does, so the two can never coexist."""

    lease_id = register(leases)
    checkpointed_proof(custodian, lease_id)
    lease = leases.get(lease_id)
    leases.claim_checkpoint(
        lease_id,
        owner="checkpoint:live",
        expected_writer_role=lease.writer_role,
        expected_writer_generation=lease.writer_generation,
    )
    with pytest.raises(CleanupBlocked, match="cannot be claimed for cleanup"):
        leases.claim_cleanup_set([lease_id], "cleanup-1")
    assert leases.get(lease_id).state == "checkpointed"
    assert leases.get(lease_id).cleanup_owner == "checkpoint:live"
    leases.release_checkpoint(lease_id, owner="checkpoint:live")
    leases.claim_cleanup_set([lease_id], "cleanup-1")
    assert leases.get(lease_id).state == "reclaiming"


# -- prepare/register split for in-transaction lease registration ----------
# (INFRA-294)


def test_prepare_issue_worktree_is_idempotent(tmp_path: Path) -> None:
    """The 'prepare' half of the split is idempotent on its own: a second
    direct call for an already-materialized path adds no worktree and
    returns an equal ``WorktreeLeaseInput``, so a caller may safely call
    it again before registering the lease."""

    from hermes_orchestrator.worktrees import prepare_issue_worktree

    repo = tmp_path / "project"
    repo.mkdir()
    git = _RecordingWorktreeGit()

    first = prepare_issue_worktree(
        git,
        issue_id="INFRA-9",
        repo_path=repo,
        branch="feature/infra-9",
        project_key="demo",
    )
    again = prepare_issue_worktree(
        git,
        issue_id="INFRA-9",
        repo_path=repo,
        branch="feature/infra-9",
        project_key="demo",
    )

    assert again == first
    assert len(git.created) == 1
    assert git.added == []


# -- INFRA-385: configured project worktree root ---------------------------


def test_default_worktree_root_keeps_the_legacy_derivation(
    leases: WorktreeLeases, tmp_path: Path
) -> None:
    """Through the real ``bind_issue_worktree`` entry point and a real
    git repository: with no ``worktree_root`` threaded, the new lane
    still lands beside ``repo_path`` exactly as before INFRA-385."""

    from hermes_orchestrator.worktrees import bind_issue_worktree

    repo = tmp_path / "project"
    _real_commit(repo, message="seed")
    _run_git(("branch", "feature/infra-9"), repo)

    lease = bind_issue_worktree(
        leases,
        WorktreeGit(),
        project_key="demo",
        issue_id="INFRA-9",
        repo_path=repo,
        branch="feature/infra-9",
    )

    lease_path = Path(lease.path)
    assert lease_path.parent == repo.parent
    assert lease_path.name == "project-issue-INFRA-9"
    assert lease_path.exists()


def test_configured_worktree_root_places_the_new_lane_under_it(
    leases: WorktreeLeases, tmp_path: Path
) -> None:
    """Through the real ``bind_issue_worktree`` entry point and a real
    git repository: a configured ``worktree_root`` is where the NEW lane
    is materialized, and its lease path is registered there -- the only
    thing that changes is the parent, never the derived directory name."""

    from hermes_orchestrator.worktrees import bind_issue_worktree

    repo = tmp_path / "project"
    _real_commit(repo, message="seed")
    _run_git(("branch", "feature/infra-9"), repo)
    worktree_root = tmp_path / "harness-worktrees"

    lease = bind_issue_worktree(
        leases,
        WorktreeGit(),
        project_key="demo",
        issue_id="INFRA-9",
        repo_path=repo,
        branch="feature/infra-9",
        worktree_root=worktree_root,
    )

    lease_path = Path(lease.path)
    assert lease_path.parent == worktree_root
    assert lease_path.name == "project-issue-INFRA-9"
    assert lease_path.is_relative_to(worktree_root)
    assert lease_path.exists()


def test_legacy_default_root_lease_still_validates_under_a_configured_root(
    leases: WorktreeLeases, tmp_path: Path
) -> None:
    """An EXISTING lease materialized before this project ever configured
    a ``worktree_root`` -- sitting at the old ``repo_path.parent``
    derived path -- keeps validating once a ``worktree_root`` IS
    configured, until a relocation actually moves it (slice B)."""

    from hermes_orchestrator.worktrees import (
        dedicated_issue_path,
        validate_issue_worktree_lease,
    )

    repo = tmp_path / "project"
    _real_commit(repo, message="seed")
    legacy_path = dedicated_issue_path(repo, "INFRA-9")
    _run_git(
        ("worktree", "add", "-b", "feature/infra-9", str(legacy_path)), repo
    )
    lease = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="INFRA-9",
            repo_path=str(repo),
            path=str(legacy_path),
            branch="feature/infra-9",
            remote="origin",
        )
    )

    configured_root = tmp_path / "harness-worktrees"

    # Must not raise: the legacy path is one of the two accepted paths.
    validate_issue_worktree_lease(
        WorktreeGit(),
        lease,
        issue_id="INFRA-9",
        repo_path=repo,
        branch="feature/infra-9",
        worktree_root=configured_root,
    )


def test_foreign_path_lease_refuses_even_with_a_configured_worktree_root(
    leases: WorktreeLeases, tmp_path: Path
) -> None:
    """A lease at neither the configured root nor the legacy default
    root is refused -- ``worktree_root`` widens acceptance to exactly
    two paths, never to an arbitrary third one."""

    from hermes_orchestrator.worktrees import (
        IssueWorktreeRefused,
        validate_issue_worktree_lease,
    )

    repo = tmp_path / "project"
    _real_commit(repo, message="seed")
    foreign_path = tmp_path / "foreign-issue-INFRA-9"
    _run_git(
        ("worktree", "add", "-b", "feature/infra-9", str(foreign_path)), repo
    )
    lease = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="INFRA-9",
            repo_path=str(repo),
            path=str(foreign_path),
            branch="feature/infra-9",
            remote="origin",
        )
    )

    configured_root = tmp_path / "harness-worktrees"

    with pytest.raises(IssueWorktreeRefused, match="dedicated path"):
        validate_issue_worktree_lease(
            WorktreeGit(),
            lease,
            issue_id="INFRA-9",
            repo_path=repo,
            branch="feature/infra-9",
            worktree_root=configured_root,
        )


# -- INFRA-428 slice D: name the holder when git refuses the lane ---------


def _held_branch_repo(
    tmp_path: Path, holder_name: str = "wt445d"
) -> tuple[Path, Path]:
    """A real repository whose ``feature/infra-9`` branch is checked out
    in a Builder-style scratch checkout the harness never registered --
    the exact shape that refused ``target-issue`` twice on 2026-09-21."""

    repo = tmp_path / "project"
    _real_commit(repo, message="seed")
    _run_git(("branch", "feature/infra-9"), repo)
    scratch = tmp_path / "scratchpad" / holder_name
    _run_git(("worktree", "add", str(scratch), "feature/infra-9"), repo)
    return repo, scratch


def test_a_held_lane_branch_refuses_with_the_holder_and_both_clearing_routes(
    tmp_path: Path,
) -> None:
    """``prepare_issue_worktree`` turns the git failure into the TYPED
    refusal its callers already handle, and the message names the
    holding checkout, the git command that removes it, and the read-only
    report that says which of the two clearing routes applies."""

    from hermes_orchestrator.worktrees import (
        IssueWorktreeRefused,
        prepare_issue_worktree,
    )

    repo, scratch = _held_branch_repo(tmp_path)

    with pytest.raises(IssueWorktreeRefused) as caught:
        prepare_issue_worktree(
            WorktreeGit(),
            project_key="demo",
            issue_id="INFRA-9",
            repo_path=repo,
            branch="feature/infra-9",
        )

    message = str(caught.value)
    assert "INFRA-9" in message
    # The holder, by path -- what the Coordinator had to find by hand.
    assert str(scratch.resolve()) in message
    # A command that actually clears an un-inventoried scratch checkout.
    assert f"git -C {repo} worktree remove -- {scratch.resolve()}" in message
    # And the read-only report that says whether that is the right route.
    assert (
        "hermes-orchestrator worktree-cleanup --project demo --report" in message
    )
    # INFRA-490 M-2: a ``scratch`` holder is retired through slice C's
    # command (pushed-work check + journal), named with the holder's own
    # folder, never raw git; and no ``--force`` advice (critique D-2).
    assert (
        "hermes-orchestrator scratch-worktree remove --project demo "
        f"--name {scratch.name}" in message
    )
    assert "--force" not in message
    # git's own account is kept, not replaced. The wording of git's
    # sentence varies by version, so the assertion is on the exit code
    # and the ``fatal:`` it used to discard, not on the prose.
    assert "git worktree failed with exit code 128" in message
    assert "fatal:" in message
    # Error path only: no lane was materialized.
    assert not (repo.parent / "project-issue-INFRA-9").exists()


def test_the_named_clearing_command_actually_clears_it(tmp_path: Path) -> None:
    """The operator rule, proven rather than asserted: running the exact
    command the refusal PRINTS makes the same call succeed. INFRA-490
    correction e93e66e1: the command is parsed out of the printed text
    with ``shlex.split`` -- not rebuilt by hand -- and the holder's path
    contains a space, so an unquoted path would split into two words
    and name a checkout that does not exist."""

    import re
    import shlex

    from hermes_orchestrator.worktrees import (
        IssueWorktreeRefused,
        prepare_issue_worktree,
    )

    repo, scratch = _held_branch_repo(tmp_path, holder_name="wt 445 d")

    def materialize() -> object:
        return prepare_issue_worktree(
            WorktreeGit(),
            project_key="demo",
            issue_id="INFRA-9",
            repo_path=repo,
            branch="feature/infra-9",
        )

    with pytest.raises(IssueWorktreeRefused) as caught:
        materialize()

    # Exactly the argv the refusal prints, parsed the way a shell would.
    printed = [
        command
        for command in re.findall(r"`([^`]*)`", str(caught.value))
        if command.startswith("git ") and " worktree remove -- " in command
    ]
    assert len(printed) == 1
    argv = shlex.split(printed[0])
    assert argv[-1] == str(scratch.resolve())
    subprocess.run(argv, capture_output=True, text=True, check=True)
    assert not scratch.exists()

    request = materialize()

    assert Path(request.path) == repo.parent / "project-issue-INFRA-9"
    assert Path(request.path).exists()


def test_an_unrelated_git_failure_becomes_a_refusal_carrying_its_own_cause(
    tmp_path: Path,
) -> None:
    """Not every git failure is a held branch. A missing start point is
    refused with git's OWN stderr and is never reported as a holder."""

    from hermes_orchestrator.worktrees import (
        IssueWorktreeRefused,
        prepare_issue_worktree,
    )

    repo = tmp_path / "project"
    _real_commit(repo, message="seed")

    with pytest.raises(IssueWorktreeRefused) as caught:
        prepare_issue_worktree(
            WorktreeGit(),
            project_key="demo",
            issue_id="INFRA-9",
            repo_path=repo,
            branch="feature/infra-9",
            fetch_integration=False,
        )

    message = str(caught.value)
    assert "git worktree failed with exit code" in message
    assert "origin/main" in message
    assert "is already checked out in the worktree at" not in message
    assert "worktree-cleanup" not in message


# -- INFRA-428: one folder per project, from the real loaded config -------


def test_two_projects_on_one_repo_path_materialize_distinct_lanes(
    leases: WorktreeLeases, tmp_path: Path
) -> None:
    """INFRA-428, end to end. The live host registers three projects
    against ONE ``repo_path``; before this slice they derived the same
    lane path for one issue id, so the second could never be
    materialized. Loaded through the real ``load_settings`` with the
    SAME shared ``worktree_root`` for both -- the configuration an
    operator would naturally write -- both lanes now exist at once, in
    their own project folders."""

    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.worktrees import bind_issue_worktree

    repo = tmp_path / "hermes-orchestrator"
    _real_commit(repo, message="seed")
    _run_git(("branch", "feature/ao-infra-428"), repo)
    _run_git(("branch", "feature/env-infra-428"), repo)

    shared_root = tmp_path / "Work/harness/worktrees"
    config_root = tmp_path / "config-root"
    (config_root / "config").mkdir(parents=True)
    (config_root / "config/projects.yaml").write_text(
        "projects:\n"
        "  agent-orchestration:\n"
        "    linear_team: infrastructure\n"
        f"    repo_path: {repo}\n"
        f"    worktree_root: {shared_root}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/hermes-orchestrator\n"
        "  harness-runtime-environments:\n"
        "    linear_team: infrastructure\n"
        f"    repo_path: {repo}\n"
        f"    worktree_root: {shared_root}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/hermes-orchestrator\n",
        encoding="utf-8",
    )
    (config_root / "config/policies.yaml").write_text(
        "mode: observe\n", encoding="utf-8"
    )

    settings = load_settings(config_root, tmp_path / "state")

    lanes: dict[str, Path] = {}
    for alias, branch in (
        ("agent-orchestration", "feature/ao-infra-428"),
        ("harness-runtime-environments", "feature/env-infra-428"),
    ):
        project = settings.projects[alias]
        lease = bind_issue_worktree(
            leases,
            WorktreeGit(),
            project_key=alias,
            issue_id="INFRA-428",
            repo_path=project.repo_path,
            branch=branch,
            worktree_root=project.issue_worktree_root,
        )
        lanes[alias] = Path(lease.path)

    assert lanes["agent-orchestration"] != lanes["harness-runtime-environments"]
    assert lanes["agent-orchestration"] == (
        shared_root / "agent-orchestration/hermes-orchestrator-issue-INFRA-428"
    )
    assert lanes["harness-runtime-environments"] == (
        shared_root
        / "harness-runtime-environments/hermes-orchestrator-issue-INFRA-428"
    )
    assert lanes["agent-orchestration"].exists()
    assert lanes["harness-runtime-environments"].exists()


def test_register_in_rolls_back_with_the_callers_transaction(
    leases: WorktreeLeases, database: Database
) -> None:
    """A caller that registers via ``register_in`` and then raises inside
    its OWN transaction leaves no lease row and no journaled event — the
    whole point of registering inside the caller's transaction is that a
    caller-side failure rolls the registration back with it."""

    request = WorktreeLeaseInput(
        project_key="demo",
        issue_id="INFRA-10",
        repo_path=REPO,
        path="/repo/.worktrees/infra-10",
        branch="feature/infra-10",
        remote="origin",
    )

    class _Boom(RuntimeError):
        pass

    with pytest.raises(_Boom), database.transaction() as connection:
        leases.register_in(connection, request)
        raise _Boom("caller-side failure after registering")

    assert leases.active("demo") == ()
    rows = database.execute(
        "SELECT count(*) AS n FROM worktree_leases WHERE path = ?",
        (request.path,),
    ).fetchone()
    assert rows["n"] == 0
    events = database.execute(
        "SELECT count(*) AS n FROM events WHERE event_type = 'worktree.registered'"
    ).fetchone()
    assert events["n"] == 0


def test_register_in_on_a_committed_transaction_is_readable(
    leases: WorktreeLeases, database: Database
) -> None:
    """Once the caller's own transaction commits, the lease registered
    via ``register_in`` is readable through every existing read path —
    ``get``, ``active``, and the new ``live_for_issue_in``."""

    request = WorktreeLeaseInput(
        project_key="demo",
        issue_id="INFRA-11",
        repo_path=REPO,
        path="/repo/.worktrees/infra-11",
        branch="feature/infra-11",
        remote="origin",
    )

    with database.transaction() as connection:
        lease = leases.register_in(connection, request)

    assert lease.state == "active"
    assert lease.writer_role == "builder"
    assert lease.writer_generation == 1
    assert leases.get(lease.lease_id) == lease
    assert lease in leases.active("demo")

    with database.transaction() as connection:
        found = leases.live_for_issue_in(connection, "demo", "INFRA-11")
    assert found == lease


def test_register_in_refuses_an_already_leased_live_path_for_the_same_issue(
    leases: WorktreeLeases, database: Database
) -> None:
    """The SAME issue re-registering the identical path is excluded from
    the exclusive-holder lease check (``except_issue``: its lane IS that
    lease) and falls through to the original refusal unchanged: the
    exact same ``ValueError`` message the ``UNIQUE`` constraint on
    ``path`` has always raised."""

    path = "/repo/.worktrees/infra-12"
    leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="INFRA-12",
            repo_path=REPO,
            path=path,
            branch="feature/infra-12",
            remote="origin",
        )
    )
    second = WorktreeLeaseInput(
        project_key="demo",
        issue_id="INFRA-12",
        repo_path=REPO,
        path=path,
        branch="feature/infra-12-retry",
        remote="origin",
    )

    with (
        pytest.raises(ValueError, match=f"worktree path {path} is already leased"),
        database.transaction() as connection,
    ):
        leases.register_in(connection, second)


def test_register_in_refuses_an_already_leased_live_path_for_another_issue(
    leases: WorktreeLeases, database: Database
) -> None:
    """Pre-submission critique of correction 285893f, finding 1: a
    DIFFERENT issue registering the identical stored path now refuses
    EARLIER and more specifically than before -- the exclusive-holder
    check's ``"lease"`` holder class (:data:`EXCLUSIVE_HOLDER_KINDS`)
    finds the first issue's still-live lease naming the identical
    (test-double) identity and raises the typed ``WorktreeHeldRefusal``
    (``code == worktree_held_by_lease``) before the INSERT is even
    attempted, rather than falling through to the ``UNIQUE`` constraint
    on ``path`` and its generic ``ValueError``. Still a plain
    ``ValueError`` subclass, so an existing ``except ValueError``
    catcher keeps working unchanged."""

    path = "/repo/.worktrees/infra-12"
    holder_lease = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="INFRA-12",
            repo_path=REPO,
            path=path,
            branch="feature/infra-12",
            remote="origin",
        )
    )
    second = WorktreeLeaseInput(
        project_key="demo",
        issue_id="INFRA-13",
        repo_path=REPO,
        path=path,
        branch="feature/infra-13",
        remote="origin",
    )

    with (
        pytest.raises(worktrees_module.WorktreeHeldRefusal) as excinfo,
        database.transaction() as connection,
    ):
        leases.register_in(connection, second)
    assert excinfo.value.code == "worktree_held_by_lease"
    assert [(h.kind, h.holder_id, h.issue_id) for h in excinfo.value.holders] == [
        ("lease", holder_lease.lease_id, "INFRA-12")
    ]
    assert isinstance(excinfo.value, ValueError)


# -- advance_submitted_candidate_in (INFRA-312) ------------------------------
#
# A bounded Sol reviewer fix moves the branch head -- and the durable
# wake/verdict identity coupled to it -- onto a later final sha WITHOUT
# changing who holds the worktree writer. These tests prove the ONE
# compare-and-set that keeps the lease's recorded ``submitted_candidate_sha``
# in step with that move: writer role/ref/generation are read back
# UNCHANGED (this is never a custody transfer), only the recorded sha
# moves, one ``worktree.submitted_candidate_advanced`` event is journaled,
# a replay at the already-advanced sha is a zero-write no-op, and every
# refusal -- not live, claimed, wrong role, wrong ref, wrong expected sha,
# observed head disagreeing with the final sha, or the writer changing
# concurrently underneath -- raises ``CleanupBlocked`` and changes nothing.

SHA_C = "c" * 40


def _row_snapshot(database: Database, lease_id: str) -> dict[str, object]:
    row = database.execute(
        "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
    ).fetchone()
    return dict(row)


def _hand_over_to_sol(
    leases: WorktreeLeases,
    lease_id: str,
    *,
    writer_ref: str = "thr-1:1",
    sha: str = SHA_A,
):
    return leases.transfer_writer(
        lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref=writer_ref,
        observed_head=sha,
        tree_clean=True,
        submitted_candidate_sha=sha,
    )


def test_advance_submitted_candidate_moves_sha_and_leaves_writer_unchanged(
    leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    sol = _hand_over_to_sol(leases, lease_id, writer_ref="thr-1:1", sha=SHA_A)
    assert sol.writer_generation == 2

    advanced = leases.advance_submitted_candidate(
        lease_id,
        expected_writer_ref="thr-1:1",
        expected_submitted_sha=SHA_A,
        final_sha=SHA_B,
        observed_head=SHA_B,
    )

    assert advanced.writer_role == "reviewer"
    assert advanced.writer_ref == "thr-1:1"
    assert advanced.writer_generation == 2
    assert advanced.submitted_candidate_sha == SHA_B

    events = database.execute(
        "SELECT event_type, payload_json FROM events "
        "WHERE event_type = 'worktree.submitted_candidate_advanced'"
    ).fetchall()
    assert len(events) == 1
    payload = json.loads(events[0]["payload_json"])
    # INFRA-284 (Sol correction cfa06077 packet 3): the lease's durable
    # project/issue scope rides in this same atomic event, so a
    # project-scoped reader can tell whose submitted candidate advanced
    # without re-resolving a lease id that names neither.
    assert payload == {
        "project_key": "demo",
        "issue_id": "ENG-431",
        "from_submitted_candidate_sha": SHA_A,
        "to_submitted_candidate_sha": SHA_B,
        "writer_role": "reviewer",
        "writer_ref": "thr-1:1",
        "writer_generation": 2,
    }


def test_advance_submitted_candidate_replay_is_a_zero_write_noop(
    leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    _hand_over_to_sol(leases, lease_id, writer_ref="thr-1:1", sha=SHA_A)
    leases.advance_submitted_candidate(
        lease_id,
        expected_writer_ref="thr-1:1",
        expected_submitted_sha=SHA_A,
        final_sha=SHA_B,
        observed_head=SHA_B,
    )
    before = _row_snapshot(database, lease_id)

    replayed = leases.advance_submitted_candidate(
        lease_id,
        expected_writer_ref="thr-1:1",
        expected_submitted_sha=SHA_A,
        final_sha=SHA_B,
        observed_head=SHA_B,
    )

    after = _row_snapshot(database, lease_id)
    assert after == before
    assert replayed.submitted_candidate_sha == SHA_B
    assert (
        database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'worktree.submitted_candidate_advanced'"
        )
        == 1
    )


def test_advance_submitted_candidate_refuses_a_reclaimed_lease(
    leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    _hand_over_to_sol(leases, lease_id, writer_ref="thr-1:1", sha=SHA_A)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET state = 'reclaimed' WHERE lease_id = ?",
            (lease_id,),
        )
    before = _row_snapshot(database, lease_id)

    with pytest.raises(CleanupBlocked, match="is reclaimed"):
        leases.advance_submitted_candidate(
            lease_id,
            expected_writer_ref="thr-1:1",
            expected_submitted_sha=SHA_A,
            final_sha=SHA_B,
            observed_head=SHA_B,
        )

    assert _row_snapshot(database, lease_id) == before


def test_advance_submitted_candidate_refuses_a_claimed_lease(
    leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    _hand_over_to_sol(leases, lease_id, writer_ref="thr-1:1", sha=SHA_A)
    leases.claim_checkpoint(
        lease_id,
        owner="checkpoint:tok-1",
        expected_writer_role="sol",
        expected_writer_generation=2,
    )
    before = _row_snapshot(database, lease_id)

    with pytest.raises(CleanupBlocked, match="claimed by checkpoint"):
        leases.advance_submitted_candidate(
            lease_id,
            expected_writer_ref="thr-1:1",
            expected_submitted_sha=SHA_A,
            final_sha=SHA_B,
            observed_head=SHA_B,
        )

    assert _row_snapshot(database, lease_id) == before


def test_advance_submitted_candidate_refuses_wrong_writer_role(
    leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    before = _row_snapshot(database, lease_id)

    with pytest.raises(CleanupBlocked, match="writer is 'builder'"):
        leases.advance_submitted_candidate(
            lease_id,
            expected_writer_ref=None,
            expected_submitted_sha=SHA_A,
            final_sha=SHA_B,
            observed_head=SHA_B,
        )

    assert _row_snapshot(database, lease_id) == before


def test_advance_submitted_candidate_refuses_wrong_writer_ref(
    leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    _hand_over_to_sol(leases, lease_id, writer_ref="thr-1:1", sha=SHA_A)
    before = _row_snapshot(database, lease_id)

    with pytest.raises(CleanupBlocked, match="writer ref"):
        leases.advance_submitted_candidate(
            lease_id,
            expected_writer_ref="thr-2:1",
            expected_submitted_sha=SHA_A,
            final_sha=SHA_B,
            observed_head=SHA_B,
        )

    assert _row_snapshot(database, lease_id) == before


def test_advance_submitted_candidate_refuses_wrong_expected_sha(
    leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    _hand_over_to_sol(leases, lease_id, writer_ref="thr-1:1", sha=SHA_A)
    before = _row_snapshot(database, lease_id)

    with pytest.raises(CleanupBlocked, match="submitted candidate sha"):
        leases.advance_submitted_candidate(
            lease_id,
            expected_writer_ref="thr-1:1",
            expected_submitted_sha=SHA_C,
            final_sha=SHA_B,
            observed_head=SHA_B,
        )

    assert _row_snapshot(database, lease_id) == before


def test_advance_submitted_candidate_refuses_when_observed_head_disagrees(
    leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    _hand_over_to_sol(leases, lease_id, writer_ref="thr-1:1", sha=SHA_A)
    before = _row_snapshot(database, lease_id)

    with pytest.raises(CleanupBlocked, match="observed HEAD"):
        leases.advance_submitted_candidate(
            lease_id,
            expected_writer_ref="thr-1:1",
            expected_submitted_sha=SHA_A,
            final_sha=SHA_B,
            observed_head=SHA_C,
        )

    assert _row_snapshot(database, lease_id) == before


def test_advance_submitted_candidate_refuses_when_writer_changed_concurrently(
    leases: WorktreeLeases, database: Database
) -> None:
    """A genuine concurrent writer transfer (bumping generation and
    replacing the recorded submitted candidate) defeats a stale advance
    attempt that still names the pre-transfer identity -- the same class
    of race ``transfer_writer``'s own generation-keyed CAS defeats."""

    lease_id = register(leases)
    _hand_over_to_sol(leases, lease_id, writer_ref="thr-1:1", sha=SHA_A)
    # A concurrent rework return-and-resubmit cycles the writer back to
    # fable and out to sol again under a NEW ref/candidate/generation.
    leases.transfer_writer(
        lease_id,
        expected_writer_role="sol",
        expected_writer_ref=None,
        to_writer_role="fable",
        to_writer_ref=None,
        observed_head=SHA_A,
        tree_clean=True,
    )
    leases.transfer_writer(
        lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref="thr-1:2",
        observed_head=SHA_C,
        tree_clean=True,
        submitted_candidate_sha=SHA_C,
    )
    before = _row_snapshot(database, lease_id)

    with pytest.raises(CleanupBlocked):
        leases.advance_submitted_candidate(
            lease_id,
            expected_writer_ref="thr-1:1",
            expected_submitted_sha=SHA_A,
            final_sha=SHA_B,
            observed_head=SHA_B,
        )

    assert _row_snapshot(database, lease_id) == before
    assert before["writer_ref"] == "thr-1:2"
    assert before["submitted_candidate_sha"] == SHA_C


# -- INFRA-375 correction f7b36ebc: ``relinquish_writer``/``relinquish_
# writer_in`` -- the ONE supported way a live Fable session durably gives
# up write authority over a lease BEFORE the escalated-recovery fence
# proves exclusion. Happy path, every identity mismatch (lease, writer
# role, generation, and an already-relinquished lease under a foreign
# identity) refuses ``CleanupBlocked``/``KeyError`` with zero writes, and
# replaying the exact same call after it committed is a no-op.

RELINQUISH_SESSION = "22222222-2222-4222-8222-222222222222"
RELINQUISH_CELL = "cell-relinquish-1"
RACE_SESSION_A = "77777777-7777-4777-8777-777777777777"
RACE_SESSION_C = "88888888-8888-4888-8888-888888888888"


def test_relinquish_writer_moves_fable_to_relinquished_and_journals_once(
    leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    _seed_live_development_seat(
        database,
        issue_id="ENG-431",
        cell_id=RELINQUISH_CELL,
        session_id=RELINQUISH_SESSION,
    )

    relinquished = leases.relinquish_writer(
        lease_id,
        expected_writer_generation=1,
        session_id=RELINQUISH_SESSION,
    )

    assert relinquished.writer_role == "relinquished"
    assert relinquished.writer_ref == RELINQUISH_SESSION
    assert relinquished.writer_generation == 2
    # A relinquish is not a submission -- the recorded candidate (here,
    # never set) is left exactly as found.
    assert relinquished.submitted_candidate_sha is None
    row = _row_snapshot(database, lease_id)
    assert row["writer_role"] == "relinquished"
    assert row["writer_ref"] == RELINQUISH_SESSION
    assert row["writer_generation"] == 2
    events = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'worktree.writer_relinquished' "
        "AND aggregate_id = ?",
        (lease_id,),
    ).fetchall()
    assert len(events) == 1
    payload = json.loads(events[0]["payload_json"])
    assert payload == {
        "session_id": RELINQUISH_SESSION,
        "from_writer_generation": 1,
        "to_writer_generation": 2,
    }


def test_relinquish_writer_replay_is_a_zero_write_noop(
    leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    _seed_live_development_seat(
        database,
        issue_id="ENG-431",
        cell_id=RELINQUISH_CELL,
        session_id=RELINQUISH_SESSION,
    )
    leases.relinquish_writer(
        lease_id,
        expected_writer_generation=1,
        session_id=RELINQUISH_SESSION,
    )
    before = _row_snapshot(database, lease_id)

    replayed = leases.relinquish_writer(
        lease_id,
        expected_writer_generation=1,
        session_id=RELINQUISH_SESSION,
    )

    assert _row_snapshot(database, lease_id) == before
    assert replayed.writer_role == "relinquished"
    assert replayed.writer_generation == 2
    assert (
        database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'worktree.writer_relinquished'"
        )
        == 1
    )


def test_relinquish_writer_refuses_unknown_lease(leases: WorktreeLeases) -> None:
    with pytest.raises(KeyError):
        leases.relinquish_writer(
            "no-such-lease",
            expected_writer_generation=1,
            session_id=RELINQUISH_SESSION,
        )


def test_relinquish_writer_refuses_wrong_generation(
    leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    _seed_live_development_seat(
        database,
        issue_id="ENG-431",
        cell_id=RELINQUISH_CELL,
        session_id=RELINQUISH_SESSION,
    )
    before = _row_snapshot(database, lease_id)

    with pytest.raises(CleanupBlocked, match="writer generation"):
        leases.relinquish_writer(
            lease_id,
            expected_writer_generation=7,
            session_id=RELINQUISH_SESSION,
        )

    assert _row_snapshot(database, lease_id) == before


def test_relinquish_writer_succeeds_with_a_paused_development_seat(
    leases: WorktreeLeases, database: Database
) -> None:
    """INFRA-375 correction 558fe7f6 (finding F1): the durable quiesce
    request an escalated recovery addresses to a session is built from
    ``ReviewService._fable_writer_live_seat_in``'s ``_LIVE_CELL_STATES``
    (``'starting'``, ``'active'``, ``'handoff_required'``, ``'paused'``)
    -- a ``'paused'`` cell is just as live a development seat as an
    ``'active'`` one, so this method's own proof must recognize it too;
    otherwise a paused seat would receive a quiesce request it could
    never honour and its own relinquish would wrongly refuse
    ``CleanupBlocked`` for a seat that is, in fact, still live."""

    lease_id = register(leases)
    _seed_live_development_seat(
        database,
        issue_id="ENG-431",
        cell_id=RELINQUISH_CELL,
        session_id=RELINQUISH_SESSION,
        cell_state="paused",
    )

    relinquished = leases.relinquish_writer(
        lease_id,
        expected_writer_generation=1,
        session_id=RELINQUISH_SESSION,
    )

    assert relinquished.writer_role == "relinquished"
    assert relinquished.writer_ref == RELINQUISH_SESSION


@pytest.mark.parametrize("cell_state", ["retired", "decommissioned"])
def test_relinquish_writer_refuses_a_retired_or_decommissioned_seat(
    leases: WorktreeLeases, database: Database, cell_state: str
) -> None:
    """A cell OUTSIDE ``LIVE_DEVELOPMENT_CELL_STATES`` (a genuinely
    stopped seat) still refuses -- F1's fix widens the live set to
    exactly the four states ``reviews.py`` trusts, it does not accept
    every state."""

    lease_id = register(leases)
    _seed_live_development_seat(
        database,
        issue_id="ENG-431",
        cell_id=RELINQUISH_CELL,
        session_id=RELINQUISH_SESSION,
        cell_state=cell_state,
    )
    before = _row_snapshot(database, lease_id)

    with pytest.raises(CleanupBlocked, match="no live development seat"):
        leases.relinquish_writer(
            lease_id,
            expected_writer_generation=1,
            session_id=RELINQUISH_SESSION,
        )

    assert _row_snapshot(database, lease_id) == before


def test_relinquish_writer_refuses_when_two_active_development_claims_match(
    leases: WorktreeLeases, database: Database
) -> None:
    """INFRA-375 correction 558fe7f6 (finding F2): ``work_claims_active``
    is unique on ``(issue_id, cell_id, role, child_lane)``, never on
    ``issue_id`` alone -- a second active ``development`` claim for the
    SAME issue and cell, differentiated only by ``child_lane`` (this
    project's own bounded-fix-child model), is a legitimate, schema-
    valid row (``project_cells``' ``one_active_cell_per_project_lane``
    partial unique index rules out two SIMULTANEOUSLY LIVE cells for
    one project/lane, so two DIFFERENT cells can never both match; two
    claims on ONE cell can). The seat proof must never silently pick
    whichever row a bare ``fetchone()`` happens to return first -- it
    refuses ``CleanupBlocked`` with zero writes whenever more than one
    active claim matches this lease's ``project_key``/``issue_id``,
    even when, as here, both claims happen to resolve to the same
    session: reconciling which claim actually governs the seat is out
    of scope for this proof."""

    lease_id = register(leases)
    _seed_live_development_seat(
        database,
        issue_id="ENG-431",
        cell_id=RELINQUISH_CELL,
        session_id=RELINQUISH_SESSION,
    )
    stamp = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO work_claims("
            "claim_id, project_key, issue_id, cell_id, role, child_lane, "
            "state, opened_at, closed_at, closed_reason, updated_at) "
            "VALUES (?, 'demo', 'ENG-431', ?, 'development', 'child-b', "
            "'active', ?, NULL, NULL, ?)",
            (
                f"wc-{RELINQUISH_CELL}-ENG-431-child-b",
                RELINQUISH_CELL,
                stamp,
                stamp,
            ),
        )
    before = _row_snapshot(database, lease_id)

    with pytest.raises(CleanupBlocked, match="live development seat"):
        leases.relinquish_writer(
            lease_id,
            expected_writer_generation=1,
            session_id=RELINQUISH_SESSION,
        )

    assert _row_snapshot(database, lease_id) == before


def test_relinquish_writer_refuses_when_writer_is_already_sol(
    leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    _hand_over_to_sol(leases, lease_id, writer_ref="thr-1:1", sha=SHA_A)
    _seed_live_development_seat(
        database,
        issue_id="ENG-431",
        cell_id=RELINQUISH_CELL,
        session_id=RELINQUISH_SESSION,
    )
    before = _row_snapshot(database, lease_id)

    with pytest.raises(CleanupBlocked, match="writer is 'reviewer'"):
        leases.relinquish_writer(
            lease_id,
            expected_writer_generation=2,
            session_id=RELINQUISH_SESSION,
        )

    assert _row_snapshot(database, lease_id) == before


def test_relinquish_writer_refuses_a_different_identity_than_the_one_already_relinquished(  # noqa: E501
    leases: WorktreeLeases, database: Database
) -> None:
    """A lease already ``'relinquished'`` under a DIFFERENT session (or
    the wrong resulting generation) is a genuine mismatch, never a
    replay of some OTHER caller's own relinquish. Since INFRA-375
    correction 558fe7f6 the ONLY way a foreign session can even reach
    that check is by first proving itself the live development seat
    owner, so this seats a real rotation (A -> C) between the two
    calls: C is a genuinely authorized caller by the time it tries,
    and still refuses because the lease is already relinquished under
    A's identity."""

    from hermes_orchestrator.work_claims import WorkerBindings

    lease_id = register(leases)
    _seed_live_development_seat(
        database,
        issue_id="ENG-431",
        cell_id=RELINQUISH_CELL,
        session_id=RELINQUISH_SESSION,
    )
    leases.relinquish_writer(
        lease_id,
        expected_writer_generation=1,
        session_id=RELINQUISH_SESSION,
    )
    rotated_session = "33333333-3333-4333-8333-333333333333"
    WorkerBindings(database, events=EventStore(database)).swap(
        cell_id=RELINQUISH_CELL,
        expected_session_id=RELINQUISH_SESSION,
        session_id=rotated_session,
        profile_alias="max-a",
        reason="rotate for the different-identity relinquish test",
    )
    before = _row_snapshot(database, lease_id)

    with pytest.raises(CleanupBlocked, match="writer is 'relinquished'"):
        leases.relinquish_writer(
            lease_id,
            expected_writer_generation=1,
            session_id=rotated_session,
        )

    assert _row_snapshot(database, lease_id) == before


def test_relinquished_lease_fences_onward_to_sol_like_a_fable_lease(
    leases: WorktreeLeases, database: Database
) -> None:
    """The escalated-recovery fence CASes FROM ``"relinquished"`` at the
    relinquishing session's own identity, exactly the shape
    ``transfer_writer_in`` already supports for a ``"fable"`` source --
    proving no other change to that method was needed for
    ``"relinquished"`` to reach ``"sol"``."""

    lease_id = register(leases)
    _seed_live_development_seat(
        database,
        issue_id="ENG-431",
        cell_id=RELINQUISH_CELL,
        session_id=RELINQUISH_SESSION,
    )
    leases.relinquish_writer(
        lease_id,
        expected_writer_generation=1,
        session_id=RELINQUISH_SESSION,
    )

    fenced = leases.transfer_writer(
        lease_id,
        expected_writer_role="relinquished",
        expected_writer_ref=RELINQUISH_SESSION,
        to_writer_role="sol",
        to_writer_ref=None,
        observed_head=SHA_A,
        tree_clean=True,
        submitted_candidate_sha=SHA_A,
    )

    assert fenced.writer_role == "reviewer"
    assert fenced.writer_generation == 3
    assert fenced.submitted_candidate_sha == SHA_A


def test_relinquish_writer_race_against_concurrent_seat_rotation_is_serialized(
    tmp_path: Path,
) -> None:
    """INFRA-375 correction 558fe7f6 (packet 4): the live-seat proof and
    the writer CAS run on the SAME ``BEGIN IMMEDIATE`` transaction, so a
    concurrent seat rotation (``WorkerBindings.swap``) racing on a
    SEPARATE connection cannot land inside the window between the proof
    and the write. While the relinquish transaction holds the write
    lock, the racing rotation's own ``BEGIN IMMEDIATE`` genuinely blocks
    at the SQLite level -- proven by starting it mid-transaction and
    asserting it has NOT completed a moment later -- and only proceeds
    once the relinquish transaction has committed. Exactly one valid
    identity (A) wins the relinquish using the seat it legitimately held
    at the instant of its own atomic proof-plus-CAS, and the rotation
    that lands strictly after leaves the lease and event rows it never
    touches byte-identical to what the relinquish itself produced."""

    import time

    from hermes_orchestrator.work_claims import WorkerBinding, WorkerBindings

    db_path = tmp_path / "race.db"
    setup_db = Database.open(db_path)
    try:
        ids = iter(f"wt-{n}" for n in range(1, 5))
        setup_leases = WorktreeLeases(
            setup_db, EventStore(setup_db), now=lambda: NOW, ids=lambda: next(ids)
        )
        lease_id = register(setup_leases, issue_id="ENG-900")
        _seed_live_development_seat(
            setup_db,
            issue_id="ENG-900",
            cell_id="cell-race",
            session_id=RACE_SESSION_A,
        )
    finally:
        setup_db.close()

    relinquish_db = Database.open(db_path)

    entered_hook = threading.Event()
    rotate_finished = threading.Event()
    rotate_result: dict[str, object] = {}

    def _rotate() -> None:
        # Its OWN connection, opened and used entirely within this
        # thread -- sqlite3 forbids sharing a connection across
        # threads, and a genuinely separate writer is the point.
        rotate_db = Database.open(db_path, busy_timeout_ms=5000)
        try:
            binding = WorkerBindings(rotate_db, events=EventStore(rotate_db)).swap(
                cell_id="cell-race",
                expected_session_id=RACE_SESSION_A,
                session_id=RACE_SESSION_C,
                profile_alias="max-a",
                reason="race rotation",
            )
            rotate_result["binding"] = binding
        except Exception as error:  # pragma: no cover - surfaced via assert
            rotate_result["error"] = error
        finally:
            rotate_finished.set()
            rotate_db.close()

    rotate_thread = threading.Thread(target=_rotate)

    def _paced_now() -> datetime:
        # The relinquish transaction holds the write lock right here,
        # past its own live-seat proof and its state/role/generation
        # checks, immediately before the CAS write. Start the
        # competing rotation now and prove it is genuinely BLOCKED --
        # not merely not-yet-scheduled -- before this transaction is
        # allowed to proceed to its write and commit.
        if not entered_hook.is_set():
            entered_hook.set()
            rotate_thread.start()
            time.sleep(0.3)
            assert not rotate_finished.is_set(), (
                "the concurrent rotation completed WHILE the relinquish "
                "transaction still held the write lock -- the seat proof "
                "and the writer CAS are not atomic"
            )
        return NOW

    try:
        relinquish_leases = WorktreeLeases(
            relinquish_db, EventStore(relinquish_db), now=_paced_now
        )

        relinquished = relinquish_leases.relinquish_writer(
            lease_id,
            expected_writer_generation=1,
            session_id=RACE_SESSION_A,
        )

        rotate_thread.join(timeout=5.0)
        assert not rotate_thread.is_alive()

        assert relinquished.writer_role == "relinquished"
        assert relinquished.writer_ref == RACE_SESSION_A
        assert relinquished.writer_generation == 2
        assert "error" not in rotate_result, rotate_result.get("error")
        rotated_binding = rotate_result["binding"]
        assert isinstance(rotated_binding, WorkerBinding)
        assert rotated_binding.session_id == RACE_SESSION_C

        # Exactly one committed writer per row: the lease moved under
        # A's identity (proven live at the instant of the CAS), and the
        # rotation -- a different table entirely, untouched by that
        # CAS -- committed strictly after it, never torn or duplicated.
        lease_row = relinquish_db.execute(
            "SELECT writer_role, writer_ref, writer_generation "
            "FROM worktree_leases WHERE lease_id = ?",
            (lease_id,),
        ).fetchone()
        assert lease_row["writer_role"] == "relinquished"
        assert lease_row["writer_ref"] == RACE_SESSION_A
        assert lease_row["writer_generation"] == 2
        assert (
            relinquish_db.scalar(
                "SELECT count(*) FROM events "
                "WHERE event_type = 'worktree.writer_relinquished'"
            )
            == 1
        )
        active_binding = relinquish_db.execute(
            "SELECT session_id FROM worker_bindings WHERE cell_id = ? "
            "AND state = 'active'",
            ("cell-race",),
        ).fetchone()
        assert active_binding["session_id"] == RACE_SESSION_C
    finally:
        relinquish_db.close()


# -- INFRA-312 (Sol correction ddee37b7): observed HEAD is a REAL git --
# -- read of the exact leased worktree, never a metadata substitute. ---


def _run_git(args: tuple[str, ...], cwd: Path) -> str:
    result = subprocess.run(
        ("git", *args), cwd=cwd, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def _real_commit(path: Path, *, message: str) -> str:
    """Create (or continue) a real git repository at ``path`` and commit
    one change, returning the new commit's actual, content-derived SHA --
    never a fixed literal, since git will not let a caller choose one."""

    path.mkdir(parents=True, exist_ok=True)
    if not (path / ".git").is_dir():
        _run_git(("init", "-q"), path)
        _run_git(("config", "user.email", "sol@example.com"), path)
        _run_git(("config", "user.name", "Sol"), path)
    (path / "NOTES.md").write_text(message, encoding="utf-8")
    _run_git(("add", "-A"), path)
    _run_git(("commit", "-q", "-m", message), path)
    return _run_git(("rev-parse", "HEAD"), path)


def test_default_observe_head_reads_the_real_worktree_head(tmp_path: Path) -> None:
    """The injected ``observe_head`` seam -- both services' own default
    and the real reader ``merge_flow`` wires -- reads the ACTUAL HEAD of
    a real git worktree, never a fabricated identity."""

    repo = tmp_path / "real-repo"
    first = _real_commit(repo, message="first")
    second = _real_commit(repo, message="second")
    assert first != second

    live_reader = _worktree_head_reader(WorktreeGit())
    for reader in (_reviews_observe_head, _turns_observe_head, live_reader):
        assert reader(repo) == second


def test_default_observe_head_returns_none_for_missing_or_non_git_path(
    tmp_path: Path,
) -> None:
    """A missing path, and a real directory that is simply not a git
    worktree, both collapse to ``None`` -- "no evidence" -- never raise
    into custody logic and never fabricate an identity."""

    missing = tmp_path / "does-not-exist"
    plain = tmp_path / "plain-directory"
    plain.mkdir()

    live_reader = _worktree_head_reader(WorktreeGit())
    for reader in (_reviews_observe_head, _turns_observe_head, live_reader):
        assert reader(missing) is None
        assert reader(plain) is None


def test_verified_head_sha_refuses_a_plain_directory_nested_in_an_ancestor_repository(
    tmp_path: Path,
) -> None:
    """Sol correction c0ffab87 (C01): ``git rev-parse --verify HEAD`` alone
    discovers ANCESTOR repositories -- a plain directory with no ``.git``
    of its own, nested inside an unrelated ancestor repository, silently
    answers with that ancestor's HEAD. ``WorktreeGit.head_sha`` still has
    this property (other callers rely on it); ``verified_head_sha`` is
    the fail-closed replacement that additionally proves the discovered
    worktree root equals the exact path asked about."""

    ancestor = tmp_path / "ancestor-repo"
    ancestor_head = _real_commit(ancestor, message="ancestor repo commit")
    nested = ancestor / "src"
    nested.mkdir()

    git = WorktreeGit()
    # The vulnerability this correction closes: the plain (non-worktree)
    # ``head_sha`` is fooled into returning the ANCESTOR's HEAD.
    assert git.head_sha(nested) == ancestor_head

    with pytest.raises(GitError, match="is not the exact leased path"):
        git.verified_head_sha(nested)

    # The ancestor repository's own root, asked about directly, still
    # verifies cleanly -- this is a real, exact worktree root.
    assert git.verified_head_sha(ancestor) == ancestor_head


def test_default_observe_head_returns_none_for_a_nested_ancestor_repo_path(
    tmp_path: Path,
) -> None:
    """The same nested-ancestor-repository shape, through the actual
    ``observe_head`` seams every advance path uses: a plain replacement
    directory inside a parent repository whose HEAD equals the final sha
    must never satisfy the HEAD check -- it collapses to ``None``, "no
    evidence", exactly like a missing or genuinely non-git path."""

    ancestor = tmp_path / "ancestor-repo-2"
    _real_commit(ancestor, message="ancestor repo commit")
    nested = ancestor / "worktree-replacement"
    nested.mkdir()

    live_reader = _worktree_head_reader(WorktreeGit())
    for reader in (_reviews_observe_head, _turns_observe_head, live_reader):
        assert reader(nested) is None


def test_advance_submitted_candidate_refuses_for_a_nested_ancestor_repo_path(
    leases: WorktreeLeases, database: Database, tmp_path: Path
) -> None:
    """The exact live-incident shape (Sol correction c0ffab87): the
    leased worktree path was replaced by a plain directory nested inside
    an unrelated ancestor repository whose OWN HEAD happens to equal the
    proven final sha. The advance must refuse with zero writes -- the
    ancestor's HEAD is never accepted as evidence for the exact leased
    path."""

    ancestor = tmp_path / "ancestor-repo-3"
    initial = _real_commit(ancestor, message="submitted candidate")
    lease_id = register(leases, issue_id="ENG-435", path=str(ancestor / "nested"))
    _hand_over_to_sol(leases, lease_id, writer_ref="thr-1:1", sha=initial)
    final = _real_commit(ancestor, message="sol's bounded reviewer fix")

    nested = ancestor / "nested"
    nested.mkdir()
    # The ancestor repository's own HEAD now equals the proven final sha
    # -- exactly what a naive ``git rev-parse --verify HEAD`` probe
    # against the nested plain directory would report.
    assert _turns_observe_head(ancestor) == final

    before = _row_snapshot(database, lease_id)

    with pytest.raises(CleanupBlocked, match="observed HEAD"):
        leases.advance_submitted_candidate(
            lease_id,
            expected_writer_ref="thr-1:1",
            expected_submitted_sha=initial,
            final_sha=final,
            observed_head=_turns_observe_head(nested),
        )

    assert _row_snapshot(database, lease_id) == before


def test_advance_submitted_candidate_over_a_real_worktree_at_the_true_head_succeeds(
    leases: WorktreeLeases, database: Database, tmp_path: Path
) -> None:
    """A real git worktree whose HEAD genuinely IS the final sha advances
    cleanly when fed the real observed-HEAD reader."""

    repo = tmp_path / "lane-eng-431"
    initial = _real_commit(repo, message="submitted candidate")
    lease_id = register(leases, path=str(repo))
    _hand_over_to_sol(leases, lease_id, writer_ref="thr-1:1", sha=initial)

    final = _real_commit(repo, message="sol's bounded reviewer fix")

    advanced = leases.advance_submitted_candidate(
        lease_id,
        expected_writer_ref="thr-1:1",
        expected_submitted_sha=initial,
        final_sha=final,
        observed_head=_turns_observe_head(repo),
    )

    assert advanced.submitted_candidate_sha == final
    assert _turns_observe_head(repo) == final


def test_advance_submitted_candidate_refuses_when_the_real_head_moved_to_a_third_sha(
    leases: WorktreeLeases, database: Database, tmp_path: Path
) -> None:
    """The real worktree drifted PAST the proven final sha to a third,
    unaccounted-for commit -- the exact live-incident shape: the advance
    must refuse with zero writes rather than trust the candidate sha it
    is supposed to be proving."""

    repo = tmp_path / "lane-eng-432"
    initial = _real_commit(repo, message="submitted candidate")
    lease_id = register(leases, issue_id="ENG-432", path=str(repo))
    _hand_over_to_sol(leases, lease_id, writer_ref="thr-1:1", sha=initial)

    intended_final = _real_commit(repo, message="sol's bounded reviewer fix")
    _real_commit(repo, message="an unrelated third commit")  # drifted further
    before = _row_snapshot(database, lease_id)

    with pytest.raises(CleanupBlocked, match="observed HEAD"):
        leases.advance_submitted_candidate(
            lease_id,
            expected_writer_ref="thr-1:1",
            expected_submitted_sha=initial,
            final_sha=intended_final,
            observed_head=_turns_observe_head(repo),
        )

    assert _row_snapshot(database, lease_id) == before


def test_advance_submitted_candidate_refuses_for_a_missing_leased_path(
    leases: WorktreeLeases, database: Database, tmp_path: Path
) -> None:
    """A leased path that no longer exists (removed, never materialized,
    or simply unreadable) observes no HEAD at all -- ``None`` -- and the
    advance refuses with zero writes exactly as a genuine SHA mismatch
    does; a real git worktree is never assumed present."""

    repo = tmp_path / "lane-eng-433"
    initial = _real_commit(repo, message="submitted candidate")
    lease_id = register(leases, issue_id="ENG-433", path=str(repo))
    _hand_over_to_sol(leases, lease_id, writer_ref="thr-1:1", sha=initial)
    final = _real_commit(repo, message="sol's bounded reviewer fix")

    missing_path = tmp_path / "never-materialized"
    before = _row_snapshot(database, lease_id)

    with pytest.raises(CleanupBlocked, match="observed HEAD"):
        leases.advance_submitted_candidate(
            lease_id,
            expected_writer_ref="thr-1:1",
            expected_submitted_sha=initial,
            final_sha=final,
            observed_head=_turns_observe_head(missing_path),
        )

    assert _row_snapshot(database, lease_id) == before


def test_advance_submitted_candidate_over_a_real_worktree_retry_is_idempotent(
    leases: WorktreeLeases, database: Database, tmp_path: Path
) -> None:
    """A crash/retry replay of the identical, already-committed advance
    over the SAME real worktree is a zero-write no-op -- never a second
    advance, never a second journaled event."""

    repo = tmp_path / "lane-eng-434"
    initial = _real_commit(repo, message="submitted candidate")
    lease_id = register(leases, issue_id="ENG-434", path=str(repo))
    _hand_over_to_sol(leases, lease_id, writer_ref="thr-1:1", sha=initial)
    final = _real_commit(repo, message="sol's bounded reviewer fix")

    first = leases.advance_submitted_candidate(
        lease_id,
        expected_writer_ref="thr-1:1",
        expected_submitted_sha=initial,
        final_sha=final,
        observed_head=_turns_observe_head(repo),
    )
    after_first = _row_snapshot(database, lease_id)

    second = leases.advance_submitted_candidate(
        lease_id,
        expected_writer_ref="thr-1:1",
        expected_submitted_sha=initial,
        final_sha=final,
        observed_head=_turns_observe_head(repo),
    )

    assert first.submitted_candidate_sha == second.submitted_candidate_sha == final
    assert _row_snapshot(database, lease_id) == after_first
    assert (
        database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'worktree.submitted_candidate_advanced'"
        )
        == 1
    )


def test_checkpoint_accepts_a_numeric_leading_team_key(
    custodian: WorktreeCustodian, leases: WorktreeLeases
) -> None:
    """INFRA-346: the installed ``1ALL`` team's numeric-leading key must
    parse as a valid issue identifier through the same checkpoint path a
    letter-leading key uses."""

    lease_id = register(leases, issue_id="1ALL-3275")
    checkpoint = custodian.checkpoint(lease_id, "1ALL-3275")
    assert checkpoint.issue_id == "1ALL-3275"


# --- review-custody fence (INFRA-361) --------------------------------------


def _seed_review_custody(
    database: Database,
    *,
    issue_id: str = "ENG-431",
    event_id: str = "evt-custody-1",
    candidate_sha: str = SHA_A,
    wake_state: str | None = "delivered",
    verdict_state: str | None = "submitted",
) -> None:
    """The exact durable custody facts ``review_custody`` reads: a
    reviewer-holding wake and an unsettled submitted verdict."""

    stamp = NOW.isoformat()
    if wake_state is not None:
        database.execute(
            "INSERT INTO wake_deliveries(project_key, event_id, status, "
            "issue_id, candidate_sha, base_sha, branch, manifest_path, "
            "manifest_digest, manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, attempts, created_at, "
            "updated_at) VALUES ('demo', ?, 'FABLE_READY', ?, ?, ?, "
            "'feature/eng-431', ?, ?, 1, 1, 1, 1, 1, ?, 0, ?, ?)",
            (
                event_id,
                issue_id,
                candidate_sha,
                SHA_B,
                f"/tmp/{event_id}.json",
                "d" * 64,
                wake_state,
                stamp,
                stamp,
            ),
        )
    if verdict_state is not None:
        database.execute(
            "INSERT INTO submitted_verdicts(event_id, project_key, issue_id, "
            "candidate_sha, reviewed_thread_id, reviewed_generation, "
            "verdict_json, state, created_at, updated_at) "
            "VALUES (?, 'demo', ?, ?, 'thr_legacy', 1, '{}', ?, ?, ?)",
            (event_id, issue_id, candidate_sha, verdict_state, stamp, stamp),
        )


def test_cleanup_claim_refuses_while_the_issue_is_in_review_custody(
    database: Database, leases: WorktreeLeases
) -> None:
    """INFRA-361: authorizing lease reclamation while the issue's current
    candidate is still in review custody is exactly what stranded
    INFRA-284's correction. The claim refuses with zero writes."""

    lease_id = register(leases)
    leases.record_checkpoint(
        lease_id, checkpoint_id="cp-1", sha=SHA_A, message="wip"
    )
    _seed_review_custody(database)
    before = [
        dict(row)
        for row in database.execute(
            "SELECT * FROM worktree_leases ORDER BY rowid"
        ).fetchall()
    ]
    events_before = database.scalar("SELECT count(*) FROM events")

    with pytest.raises(CleanupBlocked) as excinfo:
        leases.claim_cleanup(lease_id, owner="custodian-1")

    assert "review_custody_active" in str(excinfo.value)
    assert "evt-custody-1" in str(excinfo.value)
    assert leases.get(lease_id).state == "checkpointed"
    assert [
        dict(row)
        for row in database.execute(
            "SELECT * FROM worktree_leases ORDER BY rowid"
        ).fetchall()
    ] == before
    assert database.scalar("SELECT count(*) FROM events") == events_before


def test_batch_cleanup_claim_refuses_wholly_when_one_lease_is_in_custody(
    database: Database, leases: WorktreeLeases
) -> None:
    """One lease under review custody refuses the WHOLE batch: the
    caller's transaction rolls every prior claim in the call back."""

    first = register(leases, issue_id="ENG-431", path=WORKTREE)
    second = register(
        leases,
        issue_id="ENG-500",
        path="/repo/.worktrees/eng-500",
        branch="feature/eng-500",
    )
    for lease_id in (first, second):
        leases.record_checkpoint(
            lease_id, checkpoint_id=f"cp-{lease_id}", sha=SHA_A, message="wip"
        )
    _seed_review_custody(database, issue_id="ENG-500", event_id="evt-custody-500")

    with pytest.raises(CleanupBlocked, match="review_custody_active"):
        leases.claim_cleanup_set([first, second], "custodian-1")

    assert leases.get(first).state == "checkpointed"
    assert leases.get(second).state == "checkpointed"


def test_cleanup_claim_proceeds_once_the_review_custody_is_released(
    database: Database, leases: WorktreeLeases
) -> None:
    """A terminal wake and a settled verdict hold nothing: the identical
    claim that refused now commits."""

    lease_id = register(leases)
    leases.record_checkpoint(
        lease_id, checkpoint_id="cp-1", sha=SHA_A, message="wip"
    )
    _seed_review_custody(database, wake_state="completed", verdict_state="settled")

    leases.claim_cleanup(lease_id, owner="custodian-1")

    assert leases.get(lease_id).state == "reclaiming"


# ---------------------------------------------------------------------------
# INFRA-298 slice B1: read-only inventory and keep-set decision.
# ---------------------------------------------------------------------------


def _insert_packet(
    database: Database,
    *,
    packet_id: str,
    worktree: str,
    state: str,
    issue_id: str = "ENG-431",
    project_key: str = "demo",
) -> None:
    stamp = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO subagent_packets("
            "packet_id, issue_id, project_key, cell_id, session_id, "
            "generation, model_tier, effort, allowed_files_json, worktree, "
            "depends_on_json, red_test, verification_json, invariants, "
            "resource_note, state, created_at, updated_at"
            ") VALUES (?, ?, ?, 'cell-1', 'sess-1', 1, 'sonnet', 'medium', "
            "'[]', ?, '[]', 'pytest -q', '[]', 'n/a', 'n/a', ?, ?, ?)",
            (packet_id, issue_id, project_key, worktree, state, stamp, stamp),
        )


def _leased_repo(
    leases: WorktreeLeases,
    fake_git: FakeGit,
    tmp_path: Path,
    *,
    name: str = "wt",
    issue_id: str = "ENG-431",
    branch: str = "feature/eng-431",
) -> tuple[str, Path]:
    """Register a lease at a REAL git repository under ``tmp_path`` and
    make it discoverable through ``fake_git.worktree_list`` -- the two
    facts :meth:`WorktreeCustodian.observe`'s exact-root proof (INFRA-298
    slice W1, P4) requires before it will trust any status/dirty read
    from the (fake) port."""

    real_path = tmp_path / name
    real_path.mkdir()
    _run_git(("init", "-q"), real_path)
    fake_git.worktree_paths.append(str(real_path))
    lease_id = register(
        leases, issue_id=issue_id, path=str(real_path), branch=branch
    )
    return lease_id, real_path


def test_inventory_keep_true_live_lease_for_clean_checkpointed_verified(
    leases: WorktreeLeases,
    custodian: WorktreeCustodian,
    fake_git: FakeGit,
    tmp_path: Path,
) -> None:
    """A clean, checkpointed, remote-verified lease with a plain fable
    writer has nothing else to report: 'live_lease' alone."""

    lease_id, real_path = _leased_repo(leases, fake_git, tmp_path)
    checkpointed_proof(custodian, lease_id)

    observations = leases.inventory(custodian=custodian)

    assert len(observations) == 1
    observation = observations[0]
    assert observation == ArtifactObservation(
        artifact_class="worktree",
        path=str(real_path),
        lease_id=lease_id,
        project_key="demo",
        issue_id="ENG-431",
        branch="feature/eng-431",
        state="checkpointed",
        writer_role="builder",
        writer_ref=None,
        submitted_candidate_sha=None,
        cleanup_owner=None,
        checkpointed=True,
        remote_verified=True,
        dirty=False,
        symlink=False,
        path_reuse=False,
        exists=True,
        size_bytes=None,
        pending_packets=0,
        review_pending=False,
        observed_at=NOW.isoformat(),
    )
    decision = keep_set_decision(observation)
    assert decision == KeepDecision(
        keep=True, reasons=("live_lease",), decided_at=NOW.isoformat()
    )


def test_inventory_keep_true_active_writer_and_review_pending_for_sol_handover(
    leases: WorktreeLeases,
    custodian: WorktreeCustodian,
    fake_git: FakeGit,
    tmp_path: Path,
) -> None:
    lease_id, _ = _leased_repo(leases, fake_git, tmp_path)
    checkpointed_proof(custodian, lease_id)
    _hand_over_to_sol(leases, lease_id, writer_ref="thr-1:1", sha=SHA_A)

    observations = leases.inventory(custodian=custodian)

    assert len(observations) == 1
    observation = observations[0]
    assert observation.writer_role == "reviewer"
    assert observation.writer_ref == "thr-1:1"
    assert observation.submitted_candidate_sha == SHA_A
    assert observation.checkpointed is True
    assert observation.remote_verified is True
    assert observation.dirty is False
    decision = keep_set_decision(observation)
    assert decision.keep is True
    assert decision.reasons == ("active_writer", "review_pending")


def test_inventory_keep_true_dirty_tree(
    leases: WorktreeLeases,
    custodian: WorktreeCustodian,
    fake_git: FakeGit,
    tmp_path: Path,
) -> None:
    """P3/P4 (correction 12af188c): the dirty-status probe runs
    directly against the REAL checkout (never through the injected
    ``GitPort``), so a dirty tree is genuinely dirtied on disk here,
    not simulated through ``fake_git.status``."""

    lease_id, real_path = _leased_repo(leases, fake_git, tmp_path)
    checkpointed_proof(custodian, lease_id)
    (real_path / "untracked.txt").write_text("x", encoding="utf-8")

    observations = leases.inventory(custodian=custodian)

    assert len(observations) == 1
    observation = observations[0]
    assert observation.dirty is True
    decision = keep_set_decision(observation)
    assert decision == KeepDecision(
        keep=True, reasons=("dirty",), decided_at=NOW.isoformat()
    )


def test_inventory_keep_true_pending_packet(
    leases: WorktreeLeases,
    custodian: WorktreeCustodian,
    fake_git: FakeGit,
    database: Database,
    tmp_path: Path,
) -> None:
    lease_id, real_path = _leased_repo(leases, fake_git, tmp_path)
    checkpointed_proof(custodian, lease_id)
    _insert_packet(
        database, packet_id="pkt-1", worktree=str(real_path), state="reserved"
    )

    observations = leases.inventory(custodian=custodian)

    assert len(observations) == 1
    observation = observations[0]
    assert observation.pending_packets == 1
    decision = keep_set_decision(observation)
    assert decision == KeepDecision(
        keep=True, reasons=("pending_packet",), decided_at=NOW.isoformat()
    )


def test_inventory_keep_true_cleanup_claimed(
    leases: WorktreeLeases,
    custodian: WorktreeCustodian,
    fake_git: FakeGit,
    tmp_path: Path,
) -> None:
    lease_id, _ = _leased_repo(leases, fake_git, tmp_path)
    checkpointed_proof(custodian, lease_id)
    leases.claim_cleanup(lease_id, owner="custodian-1")

    observations = leases.inventory(custodian=custodian)

    assert len(observations) == 1
    observation = observations[0]
    assert observation.state == "reclaiming"
    assert observation.cleanup_owner == "custodian-1"
    decision = keep_set_decision(observation)
    assert decision == KeepDecision(
        keep=True, reasons=("cleanup_claimed",), decided_at=NOW.isoformat()
    )


def test_inventory_keep_false_for_reclaimed_lease_whose_path_is_gone(
    leases: WorktreeLeases, custodian: WorktreeCustodian
) -> None:
    """WORKTREE is never materialized on disk by these fake-git tests, so
    a reclaimed lease naming it is durably gone."""

    lease_id = register(leases)
    checkpointed_proof(custodian, lease_id)
    leases.claim_cleanup(lease_id, owner="o1")
    leases.record_reclaimed(lease_id, owner="o1")

    observations = leases.inventory(custodian=custodian)

    assert len(observations) == 1
    observation = observations[0]
    assert observation.state == "reclaimed"
    assert observation.exists is False
    decision = keep_set_decision(observation)
    assert decision == KeepDecision(keep=False, reasons=(), decided_at=NOW.isoformat())


def test_inventory_keep_none_path_mismatch_for_reclaimed_lease_whose_path_survives(
    leases: WorktreeLeases,
    custodian: WorktreeCustodian,
    fake_git: FakeGit,
    tmp_path: Path,
) -> None:
    """A reclaimed lease whose path is durably STILL present on disk is an
    ambiguous mismatch between the record and reality -- never inferred
    safe, and never silently dropped."""

    lease_id, _ = _leased_repo(leases, fake_git, tmp_path, name="still-here")
    checkpointed_proof(custodian, lease_id)
    leases.claim_cleanup(lease_id, owner="o1")
    leases.record_reclaimed(lease_id, owner="o1")

    observations = leases.inventory(custodian=custodian)

    assert len(observations) == 1
    observation = observations[0]
    assert observation.state == "reclaimed"
    assert observation.exists is True
    decision = keep_set_decision(observation)
    assert decision == KeepDecision(
        keep=None, reasons=("path_mismatch",), decided_at=NOW.isoformat()
    )


def test_inventory_keep_none_symlink(
    leases: WorktreeLeases, custodian: WorktreeCustodian, tmp_path: Path
) -> None:
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real_dir)
    lease_id = register(leases, path=str(link))

    observations = leases.inventory(custodian=custodian)

    assert len(observations) == 1
    observation = observations[0]
    assert observation.lease_id == lease_id
    assert observation.symlink is True
    decision = keep_set_decision(observation)
    assert decision == KeepDecision(
        keep=None, reasons=("symlink",), decided_at=NOW.isoformat()
    )


def test_inventory_keep_none_missing_path_for_a_non_reclaimed_lease(
    leases: WorktreeLeases, custodian: WorktreeCustodian, tmp_path: Path
) -> None:
    missing = tmp_path / "never-created"
    lease_id = register(leases, path=str(missing))

    observations = leases.inventory(custodian=custodian)

    assert len(observations) == 1
    observation = observations[0]
    assert observation.lease_id == lease_id
    assert observation.exists is False
    decision = keep_set_decision(observation)
    assert decision == KeepDecision(
        keep=None, reasons=("missing_path",), decided_at=NOW.isoformat()
    )


def test_inventory_untracked_git_worktree_path(
    leases: WorktreeLeases, custodian: WorktreeCustodian, tmp_path: Path
) -> None:
    stray = tmp_path / "stray-worktree"
    stray.mkdir()
    _run_git(("init", "-q"), stray)

    observations = leases.inventory(
        custodian=custodian, git_worktrees=(str(stray),)
    )

    assert len(observations) == 1
    observation = observations[0]
    assert observation == ArtifactObservation(
        artifact_class="worktree",
        path=str(stray),
        lease_id=None,
        project_key=None,
        issue_id=None,
        branch=None,
        state="untracked",
        writer_role=None,
        writer_ref=None,
        submitted_candidate_sha=None,
        cleanup_owner=None,
        checkpointed=None,
        remote_verified=None,
        dirty=False,
        symlink=False,
        path_reuse=False,
        exists=True,
        size_bytes=None,
        pending_packets=0,
        review_pending=None,
        observed_at=NOW.isoformat(),
    )
    decision = keep_set_decision(observation)
    assert decision == KeepDecision(
        keep=True, reasons=("untracked_path",), decided_at=NOW.isoformat()
    )


def test_inventory_a_lease_named_path_is_never_reported_as_untracked(
    leases: WorktreeLeases, custodian: WorktreeCustodian
) -> None:
    lease_id = register(leases)
    checkpointed_proof(custodian, lease_id)

    observations = leases.inventory(
        custodian=custodian, git_worktrees=(WORKTREE, REPO)
    )

    states = {(observation.path, observation.state) for observation in observations}
    assert (WORKTREE, "checkpointed") in states
    assert (REPO, "untracked") in states
    assert len(observations) == 2


def test_inventory_review_pending_field_from_active_custody(
    leases: WorktreeLeases,
    custodian: WorktreeCustodian,
    fake_git: FakeGit,
    database: Database,
    tmp_path: Path,
) -> None:
    lease_id, _ = _leased_repo(leases, fake_git, tmp_path)
    checkpointed_proof(custodian, lease_id)
    _seed_review_custody(database)

    observations = leases.inventory(custodian=custodian)

    assert len(observations) == 1
    observation = observations[0]
    assert observation.review_pending is True
    assert observation.submitted_candidate_sha is None
    decision = keep_set_decision(observation)
    assert decision == KeepDecision(
        keep=True, reasons=("review_pending",), decided_at=NOW.isoformat()
    )


def test_inventory_without_custodian_not_inspected_unless_a_keep_true_rule_applies(
    leases: WorktreeLeases,
    custodian: WorktreeCustodian,
    database: Database,
    tmp_path: Path,
) -> None:
    """No custodian -> dirty stays unknown (``None``). With no other True
    reason, that is reported as 'not_inspected'. Adding ANY True reason
    (here: a pending packet) makes True win, and 'not_inspected' never
    appears alongside it."""

    real_path = tmp_path / "wt"
    real_path.mkdir()
    lease_id = register(leases, path=str(real_path))
    checkpointed_proof(custodian, lease_id)

    bare = leases.inventory()
    assert len(bare) == 1
    assert bare[0].dirty is None
    bare_decision = keep_set_decision(bare[0])
    assert bare_decision == KeepDecision(
        keep=None, reasons=("not_inspected",), decided_at=NOW.isoformat()
    )

    _insert_packet(
        database, packet_id="pkt-1", worktree=str(real_path), state="reserved"
    )
    masked = leases.inventory()
    assert len(masked) == 1
    assert masked[0].dirty is None
    masked_decision = keep_set_decision(masked[0])
    assert masked_decision == KeepDecision(
        keep=True, reasons=("pending_packet",), decided_at=NOW.isoformat()
    )
    assert "not_inspected" not in masked_decision.reasons


def test_inventory_never_writes(
    leases: WorktreeLeases,
    custodian: WorktreeCustodian,
    database: Database,
) -> None:
    lease_id = register(leases)
    checkpointed_proof(custodian, lease_id)
    _insert_packet(database, packet_id="pkt-1", worktree=WORKTREE, state="reserved")
    _seed_review_custody(database)

    def snapshot() -> dict[str, list[dict[str, object]]]:
        tables = (
            "worktree_leases",
            "subagent_packets",
            "wake_deliveries",
            "submitted_verdicts",
            "reviews",
            "events",
        )
        return {
            table: [
                dict(row)
                for row in database.execute(f"SELECT * FROM {table} ORDER BY rowid")
            ]
            for table in tables
        }

    before = snapshot()
    leases.inventory(custodian=custodian, measure_size=True)
    after = snapshot()

    assert before == after


def test_inventory_project_filter(leases: WorktreeLeases) -> None:
    lease_id = register(leases, issue_id="ENG-431", path=WORKTREE)
    other = leases.register(
        WorktreeLeaseInput(
            project_key="other-project",
            issue_id="ENG-999",
            repo_path="/repo2",
            path="/repo2/.worktrees/eng-999",
            branch="feature/eng-999",
            remote="origin",
        )
    )

    scoped = leases.inventory(project_key="demo")
    assert {observation.lease_id for observation in scoped} == {lease_id}

    everything = leases.inventory()
    assert {observation.lease_id for observation in everything} == {
        lease_id,
        other.lease_id,
    }


def test_inventory_measure_size_reports_bytes_for_a_small_tree_and_none_when_missing(
    leases: WorktreeLeases, custodian: WorktreeCustodian, tmp_path: Path
) -> None:
    real_path = tmp_path / "small-tree"
    real_path.mkdir()
    (real_path / "a.txt").write_bytes(b"x" * 10)
    (real_path / "b.txt").write_bytes(b"y" * 20)
    present_id = register(leases, issue_id="ENG-431", path=str(real_path))

    missing_path = tmp_path / "gone"
    missing_id = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="ENG-500",
            repo_path=REPO,
            path=str(missing_path),
            branch="feature/eng-500",
            remote="origin",
        )
    ).lease_id

    observations = {
        observation.lease_id: observation
        for observation in leases.inventory(custodian=custodian, measure_size=True)
    }

    assert observations[present_id].size_bytes == 30
    assert observations[missing_id].size_bytes is None

    unmeasured = {
        observation.lease_id: observation
        for observation in leases.inventory(custodian=custodian, measure_size=False)
    }
    assert unmeasured[present_id].size_bytes is None


def test_keep_set_decision_is_pure_and_deterministic() -> None:
    observation = ArtifactObservation(
        artifact_class="worktree",
        path=WORKTREE,
        lease_id="wt-1",
        project_key="demo",
        issue_id="ENG-431",
        branch="feature/eng-431",
        state="active",
        writer_role="fable",
        writer_ref=None,
        submitted_candidate_sha=None,
        cleanup_owner=None,
        checkpointed=False,
        remote_verified=False,
        dirty=False,
        symlink=False,
        path_reuse=False,
        exists=True,
        size_bytes=None,
        pending_packets=0,
        review_pending=False,
        observed_at=NOW.isoformat(),
    )

    first = keep_set_decision(observation)
    second = keep_set_decision(observation)

    assert first == second
    assert first == KeepDecision(
        keep=True, reasons=("unverified_checkpoint",), decided_at=NOW.isoformat()
    )


# ---------------------------------------------------------------------------
# INFRA-298 slice W1 (correction 4910ab66): the Merger's P3/P4/P5 packets.
# ---------------------------------------------------------------------------


def test_inventory_foreign_project_lease_is_never_synthesized_as_untracked(
    leases: WorktreeLeases,
) -> None:
    """P3: a path durably leased to project 'other', passed as one of
    'demo's OWN ``git_worktrees`` candidates, is never emitted as demo's
    synthetic 'untracked' artifact -- omitted by default, and surfaced
    under its EXACT owner only with ``include_foreign=True``."""

    other_path = "/repo2/.worktrees/eng-999"
    other_lease_id = leases.register(
        WorktreeLeaseInput(
            project_key="other",
            issue_id="ENG-999",
            repo_path="/repo2",
            path=other_path,
            branch="feature/eng-999",
            remote="origin",
        )
    ).lease_id
    demo_lease_id = register(leases, path=WORKTREE)

    scoped = leases.inventory(project_key="demo", git_worktrees=(other_path,))

    assert len(scoped) == 1
    assert scoped[0].lease_id == demo_lease_id
    assert not any(
        observation.path == other_path or observation.state == "untracked"
        for observation in scoped
    )

    with_foreign = leases.inventory(
        project_key="demo", git_worktrees=(other_path,), include_foreign=True
    )
    by_path = {observation.path: observation for observation in with_foreign}
    assert len(with_foreign) == 2
    foreign = by_path[other_path]
    assert foreign.lease_id == other_lease_id
    assert foreign.project_key == "other"
    assert foreign.state == "foreign_project_lease"
    assert foreign.issue_id == "ENG-999"


def test_inventory_unscoped_and_owner_scoped_keep_exact_lease_identity(
    leases: WorktreeLeases,
) -> None:
    """P3: the SAME path a foreign scope must omit is reported with its
    real, exact lease identity both unscoped and in its OWNER's own
    scope -- never lost, never a second identity invented for it."""

    other_path = "/repo2/.worktrees/eng-999"
    other_lease_id = leases.register(
        WorktreeLeaseInput(
            project_key="other",
            issue_id="ENG-999",
            repo_path="/repo2",
            path=other_path,
            branch="feature/eng-999",
            remote="origin",
        )
    ).lease_id
    demo_lease_id = register(leases, path=WORKTREE)

    unscoped = leases.inventory()
    assert {observation.lease_id for observation in unscoped} == {
        demo_lease_id,
        other_lease_id,
    }
    unscoped_other = {
        observation.lease_id: observation for observation in unscoped
    }[other_lease_id]
    assert unscoped_other.project_key == "other"
    assert unscoped_other.state == "active"

    owner_scoped = leases.inventory(project_key="other")
    assert len(owner_scoped) == 1
    assert owner_scoped[0].lease_id == other_lease_id
    assert owner_scoped[0].project_key == "other"
    assert owner_scoped[0].state == "active"


def test_inventory_pending_packets_counts_only_nonterminal_states(
    leases: WorktreeLeases, database: Database
) -> None:
    """P3/P2: 'planned', 'reserved' and 'returned' all still hold the
    packet's worktree and are counted; the terminal 'accepted',
    'rejected' and 'failed' rows are not."""

    register(leases, path=WORKTREE)
    for index, state in enumerate(
        ("planned", "reserved", "returned", "accepted", "rejected", "failed")
    ):
        _insert_packet(
            database, packet_id=f"pkt-{index}", worktree=WORKTREE, state=state
        )

    observations = leases.inventory()

    assert len(observations) == 1
    assert observations[0].pending_packets == 3


def test_inventory_snapshot_is_one_committed_cut_no_duplicate_identities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P3: a second connection registering a NEW lease at an
    as-yet-untracked path strictly BETWEEN this read's snapshot pin and
    its later reads is invisible to it -- one committed cut, and the
    untracked path is reported exactly once, never duplicated or
    reclassified mid-read."""

    db_path = tmp_path / "concurrent.db"
    reader_db = Database.open(db_path)
    writer_db = Database.open(db_path)
    try:
        ids = iter(f"wt-{n}" for n in range(1, 20))
        leases = WorktreeLeases(
            reader_db, EventStore(reader_db), now=lambda: NOW, ids=lambda: next(ids)
        )
        tracked_path = tmp_path / "tracked"
        tracked_path.mkdir()
        untracked_path = tmp_path / "concurrently-leased"
        untracked_path.mkdir()
        register(leases, path=str(tracked_path))

        writer_leases = WorktreeLeases(
            writer_db,
            EventStore(writer_db),
            now=lambda: NOW,
            ids=lambda: "wt-concurrent",
        )
        original = active_review_custody_in
        calls = {"count": 0}

        def _write_mid_read(*args: object, **kwargs: object) -> object:
            calls["count"] += 1
            if calls["count"] == 1:
                writer_leases.register(
                    WorktreeLeaseInput(
                        project_key="demo",
                        issue_id="ENG-777",
                        repo_path=REPO,
                        path=str(untracked_path),
                        branch="feature/eng-777",
                        remote="origin",
                    )
                )
            return original(*args, **kwargs)

        monkeypatch.setattr(
            "hermes_orchestrator.worktrees.active_review_custody_in",
            _write_mid_read,
        )

        observations = leases.inventory(git_worktrees=(str(untracked_path),))

        by_path = {observation.path: observation for observation in observations}
        assert len(observations) == 2
        assert by_path[str(untracked_path)].state == "untracked"
        assert by_path[str(untracked_path)].lease_id is None
        assert calls["count"] >= 1
    finally:
        reader_db.close()
        writer_db.close()


def test_observe_nested_ancestor_repo_reports_path_reuse_not_ancestor_status(
    leases: WorktreeLeases, registry: FakeRegistry, tmp_path: Path
) -> None:
    """P4: a leased checkout replaced by a plain directory NESTED inside
    an unrelated ancestor repository must never report that ancestor's
    (clean) status as its own -- identity UNKNOWN, 'path_reuse'."""

    ancestor = tmp_path / "ancestor-repo"
    _real_commit(ancestor, message="ancestor repo commit")
    nested = ancestor / "nested-replacement"
    nested.mkdir()

    real_git = WorktreeGit()
    custodian = WorktreeCustodian(leases, registry, real_git, now=lambda: NOW)
    lease_id = register(leases, path=str(nested))

    observations = leases.inventory(custodian=custodian)

    assert len(observations) == 1
    observation = observations[0]
    assert observation.lease_id == lease_id
    assert observation.path_reuse is True
    assert observation.dirty is None
    assert observation.symlink is False
    assert observation.exists is True
    decision = keep_set_decision(observation)
    assert decision == KeepDecision(
        keep=None, reasons=("path_reuse",), decided_at=NOW.isoformat()
    )


def test_observe_symlinks_are_always_unknown_never_keep_false(
    leases: WorktreeLeases, custodian: WorktreeCustodian, tmp_path: Path
) -> None:
    """P4: a lease beneath a SYMLINKED ANCESTOR, a live leaf symlink, and
    a RECLAIMED lease whose leftover leaf is a DANGLING symlink are all
    reported UNKNOWN (symlink=True, dirty=None) -- never ``keep=False``,
    the old bug's outcome for the reclaimed dangling-symlink case."""

    real_root = tmp_path / "real-root"
    real_root.mkdir()
    linked_ancestor = tmp_path / "linked-ancestor"
    linked_ancestor.symlink_to(real_root)
    beneath = str(linked_ancestor / "checkout")
    lease_beneath = register(leases, path=beneath, issue_id="ENG-500")

    target = tmp_path / "target"
    target.mkdir()
    live_link = tmp_path / "live-link"
    live_link.symlink_to(target)
    lease_live_link = register(leases, path=str(live_link), issue_id="ENG-501")

    ghost_target = tmp_path / "ghost-target"
    ghost_target.mkdir()
    dangling_link = tmp_path / "dangling-link"
    dangling_link.symlink_to(ghost_target)
    lease_dangling = register(leases, path=str(dangling_link), issue_id="ENG-502")
    checkpointed_proof(custodian, lease_dangling)
    leases.claim_cleanup(lease_dangling, owner="o1")
    leases.record_reclaimed(lease_dangling, owner="o1")
    ghost_target.rmdir()

    observations = {
        observation.lease_id: observation
        for observation in leases.inventory(custodian=custodian)
    }

    for lease_id in (lease_beneath, lease_live_link, lease_dangling):
        observation = observations[lease_id]
        assert observation.symlink is True, lease_id
        assert observation.dirty is None, lease_id
        decision = keep_set_decision(observation)
        assert decision.keep is None, lease_id
        assert decision.reasons == ("symlink",), lease_id


def test_inventory_real_worktree_git_writes_no_index_lock_or_row(
    leases: WorktreeLeases,
    registry: FakeRegistry,
    database: Database,
    tmp_path: Path,
) -> None:
    """P4: inventory through the REAL ``WorktreeGit`` on a checkout whose
    index would otherwise refresh creates or changes no ``index.lock``,
    no index mtime/size, no worktree file, no DB row, and no event -- and
    the ordinary exact clean/dirty results are unaffected."""

    repo = tmp_path / "real-clean-and-dirty"
    _real_commit(repo, message="first")
    real_git = WorktreeGit()
    custodian = WorktreeCustodian(leases, registry, real_git, now=lambda: NOW)
    lease_id = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="ENG-431",
            repo_path=str(repo),
            path=str(repo),
            branch="master",
            remote="origin",
        )
    ).lease_id

    git_dir = repo / ".git"
    index_path = git_dir / "index"
    index_before = index_path.stat() if index_path.exists() else None
    git_dir_listing_before = sorted(p.name for p in git_dir.iterdir())

    def snapshot_db() -> dict[str, list[dict[str, object]]]:
        return {
            table: [
                dict(row)
                for row in database.execute(f"SELECT * FROM {table} ORDER BY rowid")
            ]
            for table in ("worktree_leases", "subagent_packets", "events")
        }

    before_db = snapshot_db()

    observations = leases.inventory(custodian=custodian)

    assert len(observations) == 1
    assert observations[0].lease_id == lease_id
    assert observations[0].path_reuse is False
    assert observations[0].dirty is False

    git_dir_listing_after = sorted(p.name for p in git_dir.iterdir())
    assert git_dir_listing_after == git_dir_listing_before
    assert not (git_dir / "index.lock").exists()
    if index_before is not None:
        index_after = index_path.stat()
        assert index_after.st_mtime_ns == index_before.st_mtime_ns
        assert index_after.st_size == index_before.st_size

    after_db = snapshot_db()
    assert after_db == before_db

    (repo / "untracked.txt").write_text("x", encoding="utf-8")
    dirty_observations = leases.inventory(custodian=custodian)
    assert dirty_observations[0].dirty is True


def test_measure_worktree_size_budget_exceeded_returns_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P5: more than the budget of empty directories -> ``None``, never
    a partial count -- the budget counts directories, not files alone."""

    monkeypatch.setattr(
        "hermes_orchestrator.worktrees._MAX_SIZE_MEASURE_FILES", 5
    )
    root = tmp_path / "big"
    root.mkdir()
    for index in range(10):
        (root / f"dir-{index}").mkdir()

    assert _measure_worktree_size(root) is None


def test_measure_worktree_size_skips_symlinks_and_git_control_metadata(
    tmp_path: Path,
) -> None:
    """P5: a root symlink, a directory symlink, a file symlink -- all to
    an EXTERNAL tree -- and a linked-worktree ``.git`` FILE are all
    excluded: neither counted nor traversed."""

    external = tmp_path / "external"
    external.mkdir()
    (external / "big.bin").write_bytes(b"z" * 999)

    root_link = tmp_path / "root-link"
    root_link.symlink_to(external)
    assert _measure_worktree_size(root_link) is None

    root = tmp_path / "wt"
    root.mkdir()
    (root / "a.txt").write_bytes(b"x" * 10)
    (root / "dir-link").symlink_to(external)
    (root / "file-link").symlink_to(external / "big.bin")
    (root / ".git").write_text(
        "gitdir: /elsewhere/.git/worktrees/wt\n", encoding="utf-8"
    )

    assert _measure_worktree_size(root) == 10


def test_measure_worktree_size_injected_failures_return_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P5: a scandir-open failure and a per-entry stat failure both
    report ``None``, never a partial integer."""

    root = tmp_path / "wt"
    root.mkdir()
    (root / "a.txt").write_bytes(b"x" * 5)

    def _boom_scandir(path: object) -> object:
        raise OSError("scandir boom")

    monkeypatch.setattr("os.scandir", _boom_scandir)
    assert _measure_worktree_size(root) is None
    monkeypatch.undo()

    class _FailingStatEntry:
        name = "broken"
        path = str(root / "broken")

        def stat(self, *, follow_symlinks: bool = True) -> object:
            raise OSError("stat boom")

    class _FailingStatScandir:
        def __enter__(self) -> Iterator[_FailingStatEntry]:
            return iter([_FailingStatEntry()])

        def __exit__(self, *exc_info: object) -> bool:
            return False

    monkeypatch.setattr(
        "os.scandir", lambda path: _FailingStatScandir()
    )
    assert _measure_worktree_size(root) is None


def test_measure_worktree_size_small_tree_exact_bytes_no_mutation(
    tmp_path: Path,
) -> None:
    """P5: a small real tree measures exact bytes, and the walk itself
    leaves an identical filesystem snapshot behind."""

    root = tmp_path / "wt"
    root.mkdir()
    (root / "a.txt").write_bytes(b"x" * 10)
    sub = root / "sub"
    sub.mkdir()
    (sub / "b.txt").write_bytes(b"y" * 20)

    def snapshot() -> dict[str, object]:
        return {
            str(entry.relative_to(root)): (
                "dir" if entry.is_dir() else entry.stat().st_size
            )
            for entry in sorted(root.rglob("*"))
        }

    before = snapshot()
    assert _measure_worktree_size(root) == 30
    after = snapshot()
    assert after == before


def test_read_only_dirty_env_is_per_call_never_global_under_concurrency(
    leases: WorktreeLeases, registry: FakeRegistry, tmp_path: Path
) -> None:
    """P3 (Merger correction 12af188c): two overlapping dirty-status
    observations, synchronized with a barrier so BOTH are genuinely
    in-flight at once, must each see ``GIT_OPTIONAL_LOCKS=0`` in THEIR
    OWN ``env`` argument -- never leaked from or to the other -- and
    process-global ``os.environ`` must stay byte-for-byte unchanged
    throughout and afterwards. The old env-mutation implementation
    could race exactly this: the second call could observe the first's
    overlay mid-flight, or leave ``GIT_OPTIONAL_LOCKS=0`` durably set on
    a process that started with it absent. A genuinely concurrent,
    UNRELATED git evidence read (``_git_show_toplevel``, with its own
    independently-built env) running alongside is unaffected."""

    assert "GIT_OPTIONAL_LOCKS" not in os.environ
    before_environ = dict(os.environ)

    barrier = threading.Barrier(2)
    seen_envs: list[dict[str, str]] = []
    observed_leak: list[bool] = []
    seen_lock = threading.Lock()

    class _BarrierRunner:
        def run(
            self, args: tuple[str, ...], cwd: Path, *, env: Mapping[str, str]
        ) -> GitEvidenceResult:
            # Force both threads to be inside this call SIMULTANEOUSLY --
            # exactly the window the old os.environ overlay raced.
            barrier.wait(timeout=5.0)
            with seen_lock:
                seen_envs.append(dict(env))
                observed_leak.append("GIT_OPTIONAL_LOCKS" in os.environ)
            barrier.wait(timeout=5.0)
            return GitEvidenceResult(returncode=0, stdout="", stderr="")

    custodian = WorktreeCustodian(
        leases,
        registry,
        FakeGit(),
        now=lambda: NOW,
        evidence_runner=_BarrierRunner(),
    )

    results: dict[int, bool | None] = {}

    def _observe(index: int) -> None:
        results[index] = custodian._read_only_dirty(tmp_path / f"p{index}")

    # An unrelated, genuinely concurrent git evidence read -- its OWN
    # independently-built env, through the completely separate
    # ``_git_show_toplevel`` probe -- runs alongside the barrier-synced
    # pair, never blocked or perturbed by it.
    real_repo = tmp_path / "unrelated-real-repo"
    real_repo.mkdir()
    subprocess.run(("git", "init", "-q"), cwd=real_repo, check=True)
    unrelated_result: dict[str, str | None] = {}

    def _unrelated() -> None:
        unrelated_result["toplevel"] = _git_show_toplevel(real_repo)

    threads = [
        threading.Thread(target=_observe, args=(0,)),
        threading.Thread(target=_observe, args=(1,)),
        threading.Thread(target=_unrelated),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5.0)

    assert len(seen_envs) == 2
    for env in seen_envs:
        assert env.get("GIT_OPTIONAL_LOCKS") == "0"
    # Neither barrier-synced call ever observed an overlay leaked into
    # process-global os.environ -- there is none there to observe, by
    # construction (the env lives only in the local dict passed as an
    # argument).
    assert observed_leak == [False, False]
    assert results == {0: False, 1: False}

    assert unrelated_result["toplevel"] is not None
    assert os.path.normpath(unrelated_result["toplevel"]) == os.path.normpath(
        str(real_repo)
    )

    assert dict(os.environ) == before_environ


def test_observe_symlinked_ancestor_never_touches_leaf_and_exists_is_unknown(
    leases: WorktreeLeases,
    custodian: WorktreeCustodian,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Merger correction 10d9a51d (P1): a symlinked ancestor must
    short-circuit ``_lstat_entry_and_ancestors`` IMMEDIATELY -- the leaf
    is never ``lstat``'d through it at all, and its existence is
    reported ``None`` (unknown), never inferred from a read that never
    happened. The prior version ``break``'d out of the ancestor loop
    but still fell through to ``os.lstat(leaf)``, which silently
    traverses every symlinked ancestor to reach it."""

    external = tmp_path / "external-target"
    external.mkdir()
    (external / "leaf-marker").write_text("x", encoding="utf-8")
    linked_ancestor = tmp_path / "linked-ancestor"
    linked_ancestor.symlink_to(external)
    leaf = linked_ancestor / "checkout"
    lease_id = register(leases, path=str(leaf), issue_id="ENG-600")

    real_lstat = os.lstat
    calls: list[str] = []

    def _recording_lstat(path: object, *args: object, **kwargs: object) -> object:
        calls.append(os.fspath(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr("os.lstat", _recording_lstat)

    observations = {
        observation.lease_id: observation
        for observation in leases.inventory(custodian=custodian)
    }
    observation = observations[lease_id]

    assert observation.symlink is True
    assert observation.exists is None
    assert observation.dirty is None
    decision = keep_set_decision(observation)
    assert decision == KeepDecision(
        keep=None, reasons=("symlink",), decided_at=NOW.isoformat()
    )

    # The leaf itself -- and anything beneath the symlinked ancestor --
    # was NEVER lstat'd, through this check or otherwise.
    normalized_leaf = os.path.normpath(str(leaf))
    normalized_ancestor = os.path.normpath(str(linked_ancestor))
    assert normalized_leaf not in calls
    for recorded in calls:
        assert not recorded.startswith(normalized_ancestor + os.sep), recorded
    # The ancestor symlink itself WAS (correctly) inspected.
    assert normalized_ancestor in calls


# -- INFRA-386: cleanup request queue, obligations, automatic reclaim -----

MERGE_SHA = "c" * 40
ISSUE = "ENG-431"
FEATURE_BRANCH = "feature/eng-431"


@dataclass
class FakeArchive:
    """A recovery-archive port that records every call and returns a fixed
    receipt (the real ``git bundle`` port is sibling S1b's)."""

    calls: list[tuple[str, str, str]] = field(default_factory=list)
    error: Exception | None = None
    # INFRA-386 F3: the pre-removal re-verification the port now
    # answers; ``verify_result`` False simulates an archive that no
    # longer hashes as journaled.
    verify_calls: list[ArchiveReceipt] = field(default_factory=list)
    verify_result: bool = True
    digest: str = "sha256:" + "d" * 64

    def archive(self, lease, path: Path, head_sha: str) -> ArchiveReceipt:
        self.calls.append((lease.lease_id, str(path), head_sha))
        if self.error is not None:
            raise self.error
        return ArchiveReceipt(
            path=f"/archives/{lease.lease_id}-{head_sha[:12]}.bundle",
            digest=self.digest,
        )

    def archive_committed(
        self, lease, repo_path: Path, head_sha: str
    ) -> ArchiveReceipt:
        return self.archive(lease, repo_path, head_sha)

    def verify(self, receipt: ArchiveReceipt) -> bool:
        self.verify_calls.append(receipt)
        return self.verify_result


def _auto_custodian(
    leases: WorktreeLeases,
    fake_git: FakeGit,
    registry: FakeRegistry,
    *,
    archive: FakeArchive | None = None,
    sleeps: list[float] | None = None,
) -> WorktreeCustodian:
    owners = iter(f"owner-{n}" for n in range(1, 20))
    return WorktreeCustodian(
        leases,
        registry,
        fake_git,
        now=lambda: NOW,
        ids=lambda: next(owners),
        recovery_archive=archive,
        sleep=(lambda seconds: None) if sleeps is None else sleeps.append,
        # INFRA-432 folded in: the live-process gate is now one of the
        # obligations this custodian resolves, so it gets the same fake
        # listing every other port here gets.
        processes=registry.scan,
    )


def _lease_row(database: Database, lease_id: str) -> dict:
    row = database.execute(
        "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
    ).fetchone()
    assert row is not None
    return dict(row)


def _events(database: Database, lease_id: str) -> list[tuple[str, dict]]:
    return [
        (str(row["event_type"]), json.loads(str(row["payload_json"])))
        for row in database.execute(
            "SELECT event_type, payload_json FROM events WHERE aggregate_id = ? "
            "ORDER BY sequence",
            (lease_id,),
        ).fetchall()
    ]


def _all_event_count(database: Database) -> int:
    return int(database.scalar("SELECT count(*) FROM events"))


def _requested(leases: WorktreeLeases, **kwargs) -> str:
    lease_id = register(leases, **kwargs)
    issue_id = kwargs.get("issue_id", ISSUE)
    assert leases.request_cleanup("demo", issue_id, reason="issue_completed") == (
        lease_id,
    )
    return lease_id


def _seed_merged_review(
    database: Database, *, reviewed_sha: str = SHA_A, event_id: str = "wake-1"
) -> None:
    stamp = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
            "repository, branch, pr_number, reviewed_sha, state, merge_sha, "
            "reason, projection_json, created_at, updated_at) VALUES "
            "(?, 'demo', ?, ?, 'org/repo', ?, 7, ?, 'merged', ?, NULL, NULL, ?, ?)",
            (
                f"review:demo:{event_id}",
                ISSUE,
                event_id,
                FEATURE_BRANCH,
                reviewed_sha,
                MERGE_SHA,
                stamp,
                stamp,
            ),
        )


def _insert(database: Database, sql: str, params: tuple = ()) -> None:
    with database.transaction() as connection:
        connection.execute(sql, params)


def _seed_process(database, leases, registry, lease_id) -> str:
    registry.leases.append(FakeProcessLease("proc-1", f"{WORKTREE}/src"))
    return "proc-1"


def _seed_live_process(database, leases, registry, lease_id) -> str:
    # INFRA-432, folded into this list: a RUNNING process nobody
    # registered as a lease, executing the checkout's own interpreter --
    # the incident itself. Before the fold the automatic attempt could
    # not see it at all; it is now one more obligation, so the deferral
    # is recorded durably instead of only printed.
    registry.processes.append(TEST_RUNNER)
    return str(TEST_RUNNER.pid)


def _seed_cleanup_claim(database, leases, registry, lease_id) -> str:
    _insert(
        database,
        "UPDATE worktree_leases SET cleanup_owner = 'other-owner', "
        "cleanup_claimed_at = ? WHERE lease_id = ?",
        (NOW.isoformat(), lease_id),
    )
    return "other-owner"


def _seed_relocation_claim(database, leases, registry, lease_id) -> str:
    # INFRA-385 correction packet 3: the relocation reserves the lane on
    # the EXISTING ``cleanup_owner`` boundary with a ``relocate:<id>``
    # owner and the shared claim TTL, so to this custodian it is the
    # ordinary ``cleanup_claimed`` obligation -- never a kind of its own.
    # Seeded raw exactly as phase 1's compare-and-set leaves the row
    # (``tests/test_worktree_relocation.py`` drives the real service end
    # to end against this same custodian).
    owner = RELOCATION_OWNER_PREFIX + "reloc-1"
    _insert(
        database,
        "UPDATE worktree_leases SET cleanup_owner = ?, "
        "cleanup_claimed_at = ? WHERE lease_id = ?",
        (owner, NOW.isoformat(), lease_id),
    )
    return owner


def _seed_sol_writer(database, leases, registry, lease_id) -> str:
    _insert(
        database,
        "UPDATE worktree_leases SET writer_role = 'sol', writer_ref = 'thread-sol' "
        "WHERE lease_id = ?",
        (lease_id,),
    )
    return "sol"


def _seed_review_pending(database, leases, registry, lease_id) -> str:
    _insert(
        database,
        "UPDATE worktree_leases SET submitted_candidate_sha = ? WHERE lease_id = ?",
        (SHA_A, lease_id),
    )
    stamp = NOW.isoformat()
    _insert(
        database,
        "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
        "repository, branch, pr_number, reviewed_sha, state, merge_sha, reason, "
        "projection_json, created_at, updated_at) VALUES "
        "('review:demo:wake-9', 'demo', ?, 'wake-9', 'org/repo', ?, 7, ?, "
        "'approved', NULL, NULL, NULL, ?, ?)",
        (ISSUE, FEATURE_BRANCH, SHA_A, stamp, stamp),
    )
    return SHA_A


def _seed_verdict_custody(database, leases, registry, lease_id) -> str:
    stamp = NOW.isoformat()
    _insert(
        database,
        "INSERT INTO submitted_verdicts(event_id, project_key, issue_id, "
        "candidate_sha, reviewed_thread_id, reviewed_generation, verdict_json, "
        "state, result_json, created_at, updated_at) VALUES "
        "('wake-5', 'demo', ?, ?, 'thread-sol', 1, '{}', 'submitted', NULL, ?, ?)",
        (ISSUE, SHA_B, stamp, stamp),
    )
    return "wake-5"


def _seed_wake_pending(database, leases, registry, lease_id) -> str:
    stamp = NOW.isoformat()
    _insert(
        database,
        "INSERT INTO wake_deliveries(project_key, event_id, status, issue_id, "
        "candidate_sha, base_sha, branch, manifest_path, manifest_digest, "
        "manifest_device, manifest_inode, manifest_size, manifest_mtime_ns, "
        "manifest_mode, state, attempts, created_at, updated_at) VALUES "
        "('demo', 'wake-2', 'candidate', ?, ?, ?, ?, '/m.json', 'digest', 1, 1, "
        "1, 1, 33188, 'pending', 0, ?, ?)",
        (ISSUE, SHA_A, SHA_B, FEATURE_BRANCH, stamp, stamp),
    )
    return "wake-2"


def _seed_review_open(database, leases, registry, lease_id) -> str:
    stamp = NOW.isoformat()
    _insert(
        database,
        "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
        "repository, branch, pr_number, reviewed_sha, state, merge_sha, reason, "
        "projection_json, created_at, updated_at) VALUES "
        "('review:demo:wake-3', 'demo', ?, 'wake-3', 'org/repo', ?, 7, ?, "
        "'approved', NULL, NULL, NULL, ?, ?)",
        (ISSUE, FEATURE_BRANCH, SHA_B, stamp, stamp),
    )
    return "review:demo:wake-3"


def _seed_acceptance_pending(database, leases, registry, lease_id) -> str:
    stamp = NOW.isoformat()
    _insert(
        database,
        "INSERT INTO acceptance_gates(issue_id, instruction_id, predicates_json, "
        "state, evidence_json, created_at, updated_at) VALUES "
        "(?, 'instr-1', '[]', 'pending', NULL, ?, ?)",
        (ISSUE, stamp, stamp),
    )
    return ISSUE


def _seed_correction_pending(database, leases, registry, lease_id) -> str:
    # INFRA-596: the same schema-shaped row (a real canonical packet, as
    # every production delivery writes) the done-issue resolver needs.
    _seed_correction_pending_for_issue(database, issue_id=ISSUE, correction_id="corr-1")
    return "corr-1"


def _seed_assignment_live(database, leases, registry, lease_id) -> str:
    _publish_assignment(database, "asg-1", ISSUE)
    return "asg-1"


def _seed_claim_active(database, leases, registry, lease_id) -> str:
    stamp = NOW.isoformat()
    _insert(
        database,
        "INSERT INTO work_claims(claim_id, project_key, issue_id, cell_id, role, "
        "child_lane, state, opened_at, closed_at, closed_reason, updated_at) "
        "VALUES ('wc-1', 'demo', ?, 'cell-1', 'development', '', 'active', ?, "
        "NULL, NULL, ?)",
        (ISSUE, stamp, stamp),
    )
    return "wc-1"


def _insert_reserved_packet(
    database: Database, packet_id: str, *, worktree: str, tool_use_id: str | None
) -> None:
    stamp = NOW.isoformat()
    _insert(
        database,
        "INSERT INTO subagent_packets(packet_id, issue_id, project_key, cell_id, "
        "session_id, generation, model_tier, effort, allowed_files_json, "
        "worktree, depends_on_json, red_test, verification_json, invariants, "
        "resource_note, state, evidence_json, tool_use_id, created_at, "
        "updated_at) VALUES (?, ?, 'demo', 'cell-1', ?, 1, 'sonnet', 'low', "
        "'[]', ?, '[]', 'tests/test_x.py', '[]', 'none', 'none', 'reserved', "
        "NULL, ?, ?, ?)",
        (packet_id, ISSUE, OWNER_SESSION, worktree, tool_use_id, stamp, stamp),
    )


def _seed_packet_pending(database, leases, registry, lease_id) -> str:
    _insert_reserved_packet(
        database, "pkt-1", worktree=f"{WORKTREE}/child", tool_use_id=None
    )
    return "pkt-1"


def _seed_child_started(database, leases, registry, lease_id) -> str:
    _insert_reserved_packet(
        database, "pkt-2", worktree="/repo/.worktrees/child-2", tool_use_id="toolu_2"
    )
    _insert(
        database,
        "INSERT INTO lead_children(session_id, child_id, execution, state, "
        "started_at, completed_at, tool_use_id, stop_observed) VALUES "
        "(?, 'child-2', 1, 'started', ?, NULL, 'toolu_2', 1)",
        (OWNER_SESSION, NOW.isoformat()),
    )
    return f"{OWNER_SESSION}/child-2"


def _seed_work_node_active(database, leases, registry, lease_id) -> str:
    stamp = NOW.isoformat()
    _insert(
        database,
        "INSERT INTO work_nodes(node_id, schema_version, project_key, kind, "
        "issue_id, title, deliverable, authorized, optional, state, owner_role, "
        "claims_json, parked_reason, created_at, updated_at) VALUES "
        "('node-1', 1, 'demo', 'roadmap', NULL, 'Node', NULL, 1, 0, 'running', "
        "NULL, '[]', NULL, ?, ?)",
        (stamp, stamp),
    )
    _insert(
        database,
        "INSERT INTO work_node_bindings(node_id, execution_node, completion_json, "
        "revision, updated_at, scope_hash) VALUES "
        "('node-1', ?, '{}', 1, ?, 'scope')",
        (f"issue:{ISSUE}", stamp),
    )
    return "node-1"


def _seed_ci_repair_wake(database, leases, registry, lease_id) -> str:
    stamp = NOW.isoformat()
    _insert(
        database,
        "INSERT INTO ci_repair_wakes(project_key, merge_sha, repository, "
        "pr_number, candidate_branch, candidate_sha, packet_json, state, "
        "attempts, created_at, updated_at) VALUES "
        "('demo', ?, 'org/repo', 7, ?, ?, '{}', 'pending', 0, ?, ?)",
        (MERGE_SHA, FEATURE_BRANCH, SHA_A, stamp, stamp),
    )
    return MERGE_SHA


def _seed_ci_repair_custody(database, leases, registry, lease_id) -> str:
    stamp = NOW.isoformat()
    _insert(
        database,
        "INSERT INTO ci_repair_custody(project_key, custody_id, repository, "
        "pr_number, branch, base_branch, head_sha, aggregate_pr_number, "
        "aggregate_designation_revision, origin_merge_sha, "
        "unresolved_merge_sha, lineage_chain_json, state, merger_thread_id, "
        "merger_generation, bound_at, bound_by, updated_at) VALUES "
        "('demo', 'cust-1', 'org/repo', 9, ?, 'main', ?, 8, 1, ?, ?, '[]', "
        "'accepting', 'thread-sol', 1, ?, 'merger', ?)",
        (FEATURE_BRANCH, SHA_A, MERGE_SHA, MERGE_SHA, stamp, stamp),
    )
    return "cust-1"


OBLIGATION_SEEDS = [
    ("process_active", _seed_process),
    ("live_process", _seed_live_process),
    ("cleanup_claimed", _seed_cleanup_claim),
    ("cleanup_claimed", _seed_relocation_claim),
    ("sol_writer", _seed_sol_writer),
    ("review_pending", _seed_review_pending),
    ("review_custody", _seed_verdict_custody),
    ("wake_pending", _seed_wake_pending),
    ("review_open", _seed_review_open),
    ("acceptance_pending", _seed_acceptance_pending),
    ("correction_pending", _seed_correction_pending),
    ("assignment_live", _seed_assignment_live),
    ("claim_active", _seed_claim_active),
    ("packet_pending", _seed_packet_pending),
    ("child_started", _seed_child_started),
    ("work_node_active", _seed_work_node_active),
    ("ci_repair_wake", _seed_ci_repair_wake),
    ("ci_repair_custody", _seed_ci_repair_custody),
]


def test_request_cleanup_marks_live_leases_once_and_journals(
    leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    before = _lease_row(database, lease_id)

    assert leases.request_cleanup("demo", ISSUE, reason="issue_completed") == (
        lease_id,
    )

    after = _lease_row(database, lease_id)
    assert after == {
        **before,
        "cleanup_requested_at": NOW.isoformat(),
        "cleanup_reason": "issue_completed",
        "updated_at": NOW.isoformat(),
    }
    assert after["cleanup_attempts"] == 0
    assert after["cleanup_last_reason"] is None
    assert after["cleanup_next_after"] is None
    assert _events(database, lease_id) == [
        (
            "worktree.registered",
            {
                "project_key": "demo",
                "issue_id": ISSUE,
                "path": WORKTREE,
                "worktree_identity": text_worktree_identity(WORKTREE),
                "branch": FEATURE_BRANCH,
                "remote": "origin",
            },
        ),
        (
            "worktree.cleanup_requested",
            {
                "project_key": "demo",
                "issue_id": ISSUE,
                "path": WORKTREE,
                "reason": "issue_completed",
            },
        ),
    ]
    total = _all_event_count(database)

    # Replay: the identical input is a zero-write no-op.
    assert leases.request_cleanup("demo", ISSUE, reason="issue_completed") == ()
    assert leases.request_cleanup("demo", ISSUE, reason="another_reason") == ()
    assert _lease_row(database, lease_id) == after
    assert _all_event_count(database) == total


def test_request_cleanup_never_touches_reclaiming_or_reclaimed_leases(
    custodian: WorktreeCustodian, leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    custodian.reclaim(lease_id, proof)
    assert leases.get(lease_id).state == "reclaimed"
    total = _all_event_count(database)

    assert leases.request_cleanup("demo", ISSUE, reason="issue_completed") == ()

    assert _lease_row(database, lease_id)["cleanup_requested_at"] is None
    assert _all_event_count(database) == total


def test_request_cleanup_in_rolls_back_with_the_callers_transaction(
    leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    before = _lease_row(database, lease_id)
    total = _all_event_count(database)

    with pytest.raises(FakeCrash), database.transaction() as connection:
        assert leases.request_cleanup_in(
            connection, "demo", ISSUE, reason="issue_completed"
        ) == (lease_id,)
        raise FakeCrash("caller failed after the request")

    assert _lease_row(database, lease_id) == before
    assert _all_event_count(database) == total


def test_request_cleanup_for_lease_targets_one_exact_lease(
    leases: WorktreeLeases, database: Database
) -> None:
    first = register(leases)
    second = register(
        leases, issue_id="ENG-432", path="/repo/.worktrees/eng-432",
        branch="feature/eng-432",
    )

    with database.transaction() as connection:
        assert leases.request_cleanup_for_lease_in(
            connection, second, reason="child_integrated"
        )
        assert not leases.request_cleanup_for_lease_in(
            connection, second, reason="child_integrated"
        )
        assert not leases.request_cleanup_for_lease_in(
            connection, "wt-missing", reason="child_integrated"
        )

    assert _lease_row(database, first)["cleanup_requested_at"] is None
    row = _lease_row(database, second)
    assert row["cleanup_requested_at"] == NOW.isoformat()
    assert row["cleanup_reason"] == "child_integrated"
    assert _events(database, second)[-1] == (
        "worktree.cleanup_requested",
        {
            "project_key": "demo",
            "issue_id": "ENG-432",
            "path": "/repo/.worktrees/eng-432",
            "reason": "child_integrated",
        },
    )
    assert [kind for kind, _ in _events(database, first)] == ["worktree.registered"]


@pytest.mark.parametrize(
    ("kind", "seed"),
    OBLIGATION_SEEDS,
    ids=[seed.__name__.removeprefix("_seed_") for _, seed in OBLIGATION_SEEDS],
)
def test_reclaim_requested_defers_on_each_obligation_with_zero_other_writes(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
    kind: str,
    seed,
) -> None:
    lease_id = _requested(leases)
    _seed_merged_review(database)  # retention would be available; never reached
    identity = seed(database, leases, registry, lease_id)
    before = _lease_row(database, lease_id)
    events_before = _events(database, lease_id)
    total = _all_event_count(database)
    custodian = _auto_custodian(leases, fake_git, registry)

    obligations = custodian.resolve_obligations(leases.get(lease_id))
    assert obligations[0].kind == kind
    assert obligations[0].identity == identity

    result = custodian.reclaim_requested("demo", integration_branch="main")

    expected_reason = f"{kind}:{identity}"
    next_after = (NOW + timedelta(minutes=1)).isoformat()
    assert result == {
        "reclaimed": [],
        "deferred": [
            {
                "lease_id": lease_id,
                "issue_id": ISSUE,
                "path": WORKTREE,
                "reason": expected_reason,
                "next_after": next_after,
            }
        ],
        "archived": [],
    }
    after = _lease_row(database, lease_id)
    assert after == {
        **before,
        "cleanup_attempts": 1,
        "cleanup_last_reason": expected_reason,
        "cleanup_next_after": next_after,
        "updated_at": NOW.isoformat(),
    }
    assert _events(database, lease_id) == [
        *events_before,
        (
            "worktree.cleanup_deferred",
            {
                "path": WORKTREE,
                "reason": expected_reason,
                "attempts": 1,
                "next_after": next_after,
            },
        ),
    ]
    assert _all_event_count(database) == total + 1
    assert fake_git.commands == []
    assert registry.stop_calls == []


def test_admitted_issue_state_alone_is_never_an_obligation(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    lease_id = _requested(leases)
    _admit_and_bind(database)  # state 'in_development', no live obligation rows
    custodian = _auto_custodian(leases, fake_git, registry)

    assert custodian.resolve_obligations(leases.get(lease_id)) == ()


def _seed_review_superseded_by_newer(database: Database) -> None:
    """INFRA-585 S2: an ``approved`` row a fresh reconciliation row has
    replaced, without ever running the ordinary verdict supersede UPDATE
    against it -- exactly what an external reconciliation insert leaves
    behind (``reviews.py`` ~12431 and ~14496)."""

    stamp = NOW.isoformat()
    later = (NOW + timedelta(minutes=1)).isoformat()
    _insert(
        database,
        "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
        "repository, branch, pr_number, reviewed_sha, state, merge_sha, reason, "
        "projection_json, created_at, updated_at) VALUES "
        "('review:demo:wake-3', 'demo', ?, 'wake-3', 'org/repo', ?, 7, ?, "
        "'approved', NULL, NULL, NULL, ?, ?)",
        (ISSUE, FEATURE_BRANCH, SHA_B, stamp, stamp),
    )
    _insert(
        database,
        "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
        "repository, branch, pr_number, reviewed_sha, state, merge_sha, reason, "
        "projection_json, created_at, updated_at) VALUES "
        "('review:demo:wake-4', 'demo', ?, 'wake-4', 'org/repo', ?, 7, ?, "
        "'merged', ?, NULL, NULL, ?, ?)",
        (ISSUE, FEATURE_BRANCH, SHA_A, MERGE_SHA, later, later),
    )


def test_a_review_superseded_by_a_newer_review_releases_the_lease_hold(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """The older row's own ``state`` is never touched -- there is no
    ordinary verdict UPDATE here, only a second row landing directly (an
    external reconciliation insert). ``review_open`` must still see the
    issue as settled, exactly as :func:`current_review`'s
    ``(created_at, rowid)`` order already would."""

    lease_id = _requested(leases)
    _seed_review_superseded_by_newer(database)
    custodian = _auto_custodian(leases, fake_git, registry)

    assert custodian.resolve_obligations(leases.get(lease_id)) == ()

    result = custodian.reclaim_requested("demo", integration_branch="main")
    assert result["deferred"] == []
    assert [item["lease_id"] for item in result["reclaimed"]] == [lease_id]


def _seed_review_pair(
    database: Database, *, older_state: str, newer_state: str
) -> None:
    """Two rows for the same issue: an OLDER row in ``older_state`` and a
    NEWER row (by ``(created_at, rowid)``) in ``newer_state``. Used to
    prove ``review_open`` only treats the newer row as superseding when
    it is itself live or ``merged`` -- a newer terminal dead end
    (``stale``, ``qa_rejected``) must not close out an older open row."""

    stamp = NOW.isoformat()
    later = (NOW + timedelta(minutes=1)).isoformat()
    _insert(
        database,
        "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
        "repository, branch, pr_number, reviewed_sha, state, merge_sha, reason, "
        "projection_json, created_at, updated_at) VALUES "
        "('review:demo:wake-3', 'demo', ?, 'wake-3', 'org/repo', ?, 7, ?, "
        "?, NULL, NULL, NULL, ?, ?)",
        (ISSUE, FEATURE_BRANCH, SHA_B, older_state, stamp, stamp),
    )
    _insert(
        database,
        "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
        "repository, branch, pr_number, reviewed_sha, state, merge_sha, reason, "
        "projection_json, created_at, updated_at) VALUES "
        "('review:demo:wake-4', 'demo', ?, 'wake-4', 'org/repo', ?, 7, ?, "
        "?, NULL, NULL, NULL, ?, ?)",
        (ISSUE, FEATURE_BRANCH, SHA_A, newer_state, later, later),
    )


@pytest.mark.parametrize("newer_state", ["stale", "qa_rejected"])
def test_a_newer_terminal_dead_end_never_supersedes_an_older_open_review(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
    newer_state: str,
) -> None:
    """INFRA-585 correction: a newer ``stale`` or ``qa_rejected`` row is a
    dead end of its own, not a live replacement -- the older ``approved``
    row is still open, so the lease hold is not released."""

    lease_id = _requested(leases)
    _seed_review_pair(database, older_state="approved", newer_state=newer_state)
    custodian = _auto_custodian(leases, fake_git, registry)

    assert [ob.kind for ob in custodian.resolve_obligations(leases.get(lease_id))] == [
        "review_open"
    ]

    result = custodian.reclaim_requested("demo", integration_branch="main")
    assert result["reclaimed"] == []
    assert [item["lease_id"] for item in result["deferred"]] == [lease_id]


def test_a_newer_live_review_supersedes_the_older_row_by_identity(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """A newer row in a LIVE (not just ``merged``) state -- here
    ``corrections_required`` -- also supersedes the OLDER row: the
    remaining obligation's identity is the newer review, never the row a
    fresh review already replaced. (Unlike the ``merged`` case above,
    the issue's review is not yet settled -- ``corrections_required`` is
    itself still open -- so one ``review_open`` obligation remains, now
    naming the newer row.)"""

    lease_id = _requested(leases)
    _seed_review_pair(
        database, older_state="approved", newer_state="corrections_required"
    )
    custodian = _auto_custodian(leases, fake_git, registry)

    obligations = custodian.resolve_obligations(leases.get(lease_id))
    assert [(o.kind, o.identity) for o in obligations] == [
        ("review_open", "review:demo:wake-4")
    ]


# --- INFRA-432 folded into the obligation list ----------------------------
#
# 432's four removal paths (``reclaim``, ``_validate_target``,
# ``_resume_cleanup``, ``reclaim_completed``) keep their own gate,
# unchanged and tested below. The AUTOMATIC attempt goes through none of
# them, and 432's notes record exactly that gap: the deferral "is
# externally caused and will not clear by itself, and today nothing
# durable names it". These tests are the naming.


def test_a_live_process_is_one_more_obligation_carrying_432s_whole_message(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """The obligation's ``detail`` is ``_checkout_in_use``'s message
    verbatim -- pids, commands, the clearing action and the ``kill``
    line -- not a re-worded summary of it."""

    lease_id = _requested(leases)
    registry.processes.append(TEST_RUNNER)
    custodian = _auto_custodian(leases, fake_git, registry)

    obligations = custodian.resolve_obligations(leases.get(lease_id))

    assert [(o.kind, o.identity) for o in obligations] == [
        ("live_process", str(TEST_RUNNER.pid))
    ]
    assert obligations[0].reason == f"live_process:{TEST_RUNNER.pid}"
    assert obligations[0].detail == custodian._checkout_in_use(
        Path(WORKTREE), (TEST_RUNNER,)
    )
    assert f"pid {TEST_RUNNER.pid}" in obligations[0].detail
    assert LIVE_PROCESS_CLEARING_ACTION in obligations[0].detail
    assert LIVE_PROCESS_LISTING_COMMAND in obligations[0].detail
    assert f"`kill {TEST_RUNNER.pid}`" in obligations[0].detail


def test_a_registered_seat_holding_the_checkout_defers_without_offering_kill(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """432's seat-aware rendering survives the fold: the recorded
    deferral tells the reader to ROTATE the seat, never to kill it, and
    the durable reason still names the count of holders."""

    lease_id = _requested(leases)
    seat = FakeProcess(pid=1143, argv=("claude", "--resume"), cwd=WORKTREE)
    stray = FakeProcess(pid=872, argv=("/bin/zsh", "-i"), cwd=WORKTREE)
    registry.processes.extend([stray, seat])
    custodian = WorktreeCustodian(
        leases,
        registry,
        fake_git,
        now=lambda: NOW,
        ids=lambda: "owner-1",
        processes=registry.scan,
        seat_bindings=lambda: {
            1143: SeatHolder(
                seat="the registered seat of cell 'ao-lead'",
                release="rotate that seat (`hermes-orchestrator rotate-lead "
                "--cell ao-lead`) rather than killing it",
            )
        },
    )

    obligations = custodian.resolve_obligations(leases.get(lease_id))

    # Two holders, so the identity is the honest COUNT -- there is no one
    # pid to name -- and the pids themselves stay in the detail.
    assert obligations[0].kind == "live_process"
    assert obligations[0].identity == "2 pids"
    assert obligations[0].reason == "live_process:2 pids"
    assert "pid 872" in obligations[0].detail
    assert "pid 1143" in obligations[0].detail
    assert "rotate-lead --cell ao-lead" in obligations[0].detail
    assert "`kill 872`" in obligations[0].detail
    assert "1143`" not in obligations[0].detail

    before = _lease_row(database, lease_id)
    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["reclaimed"] == []
    assert result["deferred"][0]["reason"] == "live_process:2 pids"
    assert _lease_row(database, lease_id) == {
        **before,
        "cleanup_attempts": 1,
        "cleanup_last_reason": "live_process:2 pids",
        "cleanup_next_after": (NOW + timedelta(minutes=1)).isoformat(),
        "updated_at": NOW.isoformat(),
    }
    assert fake_git.commands == []
    assert WORKTREE in fake_git.worktree_paths


def test_a_process_listing_that_fails_is_an_obligation_not_a_removal(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """"Nothing is using it" was not proven, so the automatic attempt
    defers -- the same fail-closed direction 432's own gate takes, now
    with a durable record."""

    lease_id = _requested(leases)
    _seed_merged_review(database)  # retention IS available; never reached
    registry.process_error = OSError("no process table")
    custodian = _auto_custodian(leases, fake_git, registry)

    obligations = custodian.resolve_obligations(leases.get(lease_id))

    assert obligations[0].reason == "live_process:unknown"
    assert "cannot list running processes" in obligations[0].detail
    assert LIVE_PROCESS_LISTING_COMMAND in obligations[0].detail

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["reclaimed"] == []
    assert result["deferred"][0]["reason"] == "live_process:unknown"
    assert fake_git.commands == []


def test_a_registered_lease_process_is_still_reported_before_the_live_one(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """Both halves of the same fact are reported, registered first: it
    is the more specific one and it clears itself through the claimed
    stop path, so it is what the deferral records."""

    lease_id = _requested(leases)
    registry.leases.append(FakeProcessLease("proc-1", f"{WORKTREE}/src"))
    registry.processes.append(TEST_RUNNER)
    custodian = _auto_custodian(leases, fake_git, registry)

    assert [
        (o.kind, o.identity)
        for o in custodian.resolve_obligations(leases.get(lease_id))
    ] == [("process_active", "proc-1"), ("live_process", str(TEST_RUNNER.pid))]

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["deferred"][0]["reason"] == "process_active:proc-1"


def test_the_automatic_sweeps_obligation_pass_lists_processes_once(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """432's reason for :meth:`_batch_process_scan` survives the fold:
    the obligation pass over N queued leases walks the process table
    ONCE, not N times (432 measured 4.5 s against 0.9 s at 50 leases).

    Only the obligation pass. A lease that reaches the claim takes a
    FRESH listing inside the reserved window -- that pass exists
    precisely to catch what changed since this one -- which is why
    every lease here is deferred before the claim.
    """

    scans = 0

    def scan() -> tuple:
        nonlocal scans
        scans += 1
        return ()

    for index in range(4):
        _requested(
            leases,
            issue_id=f"ENG-95{index}",
            path=f"{WORKTREE}-{index}",
            branch=f"feature/eng-95{index}",
        )
        registry.leases.append(
            FakeProcessLease(f"proc-{index}", f"{WORKTREE}-{index}/src")
        )
    custodian = WorktreeCustodian(
        leases,
        registry,
        fake_git,
        now=lambda: NOW,
        ids=lambda: "owner-1",
        processes=scan,
    )

    result = custodian.reclaim_requested("demo", integration_branch="main", limit=8)

    assert [item["reason"] for item in result["deferred"]] == [
        f"process_active:proc-{index}" for index in range(4)
    ]
    assert scans == 1


def test_the_re_validate_pass_under_the_claim_takes_a_fresh_listing(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """A process that appears AFTER the obligation pass still refuses
    the removal: the claim's own re-check (F5) re-runs the obligations
    on its own connection with a listing of its own."""

    lease_id = _requested(leases)
    _seed_merged_review(database)  # retention is available; the gate is the scan
    listings: list[tuple] = [(), (TEST_RUNNER,)]

    def scan() -> tuple:
        return listings.pop(0) if listings else (TEST_RUNNER,)

    custodian = WorktreeCustodian(
        leases,
        registry,
        fake_git,
        now=lambda: NOW,
        ids=lambda: "owner-1",
        processes=scan,
    )

    assert custodian.resolve_obligations(leases.get(lease_id), candidates=()) == ()

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["reclaimed"] == []
    assert result["deferred"][0]["reason"] == f"live_process:{TEST_RUNNER.pid}"
    assert WORKTREE in fake_git.worktree_paths
    assert leases.get(lease_id).state == "active"


def test_reclaim_requested_backs_off_and_repeats_harmlessly(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    lease_id = _requested(leases)
    registry.leases.append(FakeProcessLease("proc-1", WORKTREE))
    custodian = _auto_custodian(leases, fake_git, registry)

    first = custodian.reclaim_requested("demo", integration_branch="main")
    assert first["deferred"][0]["next_after"] == (
        NOW + timedelta(minutes=1)
    ).isoformat()
    total = _all_event_count(database)

    # Same instant again: the backoff has not elapsed, nothing is selected
    # and nothing is written.
    assert custodian.reclaim_requested("demo", integration_branch="main") == {
        "reclaimed": [],
        "deferred": [],
        "archived": [],
    }
    assert _all_event_count(database) == total

    later = NOW + timedelta(minutes=1)
    second = custodian.reclaim_requested(
        "demo", now=later, integration_branch="main"
    )
    assert second["deferred"][0]["next_after"] == (
        later + timedelta(minutes=2)
    ).isoformat()
    row = _lease_row(database, lease_id)
    assert row["cleanup_attempts"] == 2
    assert row["cleanup_last_reason"] == "process_active:proc-1"
    assert row["state"] == "active"

    # The cap: attempt 7 and beyond wait 60 minutes, never longer.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET cleanup_attempts = 9, "
            "cleanup_next_after = NULL WHERE lease_id = ?",
            (lease_id,),
        )
    capped = custodian.reclaim_requested(
        "demo", now=later, integration_branch="main"
    )
    assert capped["deferred"][0]["next_after"] == (
        later + timedelta(minutes=60)
    ).isoformat()
    assert _lease_row(database, lease_id)["cleanup_attempts"] == 10


def test_reclaim_requested_reclaims_a_merged_lease_whose_branch_was_deleted(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    lease_id = _requested(leases)
    _seed_merged_review(database)
    fake_git.fetch_error_by_branch[FEATURE_BRANCH] = GitError("branch deleted")
    fake_git.remote_contains_result = False
    before = _lease_row(database, lease_id)
    custodian = _auto_custodian(leases, fake_git, registry)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result == {
        "reclaimed": [
            {
                "lease_id": lease_id,
                "issue_id": ISSUE,
                "path": WORKTREE,
                "head_sha": SHA_A,
                "retained_kind": "review_merged",
                "retained_ref": MERGE_SHA,
                "archived": False,
            }
        ],
        "deferred": [],
        "archived": [],
    }
    # Removal via git only: no push, no fetch of the feature branch, no
    # commit, no checkpoint, no branch deletion.
    assert fake_git.commands == [
        ("worktree", "remove", WORKTREE),
        ("worktree", "prune"),
        ("worktree", "list"),
    ]
    assert fake_git.commit_messages == []
    assert registry.stop_calls == []
    assert _lease_row(database, lease_id) == {
        **before,
        "state": "reclaimed",
        "reclaimed_at": NOW.isoformat(),
        "retained_kind": "review_merged",
        "retained_ref": MERGE_SHA,
        "updated_at": NOW.isoformat(),
    }
    assert _events(database, lease_id)[1:] == [
        (
            "worktree.cleanup_requested",
            {
                "project_key": "demo",
                "issue_id": ISSUE,
                "path": WORKTREE,
                "reason": "issue_completed",
            },
        ),
        (
            "worktree.cleanup_claimed",
            {
                "owner": "owner-1",
                "requested": True,
                "retained_kind": "review_merged",
                "retained_ref": MERGE_SHA,
                "archived": False,
                "absent": False,
            },
        ),
        ("worktree.reclaimed", {"owner": "owner-1"}),
    ]
    # Replay: a reclaimed lease is no longer selected; nothing changes.
    assert custodian.reclaim_requested("demo", integration_branch="main") == {
        "reclaimed": [],
        "deferred": [],
        "archived": [],
    }
    assert fake_git.commands[3:] == []


def test_reclaim_requested_accepts_integration_containment_without_feature_branch(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    lease_id = _requested(leases)
    fake_git.fetch_error_by_branch[FEATURE_BRANCH] = GitError("branch deleted")
    fake_git.remote_contains_result = False
    fake_git.remote_contains_by_branch["main"] = True
    custodian = _auto_custodian(leases, fake_git, registry)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert [item["lease_id"] for item in result["reclaimed"]] == [lease_id]
    assert result["reclaimed"][0]["retained_kind"] == "integration_contains"
    assert result["reclaimed"][0]["retained_ref"] == "origin/main"
    assert fake_git.commands == [
        ("fetch", "origin", "main"),
        ("worktree", "remove", WORKTREE),
        ("worktree", "prune"),
        ("worktree", "list"),
    ]
    row = _lease_row(database, lease_id)
    assert (row["state"], row["retained_kind"], row["retained_ref"]) == (
        "reclaimed",
        "integration_contains",
        "origin/main",
    )


def test_reclaim_requested_accepts_the_leases_own_remote_verification(
    custodian: WorktreeCustodian,
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    lease_id = register(leases)
    checkpointed_proof(custodian, lease_id)  # verified_sha == HEAD, durable
    assert leases.request_cleanup("demo", ISSUE, reason="issue_completed") == (
        lease_id,
    )
    fake_git.commands.clear()
    fake_git.fetch_error_by_branch[FEATURE_BRANCH] = GitError("gone")
    fake_git.remote_contains_result = False
    automatic = _auto_custodian(leases, fake_git, registry)

    result = automatic.reclaim_requested("demo", integration_branch="main")

    assert result["reclaimed"][0]["retained_kind"] == "remote_verified"
    assert result["reclaimed"][0]["retained_ref"] == (
        f"origin/{FEATURE_BRANCH}@{SHA_A}"
    )
    assert ("fetch", "origin", "main") not in fake_git.commands
    assert not any(command[0] == "push" for command in fake_git.commands)
    assert _lease_row(database, lease_id)["state"] == "reclaimed"


def test_dirty_done_checkout_is_archived_then_reclaimed_without_a_push(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    lease_id = _requested(leases)
    _seed_merged_review(database)
    fake_git.status = WorktreeStatus(
        modified=("src/a.py",), untracked=("notes.txt",)
    )
    fake_git.fetch_error_by_branch[FEATURE_BRANCH] = GitError("gone")
    archive = FakeArchive()
    custodian = _auto_custodian(leases, fake_git, registry, archive=archive)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert archive.calls == [(lease_id, WORKTREE, SHA_A)]
    assert result["archived"] == [
        {
            "lease_id": lease_id,
            "issue_id": ISSUE,
            "path": WORKTREE,
            "head_sha": SHA_A,
            "archive_path": f"/archives/{lease_id}-{SHA_A[:12]}.bundle",
            "archive_digest": "sha256:" + "d" * 64,
        }
    ]
    assert result["reclaimed"][0]["archived"] is True
    assert result["deferred"] == []
    assert fake_git.commit_messages == []
    # F3: a dirty tree is removed by the forced primitive, only after
    # the port re-verified the exact receipt journaled below.
    assert archive.verify_calls == [
        ArchiveReceipt(
            path=f"/archives/{lease_id}-{SHA_A[:12]}.bundle",
            digest="sha256:" + "d" * 64,
        )
    ]
    assert fake_git.commands == [
        ("worktree", "remove", "--force", WORKTREE),
        ("worktree", "prune"),
        ("worktree", "list"),
    ]
    assert _events(database, lease_id)[2:] == [
        (
            "worktree.recovery_archived",
            {
                "path": WORKTREE,
                "head_sha": SHA_A,
                "dirty": True,
                "retained_kind": "review_merged",
                "retained_ref": MERGE_SHA,
                "archive_path": f"/archives/{lease_id}-{SHA_A[:12]}.bundle",
                "archive_digest": "sha256:" + "d" * 64,
            },
        ),
        (
            "worktree.cleanup_claimed",
            {
                "owner": "owner-1",
                "requested": True,
                "retained_kind": "review_merged",
                "retained_ref": MERGE_SHA,
                "archived": True,
                "absent": False,
            },
        ),
        ("worktree.reclaimed", {"owner": "owner-1"}),
    ]
    assert _lease_row(database, lease_id)["state"] == "reclaimed"


def test_unretained_clean_checkout_is_archived_when_a_port_exists(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    lease_id = _requested(leases)
    fake_git.remote_contains_result = False
    archive = FakeArchive()
    custodian = _auto_custodian(leases, fake_git, registry, archive=archive)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert archive.calls == [(lease_id, WORKTREE, SHA_A)]
    assert result["reclaimed"][0]["retained_kind"] is None
    assert result["reclaimed"][0]["archived"] is True
    claimed = [
        event
        for event in _events(database, lease_id)
        if event[0] == "worktree.cleanup_claimed"
    ]
    assert claimed == [
        (
            "worktree.cleanup_claimed",
            {
                "owner": "owner-1",
                "requested": True,
                "retained_kind": None,
                "retained_ref": None,
                "archived": True,
                "absent": False,
            },
        )
    ]


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (
            WorktreeStatus(modified=("src/a.py",), untracked=()),
            "archive_unavailable",
        ),
        (WorktreeStatus(modified=(), untracked=()), "no_retention_evidence"),
    ],
)
def test_reclaim_requested_defers_without_an_archive_port(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
    status: WorktreeStatus,
    expected: str,
) -> None:
    lease_id = _requested(leases)
    fake_git.status = status
    fake_git.remote_contains_result = False
    before = _lease_row(database, lease_id)
    custodian = _auto_custodian(leases, fake_git, registry)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    next_after = (NOW + timedelta(minutes=1)).isoformat()
    assert result["deferred"] == [
        {
            "lease_id": lease_id,
            "issue_id": ISSUE,
            "path": WORKTREE,
            "reason": expected,
            "next_after": next_after,
        }
    ]
    assert result["reclaimed"] == [] and result["archived"] == []
    assert _lease_row(database, lease_id) == {
        **before,
        "cleanup_attempts": 1,
        "cleanup_last_reason": expected,
        "cleanup_next_after": next_after,
        "updated_at": NOW.isoformat(),
    }
    # Only the integration branch was consulted; nothing was removed.
    assert fake_git.commands == [("fetch", "origin", "main")]


def test_archive_failure_defers_and_removes_nothing(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    lease_id = _requested(leases)
    fake_git.status = WorktreeStatus(modified=("src/a.py",), untracked=())
    _seed_merged_review(database)
    archive = FakeArchive(error=OSError("disk full"))
    custodian = _auto_custodian(leases, fake_git, registry, archive=archive)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["deferred"][0]["reason"] == "archive_failed:OSError"
    assert result["archived"] == []
    assert fake_git.commands == []
    assert _lease_row(database, lease_id)["state"] == "active"
    assert "worktree.recovery_archived" not in [
        kind for kind, _ in _events(database, lease_id)
    ]


def test_transient_lock_is_retried_then_the_lease_is_reclaimed(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lease_id = _requested(leases)
    _seed_merged_review(database)
    original = database.transaction
    failures = {"remaining": 1, "seen": 0}

    def flaky_transaction():
        if failures["remaining"] > 0:
            failures["remaining"] -= 1
            failures["seen"] += 1
            raise sqlite3.OperationalError("database is locked")
        return original()

    monkeypatch.setattr(database, "transaction", flaky_transaction)
    sleeps: list[float] = []
    custodian = _auto_custodian(leases, fake_git, registry, sleeps=sleeps)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert failures["seen"] == 1
    assert sleeps == [0.1]
    assert [item["lease_id"] for item in result["reclaimed"]] == [lease_id]
    assert _lease_row(database, lease_id)["state"] == "reclaimed"


def test_lock_past_the_retry_budget_is_reported_and_the_request_survives(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INFRA-471: ``reclaim_requested`` now opens ONE extra transaction
    ahead of the per-lease compare-and-set below --
    ``settle_done_issues``, retried through the SAME
    ``_retry_locked`` budget. A sustained lock exhausts that budget
    first (4 failures, 3 sleeps) and is swallowed (INFRA-471: a self-heal
    step, not a precondition -- see ``reclaim_requested``'s own
    docstring), THEN the per-lease compare-and-set below hits the SAME
    sustained lock and exhausts its own independent budget (4 more
    failures, 3 more sleeps), deferring exactly as before this issue."""

    lease_id = _requested(leases)
    _seed_merged_review(database)
    before = _lease_row(database, lease_id)
    events_before = _events(database, lease_id)
    original = database.transaction
    failures = {"remaining": 8, "seen": 0}

    def flaky_transaction():
        if failures["remaining"] > 0:
            failures["remaining"] -= 1
            failures["seen"] += 1
            raise sqlite3.OperationalError("database is locked")
        return original()

    monkeypatch.setattr(database, "transaction", flaky_transaction)
    sleeps: list[float] = []
    custodian = _auto_custodian(leases, fake_git, registry, sleeps=sleeps)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert failures["seen"] == 8
    assert sleeps == [0.1, 0.3, 0.9, 0.1, 0.3, 0.9]
    assert result == {
        "reclaimed": [],
        "deferred": [
            {
                "lease_id": lease_id,
                "issue_id": ISSUE,
                "path": WORKTREE,
                "reason": "database_locked",
                "next_after": None,
            }
        ],
        "archived": [],
    }
    # Not lost: no durable write, the request is intact and the next
    # attempt (lock gone) reclaims it.
    assert _lease_row(database, lease_id) == before
    assert _events(database, lease_id) == events_before
    assert fake_git.commands == []

    again = custodian.reclaim_requested("demo", integration_branch="main")
    assert [item["lease_id"] for item in again["reclaimed"]] == [lease_id]
    assert _lease_row(database, lease_id)["state"] == "reclaimed"


def test_non_lock_operational_error_propagates_unchanged(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _requested(leases)
    _seed_merged_review(database)

    def broken_transaction():
        raise sqlite3.OperationalError("no such table: worktree_leases")

    monkeypatch.setattr(database, "transaction", broken_transaction)
    custodian = _auto_custodian(leases, fake_git, registry)

    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        custodian.reclaim_requested("demo", integration_branch="main")


def test_competing_claim_committed_after_the_obligation_read_defers_typed(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Competing mutation: another owner takes the lease's cleanup column
    between the obligation snapshot and the claim compare-and-set; the
    claim loses, releases nothing (it never held anything) and the
    attempt is deferred ``cleanup_claimed:<owner>``."""

    lease_id = _requested(leases)
    _seed_merged_review(database)
    original = database.transaction
    injected = {"done": False}

    def racing_transaction():
        if not injected["done"]:
            injected["done"] = True
            with original() as connection:
                connection.execute(
                    "UPDATE worktree_leases SET cleanup_owner = 'rival', "
                    "cleanup_claimed_at = ? WHERE lease_id = ?",
                    (NOW.isoformat(), lease_id),
                )
        return original()

    custodian = _auto_custodian(leases, fake_git, registry)
    # Arm the race on the FIRST write after the obligation read: the
    # retention persist.
    monkeypatch.setattr(database, "transaction", racing_transaction)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["reclaimed"] == []
    assert result["deferred"][0]["reason"] == "cleanup_claimed:rival"
    row = _lease_row(database, lease_id)
    assert row["state"] == "active"
    assert row["cleanup_owner"] == "rival"
    assert row["cleanup_attempts"] == 1
    assert not any(command[0] == "worktree" for command in fake_git.commands)


def test_head_moved_under_the_claim_releases_to_the_original_state(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    lease_id = _requested(leases)
    _seed_merged_review(database)
    heads = iter([SHA_A, SHA_B])
    real_head_sha = fake_git.head_sha

    def moving_head(path: Path) -> str:
        try:
            return next(heads)
        except StopIteration:
            return real_head_sha(path)

    fake_git.head_sha = moving_head  # type: ignore[method-assign]
    custodian = _auto_custodian(leases, fake_git, registry)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["deferred"][0]["reason"] == "head_moved"
    row = _lease_row(database, lease_id)
    assert row["state"] == "active"
    assert row["cleanup_owner"] is None
    assert row["cleanup_attempts"] == 1
    assert [kind for kind, _ in _events(database, lease_id)][2:] == [
        "worktree.cleanup_claimed",
        "worktree.cleanup_released",
        "worktree.cleanup_deferred",
    ]
    assert _events(database, lease_id)[3][1] == {
        "owner": "owner-1",
        "reason": "head_moved",
        "restored_state": "active",
    }
    assert not any(command[0] == "worktree" for command in fake_git.commands)


def test_reconcile_hands_a_crashed_automatic_claim_back_to_the_queue(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    lease_id = _requested(leases)
    _seed_merged_review(database)
    custodian = _auto_custodian(leases, fake_git, registry)
    assert custodian.resolve_retention(
        leases.get(lease_id), integration_branch="main"
    ) == Retention("review_merged", MERGE_SHA)
    assert leases.claim_requested_cleanup(
        lease_id,
        owner="crashed-owner",
        path=WORKTREE,
        retention=Retention("review_merged", MERGE_SHA),
        archived=False,
    ) == "active"
    # The claim's owner crashed and its TTL expired.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET cleanup_claimed_at = ? WHERE lease_id = ?",
            ((NOW - timedelta(hours=1)).isoformat(), lease_id),
        )

    with pytest.raises(CleanupBlocked, match="released for the next requested"):
        custodian.reconcile(lease_id)

    row = _lease_row(database, lease_id)
    assert row["state"] == "active"
    assert row["cleanup_owner"] is None
    assert row["cleanup_requested_at"] == NOW.isoformat()
    # INFRA-610: the fake checkout path is absent on the real disk, so the
    # resume finishes a prune a crashed removal may have skipped; prune
    # drops only records whose checkout is gone. Nothing is removed.
    assert not any(
        command[0] == "worktree" and command[1] not in ("list", "prune")
        for command in fake_git.commands
    )

    # And the next automatic attempt converges it.
    result = custodian.reclaim_requested("demo", integration_branch="main")
    assert [item["lease_id"] for item in result["reclaimed"]] == [lease_id]


def test_claim_requested_cleanup_refuses_typed_with_zero_writes(
    leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    before = _lease_row(database, lease_id)
    total = _all_event_count(database)
    retention = Retention("review_merged", MERGE_SHA)

    with pytest.raises(ValueError):
        leases.claim_requested_cleanup(
            lease_id, owner="o", path=WORKTREE, retention=None, archived=False
        )
    with pytest.raises(CleanupBlocked) as not_requested:
        leases.claim_requested_cleanup(
            lease_id, owner="o", path=WORKTREE, retention=retention, archived=False
        )
    assert not_requested.value.reason == "not_requested"  # type: ignore[attr-defined]
    assert leases.request_cleanup("demo", ISSUE, reason="issue_completed") == (
        lease_id,
    )
    with pytest.raises(CleanupBlocked) as unbound:
        leases.claim_requested_cleanup(
            lease_id, owner="o", path=WORKTREE, retention=retention, archived=False
        )
    assert unbound.value.reason == "retention_changed"  # type: ignore[attr-defined]
    with pytest.raises(CleanupBlocked) as moved:
        leases.claim_requested_cleanup(
            lease_id, owner="o", path="/elsewhere", retention=None, archived=True
        )
    assert moved.value.reason == "path_moved"  # type: ignore[attr-defined]
    with pytest.raises(CleanupBlocked) as missing:
        leases.claim_requested_cleanup(
            "wt-none", owner="o", path=WORKTREE, retention=None, archived=True
        )
    assert missing.value.reason == "lease_missing"  # type: ignore[attr-defined]

    requested = _lease_row(database, lease_id)
    assert requested == {
        **before,
        "cleanup_requested_at": NOW.isoformat(),
        "cleanup_reason": "issue_completed",
        "updated_at": NOW.isoformat(),
    }
    assert _all_event_count(database) == total + 1


def test_report_remaining_names_the_owning_obligation_or_eligibility(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    held = register(leases)
    registry.leases.append(FakeProcessLease("proc-1", f"{WORKTREE}/src"))
    queued = _requested(
        leases, issue_id="ENG-432", path="/repo/.worktrees/eng-432",
        branch="feature/eng-432",
    )
    idle = register(
        leases, issue_id="ENG-433", path="/repo/.worktrees/eng-433",
        branch="feature/eng-433",
    )
    _insert_reserved_packet(
        database, "pkt-7", worktree="/repo/scratch/child-7/sub", tool_use_id=None
    )
    custodian = _auto_custodian(leases, fake_git, registry)

    report = custodian.report_remaining(
        "demo",
        git_worktrees=[REPO, WORKTREE, "/repo/scratch/child-7", "/repo/scratch/free"],
    )

    by_path = {entry["path"]: entry for entry in report}
    assert set(by_path) == {
        WORKTREE,
        "/repo/.worktrees/eng-432",
        "/repo/.worktrees/eng-433",
        REPO,
        "/repo/scratch/child-7",
        "/repo/scratch/free",
    }
    assert by_path[WORKTREE] == {
        "path": WORKTREE,
        "lease_id": held,
        "issue_id": ISSUE,
        "branch": FEATURE_BRANCH,
        "state": "active",
        "exists": False,
        "pending_packets": 0,
        "cleanup_requested_at": None,
        "cleanup_reason": None,
        "cleanup_attempts": 0,
        "cleanup_last_reason": None,
        "cleanup_next_after": None,
        "retained_kind": None,
        "retained_ref": None,
        "protected_reason": None,
        "obligations": [
            {
                "kind": "process_active",
                "identity": "proc-1",
                "detail": f"process lease proc-1 is bound inside {WORKTREE}",
            }
        ],
        "status": "held",
    }
    assert by_path["/repo/.worktrees/eng-432"]["lease_id"] == queued
    assert by_path["/repo/.worktrees/eng-432"]["status"] == "requested"
    assert by_path["/repo/.worktrees/eng-432"]["cleanup_reason"] == (
        "issue_completed"
    )
    assert by_path["/repo/.worktrees/eng-433"]["lease_id"] == idle
    assert by_path["/repo/.worktrees/eng-433"]["status"] == "eligible"
    assert by_path["/repo/.worktrees/eng-433"]["obligations"] == []
    assert by_path["/repo/scratch/child-7"] == {
        "path": "/repo/scratch/child-7",
        "lease_id": None,
        "issue_id": None,
        "branch": None,
        "state": "untracked",
        "exists": False,
        "pending_packets": 0,
        "cleanup_requested_at": None,
        "cleanup_reason": None,
        "cleanup_attempts": 0,
        "cleanup_last_reason": None,
        "cleanup_next_after": None,
        "retained_kind": None,
        "retained_ref": None,
        "protected_reason": None,
        "obligations": [
            {
                "kind": "packet_pending",
                "identity": "pkt-7",
                "detail": "packet_pending pkt-7",
            }
        ],
        "status": "held",
    }
    assert by_path["/repo/scratch/free"]["status"] == "eligible"
    # The primary checkout is an ancestor of every nested path: prefix
    # matching truthfully reports the nested process and packet as holding
    # it too, never "eligible" for a path something lives under.
    assert by_path[REPO]["status"] == "held"
    assert [(o["kind"], o["identity"]) for o in by_path[REPO]["obligations"]] == [
        ("process_active", "proc-1"),
        ("packet_pending", "pkt-7"),
    ]
    assert Obligation("x", "y", "z").reason == "x:y"


# -- INFRA-386 critique 3f24e14: F3 archive verification and dedupe, F4 stale
# -- retention, F5 claim-time obligations ---------------------------------


def _dirty() -> WorktreeStatus:
    return WorktreeStatus(modified=("src/a.py",), untracked=("notes.txt",))


def test_reattempt_with_the_same_receipt_journals_no_second_archive_event(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """F3 dedupe: the archive port is idempotent per lease head, so a
    deferred attempt that re-archives gets the same receipt back;
    ``worktree.recovery_archived`` is journaled once per distinct digest,
    and only a newly journaled receipt is reported under ``archived``."""

    lease_id = _requested(leases)
    _seed_merged_review(database)
    fake_git.status = _dirty()
    fake_git.remove_error = GitError("simulated refusal")
    archive = FakeArchive()
    custodian = _auto_custodian(leases, fake_git, registry, archive=archive)

    first = custodian.reclaim_requested("demo", integration_branch="main")

    assert [item["lease_id"] for item in first["archived"]] == [lease_id]
    assert first["deferred"][0]["reason"] == "remove_refused:GitError"
    assert first["reclaimed"] == []
    # The refusal happened on the FORCED primitive, after verification.
    assert ("worktree", "remove", "--force", WORKTREE) not in fake_git.commands
    assert len(archive.verify_calls) == 1
    row = _lease_row(database, lease_id)
    assert row["state"] == "active"
    assert row["cleanup_owner"] is None

    fake_git.remove_error = None
    second = custodian.reclaim_requested(
        "demo", integration_branch="main", now=NOW + timedelta(hours=1)
    )

    assert second["archived"] == []
    assert [item["lease_id"] for item in second["reclaimed"]] == [lease_id]
    assert second["reclaimed"][0]["archived"] is True
    assert archive.calls == [(lease_id, WORKTREE, SHA_A), (lease_id, WORKTREE, SHA_A)]
    archived_events = [
        payload
        for event_type, payload in _events(database, lease_id)
        if event_type == "worktree.recovery_archived"
    ]
    assert len(archived_events) == 1
    assert archived_events[0]["archive_digest"] == "sha256:" + "d" * 64
    assert fake_git.commands[-3:] == [
        ("worktree", "remove", "--force", WORKTREE),
        ("worktree", "prune"),
        ("worktree", "list"),
    ]
    assert _lease_row(database, lease_id)["state"] == "reclaimed"


def test_a_different_digest_for_the_same_lease_is_journaled_again(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    lease_id = _requested(leases)
    _seed_merged_review(database)
    fake_git.status = _dirty()
    fake_git.remove_error = GitError("simulated refusal")
    archive = FakeArchive()
    custodian = _auto_custodian(leases, fake_git, registry, archive=archive)

    custodian.reclaim_requested("demo", integration_branch="main")
    archive.digest = "sha256:" + "e" * 64
    second = custodian.reclaim_requested(
        "demo", integration_branch="main", now=NOW + timedelta(hours=1)
    )

    assert [item["archive_digest"] for item in second["archived"]] == [
        "sha256:" + "e" * 64
    ]
    digests = [
        payload["archive_digest"]
        for event_type, payload in _events(database, lease_id)
        if event_type == "worktree.recovery_archived"
    ]
    assert digests == ["sha256:" + "d" * 64, "sha256:" + "e" * 64]


def test_unverifiable_archive_defers_archive_unverified_with_zero_removal(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """F3: the receipt is re-verified through the port immediately
    before the forced removal; a miss releases the claim to its
    pre-claim state and defers ``archive_unverified`` -- nothing is
    removed."""

    lease_id = _requested(leases)
    _seed_merged_review(database)
    fake_git.status = _dirty()
    archive = FakeArchive(verify_result=False)
    custodian = _auto_custodian(leases, fake_git, registry, archive=archive)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["reclaimed"] == []
    assert result["deferred"][0]["reason"] == "archive_unverified"
    assert len(archive.verify_calls) == 1
    assert not any(command[0] == "worktree" for command in fake_git.commands)
    row = _lease_row(database, lease_id)
    assert row["state"] == "active"
    assert row["cleanup_owner"] is None
    assert row["cleanup_attempts"] == 1
    assert row["cleanup_last_reason"] == "archive_unverified"
    assert [event_type for event_type, _ in _events(database, lease_id)][2:] == [
        "worktree.recovery_archived",
        "worktree.cleanup_claimed",
        "worktree.cleanup_released",
        "worktree.cleanup_deferred",
    ]


def test_new_uncommitted_work_after_the_archive_halts_the_forced_removal(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """The receipt covers exactly the tree it was taken from: work that
    appears between the archive and the re-check under the claim halts
    ``dirty`` (release, defer) rather than being force-removed."""

    lease_id = _requested(leases)
    _seed_merged_review(database)
    fake_git.status = _dirty()

    class _LateWorkArchive(FakeArchive):
        def archive(self, lease, path: Path, head_sha: str) -> ArchiveReceipt:
            receipt = super().archive(lease, path, head_sha)
            fake_git.status = WorktreeStatus(
                modified=("src/a.py",), untracked=("notes.txt", "late.txt")
            )
            return receipt

    archive = _LateWorkArchive()
    custodian = _auto_custodian(leases, fake_git, registry, archive=archive)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["deferred"][0]["reason"] == "dirty"
    assert archive.verify_calls == []
    assert not any(command[0] == "worktree" for command in fake_git.commands)
    assert _lease_row(database, lease_id)["state"] == "active"


def test_stale_retention_is_cleared_so_the_next_attempt_claims_unchanged(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """F4: attempt 1 persists ``integration_contains`` and is refused at
    removal; HEAD then moves past the evidence. Attempt 2 resolves no
    retention, CLEARS the stale columns, archives, and its claim binds
    ``retained_kind IS NULL`` -- never ``retention_changed``."""

    lease_id = _requested(leases)
    fake_git.remove_error = GitError("simulated refusal")
    archive = FakeArchive()
    custodian = _auto_custodian(leases, fake_git, registry, archive=archive)

    first = custodian.reclaim_requested("demo", integration_branch="main")

    assert first["deferred"][0]["reason"] == "remove_refused:GitError"
    row = _lease_row(database, lease_id)
    assert row["state"] == "active"
    assert (row["retained_kind"], row["retained_ref"]) == (
        "integration_contains",
        "origin/main",
    )
    assert archive.calls == []

    fake_git.head = SHA_B
    fake_git.remote_contains_result = False
    fake_git.remove_error = None
    second = custodian.reclaim_requested(
        "demo", integration_branch="main", now=NOW + timedelta(hours=1)
    )

    assert second["deferred"] == []
    assert [item["lease_id"] for item in second["reclaimed"]] == [lease_id]
    assert second["reclaimed"][0]["retained_kind"] is None
    assert second["reclaimed"][0]["archived"] is True
    assert archive.calls == [(lease_id, WORKTREE, SHA_B)]
    row = _lease_row(database, lease_id)
    assert row["state"] == "reclaimed"
    assert (row["retained_kind"], row["retained_ref"]) == (None, None)
    reasons = [
        payload["reason"]
        for event_type, payload in _events(database, lease_id)
        if event_type == "worktree.cleanup_deferred"
    ]
    assert reasons == ["remove_refused:GitError"]
    claimed = [
        payload
        for event_type, payload in _events(database, lease_id)
        if event_type == "worktree.cleanup_claimed"
    ]
    assert claimed[-1]["retained_kind"] is None
    assert claimed[-1]["archived"] is True


def test_record_retention_none_clears_only_when_columns_are_set(
    leases: WorktreeLeases, database: Database
) -> None:
    lease_id = register(leases)
    assert leases.record_retention(lease_id, path=WORKTREE, retention=None) is False
    retention = Retention("integration_contains", "origin/main")
    assert leases.record_retention(lease_id, path=WORKTREE, retention=retention) is True
    assert leases.record_retention(lease_id, path=WORKTREE, retention=None) is True
    row = _lease_row(database, lease_id)
    assert (row["retained_kind"], row["retained_ref"]) == (None, None)
    assert leases.record_retention(lease_id, path=WORKTREE, retention=None) is False


def test_obligation_committed_on_another_connection_before_the_claim_defers_typed(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """F5: a live assignment committed on a SECOND connection between the
    obligation snapshot and the claim is re-resolved inside the claim's
    own ``BEGIN IMMEDIATE`` and refuses it typed
    (``assignment_live:<id>``) -- zero removal, claim never held."""

    lease_id = _requested(leases)
    _seed_merged_review(database)
    original = database.transaction
    injected = {"done": False}

    def racing_transaction():
        if not injected["done"]:
            injected["done"] = True
            rival = Database.open(tmp_path / "state.db")
            try:
                with rival.transaction() as connection:
                    connection.execute(
                        "INSERT INTO lead_assignments(assignment_id, "
                        "schema_version, project_key, issue_id, cell_id, "
                        "session_id, profile_alias, instruction_id, "
                        "queue_transition, state, created_at, updated_at) "
                        "VALUES ('asg-race', 1, 'demo', ?, 'cell-1', ?, "
                        "'max-a', 'chat-1', 'queued->in_development', "
                        "'published', ?, ?)",
                        (ISSUE, OWNER_SESSION, NOW.isoformat(), NOW.isoformat()),
                    )
            finally:
                rival.close()
        return original()

    custodian = _auto_custodian(leases, fake_git, registry)
    # Armed on the FIRST write after the obligation read (the retention
    # persist), so the assignment lands strictly between snapshot and
    # claim.
    monkeypatch.setattr(database, "transaction", racing_transaction)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["reclaimed"] == []
    assert result["deferred"][0]["reason"] == "assignment_live:asg-race"
    row = _lease_row(database, lease_id)
    assert row["state"] == "active"
    assert row["cleanup_owner"] is None
    assert row["cleanup_attempts"] == 1
    assert row["cleanup_last_reason"] == "assignment_live:asg-race"
    assert not any(command[0] == "worktree" for command in fake_git.commands)
    assert "worktree.cleanup_claimed" not in [
        event_type for event_type, _ in _events(database, lease_id)
    ]


@pytest.mark.parametrize(
    ("sql", "expected"),
    [
        (
            "INSERT INTO lead_corrections(correction_id, project_key, issue_id, "
            "source, repository, branch, pr_number, reviewed_sha, packets_json, "
            "state, created_at) VALUES ('corr-race', 'demo', :issue, 'merger', "
            f"'org/repo', 'feature/eng-431', 7, '{SHA_A}', '[]', 'pending', :now)",
            "correction_pending:corr-race",
        ),
        (
            "INSERT INTO work_claims(claim_id, project_key, issue_id, cell_id, "
            "role, state, opened_at, updated_at) VALUES ('claim-race', 'demo', "
            ":issue, 'cell-1', 'development', 'active', :now, :now)",
            "claim_active:claim-race",
        ),
    ],
)
def test_other_obligation_kinds_committed_before_the_claim_defer_typed(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sql: str,
    expected: str,
) -> None:
    lease_id = _requested(leases)
    _seed_merged_review(database)
    original = database.transaction
    injected = {"done": False}

    def racing_transaction():
        if not injected["done"]:
            injected["done"] = True
            rival = Database.open(tmp_path / "state.db")
            try:
                with rival.transaction() as connection:
                    connection.execute(sql, {"issue": ISSUE, "now": NOW.isoformat()})
            finally:
                rival.close()
        return original()

    custodian = _auto_custodian(leases, fake_git, registry)
    monkeypatch.setattr(database, "transaction", racing_transaction)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["deferred"][0]["reason"] == expected
    assert _lease_row(database, lease_id)["state"] == "active"
    assert not any(command[0] == "worktree" for command in fake_git.commands)


def test_claim_requested_cleanup_refuses_typed_on_a_claim_time_obligation(
    leases: WorktreeLeases, database: Database
) -> None:
    lease_id = _requested(leases)
    retention = Retention("review_merged", MERGE_SHA)
    leases.record_retention(lease_id, path=WORKTREE, retention=retention)
    before = _lease_row(database, lease_id)
    total = _all_event_count(database)
    seen: list[object] = []

    def obligations(connection):
        seen.append(connection)
        return (Obligation("correction_pending", "corr-1", "correction corr-1"),)

    with pytest.raises(CleanupBlocked) as refused:
        leases.claim_requested_cleanup(
            lease_id,
            owner="o",
            path=WORKTREE,
            retention=retention,
            archived=False,
            obligations=obligations,
        )

    assert refused.value.reason == "correction_pending:corr-1"  # type: ignore[attr-defined]
    assert len(seen) == 1
    assert _lease_row(database, lease_id) == before
    assert _all_event_count(database) == total
# -- INFRA-371 correction db630835: the lease write boundary ---------------


def _production_leases(database: Database) -> WorktreeLeases:
    """A lease store on the PRODUCTION identity seam (the real
    ``compute_git_worktree_identity``), opting out of this module's
    autouse text double."""

    ids = iter(f"wt-real-{n}" for n in range(1, 20))
    return WorktreeLeases(
        database,
        EventStore(database),
        now=lambda: NOW,
        ids=lambda: next(ids),
        worktree_identity=compute_git_worktree_identity,
    )


def _lease_request(path: Path, *, repo: Path, issue_id: str = "ENG-431"):
    return WorktreeLeaseInput(
        project_key="demo",
        issue_id=issue_id,
        repo_path=str(repo),
        path=str(path),
        branch="feature/eng-431",
        remote="origin",
    )


def test_register_in_establishes_the_typed_identity_from_the_live_checkout(
    database: Database, tmp_path: Path
) -> None:
    """The authoritative write boundary: ``register`` computes the
    minted ``wt:phys:<uuid>`` identity (correction 18656c91) ONCE from
    the live checkout -- here reached through a symlink alias -- stores
    it beside the raw path, journals it on ``worktree.registered``, and
    never recomputes it: unlinking the alias afterwards changes nothing
    a reader sees."""

    repo = tmp_path / "repo"
    _real_commit(repo, message="seed")
    linked = tmp_path / "linked"
    _run_git(("worktree", "add", "-q", str(linked), "-b", "feature/eng-431"), repo)
    alias = tmp_path / "linked-link"
    alias.symlink_to(linked, target_is_directory=True)

    leases = _production_leases(database)
    lease = leases.register(_lease_request(alias, repo=repo))
    expected = compute_git_worktree_identity(str(linked))
    assert lease.worktree_identity == expected
    parsed = parse_worktree_identity(expected)
    assert parsed.kind == "phys"
    assert parsed.value  # a non-empty minted uuid, no hash/name payload
    assert lease.path == str(alias)
    assert (
        database.execute(
            "SELECT worktree_identity FROM worktree_leases WHERE lease_id = ?",
            (lease.lease_id,),
        ).fetchone()[0]
        == expected
    )
    # Correction 3f756037 (Sol packet 2, important): ``checkout_key`` is
    # the canonical realpath -- resolved through the ALIAS to the SAME
    # target ``linked`` names -- persisted at this SAME write boundary.
    assert (
        database.execute(
            "SELECT checkout_key FROM worktree_leases WHERE lease_id = ?",
            (lease.lease_id,),
        ).fetchone()[0]
        == os.path.realpath(str(linked))
    )
    payloads = [
        json.loads(str(row["payload_json"]))
        for row in database.execute(
            "SELECT payload_json FROM events WHERE event_type = 'worktree.registered'"
        ).fetchall()
    ]
    assert [payload["worktree_identity"] for payload in payloads] == [expected]

    alias.unlink()
    assert leases.get(lease.lease_id).worktree_identity == expected
    assert leases.active("demo")[0].worktree_identity == expected


def test_register_in_never_refuses_an_existing_non_git_directory(
    database: Database, tmp_path: Path
) -> None:
    """INFRA-371 correction 18656c91 (P0): a plain, existing, non-git
    directory is never refused at registration -- it gets the ONE
    minted ``wt:phys:<uuid>`` identity instead (read or minted into its
    own ``.hermes-worktree-identity`` marker); the row and its
    ``worktree.registered`` event are written exactly as for a real
    checkout, on ``register`` and on a caller's own ``register_in``
    transaction alike."""

    repo = tmp_path / "repo"
    _real_commit(repo, message="seed")
    plain = tmp_path / "plain"
    plain.mkdir()
    ids = iter(f"wt-path-{n}" for n in range(1, 4))
    leases = WorktreeLeases(
        database,
        EventStore(database),
        now=lambda: NOW,
        ids=lambda: next(ids),
        worktree_identity=compute_worktree_identity,
    )

    # Captured by calling the write-boundary function itself -- there
    # is no independent formula for a minted uuid to compute this from.
    expected = compute_worktree_identity(str(plain))
    lease = leases.register(_lease_request(plain, repo=repo, issue_id="ENG-500"))
    assert lease.worktree_identity == expected
    assert (
        database.execute(
            "SELECT worktree_identity FROM worktree_leases WHERE lease_id = ?",
            (lease.lease_id,),
        ).fetchone()[0]
        == expected
    )
    assert (plain / ".hermes-worktree-identity").exists()

    other_plain = tmp_path / "plain-in-transaction"
    other_plain.mkdir()
    expected_other = compute_worktree_identity(str(other_plain))
    with database.transaction() as connection:
        lease = leases.register_in(
            connection,
            _lease_request(other_plain, repo=repo, issue_id="ENG-502"),
        )
        assert lease.worktree_identity == expected_other


def test_register_in_refuses_a_not_yet_existing_path_with_zero_writes(
    database: Database, tmp_path: Path
) -> None:
    """Required test 1: a path that does not exist AT ALL at
    registration time is refused typed, with ZERO rows or events
    written -- never a second, comparable identity (the removed
    ancestor-resolution ``wt:path:`` fallback). The message names the
    recovery. ``register_in``, on a caller's own transaction, refuses
    identically and rolls back cleanly."""

    repo = tmp_path / "repo"
    _real_commit(repo, message="seed")
    missing = tmp_path / "missing"
    ids = iter(f"wt-missing-{n}" for n in range(1, 4))
    leases = WorktreeLeases(
        database,
        EventStore(database),
        now=lambda: NOW,
        ids=lambda: next(ids),
        worktree_identity=compute_worktree_identity,
    )

    with pytest.raises(ValueError, match="worktree_identity_unprovable") as excinfo:
        leases.register(_lease_request(missing, repo=repo, issue_id="ENG-501"))
    # Finding 6 (pre-submission critique, correction 18656c91): a stable
    # ``code`` attribute, never string-matched from the message.
    assert excinfo.value.code == "worktree_identity_unprovable"

    assert (
        database.execute(
            "SELECT COUNT(*) FROM worktree_leases"
        ).fetchone()[0]
        == 0
    )
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE event_type = 'worktree.registered'"
        ).fetchone()[0]
        == 0
    )

    other_missing = tmp_path / "missing-in-transaction"
    with (
        pytest.raises(ValueError, match="worktree_identity_unprovable") as excinfo2,
        database.transaction() as connection,
    ):
        leases.register_in(
            connection,
            _lease_request(other_missing, repo=repo, issue_id="ENG-502"),
        )
    assert excinfo2.value.code == "worktree_identity_unprovable"
    assert (
        database.execute(
            "SELECT COUNT(*) FROM worktree_leases"
        ).fetchone()[0]
        == 0
    )

    # After materialization, the SAME path registers successfully and
    # gets the real checkout's minted identity.
    _run_git(
        ("worktree", "add", "-q", str(missing), "-b", "feature/eng-501"), repo
    )
    expected = compute_git_worktree_identity(str(missing))
    lease = leases.register(_lease_request(missing, repo=repo, issue_id="ENG-501"))
    assert lease.worktree_identity == expected


def test_register_in_refuses_a_tracked_root_marker_with_zero_writes(
    database: Database, tmp_path: Path
) -> None:
    """Correction 97071647 (Sol packet 1), corrected by correction
    1b5bd510 (Sol packet 1, critical): a plain-directory root identity
    marker that git's index already names -- committed by the SAME
    ``git add -A`` that turns the directory into a repository, before
    this store ever gets a chance to migrate and exclude it -- cannot
    prove its provenance (a clone would carry the identical committed
    file), so ``register``/``register_in`` refuse typed with ZERO rows
    or events written, exactly like the not-yet-existing-path refusal
    above -- never a silent reuse, and never a second identity minted
    either. Untracking the marker (``git rm --cached``) is NECESSARY
    but not sufficient once it was ever committed: Sol's packet 1 found
    the prior recovery left the copied bytes in the working tree, where
    the next recomputation wrongly treated them as safe provenance --
    so ``register`` must refuse AGAIN after untracking alone, and only
    deleting the marker file itself recovers, with a FRESH identity
    distinct from the checkout's original one."""

    repo = tmp_path / "repo"
    _real_commit(repo, message="seed")
    tracked = tmp_path / "tracked"
    tracked.mkdir()
    ids = iter(f"wt-tracked-{n}" for n in range(1, 4))
    leases = WorktreeLeases(
        database,
        EventStore(database),
        now=lambda: NOW,
        ids=lambda: next(ids),
        worktree_identity=compute_worktree_identity,
    )

    # Mint the plain-directory marker, then sweep it into the checkout's
    # very first commit before ever recomputing the identity -- the
    # unsupported ordering.
    plain_identity = compute_worktree_identity(str(tracked))
    _real_commit(tracked, message="seed")

    with pytest.raises(ValueError, match="worktree_identity_unprovable") as excinfo:
        leases.register(_lease_request(tracked, repo=repo, issue_id="ENG-503"))
    assert excinfo.value.code == "worktree_identity_unprovable"
    assert (
        database.execute("SELECT COUNT(*) FROM worktree_leases").fetchone()[0] == 0
    )
    assert (
        database.execute(
            "SELECT COUNT(*) FROM events WHERE event_type = 'worktree.registered'"
        ).fetchone()[0]
        == 0
    )
    assert not (tracked / ".git" / "hermes-worktree-identity").exists()

    other_tracked = tmp_path / "tracked-in-transaction"
    other_tracked.mkdir()
    compute_worktree_identity(str(other_tracked))
    _real_commit(other_tracked, message="seed")
    with (
        pytest.raises(ValueError, match="worktree_identity_unprovable") as excinfo2,
        database.transaction() as connection,
    ):
        leases.register_in(
            connection,
            _lease_request(other_tracked, repo=repo, issue_id="ENG-504"),
        )
    assert excinfo2.value.code == "worktree_identity_unprovable"
    assert (
        database.execute("SELECT COUNT(*) FROM worktree_leases").fetchone()[0] == 0
    )

    # Untracking alone (step 1 of the documented recovery) is NOT
    # enough: the marker was committed, so this refuses AGAIN, now for
    # historical provenance -- zero writes, still.
    _run_git(("rm", "--cached", ".hermes-worktree-identity"), tracked)
    with pytest.raises(ValueError, match="worktree_identity_unprovable") as excinfo3:
        leases.register(_lease_request(tracked, repo=repo, issue_id="ENG-503"))
    assert excinfo3.value.code == "worktree_identity_unprovable"
    assert "committed at some point" in str(excinfo3.value)
    assert (
        database.execute("SELECT COUNT(*) FROM worktree_leases").fetchone()[0] == 0
    )
    assert (tracked / ".hermes-worktree-identity").exists()

    # Step 2 of the documented recovery: delete the marker file itself.
    # Registration now succeeds, with a FRESH identity, never the
    # checkout's original one -- that provenance is no longer exclusive
    # to it.
    (tracked / ".hermes-worktree-identity").unlink()
    lease = leases.register(_lease_request(tracked, repo=repo, issue_id="ENG-503"))
    assert lease.worktree_identity != plain_identity


def test_pre_correction_lease_rows_backfill_deterministically_on_first_read(
    database: Database, tmp_path: Path
) -> None:
    """Required test 4 (``worktree_leases`` rows): a row written before
    migration 0116 (``worktree_identity IS NULL``) is backfilled ONCE by
    the first comparison read -- its real minted ``wt:phys:<uuid>``
    identity whether its path is still a git checkout or an existing
    non-git directory, and only ``wt:legacy:<lease_id>`` when the path
    does not exist at all -- and never touched again, even after the
    checkout is removed."""

    repo = tmp_path / "repo"
    _real_commit(repo, message="seed")
    linked = tmp_path / "linked"
    _run_git(("worktree", "add", "-q", str(linked), "-b", "feature/x"), repo)
    plain = tmp_path / "plain"
    plain.mkdir()
    with database.transaction() as connection:
        for lease_id, path in (("old-provable", linked), ("old-unprovable", plain)):
            connection.execute(
                "INSERT INTO worktree_leases("
                "lease_id, project_key, issue_id, repo_path, path, branch, "
                "remote, state, acquired_at, updated_at) "
                "VALUES (?, 'demo', ?, ?, ?, 'feature/x', 'origin', 'active', ?, ?)",
                (
                    lease_id,
                    f"ENG-{lease_id}",
                    str(repo),
                    str(path),
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )
    leases = _production_leases(database)
    assert leases.get("old-provable").worktree_identity is None
    assert leases.get("old-unprovable").worktree_identity is None
    expected = compute_git_worktree_identity(str(linked))
    expected_plain = compute_worktree_identity(str(plain))

    assert backfill_worktree_identities(database, "demo") == 2
    assert leases.get("old-provable").worktree_identity == expected
    assert leases.get("old-unprovable").worktree_identity == expected_plain

    changes_before = database._connection.total_changes
    assert backfill_worktree_identities(database, "demo") == 0
    _run_git(("worktree", "remove", "--force", str(linked)), repo)
    assert backfill_worktree_identities(database, "demo") == 0
    assert database._connection.total_changes == changes_before
    assert leases.get("old-provable").worktree_identity == expected


# --- INFRA-371 correction 34c0d70b (Sol packet 1, critical): ONE resolved -----
# checkout per write, revalidated at the INSERT boundary. ------------------------


def test_register_in_symlink_retarget_after_resolution_refuses_checkout_moved_then_retry_is_coherent(  # noqa: E501
    database: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sol correction 34c0d70b (packet 1, critical), required test 1, the
    ``WorktreeLeases.register_in`` write boundary: ``checkout_key`` and
    ``worktree_identity`` come from ONE resolution of ``request.path``
    (``resolve_checkout_for_write``), and the resolution is re-proven
    (``revalidate_resolved_checkout``) inside the same transaction right
    before the INSERT. A symlink retarget from checkout A to checkout B
    after resolution refuses typed (``checkout_moved``, a
    ``WorktreeIdentityUnprovableRefusal`` subclass) with ZERO lease
    rows, events or reseed-projection rows -- never A's key beside B's
    identity. The retry commits ONE coherent pair for B."""

    repo = tmp_path / "repo"
    _real_commit(repo, message="seed")
    linked = tmp_path / "linked"
    _run_git(("worktree", "add", "-q", str(linked), "-b", "feature/moved"), repo)
    checkout_a, checkout_b = repo, linked
    alias = tmp_path / "alias"
    alias.symlink_to(checkout_a, target_is_directory=True)
    leases = _production_leases(database)

    original = worktrees_module.resolve_checkout_for_write
    retarget = {"armed": True}

    def resolve_then_retarget(connection, path, compute, **kwargs):
        resolved = original(connection, path, compute, **kwargs)
        if retarget["armed"]:
            retarget["armed"] = False
            alias.unlink()
            alias.symlink_to(checkout_b, target_is_directory=True)
        return resolved

    monkeypatch.setattr(
        worktrees_module, "resolve_checkout_for_write", resolve_then_retarget
    )
    with pytest.raises(
        worktrees_module.WorktreeIdentityUnprovableRefusal, match="checkout_moved"
    ) as excinfo:
        leases.register(_lease_request(alias, repo=repo, issue_id="ENG-701"))
    assert excinfo.value.code == "checkout_moved"
    assert isinstance(excinfo.value, worktrees_module.WorktreeCheckoutMovedRefusal)
    assert database.scalar("SELECT COUNT(*) FROM worktree_leases") == 0
    assert database.scalar("SELECT COUNT(*) FROM events") == 0
    assert database.scalar("SELECT COUNT(*) FROM worktree_identity_reseeds") == 0

    with database.transaction() as connection:
        lease = leases.register_in(
            connection, _lease_request(alias, repo=repo, issue_id="ENG-701")
        )
    row = database.execute(
        "SELECT path, worktree_identity, checkout_key FROM worktree_leases "
        "WHERE lease_id = ?",
        (lease.lease_id,),
    ).fetchone()
    identity_a = compute_git_worktree_identity(str(checkout_a))
    identity_b = compute_git_worktree_identity(str(checkout_b))
    assert identity_a != identity_b
    assert row["path"] == str(alias)
    assert row["worktree_identity"] == identity_b
    assert row["checkout_key"] == os.path.realpath(str(checkout_b))
    assert database.scalar("SELECT COUNT(*) FROM worktree_leases") == 1


# -- INFRA-371 correction 34c0d70b, packet 2: register_in vs binding/packet holders


def _seed_admitted_issue(database: Database, issue_id: str, *, state: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, state, "
            "admitted_at, updated_at) VALUES (?, 'demo', 1, ?, ?, ?)",
            (issue_id, state, NOW.isoformat(), NOW.isoformat()),
        )


def _seed_bound_holder(
    database: Database, *, node_id: str, issue_id: str, claims: list[str]
) -> None:
    """A roadmap node bound to ``issue:<issue_id>`` whose binding HOLDS
    ``claims`` -- seeded directly (this module never imports the graph
    store) in the exact row shape ``graph_lifecycle.bind_node_in``
    writes."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO work_nodes(node_id, schema_version, project_key, kind, "
            "issue_id, title, deliverable, authorized, optional, state, "
            "owner_role, claims_json, parked_reason, created_at, updated_at) "
            "VALUES (?, 1, 'demo', 'roadmap', ?, ?, NULL, 1, 0, 'planned', NULL, "
            "?, NULL, ?, ?)",
            (
                node_id,
                issue_id,
                node_id,
                json.dumps(claims),
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
        connection.execute(
            "INSERT INTO work_node_bindings(node_id, execution_node, "
            "completion_json, revision, updated_at, scope_hash, claims_json, "
            "claims_worktree_pending, project_key) "
            "VALUES (?, ?, '{\"kind\":\"manual\"}', 1, ?, 'scope', ?, 0, 'demo')",
            (node_id, f"issue:{issue_id}", NOW.isoformat(), json.dumps(claims)),
        )


def _seed_packet_holder(
    database: Database,
    *,
    packet_id: str,
    issue_id: str,
    state: str,
    worktree: str,
    worktree_identity: str | None,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO subagent_packets(packet_id, issue_id, project_key, "
            "cell_id, session_id, generation, model_tier, effort, "
            "allowed_files_json, worktree, depends_on_json, red_test, "
            "verification_json, invariants, resource_note, state, created_at, "
            "updated_at, worktree_identity) VALUES (?, ?, 'demo', 'cell-1', "
            "'session-1', 1, 'sonnet', 'medium', '[\"src/a.py\"]', ?, '[]', "
            "'test_x', '[]', 'inv', 'note', ?, ?, ?, ?)",
            (
                packet_id,
                issue_id,
                worktree,
                state,
                NOW.isoformat(),
                NOW.isoformat(),
                worktree_identity,
            ),
        )


def _lease_and_event_counts(database: Database) -> tuple[int, int, int]:
    return (
        database.execute("SELECT COUNT(*) FROM worktree_leases").fetchone()[0],
        database.execute("SELECT COUNT(*) FROM events").fetchone()[0],
        database.execute(
            "SELECT COUNT(*) FROM events WHERE event_type IN "
            "('worktree.registered', 'worktree.identity_reseeded')"
        ).fetchone()[0],
    )


def _real_lane_with_alias(tmp_path: Path) -> tuple[Path, Path, Path, str]:
    repo = tmp_path / "repo"
    _real_commit(repo, message="seed")
    linked = tmp_path / "linked"
    _run_git(("worktree", "add", "-q", str(linked), "-b", "feature/held"), repo)
    alias = tmp_path / "linked-link"
    alias.symlink_to(linked, target_is_directory=True)
    return repo, linked, alias, compute_git_worktree_identity(str(linked))


def test_register_in_refuses_a_worktree_held_by_another_issues_live_binding(
    database: Database, tmp_path: Path
) -> None:
    """Packet 2 (the ``register_in`` half of the symmetric rule): the
    checkout's ``wt:phys`` identity -- computed here from the live
    checkout through a symlink ALIAS -- is already an exclusive claim of
    ANOTHER issue's live (non-terminal) binding. Registration refuses
    the typed ``WorktreeHeldRefusal`` (``code == worktree_held_by_
    binding``, a ``ValueError``) with ZERO writes: no lease row, no
    ``worktree.registered``/reseed event. The registering issue's OWN
    binding holding that identity (its lane) never refuses, and neither
    does a TERMINAL issue's stale binding claim."""

    repo, _linked, alias, identity = _real_lane_with_alias(tmp_path)
    _seed_admitted_issue(database, "ENG-9001", state="in_development")
    _seed_admitted_issue(database, "ENG-9002", state="in_development")
    _seed_bound_holder(
        database,
        node_id="roadmap:held-by-binding",
        issue_id="ENG-9001",
        claims=[identity, "file:src/shared.py"],
    )
    leases = _production_leases(database)
    before = _lease_and_event_counts(database)

    with pytest.raises(worktrees_module.WorktreeHeldRefusal) as excinfo:
        leases.register(_lease_request(alias, repo=repo, issue_id="ENG-9002"))
    assert excinfo.value.code == "worktree_held_by_binding"
    assert excinfo.value.worktree_identity == identity
    assert [(h.kind, h.holder_id, h.issue_id) for h in excinfo.value.holders] == [
        ("binding", "roadmap:held-by-binding", "ENG-9001")
    ]
    assert excinfo.value.holders[0].claims == (identity,)
    assert isinstance(excinfo.value, ValueError)
    assert _lease_and_event_counts(database) == before

    # The identical refusal through ``register_in`` on the caller's own
    # transaction: nothing of that transaction's earlier work survives
    # either, exactly like the established zero-write refusals.
    with (
        pytest.raises(worktrees_module.WorktreeHeldRefusal),
        database.transaction() as connection,
    ):
        leases.register_in(
            connection, _lease_request(alias, repo=repo, issue_id="ENG-9002")
        )
    assert _lease_and_event_counts(database) == before

    # The registering issue's OWN binding is its lane: allowed.
    own = leases.register(_lease_request(alias, repo=repo, issue_id="ENG-9001"))
    assert own.worktree_identity == identity
    assert _lease_and_event_counts(database)[0] == before[0] + 1


def test_register_in_ignores_a_terminal_issues_stale_binding_claim(
    database: Database, tmp_path: Path
) -> None:
    """The same terminal classification ``bind_node_in`` uses: a binding
    whose issue is ``done`` no longer holds its claims for any live
    comparison, so a fresh lease at that checkout registers."""

    repo, _linked, alias, identity = _real_lane_with_alias(tmp_path)
    _seed_admitted_issue(database, "ENG-9011", state="done")
    _seed_admitted_issue(database, "ENG-9012", state="in_development")
    _seed_bound_holder(
        database,
        node_id="roadmap:held-by-done",
        issue_id="ENG-9011",
        claims=[identity],
    )
    lease = _production_leases(database).register(
        _lease_request(alias, repo=repo, issue_id="ENG-9012")
    )
    assert lease.worktree_identity == identity


def _real_lane_with_two_aliases(tmp_path: Path) -> tuple[Path, Path, Path, Path, str]:
    repo = tmp_path / "repo"
    _real_commit(repo, message="seed")
    linked = tmp_path / "linked-two-aliases"
    _run_git(("worktree", "add", "-q", str(linked), "-b", "feature/two-aliases"), repo)
    alias_a = tmp_path / "linked-two-aliases-a"
    alias_a.symlink_to(linked, target_is_directory=True)
    alias_b = tmp_path / "linked-two-aliases-b"
    alias_b.symlink_to(linked, target_is_directory=True)
    return repo, linked, alias_a, alias_b, compute_git_worktree_identity(str(linked))


def test_register_in_refuses_a_worktree_held_by_another_issues_live_lease(
    database: Database, tmp_path: Path
) -> None:
    """Pre-submission critique of correction 285893f, finding 1: another
    issue's LIVE LEASE on an alias of the identical physical checkout is
    an exclusive holder for ``register_in`` too, not just a binding or a
    packet. Identity reconciliation alone only ever refuses a checkout
    with MORE THAN ONE distinct durable seed -- a SECOND alias of the
    SAME checkout resolves to the identical ``wt:phys`` identity, a seed
    MATCH rather than a conflict, so it passes that resolution cleanly
    and (before this fix) nothing else stopped a second issue from
    leasing it too. ISSUE-A leases ``alias_a``; ISSUE-B registering
    ``alias_b`` (the SAME physical checkout, a DIFFERENT alias) refuses
    ``WorktreeHeldRefusal`` (``code == worktree_held_by_lease``) naming
    ISSUE-A's own lease, with ZERO writes. ISSUE-A registering a THIRD
    alias of its own checkout is unaffected (its lane IS that lease,
    excluded by ``except_issue``), and once ISSUE-A's lease is
    RECLAIMED it is no longer a holder at all."""

    repo, linked, alias_a, alias_b, identity = _real_lane_with_two_aliases(tmp_path)
    leases = _production_leases(database)
    holder = leases.register(_lease_request(alias_a, repo=repo, issue_id="ENG-9111"))
    assert holder.worktree_identity == identity
    before = _lease_and_event_counts(database)

    with pytest.raises(worktrees_module.WorktreeHeldRefusal) as excinfo:
        leases.register(_lease_request(alias_b, repo=repo, issue_id="ENG-9112"))
    assert excinfo.value.code == "worktree_held_by_lease"
    assert excinfo.value.worktree_identity == identity
    assert [(h.kind, h.holder_id, h.issue_id) for h in excinfo.value.holders] == [
        ("lease", holder.lease_id, "ENG-9111")
    ]
    assert excinfo.value.holders[0].claims == (identity,)
    assert isinstance(excinfo.value, ValueError)
    assert _lease_and_event_counts(database) == before

    # The identical refusal through ``register_in`` on the caller's own
    # transaction: nothing of that transaction's earlier work survives.
    with (
        pytest.raises(worktrees_module.WorktreeHeldRefusal),
        database.transaction() as connection,
    ):
        leases.register_in(
            connection, _lease_request(alias_b, repo=repo, issue_id="ENG-9112")
        )
    assert _lease_and_event_counts(database) == before

    # ISSUE-A registering a THIRD alias of its OWN checkout is its own
    # lane (excluded by ``except_issue``): never refused by this check.
    alias_c = tmp_path / "linked-two-aliases-c"
    alias_c.symlink_to(linked, target_is_directory=True)
    own = leases.register(_lease_request(alias_c, repo=repo, issue_id="ENG-9111"))
    assert own.worktree_identity == identity
    assert _lease_and_event_counts(database)[0] == before[0] + 1

    # A RECLAIMED lease of another issue is not a holder at all -- both
    # of ISSUE-A's own live leases (``holder`` and ``own``) are reclaimed
    # here so a THIRD issue's registration is proven against no live
    # ISSUE-A lease remaining at all, not merely against ``holder``.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET state = 'reclaimed' "
            "WHERE lease_id IN (?, ?)",
            (holder.lease_id, own.lease_id),
        )
    reclaimed_before = _lease_and_event_counts(database)
    third = leases.register(_lease_request(alias_b, repo=repo, issue_id="ENG-9113"))
    assert third.worktree_identity == identity
    assert _lease_and_event_counts(database)[0] == reclaimed_before[0] + 1


@pytest.mark.parametrize(
    ("state", "refuses"),
    [("reserved", True), ("returned", True), ("planned", False), ("accepted", False)],
)
def test_register_in_refuses_a_worktree_held_by_a_claim_holding_packet(
    database: Database, tmp_path: Path, state: str, refuses: bool
) -> None:
    """Packet 2: a ``reserved`` or ``returned`` packet holds its worktree
    claim until settlement (the SAME claim-holding set ``build_graph``
    uses) and refuses ``worktree_held_by_packet`` with zero writes --
    for ANY issue's packet, including the registering issue's own
    (INFRA-371 packet 1: no same-issue exemption from an exclusive
    worktree conflict). A ``planned`` packet is durable identity
    evidence only, and a settled one holds nothing."""

    repo, linked, alias, identity = _real_lane_with_alias(tmp_path)
    _seed_admitted_issue(database, "ENG-9021", state="in_development")
    _seed_packet_holder(
        database,
        packet_id="pkt-holder",
        issue_id="ENG-9021",
        state=state,
        worktree=str(linked),
        worktree_identity=identity,
    )
    leases = _production_leases(database)
    before = _lease_and_event_counts(database)
    request = _lease_request(alias, repo=repo, issue_id="ENG-9021")
    if not refuses:
        assert leases.register(request).worktree_identity == identity
        return
    with pytest.raises(worktrees_module.WorktreeHeldRefusal) as excinfo:
        leases.register(request)
    assert excinfo.value.code == "worktree_held_by_packet"
    assert [(h.kind, h.holder_id) for h in excinfo.value.holders] == [
        ("packet", "pkt-holder")
    ]
    assert _lease_and_event_counts(database) == before


def test_register_in_refuses_typed_against_an_unprovable_binding_holder(
    database: Database, tmp_path: Path
) -> None:
    """A live binding still holding a pre-correction raw ``worktree:``
    claim resolves to ``wt:legacy:<node_id>`` and can never be proven
    distinct from the checkout being leased: the registration refuses
    ``WorktreeIdentityUnprovableRefusal`` (``code == worktree_identity_
    unprovable``) with zero writes, exactly like every other worktree
    comparison in the project, instead of guessing either way."""

    repo, _linked, alias, _identity = _real_lane_with_alias(tmp_path)
    _seed_admitted_issue(database, "ENG-9031", state="in_development")
    _seed_admitted_issue(database, "ENG-9032", state="in_development")
    _seed_bound_holder(
        database,
        node_id="roadmap:legacy-holder",
        issue_id="ENG-9031",
        claims=["worktree:/somewhere/else"],
    )
    leases = _production_leases(database)
    before = _lease_and_event_counts(database)
    with pytest.raises(worktrees_module.WorktreeIdentityUnprovableRefusal) as excinfo:
        leases.register(_lease_request(alias, repo=repo, issue_id="ENG-9032"))
    assert excinfo.value.code == "worktree_identity_unprovable"
    assert "roadmap:legacy-holder" in str(excinfo.value)
    assert _lease_and_event_counts(database) == before


def _break_git_head(checkout: Path) -> bytes:
    head = checkout / ".git" / "HEAD"
    original = head.read_bytes()
    head.write_bytes(b"not a ref\n")
    return original


def test_register_in_types_a_composed_backfill_refusal_for_another_row(
    database: Database, tmp_path: Path
) -> None:
    """Pre-submission critique of correction 285893f, finding 2: the
    composed ``backfill_worktree_identities_in`` call in ``register_in``
    used to run OUTSIDE the ``WorktreeIdentityUnprovable ->
    WorktreeIdentityUnprovableRefusal`` translation every other
    resolution in this method gets. A legacy (``worktree_identity IS
    NULL``) packet row whose checkout has a broken ``.git`` (``git
    rev-parse`` exits non-zero) makes ``graph_lifecycle.backfill_
    worktree_identities_in`` raise ``WorktreeIdentityOperationalRefusal``
    for THAT row while converting the project's backlog -- and, before
    this fix, that raw exception propagated straight out of
    ``register_in`` past this write boundary's own typed vocabulary,
    for a lease registration of a COMPLETELY UNRELATED issue at a
    COMPLETELY UNRELATED checkout. It now refuses the typed
    ``WorktreeBackfillRefusal`` (a ``WorktreeIdentityUnprovableRefusal``
    subclass, never the raw ``graph_lifecycle`` exception, ``code ==
    worktree_identity_unprovable``, naming the offending row's id and
    checkout path), with ZERO writes: no lease row, no event, and the
    legacy row stays NULL for retry."""

    broken = tmp_path / "legacy-broken-head"
    _real_commit(broken, message="seed")
    _seed_packet_holder(
        database,
        packet_id="pkt-legacy-broken",
        issue_id="OTHER-9201",
        state="planned",
        worktree=str(broken),
        worktree_identity=None,
    )
    original_head = _break_git_head(broken)

    repo = tmp_path / "repo"
    _real_commit(repo, message="seed")
    linked = tmp_path / "unrelated-linked"
    _run_git(("worktree", "add", "-q", str(linked), "-b", "feature/unrelated"), repo)

    leases = _production_leases(database)
    before = _lease_and_event_counts(database)
    try:
        with pytest.raises(worktrees_module.WorktreeBackfillRefusal) as excinfo:
            leases.register(_lease_request(linked, repo=repo, issue_id="ENG-9202"))
    finally:
        (broken / ".git" / "HEAD").write_bytes(original_head)
    assert excinfo.value.code == "worktree_identity_unprovable"
    assert excinfo.value.row_id == "pkt-legacy-broken"
    assert excinfo.value.checkout_path == os.path.realpath(str(broken))
    assert isinstance(
        excinfo.value, worktrees_module.WorktreeIdentityUnprovableRefusal
    )
    assert isinstance(excinfo.value, ValueError)
    assert not isinstance(excinfo.value, WorktreeIdentityOperationalRefusal)
    assert _lease_and_event_counts(database) == before
    assert (
        database.execute(
            "SELECT worktree_identity FROM subagent_packets WHERE packet_id = ?",
            ("pkt-legacy-broken",),
        ).fetchone()[0]
        is None
    )

    # Once the checkout is repaired, an unrelated registration converts
    # the same legacy row as an ordinary composed backfill side effect.
    lease = leases.register(_lease_request(linked, repo=repo, issue_id="ENG-9203"))
    assert lease.worktree_identity == compute_git_worktree_identity(str(linked))
    assert (
        database.execute(
            "SELECT worktree_identity FROM subagent_packets WHERE packet_id = ?",
            ("pkt-legacy-broken",),
        ).fetchone()[0]
        is not None
    )


def test_resolve_obligations_matches_packet_pending_by_checkout_key_across_aliases(
    database: Database, fake_git: FakeGit, registry: FakeRegistry, tmp_path: Path
) -> None:
    """INFRA-386/371: ``resolve_obligations``'s ``packet_pending`` match
    now goes through the lease's own ``checkout_key`` (migration 0123)
    when it is set, not the lease's ``path`` text alone -- so a packet
    recorded against a DIFFERENT alias of the IDENTICAL physical checkout
    is still found, something the old ``worktree = ? OR worktree LIKE ?``
    path comparison could never prove for two alias strings that are
    neither equal nor one a strict descendant of the other."""

    repo, linked, alias_a, alias_b, identity = _real_lane_with_two_aliases(tmp_path)
    leases = _production_leases(database)
    lease = leases.register(_lease_request(alias_a, repo=repo, issue_id="ENG-9401"))
    checkout_key = _lease_row(database, lease.lease_id)["checkout_key"]
    assert checkout_key == os.path.realpath(str(linked))

    # alias_b's own path text is neither equal to nor a strict descendant
    # of alias_a's -- the OLD path-only comparison would have missed a
    # packet recorded against it entirely.
    assert str(alias_b) != str(alias_a)
    assert not str(alias_b).startswith(str(alias_a) + os.sep)

    # A packet recorded against alias_b carries the SAME checkout_key:
    # the identical physical checkout, reached through a different alias.
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO subagent_packets(packet_id, issue_id, project_key, "
            "cell_id, session_id, generation, model_tier, effort, "
            "allowed_files_json, worktree, depends_on_json, red_test, "
            "verification_json, invariants, resource_note, state, "
            "created_at, updated_at, worktree_identity, checkout_key) "
            "VALUES ('pkt-alias-b', 'ENG-9401', 'demo', 'cell-1', "
            "'session-1', 1, 'sonnet', 'medium', '[]', ?, '[]', 'test_x', "
            "'[]', 'inv', 'note', 'reserved', ?, ?, ?, ?)",
            (
                str(alias_b),
                NOW.isoformat(),
                NOW.isoformat(),
                identity,
                checkout_key,
            ),
        )

    custodian = _auto_custodian(leases, fake_git, registry)
    obligations = custodian.resolve_obligations(leases.get(lease.lease_id))
    assert ("packet_pending", "pkt-alias-b") in [
        (o.kind, o.identity) for o in obligations
    ]


def test_resolve_obligations_defers_to_path_match_when_lease_checkout_key_is_null(
    database: Database, fake_git: FakeGit, registry: FakeRegistry, tmp_path: Path
) -> None:
    """A ``wt:legacy:`` (or otherwise unbackfilled) lease's own
    ``checkout_key`` is NULL -- an unprovable identity that can never be
    proven equal (or unequal) to anything -- so ``packet_pending`` never
    attempts identity comparison for it and falls back to the exact
    pre-0123 path match instead: a packet naming the lease's own path is
    still found (the checkout is KEPT, deferred, never silently
    reclaimed just because identity comparison could not be attempted)."""

    repo, _linked, alias_a, _alias_b, _identity = _real_lane_with_two_aliases(tmp_path)
    leases = _production_leases(database)
    lease = leases.register(_lease_request(alias_a, repo=repo, issue_id="ENG-9402"))

    # Simulate a pre-0123 (or otherwise unprovable) row: NULL identity and
    # checkout_key on the live lease itself.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET worktree_identity = NULL, "
            "checkout_key = NULL WHERE lease_id = ?",
            (lease.lease_id,),
        )
    assert _lease_row(database, lease.lease_id)["checkout_key"] is None

    _insert_reserved_packet(
        database, "pkt-legacy-path", worktree=str(alias_a), tool_use_id=None
    )

    custodian = _auto_custodian(leases, fake_git, registry)
    obligations = custodian.resolve_obligations(leases.get(lease.lease_id))
    assert ("packet_pending", "pkt-legacy-path") in [
        (o.kind, o.identity) for o in obligations
    ]
# --- INFRA-432: never reclaim a checkout a live process is using ----------


@dataclass(frozen=True)
class FakeProcess:
    """One live process, shaped exactly like the fields
    :class:`hermes_orchestrator.process_identity.ProcessCandidate`
    exposes and this check reads."""

    pid: int
    argv: tuple[str, ...] = ()
    cwd: str | None = None
    executable: str | None = None
    venv_launcher: str | None = None
    #: INFRA-465: the ``kill`` line names each pid by its start time, so
    #: a listed process carries one (``None`` withholds its ``kill``).
    create_time: float | None = 1.79e9


def _custodian_with_processes(
    leases: WorktreeLeases,
    registry: FakeRegistry,
    fake_git: FakeGit,
    processes: object,
) -> WorktreeCustodian:
    return WorktreeCustodian(
        leases,
        registry,
        fake_git,
        now=lambda: NOW,
        max_proof_age_seconds=900.0,
        processes=processes,
    )


#: The incident itself: six test runners executing the worktree's own
#: interpreter while the supported cleanup removed the checkout.
TEST_RUNNER = FakeProcess(
    pid=4242,
    argv=(f"{WORKTREE}/.venv/bin/python", "-m", "pytest", "tests/test_db.py"),
    cwd="/somewhere/else",
    executable=f"{WORKTREE}/.venv/bin/python",
)


#: The SAME incident as ``TEST_RUNNER``, observed the way the operating
#: system actually reports it (correction 4f3c7412). Every worktree venv's
#: ``bin/python`` is a SYMLINK to the interpreter it was built from, and a
#: macOS framework CPython additionally re-execs itself and REWRITES its own
#: argv, so both ``exe()`` and ``argv[0]`` name the Homebrew framework
#: binary -- outside every checkout. ``__PYVENV_LAUNCHER__`` (captured as
#: ``venv_launcher``) is what still names the checkout.
FRAMEWORK_BINARY = (
    "/opt/homebrew/Cellar/python@3.13/3.13.12_1/Frameworks/Python.framework"
    "/Versions/3.13/Resources/Python.app/Contents/MacOS/Python"
)
RESOLVED_TEST_RUNNER = FakeProcess(
    pid=4343,
    argv=(FRAMEWORK_BINARY, "-m", "pytest", "tests/test_db.py"),
    cwd="/somewhere/else",
    executable=FRAMEWORK_BINARY,
    venv_launcher=f"{WORKTREE}/.venv/bin/python",
)


def test_reclaim_defers_on_a_symlinked_checkout_interpreter_seen_resolved(
    leases: WorktreeLeases, registry: FakeRegistry, fake_git: FakeGit
) -> None:
    """The incident as the OS really reports it: nothing the process
    presents about its executable is inside the checkout any more -- both
    ``executable`` and ``argv[0]`` are the resolved framework binary and
    the cwd is elsewhere -- and it is still detected, from the unresolved
    launcher path alone."""

    custodian = _custodian_with_processes(
        leases, registry, fake_git, lambda: (RESOLVED_TEST_RUNNER,)
    )
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    before_commands = list(fake_git.commands)

    with pytest.raises(CleanupBlocked) as raised:
        custodian.reclaim(lease_id, proof)

    assert "pid 4343" in str(raised.value)
    assert WORKTREE in fake_git.worktree_paths
    assert fake_git.commands == before_commands
    assert leases.get(lease_id).state == "checkpointed"


def _sleeper(interpreter: Path | str, cwd: Path) -> subprocess.Popen[bytes]:
    """A real child process running ``interpreter``, started from ``cwd``,
    which has PROVEN it reached python before this returns.

    It prints one byte and then sleeps; reading that byte is the
    synchronisation (no sleep loop, no ``pgrep``). The caller kills and
    reaps it by its own explicit pid.
    """

    process = subprocess.Popen(
        [
            str(interpreter),
            "-c",
            "import sys, time; sys.stdout.write('r'); sys.stdout.flush();"
            " time.sleep(120)",
        ],
        cwd=str(cwd),
        stdout=subprocess.PIPE,
    )
    assert process.stdout is not None
    assert process.stdout.read(1) == b"r"
    return process


def test_a_real_symlinked_venv_python_is_detected_from_an_outside_cwd(
    tmp_path: Path,
) -> None:
    """Acceptance 1's ".venv python" half and acceptance 4, against REAL
    processes and the REAL scan (correction 4f3c7412).

    A genuine ``<checkout>/.venv/bin/python`` symlink -- the exact shape
    every issue worktree's venv has on this host, a link to the Homebrew
    framework interpreter -- is executed from ``cwd`` OUTSIDE the
    checkout. Before this correction the check missed it entirely:
    ``psutil.exe()`` and ``argv[0]`` both report the resolved framework
    binary, and even resolving ``<checkout>/.venv/bin/python`` by hand
    lands outside the checkout.

    The control in the same scan is a sibling sleeper on the SAME
    interpreter reached by its own path, from the same outside cwd:
    that one must not be detected, or "detected" would only mean "is a
    python".
    """

    checkout = tmp_path / "hermes-orchestrator-issue-ENG-8801"
    (checkout / ".venv" / "bin").mkdir(parents=True)
    venv_python = checkout / ".venv" / "bin" / "python"
    venv_python.symlink_to(sys.executable)
    (checkout / ".venv" / "pyvenv.cfg").write_text(
        f"home = {Path(sys.executable).resolve().parent}\n"
        "include-system-site-packages = false\n",
        encoding="utf-8",
    )
    # The link really does resolve OUT of the checkout: that is the whole
    # reason the resolved observations cannot see this.
    assert venv_python.is_symlink()
    assert not venv_python.resolve().is_relative_to(checkout.resolve())

    outside = tmp_path / "elsewhere"
    outside.mkdir()

    inside = _sleeper(venv_python, outside)
    control = _sleeper(sys.executable, outside)
    try:
        scan = _default_process_candidates()
        using = {pid for pid, _ in processes_using_checkout(checkout, scan)}
        assert inside.pid in using
        assert control.pid not in using
    finally:
        for process in (inside, control):
            process.kill()
            process.wait(timeout=30)
            if process.stdout is not None:
                process.stdout.close()


def test_reclaim_defers_while_a_process_executes_the_checkout_interpreter(
    leases: WorktreeLeases, registry: FakeRegistry, fake_git: FakeGit
) -> None:
    """The INFRA-432 incident, at the real entry point: the lease is clean,
    pushed and fully proven, so every pre-existing gate says "reclaim" --
    but a live, UNREGISTERED process is executing
    ``<worktree>/.venv/bin/python``. The cleanup defers, names the pid and
    its command, names the clearing action, leaves the worktree on disk
    and writes nothing."""

    custodian = _custodian_with_processes(
        leases, registry, fake_git, lambda: (TEST_RUNNER,)
    )
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    before_commands = list(fake_git.commands)
    before_state = leases.get(lease_id).state

    with pytest.raises(CleanupBlocked) as raised:
        custodian.reclaim(lease_id, proof)

    message = str(raised.value)
    assert "pid 4242" in message
    assert "pytest" in message
    assert WORKTREE in message
    assert LIVE_PROCESS_CLEARING_ACTION in message
    # Zero writes and zero effect: the checkout is still there, the lease
    # is exactly as it was, and no git command ran.
    assert WORKTREE in fake_git.worktree_paths
    assert fake_git.commands == before_commands
    assert leases.get(lease_id).state == before_state == "checkpointed"


def test_reclaim_defers_while_a_process_sits_in_the_checkout(
    leases: WorktreeLeases, registry: FakeRegistry, fake_git: FakeGit
) -> None:
    """The other half of the rule: an unrelated executable whose CURRENT
    WORKING DIRECTORY is inside the checkout defers it too."""

    shell = FakeProcess(
        pid=77,
        argv=("/bin/zsh", "-l"),
        cwd=f"{WORKTREE}/src",
        executable="/bin/zsh",
    )
    custodian = _custodian_with_processes(
        leases, registry, fake_git, lambda: (shell,)
    )
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)

    with pytest.raises(CleanupBlocked, match="pid 77"):
        custodian.reclaim(lease_id, proof)

    assert WORKTREE in fake_git.worktree_paths
    assert leases.get(lease_id).state == "checkpointed"


def test_a_deferred_cleanup_names_the_kill_and_the_rerun_command(
    leases: WorktreeLeases, registry: FakeRegistry, fake_git: FakeGit
) -> None:
    """Retroactive-first-run audit MINOR (2026-09-21): the ``cwd`` half
    of the rule means one abandoned shell sitting in a worktree defers
    that lease indefinitely, and the operator rule is that every
    fail-closed state carries a clearing command an agent can RUN.

    So the defer names all three: the exact pids, the exact ``kill``
    for those pids, and the existing command that re-lists whatever is
    still holding the checkout and retries the cleanup. No override
    flag, and no process is exempted -- the deferral itself is correct,
    it was only unactionable."""

    shell = FakeProcess(
        pid=77, argv=("/bin/zsh", "-l"), cwd=f"{WORKTREE}/src", executable="/bin/zsh"
    )
    watcher = FakeProcess(
        pid=78,
        argv=("tail", "-f", "log"),
        cwd=WORKTREE,
        executable="/usr/bin/tail",
    )
    custodian = _custodian_with_processes(
        leases, registry, fake_git, lambda: (shell, watcher)
    )
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    before_commands = list(fake_git.commands)

    with pytest.raises(CleanupBlocked) as raised:
        custodian.reclaim(lease_id, proof)

    message = str(raised.value)
    assert "pid 77" in message and "pid 78" in message
    assert "`kill 77 78`" in message
    assert LIVE_PROCESS_LISTING_COMMAND in message
    assert LIVE_PROCESS_CLEARING_ACTION in message
    # Still zero writes and zero effect.
    assert WORKTREE in fake_git.worktree_paths
    assert fake_git.commands == before_commands
    assert leases.get(lease_id).state == "checkpointed"


def test_the_named_cleanup_rerun_command_is_real(
    leases: WorktreeLeases, registry: FakeRegistry, fake_git: FakeGit
) -> None:
    """A clearing command that does not exist is worse than none.

    The line the refusal prints is checked against argparse and against
    the command model: ``hermes-command`` is a real subcommand taking
    ``--json``, and the payload it names validates as
    ``RequestCleanupCommand`` -- whose only field besides the intent is
    the project key, so nothing else has to be guessed. The sweep that
    command runs reports the same pid listing in its ``skipped`` detail
    (``reclaim_completed``), which is what makes it a RE-LISTING."""

    import hermes_orchestrator.cli as cli_module
    from hermes_orchestrator.hermes_tools import RequestCleanupCommand

    parser = cli_module._parser()
    root = parser._subparsers._group_actions[0].choices
    # INFRA-582 slice 2: hook entry points live under the hidden ``hook``.
    choices = root["hook"]._subparsers._group_actions[0].choices
    assert "hermes-command" in choices
    assert "--json" in choices["hermes-command"].format_usage()

    prefix = "hermes-orchestrator hermes-command --json "
    assert LIVE_PROCESS_LISTING_COMMAND.startswith(prefix)
    payload = json.loads(LIVE_PROCESS_LISTING_COMMAND[len(prefix) :].strip("'"))
    command = RequestCleanupCommand(**payload)
    assert command.intent == "request_cleanup"
    assert set(payload) == {"intent", "project_key"}

    custodian = _custodian_with_processes(
        leases,
        registry,
        fake_git,
        lambda: (
            FakeProcess(
                pid=77,
                argv=("/bin/zsh", "-l"),
                cwd=WORKTREE,
                executable="/bin/zsh",
            ),
        ),
    )
    register(leases)
    result = custodian.reclaim_completed("demo", {"ENG-431"})
    detail = result["skipped"][0]["detail"]
    assert "`kill 77`" in detail
    assert LIVE_PROCESS_LISTING_COMMAND in detail


def test_a_registered_seat_holder_is_named_as_its_seat_and_never_killed(
    leases: WorktreeLeases, registry: FakeRegistry, fake_git: FakeGit
) -> None:
    """Correction 4f3c7412, packet 2: a refusal never tells an agent to
    ``kill`` a pid this harness itself bound.

    Against the live process table the previous message produced
    ``kill 819 872 1143 1380 44023`` -- 1143 was the live lead and 1380
    its sidecar. Here the same two shapes hold the checkout alongside a
    stray shell: the bound pair is named as the seat it is, with the
    supported rotation, and ONLY the stray shell is offered to ``kill``.
    """

    lead = FakeProcess(
        pid=1143,
        argv=("/Users/x/.local/bin/claude", "--resume", "abc"),
        cwd=WORKTREE,
        executable="/Users/x/.local/bin/claude",
    )
    sidecar = FakeProcess(
        pid=1380, argv=("node", "hermes-control"), cwd=WORKTREE, executable="/bin/node"
    )
    stray = FakeProcess(
        pid=872, argv=("/bin/zsh", "-lic"), cwd=WORKTREE, executable="/bin/zsh"
    )
    custodian = WorktreeCustodian(
        leases,
        registry,
        fake_git,
        now=lambda: NOW,
        max_proof_age_seconds=900.0,
        processes=lambda: (lead, sidecar, stray),
        seat_bindings=lambda: {
            1143: SeatHolder(
                seat="the registered seat of cell 'ao-lead' session 's-1'",
                release=(
                    "rotate that seat (`hermes-orchestrator rotate-lead "
                    "--cell ao-lead`) rather than killing it"
                ),
            ),
            1380: SeatHolder(
                seat="the registered sidecar of cell 'ao-lead' session 's-1'",
                release=(
                    "rotate that seat (`hermes-orchestrator rotate-lead "
                    "--cell ao-lead`) rather than killing it"
                ),
            ),
        },
    )
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    before_commands = list(fake_git.commands)

    with pytest.raises(CleanupBlocked) as raised:
        custodian.reclaim(lease_id, proof)

    message = str(raised.value)
    # All three still DEFER the cleanup -- packet 2 changes what the
    # refusal says to do, never what it refuses.
    assert "pid 1143" in message and "pid 1380" in message
    assert "pid 872" in message
    # The bound pair is named as the seat, with the rotation.
    assert "pid 1143 is the registered seat of cell 'ao-lead'" in message
    assert "hermes-orchestrator rotate-lead --cell ao-lead" in message
    assert "pid 1380 is the registered sidecar" in message
    # ... and ONLY the unregistered holder is offered to kill.
    assert "`kill 872`" in message
    assert "1143" not in message.split("`kill ")[1]
    assert "1380" not in message.split("`kill ")[1]
    # Still a pure read gate.
    assert WORKTREE in fake_git.worktree_paths
    assert fake_git.commands == before_commands
    assert leases.get(lease_id).state == "checkpointed"


def test_a_leased_worker_pid_is_named_as_its_lease_and_never_killed(
    leases: WorktreeLeases, registry: FakeRegistry, fake_git: FakeGit
) -> None:
    """The second binding surface, with no injected seat reader at all:
    a pid carrying an ACTIVE process lease is the harness's own worker.
    ``_bound_processes`` already reads these rows (by cwd); this reads
    the same rows by pid, so no new query and no new dependency."""

    registry.leases.append(
        FakeProcessLease(
            lease_id="pl-1", cwd="/elsewhere", pid=4242, kind="claude_lead"
        )
    )
    worker = FakeProcess(
        pid=4242,
        argv=("/opt/py", "-m", "pytest"),
        cwd=WORKTREE,
        executable="/opt/py",
    )
    stray = FakeProcess(
        pid=99, argv=("tail", "-f"), cwd=WORKTREE, executable="/usr/bin/tail"
    )
    custodian = _custodian_with_processes(
        leases, registry, fake_git, lambda: (worker, stray)
    )
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)

    with pytest.raises(CleanupBlocked) as raised:
        custodian.reclaim(lease_id, proof)

    message = str(raised.value)
    assert "pid 4242 is registered process lease pl-1 (claude_lead)" in message
    assert "hermes-orchestrator reconcile" in message
    assert "`kill 99`" in message
    assert "4242" not in message.split("`kill ")[1]


def test_no_kill_is_offered_when_every_holder_is_a_registered_seat(
    leases: WorktreeLeases, registry: FakeRegistry, fake_git: FakeGit
) -> None:
    """With nothing unregistered left there is no honest ``kill`` to
    print, so the refusal says so instead of printing an empty one --
    and still names the rotation and the re-listing command, so the
    state stays clearable."""

    lead = FakeProcess(
        pid=1143, argv=("claude", "--resume"), cwd=WORKTREE, executable="/bin/claude"
    )
    custodian = WorktreeCustodian(
        leases,
        registry,
        fake_git,
        now=lambda: NOW,
        max_proof_age_seconds=900.0,
        processes=lambda: (lead,),
        seat_bindings=lambda: {
            1143: SeatHolder(
                seat="the registered seat of cell 'c'", release="rotate it"
            )
        },
    )
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)

    with pytest.raises(CleanupBlocked) as raised:
        custodian.reclaim(lease_id, proof)

    message = str(raised.value)
    assert "`kill " not in message  # no kill INVOCATION is printed
    assert "every holder named here is a registered seat" in message
    assert LIVE_PROCESS_LISTING_COMMAND in message


def test_an_unreadable_seat_binding_withholds_the_kill_rather_than_guessing(
    leases: WorktreeLeases, registry: FakeRegistry, fake_git: FakeGit
) -> None:
    """"Cannot classify" must not become "safe to kill": if the seat
    bindings cannot be read, one of these pids may well be a seat, so
    the refusal names the pids and the re-listing command and offers no
    ``kill`` at all."""

    def broken() -> Mapping[int, SeatHolder]:
        raise sqlite3.OperationalError("no such table: channel_registrations")

    custodian = WorktreeCustodian(
        leases,
        registry,
        fake_git,
        now=lambda: NOW,
        max_proof_age_seconds=900.0,
        processes=lambda: (
            FakeProcess(
                pid=77, argv=("/bin/zsh",), cwd=WORKTREE, executable="/bin/zsh"
            ),
        ),
        seat_bindings=broken,
    )
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)

    with pytest.raises(CleanupBlocked) as raised:
        custodian.reclaim(lease_id, proof)

    message = str(raised.value)
    assert "pid 77" in message
    assert "`kill " not in message  # no kill INVOCATION is printed
    assert "the seat bindings could not be read" in message
    assert LIVE_PROCESS_LISTING_COMMAND in message


def test_the_named_seat_release_commands_are_real(database: Database) -> None:
    """A release path that does not exist is worse than none.

    Both commands the production reader prints are checked against
    argparse, and the reader itself is run against a REAL
    ``channel_registrations`` table so the columns it reads are the
    columns that exist: a reviewer-seat cell gets ``reviewer-seat
    rotate``, any other cell gets ``rotate-lead --cell``, and both the
    seat pid and the sidecar pid are classified.
    """

    import hermes_orchestrator.cli as cli_module
    from hermes_orchestrator.reviewer_seats import reviewer_seat_cell_id

    choices = cli_module._parser()._subparsers._group_actions[0].choices
    # INFRA-582 slice 2: ``rotate-lead`` is an alias of ``seat rotate``.
    seat = choices["seat"]._subparsers._group_actions[0].choices
    assert "rotate" in seat
    assert "--cell" in seat["rotate"].format_usage()
    assert "reviewer-seat" in choices
    reviewer_actions = (
        choices["reviewer-seat"]._subparsers._group_actions[0].choices
    )
    assert "rotate" in reviewer_actions
    rotate_usage = reviewer_actions["rotate"].format_usage()
    for flag in ("--project", "--session", "--expected-generation"):
        assert flag in rotate_usage

    with database.transaction() as connection:
        for cell_id, session_id, seat_pid, peer_pid in (
            ("ao-lead", "s-lead", 1143, 1380),
            (reviewer_seat_cell_id("demo"), "s-rev", 2001, 2002),
        ):
            connection.execute(
                "INSERT INTO channel_registrations(registration_id, "
                "project_key, cell_id, session_id, profile_alias, "
                "generation, state, connected_at, seat_pid, peer_pid) "
                "VALUES(?, 'demo', ?, ?, 'alias', 7, 'active', ?, ?, ?)",
                (
                    f"reg-{cell_id}",
                    cell_id,
                    session_id,
                    NOW.isoformat(),
                    seat_pid,
                    peer_pid,
                ),
            )

    holders = channel_registration_seats(database)
    assert set(holders) == {1143, 1380, 2001, 2002}
    assert "rotate-lead --cell ao-lead" in holders[1143].release
    assert "sidecar" in holders[1380].seat
    assert "reviewer-seat rotate" in holders[2001].release
    assert "--expected-generation 7" in holders[2001].release


def test_reclaim_removes_exactly_as_before_when_nothing_uses_the_checkout(
    leases: WorktreeLeases, registry: FakeRegistry, fake_git: FakeGit
) -> None:
    """Byte-identical to the behaviour without this check: a worktree
    nothing is running out of is removed, pruned and recorded exactly as
    ``test_reclaim_uses_git_worktree_remove_then_prune`` proves."""

    elsewhere = FakeProcess(
        pid=9,
        argv=("/usr/bin/python3", "-m", "pytest"),
        cwd="/repo",
        executable="/usr/bin/python3",
    )
    custodian = _custodian_with_processes(
        leases, registry, fake_git, lambda: (elsewhere,)
    )
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)

    result = custodian.reclaim(lease_id, proof)

    assert result.removed is True
    assert [c for c in fake_git.commands if c[0] == "worktree"] == [
        ("worktree", "remove", WORKTREE),
        ("worktree", "prune"),
        ("worktree", "list"),
    ]
    assert leases.get(lease_id).state == "reclaimed"


def test_reclaim_defers_when_the_process_listing_fails(
    leases: WorktreeLeases, registry: FakeRegistry, fake_git: FakeGit
) -> None:
    """"Nothing is using it" is never assumed. A process lister that raises
    defers the cleanup (it does NOT raise into it, and it does NOT remove),
    and still names the clearing action."""

    def explode() -> tuple[FakeProcess, ...]:
        raise RuntimeError("ps unavailable")

    custodian = _custodian_with_processes(leases, registry, fake_git, explode)
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)
    before_commands = list(fake_git.commands)

    with pytest.raises(CleanupBlocked) as raised:
        custodian.reclaim(lease_id, proof)

    message = str(raised.value)
    assert "cannot list running processes (RuntimeError)" in message
    assert LIVE_PROCESS_CLEARING_ACTION in message
    assert WORKTREE in fake_git.worktree_paths
    assert fake_git.commands == before_commands
    assert leases.get(lease_id).state == "checkpointed"


def test_reclaim_ignores_a_sibling_checkout_with_a_common_path_prefix(
    leases: WorktreeLeases, registry: FakeRegistry, fake_git: FakeGit
) -> None:
    """``.../eng-431`` is not ``.../eng-43``: the match is on resolved path
    COMPONENTS, never a string prefix, so a process running out of a
    sibling checkout whose name is a prefix of this one never defers the
    wrong worktree -- and vice versa."""

    sibling = FakeProcess(
        pid=1234,
        argv=("/repo/.worktrees/eng-43/.venv/bin/python", "-m", "pytest"),
        cwd="/repo/.worktrees/eng-43",
        executable="/repo/.worktrees/eng-43/.venv/bin/python",
    )
    longer = FakeProcess(
        pid=5678,
        argv=("/repo/.worktrees/eng-4310/.venv/bin/python", "-m", "pytest"),
        cwd="/repo/.worktrees/eng-4310",
        executable="/repo/.worktrees/eng-4310/.venv/bin/python",
    )
    custodian = _custodian_with_processes(
        leases, registry, fake_git, lambda: (sibling, longer)
    )
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)

    result = custodian.reclaim(lease_id, proof)

    assert result.removed is True
    assert leases.get(lease_id).state == "reclaimed"


def test_reclaim_completed_strict_refuses_with_the_sanitized_live_process_reason(
    leases: WorktreeLeases, registry: FakeRegistry, fake_git: FakeGit
) -> None:
    """The strict, fail-closed path reports the same fact through its own
    sanitized reason grammar (``lease_id:reason``, never a path or a
    command line), refuses the WHOLE set, and mutates nothing."""

    custodian = _custodian_with_processes(
        leases, registry, fake_git, lambda: (TEST_RUNNER,)
    )
    lease_id = register(leases)
    checkpointed_proof(custodian, lease_id)
    before_commands = list(fake_git.commands)

    with pytest.raises(CleanupBlocked, match=f"{lease_id}:live_process"):
        custodian.reclaim_completed_strict("demo", {"ENG-431"})

    assert leases.get(lease_id).state == "checkpointed"
    assert fake_git.commands == before_commands
    assert WORKTREE in fake_git.worktree_paths


def test_reclaim_completed_skips_a_lease_whose_checkout_is_in_use(
    leases: WorktreeLeases, registry: FakeRegistry, fake_git: FakeGit
) -> None:
    """The sweeping entry point contains the defer as an ordinary skip, so
    one busy checkout never stops the others from being reclaimed."""

    custodian = _custodian_with_processes(
        leases, registry, fake_git, lambda: (TEST_RUNNER,)
    )
    lease_id = register(leases)

    result = custodian.reclaim_completed("demo", {"ENG-431"})

    assert result["reclaimed"] == []
    # ONE name for this condition on every surface: the sweep's skip
    # reason is the same LIVE_PROCESS_REASON the strict path refuses on.
    assert [item["reason"] for item in result["skipped"]] == [LIVE_PROCESS_REASON]
    assert "pid 4242" in result["skipped"][0]["detail"]
    assert LIVE_PROCESS_CLEARING_ACTION in result["skipped"][0]["detail"]
    assert WORKTREE in fake_git.worktree_paths
    # Skipped BEFORE the sweep checkpoints anything: zero writes.
    assert leases.get(lease_id).state == "active"


def test_the_cleanup_never_defers_on_the_checking_process_itself(
    leases: WorktreeLeases, registry: FakeRegistry, fake_git: FakeGit
) -> None:
    """"Stop those processes or wait for them to exit" is not an action a
    process can take against its OWN pid, so the custodian's own process
    never counts as a user of the checkout. Its git subprocesses are
    synchronous children that have already exited by the time this runs;
    anything else still running out of the checkout does count."""

    myself = FakeProcess(
        pid=os.getpid(),
        argv=("python", "-m", "hermes_orchestrator", "reconcile"),
        cwd=WORKTREE,
        executable="/usr/bin/python",
    )
    custodian = _custodian_with_processes(
        leases, registry, fake_git, lambda: (myself,)
    )
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)

    assert custodian.reclaim(lease_id, proof).removed is True
    assert WORKTREE not in fake_git.worktree_paths


def test_a_sweep_scans_the_process_table_once_for_every_lease(
    leases: WorktreeLeases, registry: FakeRegistry, fake_git: FakeGit
) -> None:
    """One listing per sweep, not one per lease: walking the table per
    lease cost 4.5 s for 50 leases against 0.9 s for one shared scan."""

    scans = 0

    issues = [f"ENG-100{index}" for index in range(4)]
    for index, issue_id in enumerate(issues):
        register(
            leases,
            issue_id=issue_id,
            path=f"{WORKTREE}-{index}",
            branch=f"feature/eng-100{index}",
        )

    def counted_listing() -> tuple[FakeProcess, ...]:
        nonlocal scans
        scans += 1
        return tuple(
            FakeProcess(pid=5000 + index, cwd=f"{WORKTREE}-{index}")
            for index in range(4)
        )

    custodian = _custodian_with_processes(
        leases, registry, fake_git, counted_listing
    )

    result = custodian.reclaim_completed("demo", set(issues))

    assert [item["reason"] for item in result["skipped"]] == [
        LIVE_PROCESS_REASON
    ] * 4
    assert scans == 1


# -- INFRA-386 correction c44c5c49 ----------------------------------------
# P1: the report classifies exactly what the sweep would act on.
# P2: a requested lease whose checkout is gone converges instead of
#     deferring ``git_unavailable`` on every attempt forever.


LEAD_CWD = "/repo-lead"
MAIN_CHECKOUT = "/main-checkout"
STATE_DIR = "/state"
ACTIVATION_CHECKOUT = "/state/checkouts/abc123def456"
FREE_SCRATCH = "/scratch/free"


def _sweep_exclusions() -> object:
    return protected_worktree_paths(
        repo_path=REPO,
        lead_cwd=LEAD_CWD,
        main_worktree=MAIN_CHECKOUT,
        state_dir=STATE_DIR,
    )


def test_the_report_protects_every_path_the_sweep_excludes_with_its_reason(
    leases: WorktreeLeases,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """P1 acceptance: ``repo_path``, the lead cwd, the main working tree
    and anything under the state dir are reported PROTECTED, naming the
    excluding rule, and never ``eligible``; every row left eligible is
    one the sweep would actually reclaim.

    The same four paths read ``untracked``/``held``-or-``eligible``
    without the exclusion set -- and the primary checkout's ``held`` is
    a ``live_process`` obligation whose detail tells an agent to KILL
    the operator's own shell, which is exactly what a protected row must
    never carry.
    """

    registry.processes.append(TEST_RUNNER)
    custodian = _auto_custodian(leases, fake_git, registry)
    listing = [
        MAIN_CHECKOUT,
        REPO,
        LEAD_CWD,
        ACTIVATION_CHECKOUT,
        FREE_SCRATCH,
    ]

    before = {
        entry["path"]: entry
        for entry in custodian.report_remaining("demo", git_worktrees=listing)
    }
    after = {
        entry["path"]: entry
        for entry in custodian.report_remaining(
            "demo", git_worktrees=listing, protected=_sweep_exclusions()
        )
    }

    # Before: the primary checkout is 'untracked eligible'-or-'held'
    # and its holder detail prescribes a kill.
    assert before[REPO]["status"] == "held"
    assert [item["kind"] for item in before[REPO]["obligations"]] == [
        "live_process"
    ]
    assert "kill " in before[REPO]["obligations"][0]["detail"]
    assert before[ACTIVATION_CHECKOUT]["status"] == "eligible"
    assert before[LEAD_CWD]["status"] == "eligible"
    assert before[MAIN_CHECKOUT]["status"] == "eligible"

    # After: each is protected, by name, with NO obligation at all.
    assert {path: after[path]["protected_reason"] for path in listing} == {
        REPO: "repo_path",
        LEAD_CWD: "lead_cwd",
        MAIN_CHECKOUT: "main_worktree",
        ACTIVATION_CHECKOUT: "state_dir",
        FREE_SCRATCH: None,
    }
    for path in (REPO, LEAD_CWD, MAIN_CHECKOUT, ACTIVATION_CHECKOUT):
        assert after[path]["state"] == "protected"
        assert after[path]["status"] == "protected"
        assert after[path]["obligations"] == []
    assert not any(
        "kill " in item["detail"]
        for entry in after.values()
        for item in entry["obligations"]
    )
    # The one path no exclusion covers keeps its real classification, so
    # the sweep's scope is unchanged where it was already right.
    assert after[FREE_SCRATCH]["state"] == "untracked"
    assert after[FREE_SCRATCH]["status"] == "eligible"
    assert [
        path
        for path, entry in after.items()
        if entry["status"] == "eligible"
    ] == [FREE_SCRATCH]


def test_the_report_and_the_sweep_ask_the_one_exclusion_predicate(
    leases: WorktreeLeases,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """P1 design: ONE predicate, never a second spelling. The report's
    ``protected_reason`` for every path is exactly what
    :func:`_untracked_sweep_excluded` -- the function the ``cli``
    untracked sweep filters its candidates with -- returns for it."""

    from hermes_orchestrator.cli import (
        _untracked_sweep_excluded as sweep_predicate,
    )

    assert sweep_predicate is _untracked_sweep_excluded
    protected = _sweep_exclusions()
    listing = [
        MAIN_CHECKOUT,
        REPO,
        LEAD_CWD,
        ACTIVATION_CHECKOUT,
        f"{STATE_DIR}/runtimes/r1",
        FREE_SCRATCH,
        # A sibling whose name merely STARTS with a protected path is
        # not under it, and is not protected.
        "/repo-lead-other",
        "/state-other/checkouts/x",
    ]
    custodian = _auto_custodian(leases, fake_git, registry)

    report = custodian.report_remaining(
        "demo", git_worktrees=listing, protected=protected
    )

    assert {entry["path"]: entry["protected_reason"] for entry in report} == {
        path: sweep_predicate(path, protected=protected) for path in listing
    }
    assert sweep_predicate("/repo-lead-other", protected=protected) is None
    assert sweep_predicate("/state-other/checkouts/x", protected=protected) is None
    assert (
        sweep_predicate(f"{STATE_DIR}/runtimes/r1", protected=protected)
        == "state_dir"
    )


def test_a_report_of_only_protected_paths_lists_no_process_at_all(
    leases: WorktreeLeases,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """P1 design: a protected row short-circuits BEFORE obligations are
    resolved, so a report whose every row is protected never walks the
    process table -- no psutil scan to produce kill text from."""

    scans = 0

    def counted_listing() -> tuple[FakeProcess, ...]:
        nonlocal scans
        scans += 1
        return (TEST_RUNNER,)

    custodian = _custodian_with_processes(
        leases, registry, fake_git, counted_listing
    )

    report = custodian.report_remaining(
        "demo",
        git_worktrees=[REPO, LEAD_CWD, MAIN_CHECKOUT, ACTIVATION_CHECKOUT],
        protected=_sweep_exclusions(),
    )

    assert scans == 0
    assert {entry["status"] for entry in report} == {"protected"}
    assert all(entry["obligations"] == [] for entry in report)


def test_a_leased_row_at_a_protected_path_is_never_reported_eligible(
    leases: WorktreeLeases,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """P1 acceptance, the leased half: a lease whose path IS a hard
    exclusion keeps its real lease state -- the lease is real -- but is
    reported ``protected`` with the reason rather than ``eligible``, so
    nothing reads it as something the sweep would reclaim."""

    lease_id = register(leases, issue_id="ENG-900", path=LEAD_CWD)
    custodian = _auto_custodian(leases, fake_git, registry)

    plain = {
        entry["path"]: entry
        for entry in custodian.report_remaining("demo", git_worktrees=[LEAD_CWD])
    }
    guarded = {
        entry["path"]: entry
        for entry in custodian.report_remaining(
            "demo", git_worktrees=[LEAD_CWD], protected=_sweep_exclusions()
        )
    }

    assert plain[LEAD_CWD]["status"] == "eligible"
    assert guarded[LEAD_CWD]["lease_id"] == lease_id
    assert guarded[LEAD_CWD]["state"] == "active"
    assert guarded[LEAD_CWD]["status"] == "protected"
    assert guarded[LEAD_CWD]["protected_reason"] == "lead_cwd"
    assert guarded[LEAD_CWD]["obligations"] == []


def _vanished(fake_git: FakeGit) -> None:
    """The checkout was removed out of band (the Coordinator's hand
    ``git worktree remove`` of 2026-09-21): git no longer registers it
    and the real ``GitPort.status_of`` raises on the missing path."""

    fake_git.worktree_paths = [REPO]
    fake_git.status_error = GitError(
        f"fatal: cannot change to '{WORKTREE}': No such file or directory"
    )


def test_a_requested_lease_whose_directory_is_gone_settles_on_the_first_attempt(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """P2 acceptance: the lease path is in NEITHER ``git worktree list``
    NOR on disk, so there is no directory to archive and nothing to
    force-remove. It converges through the existing removed-path
    receipt on the FIRST attempt -- zero deferrals, no backoff -- and
    the report no longer lists it at all."""

    lease_id = _requested(leases)
    _vanished(fake_git)
    custodian = _auto_custodian(leases, fake_git, registry)
    total = _all_event_count(database)

    first = custodian.reclaim_requested("demo", integration_branch="main")

    assert first["deferred"] == []
    assert first["archived"] == []
    assert first["reclaimed"] == [
        {
            "lease_id": lease_id,
            "issue_id": ISSUE,
            "path": WORKTREE,
            "head_sha": None,
            "retained_kind": None,
            "retained_ref": None,
            "archived": False,
            "absent": True,
        }
    ]
    row = _lease_row(database, lease_id)
    assert row["state"] == "reclaimed"
    assert row["cleanup_attempts"] == 0
    assert row["cleanup_last_reason"] is None
    assert row["cleanup_next_after"] is None
    assert row["cleanup_owner"] is None
    # The SAME receipt the removed-path convergence writes, and no
    # removal primitive was ever invoked -- only the prune and the
    # registration re-read ``_converge_removed`` already does.
    assert _events(database, lease_id)[-2:] == [
        (
            "worktree.cleanup_claimed",
            {
                "owner": "owner-1",
                "requested": True,
                "retained_kind": None,
                "retained_ref": None,
                "archived": False,
                "absent": True,
            },
        ),
        ("worktree.reclaimed", {"owner": "owner-1"}),
    ]
    assert _all_event_count(database) == total + 2
    # Only the absence READ, then the prune and registration re-read
    # ``_converge_removed`` already does. No removal primitive, forced
    # or plain, was ever invoked.
    assert fake_git.commands == [
        ("worktree", "list"),
        ("worktree", "prune"),
        ("worktree", "list"),
    ]
    assert registry.stop_calls == []

    # Replay: the settled lease is no longer selected, and the report
    # shows it settled rather than deferred.
    again = custodian.reclaim_requested(
        "demo", integration_branch="main", now=NOW + timedelta(hours=1)
    )

    assert again == {"reclaimed": [], "deferred": [], "archived": []}
    assert _all_event_count(database) == total + 2
    assert custodian.report_remaining("demo", git_worktrees=[REPO]) == [
        {
            "path": REPO,
            "lease_id": None,
            "issue_id": None,
            "branch": None,
            "state": "untracked",
            "exists": False,
            "pending_packets": 0,
            "cleanup_requested_at": None,
            "cleanup_reason": None,
            "cleanup_attempts": 0,
            "cleanup_last_reason": None,
            "cleanup_next_after": None,
            "retained_kind": None,
            "retained_ref": None,
            "protected_reason": None,
            "obligations": [],
            "status": "eligible",
        }
    ]


def test_a_missing_directory_that_git_still_registers_defers_git_unavailable(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """P2, the half that must NOT converge: both halves are required.
    A path git still registers is the ordinary removal path's business
    -- a repair, not a settlement -- so the attempt defers exactly as
    it did before, with zero writes beyond the deferral record.

    INFRA-610: the prune-and-re-read repair of a vanished checkout is
    only for a DONE issue; this lease's issue is open, so the P2 rule
    holds unchanged."""

    lease_id = _requested(leases)
    fake_git.status_error = GitError("fatal: not a git repository")
    custodian = _auto_custodian(leases, fake_git, registry)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["reclaimed"] == []
    assert result["deferred"] == [
        {
            "lease_id": lease_id,
            "issue_id": ISSUE,
            "path": WORKTREE,
            "reason": "git_unavailable:GitError",
            "next_after": (NOW + timedelta(minutes=1)).isoformat(),
        }
    ]
    row = _lease_row(database, lease_id)
    assert row["state"] == "active"
    assert row["cleanup_attempts"] == 1
    assert row["cleanup_last_reason"] == "git_unavailable:GitError"
    # One READ to answer "is it gone?", and nothing else; the deferral
    # is still the only write. Every pre-existing zero-command proof in
    # this file is untouched because none of them reaches this branch.
    assert fake_git.commands == [("worktree", "list")]


def test_a_sol_held_lease_with_no_directory_defers_typed_and_is_not_settled(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """P2 design question, answered: ``_converge_removed`` has no writer
    role of its own, and it never needs one -- the obligation pass runs
    FIRST, so a Sol-held lease whose directory vanished defers typed
    ``sol_writer:sol`` and is never settled by this (Builder-side)
    custodian. The Reviewer-side operation that clears it is the
    Sol->fable writer return, ``ReviewService.reconcile_merged_leases``;
    only after it runs does this lease become settleable here."""

    lease_id = _requested(leases)
    _seed_sol_writer(database, leases, registry, lease_id)
    _vanished(fake_git)
    custodian = _auto_custodian(leases, fake_git, registry)
    total = _all_event_count(database)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["reclaimed"] == []
    assert [item["reason"] for item in result["deferred"]] == ["sol_writer:sol"]
    row = _lease_row(database, lease_id)
    assert row["state"] == "active"
    assert row["cleanup_last_reason"] == "sol_writer:sol"
    assert fake_git.commands == []
    assert registry.stop_calls == []
    assert _all_event_count(database) == total + 1

    # After the writer returns to fable, the very same attempt settles.
    _insert(
        database,
        "UPDATE worktree_leases SET writer_role = 'fable' WHERE lease_id = ?",
        (lease_id,),
    )

    settled = custodian.reclaim_requested(
        "demo", integration_branch="main", now=NOW + timedelta(hours=1)
    )

    assert [item["lease_id"] for item in settled["reclaimed"]] == [lease_id]
    assert settled["deferred"] == []
    assert _lease_row(database, lease_id)["state"] == "reclaimed"


@pytest.mark.parametrize(
    ("reviewer_spelling", "builder_spelling"),
    [("reviewer", "builder"), ("reviewer", "fable"), ("sol", "builder")],
)
def test_reclaim_reads_either_writer_role_spelling(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
    reviewer_spelling: str,
    builder_spelling: str,
) -> None:
    """INFRA-518: a lease written by a role-named binary (state B) is read
    by this one exactly as the legacy spelling is -- the reviewer-held
    lease defers ``sol_writer:<stored spelling>`` (the reason code keeps
    the stored value) and the builder-held one settles."""

    lease_id = _requested(leases)
    _insert(
        database,
        "UPDATE worktree_leases SET writer_role = ?, writer_ref = 'thread-sol' "
        "WHERE lease_id = ?",
        (reviewer_spelling, lease_id),
    )
    _vanished(fake_git)
    custodian = _auto_custodian(leases, fake_git, registry)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["reclaimed"] == []
    assert [item["reason"] for item in result["deferred"]] == [
        f"sol_writer:{reviewer_spelling}"
    ]
    assert _lease_row(database, lease_id)["state"] == "active"

    _insert(
        database,
        "UPDATE worktree_leases SET writer_role = ? WHERE lease_id = ?",
        (builder_spelling, lease_id),
    )
    settled = custodian.reclaim_requested(
        "demo", integration_branch="main", now=NOW + timedelta(hours=1)
    )

    assert [item["lease_id"] for item in settled["reclaimed"]] == [lease_id]
    assert settled["deferred"] == []


# --- INFRA-428 slice B: the review lane's checkout is not a sweep candidate ---


def test_the_untracked_sweep_protects_the_review_checkout() -> None:
    """INFRA-428 slice B. Until this slice the Reviewer's checkout WAS
    ``repo_path``, so the first exclusion covered it and the sweep could
    never reclaim it. Moved into the project folder it is an ordinary
    registered worktree of the repository that no lease names -- exactly
    the shape ``_untracked_sweep_excluded`` would otherwise leave
    eligible -- so it needs its own slot, with its own reason."""

    review_cwd = "/Work/harness/worktrees/demo/repo-review"
    protected = protected_worktree_paths(
        repo_path=REPO,
        lead_cwd=LEAD_CWD,
        review_cwd=review_cwd,
        main_worktree=MAIN_CHECKOUT,
        state_dir=STATE_DIR,
    )

    assert _untracked_sweep_excluded(review_cwd, protected=protected) == "review_cwd"
    # Without the slot it would be swept: the same call with the
    # argument omitted leaves it eligible.
    unprotected = protected_worktree_paths(
        repo_path=REPO,
        lead_cwd=LEAD_CWD,
        main_worktree=MAIN_CHECKOUT,
        state_dir=STATE_DIR,
    )
    assert _untracked_sweep_excluded(review_cwd, protected=unprotected) is None


def test_the_untracked_sweep_protects_every_post_merge_ab_checkout() -> None:
    """INFRA-551 (correction 27ef2793 packet 3): every project's
    configured A/B checkout is protected by its own named rule, after
    every earlier one (so a checkout that is also ``review_cwd`` keeps
    that name)."""

    from types import SimpleNamespace

    from hermes_orchestrator.worktrees import post_merge_ab_checkouts

    ab = "/Work/harness/worktrees/demo/scratch/ab-checkout"
    other_ab = "/Work/harness/worktrees/other/scratch/ab-checkout"
    projects = {
        "demo": SimpleNamespace(post_merge_ab=SimpleNamespace(checkout=Path(ab))),
        "other": SimpleNamespace(
            post_merge_ab=SimpleNamespace(checkout=Path(other_ab))
        ),
        "plain": SimpleNamespace(post_merge_ab=None),
    }
    checkouts = post_merge_ab_checkouts(projects)
    assert checkouts == (Path(ab), Path(other_ab))
    protected = protected_worktree_paths(
        repo_path=REPO,
        lead_cwd=LEAD_CWD,
        review_cwd=ab,
        main_worktree=MAIN_CHECKOUT,
        state_dir=STATE_DIR,
        post_merge_ab_checkouts=checkouts,
    )
    assert _untracked_sweep_excluded(ab, protected=protected) == "review_cwd"
    assert (
        _untracked_sweep_excluded(other_ab, protected=protected)
        == "post_merge_ab_checkout"
    )
    unprotected = protected_worktree_paths(
        repo_path=REPO,
        lead_cwd=LEAD_CWD,
        main_worktree=MAIN_CHECKOUT,
        state_dir=STATE_DIR,
    )
    assert _untracked_sweep_excluded(other_ab, protected=unprotected) is None


def test_an_unconfigured_review_checkout_still_reports_repo_path() -> None:
    """Precedence, unchanged for every project that has not configured a
    project folder: there ``review_lane_cwd`` IS ``repo_path``, and the
    report must still name the rule it named before this slice."""

    protected = protected_worktree_paths(
        repo_path=REPO,
        lead_cwd=REPO,
        review_cwd=REPO,
        main_worktree=REPO,
        state_dir=STATE_DIR,
    )

    assert _untracked_sweep_excluded(REPO, protected=protected) == "repo_path"


def test_an_issue_lane_can_never_be_derived_at_the_review_checkout(
    leases: WorktreeLeases, tmp_path: Path
) -> None:
    """INFRA-428 slice B, with a correction to the diagnosis.

    The diagnosis (``docs/infra-428-diagnosis.md`` §2.4) says that once
    the review lane moves off ``repo_path`` "an issue lane could lease
    the Reviewer's checkout" unless ``REVIEW_LANE`` is added to
    ``cells._forbidden_lane_paths``. That is NOT reachable, and this
    test is the evidence. An issue lane's path is DERIVED
    (``dedicated_issue_path`` -> ``<root>/<repo>-issue-<ID>``); the
    forbidden list is consulted only against that derived path, AFTER
    it is derived, in both ``prepare_issue_worktree`` (the create path)
    and ``validate_issue_worktree_lease`` (the validate path). The
    review checkout is ``<root>/<repo>-review``, a different name in
    the same folder, so no issue id can derive it.

    This is the same "belt-and-braces" the harness lane's own entry
    already is -- ``test_refuses_forbidden_and_branchless_lanes`` says
    so in as many words -- and the forbidden entry was still added,
    because it is the structural rule and the name convention is not
    something this module should have to depend on. What genuinely
    would have gone unprotected is the untracked SWEEP, which is
    covered above.
    """

    from hermes_orchestrator.worktrees import (
        IssueWorktreeRefused,
        dedicated_issue_path,
        validate_issue_worktree_lease,
    )

    repo = tmp_path / "hermes-orchestrator"
    project_folder = tmp_path / "Work/harness/worktrees/agent-orchestration"
    review_cwd = project_folder / "hermes-orchestrator-review"
    review_cwd.mkdir(parents=True)

    # Same folder, different name: no issue id derives the review path.
    assert dedicated_issue_path(
        repo, "INFRA-428", worktree_root=project_folder
    ).parent == review_cwd.parent
    assert (
        dedicated_issue_path(repo, "INFRA-428", worktree_root=project_folder)
        != review_cwd
    )

    lease = leases.register(
        WorktreeLeaseInput(
            project_key="agent-orchestration",
            issue_id="INFRA-428",
            repo_path=str(repo),
            path=str(review_cwd),
            branch="feature/infra-428",
            remote="origin",
        )
    )
    # A lease planted at the review checkout by hand is refused by the
    # DERIVED-PATH rule, before the forbidden list is ever consulted.
    with pytest.raises(IssueWorktreeRefused, match="dedicated path"):
        validate_issue_worktree_lease(
            object(),
            lease,
            issue_id="INFRA-428",
            repo_path=repo,
            branch="feature/infra-428",
            forbidden=(review_cwd,),
            worktree_root=project_folder,
        )


def test_the_kill_hint_excludes_a_registered_seats_ancestor_chain(
    leases: WorktreeLeases, registry: FakeRegistry, fake_git: FakeGit
) -> None:
    """INFRA-465 (AO Reviewer pre-review after INFRA-432): 432 kept the
    registered ``claude`` pid out of the ``kill`` line, but the seat's
    PARENT shell -- here a zsh with the checkout's ``.venv`` activated,
    and the wrapper shim between it and the seat -- was still offered
    to ``kill``, and following that line takes the seat down with it.

    Driven through the real :meth:`WorktreeCustodian.reclaim` gate over
    a fake process table of real :class:`ProcessCandidate` rows: only
    the unregistered test runner may be named for ``kill``, and it is
    named by pid, start time and command behind a ``ps`` re-check, so a
    recycled pid is never the one killed."""

    from hermes_orchestrator import command_names
    from hermes_orchestrator.process_identity import ProcessCandidate, lstart_text

    venv_python = f"{WORKTREE}/.venv/bin/python"
    surface = ProcessCandidate(
        pid=800, ppid=1, argv=("/Applications/cmux.app/cmux",), create_time=1.0e9
    )
    seat_shell = ProcessCandidate(
        pid=900,
        ppid=800,
        argv=("-zsh",),
        create_time=1.79e9,
        cwd=WORKTREE,
        executable="/bin/zsh",
        venv_launcher=venv_python,
    )
    shim = ProcessCandidate(
        pid=950,
        ppid=900,
        argv=("/Users/x/.local/bin/claude-wrapper", "--resume", "s-1"),
        create_time=1.79e9 + 5,
        cwd=WORKTREE,
        executable="/bin/node",
    )
    seat = ProcessCandidate(
        pid=1143,
        ppid=950,
        argv=("/Users/x/.local/bin/claude", "--resume", "s-1"),
        create_time=1.79e9 + 6,
        cwd="/Users/x/elsewhere",
        executable="/Users/x/.local/bin/claude",
    )
    runner = ProcessCandidate(
        pid=872,
        ppid=1,
        argv=(venv_python, "-m", "pytest", "-q"),
        create_time=1.79e9 + 60,
        cwd="/Users/x/elsewhere",
        executable=venv_python,
    )
    rotate = command_names.render("rotate-lead", "--cell", "ao-lead")
    custodian = WorktreeCustodian(
        leases,
        registry,
        fake_git,
        now=lambda: NOW,
        max_proof_age_seconds=900.0,
        processes=lambda: (surface, seat_shell, shim, seat, runner),
        seat_bindings=lambda: {
            1143: SeatHolder(
                seat="the registered seat of cell 'ao-lead' session 's-1'",
                release=f"rotate that seat (`{rotate}`) rather than killing it",
            )
        },
    )
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)

    with pytest.raises(CleanupBlocked) as raised:
        custodian.reclaim(lease_id, proof)

    message = str(raised.value)
    # The seat's shell and shim still DEFER the cleanup ...
    assert "pid 900" in message and "pid 950" in message
    # ... but are named as the seat's ancestors, with its rotation.
    assert "pid 900 is an ancestor of pid 1143" in message
    assert "pid 950 is an ancestor of pid 1143" in message
    assert f"`{rotate}`" in message
    assert rotate.startswith(command_names.CLI_LAUNCHER + " ")
    # Only the unregistered runner is offered to kill, and only behind a
    # re-check of its exact start time and command.
    kill_line = message.split("`kill ", 1)[1]
    assert kill_line.startswith("872`")
    for seat_pid in ("800", "900", "950", "1143"):
        assert f"pid {seat_pid}" not in kill_line
    assert "`ps -o lstart=,command= -p 872`" in kill_line
    assert f"pid 872 started {lstart_text(runner.create_time)}" in kill_line
    assert f"`{venv_python} -m pytest -q`" in kill_line
    assert WORKTREE in fake_git.worktree_paths
    assert leases.get(lease_id).state == "checkpointed"


def test_the_kill_hint_withholds_a_pid_whose_start_time_is_unreadable(
    leases: WorktreeLeases, registry: FakeRegistry, fake_git: FakeGit
) -> None:
    """INFRA-465: the ``ps`` re-check needs the start time; without one a
    recycled pid cannot be told apart, so that pid gets no ``kill``."""

    custodian = _custodian_with_processes(
        leases,
        registry,
        fake_git,
        lambda: (
            FakeProcess(
                pid=77, argv=("/bin/zsh",), cwd=WORKTREE, create_time=None
            ),
        ),
    )
    lease_id = register(leases)
    proof = checkpointed_proof(custodian, lease_id)

    with pytest.raises(CleanupBlocked) as raised:
        custodian.reclaim(lease_id, proof)

    message = str(raised.value)
    assert "pid 77" in message
    assert "`kill " not in message
    assert "no `kill` is offered for pid(s) 77" in message


# -- INFRA-471: no lease of a done issue waits on a fact nothing writes


def _acknowledged_assignment(
    database: Database, assignment_id: str, lease_id: str
) -> None:
    """The live 1ALL-3470 shape: the lead acknowledged the assignment,
    which names the lease, and ``queue-complete`` later closed the issue
    without a review. Nothing retires this row afterwards."""

    _publish_assignment(database, assignment_id, ISSUE)
    _insert(
        database,
        "UPDATE lead_assignments SET state = 'acknowledged', "
        "worktree_lease_id = ? WHERE assignment_id = ?",
        (lease_id, assignment_id),
    )


def test_a_done_issues_acknowledged_assignment_no_longer_defers_its_lease(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """Live 1ALL-3470/1ALL-3474: operator-completed, no review, clean,
    HEAD contained in the integration branch. Before the fix every
    attempt deferred ``assignment_live:<id>`` forever (21 deferrals on
    the live DB)."""

    lease_id = _requested(leases)
    _acknowledged_assignment(database, "asg-3470", lease_id)
    _seed_admitted_issue(database, ISSUE, state="done")
    custodian = _auto_custodian(leases, fake_git, registry)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["deferred"] == []
    assert [item["lease_id"] for item in result["reclaimed"]] == [lease_id]
    assert result["reclaimed"][0]["retained_kind"] == "integration_contains"
    assert _lease_row(database, lease_id)["state"] == "reclaimed"


def test_an_open_issues_assignment_still_defers_its_lease(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """The same row on an issue that is not done still holds the lane."""

    lease_id = _requested(leases)
    _acknowledged_assignment(database, "asg-open", lease_id)
    _seed_admitted_issue(database, ISSUE, state="in_development")
    custodian = _auto_custodian(leases, fake_git, registry)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["reclaimed"] == []
    assert [item["reason"] for item in result["deferred"]] == [
        "assignment_live:asg-open"
    ]
    assert not any(command[0] == "worktree" for command in fake_git.commands)


def test_a_done_issues_lease_with_no_request_is_requested_and_reclaimed(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """Live INFRA-479 shape: the issue row was already ``done`` (written
    outside ``QueueService``), so the Done transition that requests
    cleanup was a no-op and ``cleanup_requested_at`` stayed NULL. The
    report called it ``eligible``; ``reclaim_requested`` never selected
    it."""

    lease_id = register(leases)
    _seed_admitted_issue(database, ISSUE, state="done")
    _seed_merged_review(database)
    custodian = _auto_custodian(leases, fake_git, registry)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert [item["lease_id"] for item in result["reclaimed"]] == [lease_id]
    assert result["reclaimed"][0]["retained_kind"] == "review_merged"
    requested = [
        payload
        for event_type, payload in _events(database, lease_id)
        if event_type == "worktree.cleanup_requested"
    ]
    assert requested == [
        {
            "project_key": "demo",
            "issue_id": ISSUE,
            "path": WORKTREE,
            "reason": "issue.done",
        }
    ]
    before = _all_event_count(database)
    assert custodian.reclaim_requested("demo", integration_branch="main") == {
        "reclaimed": [],
        "deferred": [],
        "archived": [],
    }
    assert _all_event_count(database) == before


def test_a_done_issues_lease_is_requested_but_a_live_process_still_holds_it(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    lease_id = register(leases)
    _seed_admitted_issue(database, ISSUE, state="done")
    _seed_merged_review(database)
    registry.processes.append(TEST_RUNNER)
    custodian = _auto_custodian(leases, fake_git, registry)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["reclaimed"] == []
    assert [item["reason"] for item in result["deferred"]] == [
        f"live_process:{TEST_RUNNER.pid}"
    ]
    assert _lease_row(database, lease_id)["state"] == "active"
    assert not any(command[0] == "worktree" for command in fake_git.commands)


def test_an_open_issues_lease_is_never_requested(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    lease_id = register(leases)
    _seed_admitted_issue(database, ISSUE, state="in_development")
    custodian = _auto_custodian(leases, fake_git, registry)

    assert custodian.reclaim_requested("demo", integration_branch="main") == {
        "reclaimed": [],
        "deferred": [],
        "archived": [],
    }
    assert _lease_row(database, lease_id)["cleanup_requested_at"] is None


# -- INFRA-531: the cleanup pass settles a done issue's late leftovers


def _plan_late_rework_packet(database: Database, packet_id: str) -> None:
    """A rework packet planned under the done issue at its checkout --
    the ``packet_pending`` shape that deferred the lease forever."""

    stamp = NOW.isoformat()
    _insert(
        database,
        "INSERT INTO subagent_packets(packet_id, issue_id, project_key, cell_id, "
        "session_id, generation, model_tier, effort, allowed_files_json, "
        "worktree, depends_on_json, red_test, verification_json, invariants, "
        "resource_note, state, evidence_json, tool_use_id, created_at, "
        "updated_at) VALUES (?, ?, 'demo', 'cell-1', ?, 1, 'sonnet', 'low', "
        "'[]', ?, '[]', 'tests/test_x.py', '[]', 'none', 'none', 'planned', "
        "NULL, NULL, ?, ?)",
        (packet_id, ISSUE, OWNER_SESSION, WORKTREE, stamp, stamp),
    )


def _row_state(database: Database, table: str, key: str, value: str) -> str:
    return str(
        database.scalar(f"SELECT state FROM {table} WHERE {key} = ?", (value,))
    )


def _settle_event_count(database: Database) -> int:
    return int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type IN "
            "('work_claim.closed', 'subagent_packet.retired')"
        )
    )


def test_a_done_issues_late_claim_and_rework_packet_settle_and_free_the_lease(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """The INFRA-531 incident shape: the issue is done and its lease was
    requested, but a claim and a planned rework packet exist that its
    Done write never saw. Before the fix the lease deferred on
    ``claim_active``/``packet_pending`` every pass. The cleanup pass now
    settles both through ``settle_terminal_issue_in`` and reclaims the
    lease in the same pass; the next pass writes nothing."""

    lease_id = _requested(leases)
    _seed_admitted_issue(database, ISSUE, state="done")
    _seed_merged_review(database)
    claim_id = _seed_claim_active(database, leases, registry, lease_id)
    _plan_late_rework_packet(database, "rework:corr-531")
    custodian = _auto_custodian(leases, fake_git, registry)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["deferred"] == []
    assert [item["lease_id"] for item in result["reclaimed"]] == [lease_id]
    assert _row_state(database, "work_claims", "claim_id", claim_id) == "closed"
    assert (
        _row_state(database, "subagent_packets", "packet_id", "rework:corr-531")
        == "rejected"
    )
    assert _settle_event_count(database) == 2
    closed_reason = database.scalar(
        "SELECT closed_reason FROM work_claims WHERE claim_id = ?", (claim_id,)
    )
    assert closed_reason == "issue.done"
    before = _all_event_count(database)
    assert custodian.reclaim_requested("demo", integration_branch="main") == {
        "reclaimed": [],
        "deferred": [],
        "archived": [],
    }
    assert _all_event_count(database) == before


def _seed_correction_pending_for_issue(
    database: Database,
    *,
    issue_id: str,
    correction_id: str,
    state: str = "pending",
    source: str = "merger",
) -> None:
    """A ``lead_corrections`` row shaped exactly like the production
    delivery (INFRA-596): its own linked issue id, a real branch/sha
    identity pair, and a Date-bearing ``created_at``."""

    from hermes_orchestrator.lead_outbox import canonical_packets_json
    from hermes_orchestrator.verdicts import CorrectionPacket

    stamp = NOW.isoformat()
    packets_json = canonical_packets_json(
        (
            CorrectionPacket(
                severity="Critical",
                repository="org/repo",
                branch=FEATURE_BRANCH,
                pr_number=7,
                reviewed_sha=SHA_A,
                evidence="tests fail",
                acceptance_criterion="tests pass",
                required_correction="fix",
                required_tests=("test_fix",),
            ),
        )
    )
    _insert(
        database,
        "INSERT INTO lead_corrections(correction_id, project_key, issue_id, "
        "source, repository, branch, pr_number, reviewed_sha, packets_json, "
        "state, created_at, acknowledged_at) VALUES "
        "(?, 'demo', ?, ?, 'org/repo', ?, 7, ?, ?, ?, ?, NULL)",
        (
            correction_id,
            issue_id,
            source,
            FEATURE_BRANCH,
            SHA_A,
            packets_json,
            state,
            stamp,
        ),
    )


def test_a_done_issues_open_correction_settles_and_frees_the_lease(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """INFRA-596: the historical-residue shape -- the issue went done
    before a settle step ever resolved corrections (or the daemon has
    not yet re-settled it), so an open correction is still ``pending``.
    Before the fix this residue clutters explain, packets and the board
    forever. The cleanup pass now resolves it through the SAME
    ``settle_terminal_issue_in`` call that frees the lease; the next
    pass writes nothing."""

    lease_id = _requested(leases)
    _seed_admitted_issue(database, ISSUE, state="done")
    _seed_merged_review(database)
    _seed_correction_pending_for_issue(
        database, issue_id=ISSUE, correction_id="corr-596"
    )
    custodian = _auto_custodian(leases, fake_git, registry)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["deferred"] == []
    assert [item["lease_id"] for item in result["reclaimed"]] == [lease_id]
    assert _row_state(database, "lead_corrections", "correction_id", "corr-596") == (
        "resolved"
    )
    resolved_events = [
        payload
        for event_type, payload in _events(database, lease_id)
        if event_type == "worktree.reclaimed"
    ]
    assert resolved_events  # the lease itself reclaimed alongside the correction
    payload = database.scalar(
        "SELECT payload_json FROM events WHERE event_type = "
        "'lead_correction.resolved' AND aggregate_id = 'corr-596'"
    )
    assert json.loads(payload)["resolution_reason"] == "issue_terminal"

    before = _all_event_count(database)
    assert custodian.reclaim_requested("demo", integration_branch="main") == {
        "reclaimed": [],
        "deferred": [],
        "archived": [],
    }
    assert _all_event_count(database) == before


def test_an_active_issues_open_correction_is_untouched_by_the_cleanup_pass(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """The schema-shaped fixture the brief asks for: two DISTINCT
    issues, each carrying its own open correction. The done issue's
    correction resolves; the active issue's correction -- still doing
    real review work -- is left exactly as it was."""

    _requested(leases)
    _seed_admitted_issue(database, ISSUE, state="done")
    _seed_merged_review(database)
    _seed_correction_pending_for_issue(
        database, issue_id=ISSUE, correction_id="corr-596-done"
    )
    other_issue = "ENG-432"
    _seed_admitted_issue(database, other_issue, state="in_development")
    _seed_correction_pending_for_issue(
        database, issue_id=other_issue, correction_id="corr-596-active"
    )
    custodian = _auto_custodian(leases, fake_git, registry)

    custodian.reclaim_requested("demo", integration_branch="main")

    assert (
        _row_state(database, "lead_corrections", "correction_id", "corr-596-done")
        == "resolved"
    )
    assert (
        _row_state(database, "lead_corrections", "correction_id", "corr-596-active")
        == "pending"
    )


def _append_review_event(
    database: Database, *, review_id: str, event_type: str, payload: dict
) -> None:
    from hermes_orchestrator.events import EventInput

    with database.transaction() as connection:
        EventStore(database).append(
            connection,
            EventInput(
                event_type=event_type,
                aggregate_type="review",
                aggregate_id=review_id,
                payload=payload,
            ),
        )


def _seed_review_in_state(
    database: Database, *, review_id: str, event_id: str, state: str
) -> None:
    stamp = NOW.isoformat()
    _insert(
        database,
        "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
        "repository, branch, pr_number, reviewed_sha, state, merge_sha, "
        "reason, projection_json, created_at, updated_at) VALUES "
        "(?, 'demo', ?, ?, 'org/repo', ?, 7, ?, ?, ?, NULL, NULL, ?, ?)",
        (
            review_id,
            ISSUE,
            event_id,
            FEATURE_BRANCH,
            SHA_A,
            state,
            MERGE_SHA,
            stamp,
            stamp,
        ),
    )


def _assert_held_and_not_reselected(
    database: Database, leases: WorktreeLeases, correction_id: str
) -> None:
    assert (
        _row_state(database, "lead_corrections", "correction_id", correction_id)
        == "pending"
    )
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = "
            "'lead_correction.resolved' AND aggregate_id = ?",
            (correction_id,),
        )
        == 0
    )
    # F4: the held correction is not a sweep candidate, so the next pass
    # selects nothing and writes nothing.
    before = _all_event_count(database)
    assert leases.settle_done_issues("demo") == ()
    assert _all_event_count(database) == before


def test_a_done_issues_reviewer_correction_awaiting_its_return_is_held(
    leases: WorktreeLeases, database: Database
) -> None:
    """INFRA-596 F3: ``record_verdict`` commits the Reviewer correction
    with the issue still ``done``; the return to the lead runs after
    commit. Until ``review.returned`` is journaled the sweep must not
    resolve it -- the return would move the issue back to development
    with nothing to act on. Once returned it resolves on the next pass."""

    _seed_admitted_issue(database, ISSUE, state="done")
    review_id = "review:demo:wake-cr"
    _seed_review_in_state(
        database, review_id=review_id, event_id="wake-cr", state="corrections_required"
    )
    _append_review_event(
        database,
        review_id=review_id,
        event_type="review.return_pending",
        payload={"issue_id": ISSUE},
    )
    _seed_correction_pending_for_issue(
        database, issue_id=ISSUE, correction_id="corr-596-rv", source="review"
    )

    leases.settle_done_issues("demo")
    _assert_held_and_not_reselected(database, leases, "corr-596-rv")

    _append_review_event(
        database,
        review_id=review_id,
        event_type="review.returned",
        payload={"issue_id": ISSUE},
    )
    leases.settle_done_issues("demo")
    assert (
        _row_state(database, "lead_corrections", "correction_id", "corr-596-rv")
        == "resolved"
    )


def test_a_done_issues_qa_rejection_awaiting_its_return_is_held(
    leases: WorktreeLeases, database: Database
) -> None:
    """INFRA-596 F3: ``reject_from_qa`` commits the ``qa_rejection``
    correction and the ``qa_rejected`` review with the issue still done;
    ``_return_to_lead``'s queue move runs after commit. Held until the
    issue transitions after the rejection."""

    _seed_admitted_issue(database, ISSUE, state="done")
    review_id = "review:demo:wake-qa"
    _seed_review_in_state(
        database, review_id=review_id, event_id="wake-qa", state="qa_rejected"
    )
    _append_review_event(
        database,
        review_id=review_id,
        event_type="review.qa_rejected",
        payload={"issue_id": ISSUE, "from": "merged"},
    )
    _seed_correction_pending_for_issue(
        database, issue_id=ISSUE, correction_id="corr-596-qa", source="qa_rejection"
    )

    leases.settle_done_issues("demo")
    _assert_held_and_not_reselected(database, leases, "corr-596-qa")

    # The return ran (done -> in_development) and the issue was later
    # marked done again: the rejection is no longer awaiting its return.
    from hermes_orchestrator.events import EventInput

    with database.transaction() as connection:
        EventStore(database).append(
            connection,
            EventInput(
                event_type="issue.transitioned",
                aggregate_type="issue",
                aggregate_id=ISSUE,
                payload={"from": "done", "to": "in_development", "reason": "qa"},
            ),
        )
    leases.settle_done_issues("demo")
    assert (
        _row_state(database, "lead_corrections", "correction_id", "corr-596-qa")
        == "resolved"
    )


def test_a_done_issues_ci_failure_correction_on_a_red_merge_is_held(
    leases: WorktreeLeases, database: Database
) -> None:
    """INFRA-596 F2: the Done-write/sweep path keeps INFRA-470's
    ``ci_failure_current`` hold -- a ``ci_failure`` correction stays open
    while the escalated merge still has a ``failed`` ledger row."""

    _seed_admitted_issue(database, ISSUE, state="done")
    _seed_merged_review(database, event_id="wake-ci")
    review_id = "review:demo:wake-ci"
    _append_review_event(
        database,
        review_id=review_id,
        event_type="review.ci_escalated",
        payload={"merge_sha": MERGE_SHA, "reviewed_sha": SHA_A},
    )
    stamp = NOW.isoformat()
    _insert(
        database,
        "INSERT INTO ci_merge_ledger(project_key, merge_sha, repository, "
        "pr_number, integration_branch, candidate_sha, candidate_branch, "
        "state, reason, packet_json, recorded_at, updated_at) VALUES "
        "('demo', ?, 'org/repo', 7, 'main', ?, ?, 'failed', NULL, NULL, ?, ?)",
        (MERGE_SHA, SHA_A, FEATURE_BRANCH, stamp, stamp),
    )
    _seed_correction_pending_for_issue(
        database, issue_id=ISSUE, correction_id="corr-596-ci", source="ci_failure"
    )

    leases.settle_done_issues("demo")
    _assert_held_and_not_reselected(database, leases, "corr-596-ci")

    _insert(
        database,
        "UPDATE ci_merge_ledger SET state = 'corrected' WHERE merge_sha = ?",
        (MERGE_SHA,),
    )
    leases.settle_done_issues("demo")
    assert (
        _row_state(database, "lead_corrections", "correction_id", "corr-596-ci")
        == "resolved"
    )
    payload = json.loads(
        database.scalar(
            "SELECT payload_json FROM events WHERE event_type = "
            "'lead_correction.resolved' AND aggregate_id = 'corr-596-ci'"
        )
    )
    assert payload["resolution_reason"] == "issue_terminal"
    assert payload["corrective_merge_sha"] == MERGE_SHA
    assert payload["custody_id"] == f"issue-terminal:{MERGE_SHA}"


def test_a_done_issue_under_review_custody_is_not_settled_by_the_cleanup_pass(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """Review custody still holds the issue: the sweep skips it with zero
    settle writes, and the lease stays deferred on ``review_custody``."""

    lease_id = _requested(leases)
    _seed_admitted_issue(database, ISSUE, state="done")
    claim_id = _seed_claim_active(database, leases, registry, lease_id)
    _plan_late_rework_packet(database, "rework:corr-531")
    _seed_review_custody(database)
    custodian = _auto_custodian(leases, fake_git, registry)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["reclaimed"] == []
    assert any(
        item["reason"].startswith("review_custody") for item in result["deferred"]
    )
    assert _row_state(database, "work_claims", "claim_id", claim_id) == "active"
    assert (
        _row_state(database, "subagent_packets", "packet_id", "rework:corr-531")
        == "planned"
    )
    assert _settle_event_count(database) == 0


def test_a_reactivated_issue_is_not_settled_by_the_cleanup_pass(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """The competing mutation: the issue left ``done`` (a reactivation
    committed) before the pass ran. Its claim and packet are live work
    again, so nothing is settled and the lease keeps deferring."""

    lease_id = _requested(leases)
    _seed_admitted_issue(database, ISSUE, state="done")
    claim_id = _seed_claim_active(database, leases, registry, lease_id)
    _plan_late_rework_packet(database, "rework:corr-531")
    _insert(
        database,
        "UPDATE admitted_issues SET state = 'in_development' WHERE issue_id = ?",
        (ISSUE,),
    )
    custodian = _auto_custodian(leases, fake_git, registry)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["reclaimed"] == []
    assert f"claim_active:{claim_id}" in [
        item["reason"] for item in result["deferred"]
    ]
    assert _row_state(database, "work_claims", "claim_id", claim_id) == "active"
    assert _settle_event_count(database) == 0


# -- INFRA-531 corrections: the writer and every packet of a done issue


def _make_sol_writer(database: Database, lease_id: str, *, sha: str = SHA_B) -> None:
    _insert(
        database,
        "UPDATE worktree_leases SET writer_role = 'sol', writer_ref = 'thread-sol', "
        "submitted_candidate_sha = ? WHERE lease_id = ?",
        (sha, lease_id),
    )


def test_a_done_issues_sol_writer_is_handed_back_and_the_lease_reclaimed(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """The 1ALL-3283 shape with no owner left: a done issue's lease is
    still Sol-held at a candidate no review owns. The cleanup pass hands
    the writer back through ``transfer_writer_in`` and reclaims the
    lease in the same pass; the next pass writes nothing."""

    lease_id = _requested(leases)
    _seed_admitted_issue(database, ISSUE, state="done")
    _make_sol_writer(database, lease_id)
    custodian = _auto_custodian(leases, fake_git, registry)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["deferred"] == []
    assert [item["lease_id"] for item in result["reclaimed"]] == [lease_id]
    row = _lease_row(database, lease_id)
    assert row["writer_role"] == "builder"
    assert row["submitted_candidate_sha"] is None
    transfers = [
        payload
        for kind, payload in _events(database, lease_id)
        if kind == "worktree.writer_transferred"
    ]
    assert len(transfers) == 1
    assert transfers[0]["from_writer_role"] == "sol"
    before = _all_event_count(database)
    assert custodian.reclaim_requested("demo", integration_branch="main") == {
        "reclaimed": [],
        "deferred": [],
        "archived": [],
    }
    assert _all_event_count(database) == before


@pytest.mark.parametrize(
    "owner",
    ["merged_review", "open_review", "ci_repair_custody", "ci_repair_wake"],
)
def test_a_done_issues_sol_writer_with_an_owner_is_left_alone(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
    owner: str,
) -> None:
    """A merged or open review of the candidate, or CI repair custody of
    the branch, owns the Sol writer: the pass never transfers it and the
    lease keeps deferring on ``sol_writer``."""

    lease_id = _requested(leases)
    _seed_admitted_issue(database, ISSUE, state="done")
    _make_sol_writer(database, lease_id, sha=SHA_A)
    if owner == "merged_review":
        _seed_merged_review(database, reviewed_sha=SHA_A)
    elif owner == "open_review":
        _seed_review_pending(database, leases, registry, lease_id)
    elif owner == "ci_repair_custody":
        _seed_ci_repair_custody(database, leases, registry, lease_id)
    else:
        _seed_ci_repair_wake(database, leases, registry, lease_id)
    custodian = _auto_custodian(leases, fake_git, registry)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["reclaimed"] == []
    assert "sol_writer:sol" in [item["reason"] for item in result["deferred"]]
    row = _lease_row(database, lease_id)
    assert row["writer_role"] == "sol"
    assert row["submitted_candidate_sha"] == SHA_A
    assert "worktree.writer_transferred" not in [
        kind for kind, _ in _events(database, lease_id)
    ]


def _insert_packet_in_state(
    database: Database, packet_id: str, *, state: str, tool_use_id: str | None
) -> None:
    stamp = NOW.isoformat()
    _insert(
        database,
        "INSERT INTO subagent_packets(packet_id, issue_id, project_key, cell_id, "
        "session_id, generation, model_tier, effort, allowed_files_json, "
        "worktree, depends_on_json, red_test, verification_json, invariants, "
        "resource_note, state, evidence_json, tool_use_id, created_at, "
        "updated_at) VALUES (?, ?, 'demo', 'cell-1', ?, 1, 'sonnet', 'low', "
        "'[]', ?, '[]', 'tests/test_x.py', '[]', 'none', 'none', ?, "
        "NULL, ?, ?, ?)",
        (packet_id, ISSUE, OWNER_SESSION, WORKTREE, state, tool_use_id, stamp, stamp),
    )


def test_a_done_issues_returned_reserved_packets_corrections_and_wakes_do_not_hold(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """The 11bb473d/66e30e5d shape: a returned packet and a reserved one
    with no live child at the done issue's checkout, plus a pending
    correction and wake. None of them holds a finished issue's lease, so
    it is reclaimed; the packet rows are untouched, but the correction
    resolves as part of the same sweep (INFRA-596: a done issue's open
    correction never survives settlement)."""

    lease_id = _requested(leases)
    _seed_admitted_issue(database, ISSUE, state="done")
    _insert_packet_in_state(database, "pkt-ret-531", state="returned", tool_use_id="t1")
    _insert_packet_in_state(database, "pkt-res-531", state="reserved", tool_use_id=None)
    _seed_correction_pending(database, leases, registry, lease_id)
    _seed_wake_pending(database, leases, registry, lease_id)
    custodian = _auto_custodian(leases, fake_git, registry)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["deferred"] == []
    assert [item["lease_id"] for item in result["reclaimed"]] == [lease_id]
    assert _row_state(database, "subagent_packets", "packet_id", "pkt-ret-531") == (
        "returned"
    )
    assert _row_state(database, "subagent_packets", "packet_id", "pkt-res-531") == (
        "reserved"
    )
    assert _row_state(database, "lead_corrections", "correction_id", "corr-1") == (
        "resolved"
    )


def test_the_same_packets_still_hold_an_open_issues_lease(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """The exclusion is keyed on the issue being done: the same rows on
    an in-development issue still defer its lease."""

    lease_id = _requested(leases)
    _seed_admitted_issue(database, ISSUE, state="in_development")
    _insert_packet_in_state(database, "pkt-ret-532", state="returned", tool_use_id="t1")
    _seed_correction_pending(database, leases, registry, lease_id)
    custodian = _auto_custodian(leases, fake_git, registry)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["reclaimed"] == []
    assert [item["lease_id"] for item in result["deferred"]] == [lease_id]
    obligations = {
        item.reason
        for item in custodian.resolve_obligations(leases.get(lease_id))
    }
    assert {"packet_pending:pkt-ret-532", "correction_pending:corr-1"} <= obligations


def test_a_reserved_packet_with_a_live_child_still_holds_a_done_issue(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
) -> None:
    """A child still running a done issue's packet holds the lease through
    ``child_started``; the packet row is never written."""

    lease_id = _requested(leases)
    _seed_admitted_issue(database, ISSUE, state="done")
    identity = _seed_child_started(database, leases, registry, lease_id)
    custodian = _auto_custodian(leases, fake_git, registry)

    result = custodian.reclaim_requested("demo", integration_branch="main")

    assert result["reclaimed"] == []
    assert f"child_started:{identity}" in [
        item["reason"] for item in result["deferred"]
    ]
    assert _row_state(database, "subagent_packets", "packet_id", "pkt-2") == (
        "reserved"
    )


def test_one_done_issues_settle_failure_does_not_halt_the_others(
    leases: WorktreeLeases,
    database: Database,
    fake_git: FakeGit,
    registry: FakeRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two done issues hold leftovers; the settle raises for the first.
    Its writes roll back to its savepoint, and the second still settles
    and reclaims in the same pass."""

    import hermes_orchestrator.queue as queue_module

    bad, good = "ENG-5311", "ENG-5312"
    bad_lease = register(
        leases, issue_id=bad, path="/repo/.worktrees/eng-5311", branch="f/5311"
    )
    good_lease = register(
        leases, issue_id=good, path="/repo/.worktrees/eng-5312", branch="f/5312"
    )
    for issue_id in (bad, good):
        _seed_admitted_issue(database, issue_id, state="done")
    real = queue_module.settle_terminal_issue_in

    def failing(connection, events, **kwargs):
        settlement = real(connection, events, **kwargs)
        if kwargs["issue_id"] == bad:
            raise RuntimeError("boom")
        return settlement

    monkeypatch.setattr(queue_module, "settle_terminal_issue_in", failing)
    custodian = _auto_custodian(leases, fake_git, registry)

    custodian.reclaim_requested("demo", integration_branch="main")

    def requested(lease_id: str) -> int:
        return sum(
            kind == "worktree.cleanup_requested"
            for kind, _ in _events(database, lease_id)
        )

    assert requested(bad_lease) == 0
    assert _lease_row(database, bad_lease)["cleanup_requested_at"] is None
    assert requested(good_lease) == 1
