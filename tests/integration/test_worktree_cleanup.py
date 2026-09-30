"""End-to-end worktree checkpoint, remote proof, and reclaim (INFRA-171).

Real git repositories under a temporary directory with a local bare
remote, the real ``WorktreeGit`` adapter, real SQLite durable state, and
the real ``ProcessRegistry`` claimed-stop path driven by fake OS ports so
no real process is ever signaled.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hermes_orchestrator.config import PolicyConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.git import SubprocessGitRunner, WorktreeGit
from hermes_orchestrator.processes import (
    ProcessLeaseInput,
    ProcessRegistry,
)
from hermes_orchestrator.worktree_relocation import WorktreeRelocation
from hermes_orchestrator.worktrees import (
    CleanupBlocked,
    WorktreeCustodian,
    WorktreeLeaseInput,
    WorktreeLeases,
)

PID = 120


@dataclass
class FakeInfo:
    create_times: dict[int, float] = field(default_factory=dict)
    running: set[int] = field(default_factory=set)

    def create_time(self, pid: int) -> float | None:
        return self.create_times.get(pid)

    def is_running(self, pid: int, create_time: float) -> bool:
        return self.create_times.get(pid) == create_time and pid in self.running

    def tree_rss_bytes(self, pid: int, create_time: float) -> int:
        return 0

    def wait_exit(self, pid: int, create_time: float, timeout: float) -> bool:
        return not self.is_running(pid, create_time)


@dataclass
class FakeOs:
    groups: dict[int, int] = field(default_factory=dict)
    info: FakeInfo | None = None
    killpg_calls: list[tuple[int, int]] = field(default_factory=list)
    ignore_signals: bool = False

    def killpg(self, pgid: int, sig: int) -> None:
        self.killpg_calls.append((pgid, sig))
        if self.ignore_signals or self.info is None:
            return
        for pid, group in list(self.groups.items()):
            if group == pgid:
                self.info.running.discard(pid)

    def getpgid(self, pid: int) -> int:
        if pid not in self.groups:
            raise ProcessLookupError
        return self.groups[pid]


@dataclass
class Harness:
    repo: Path
    worktree: Path
    origin: Path
    env: dict[str, str]
    database: Database
    leases: WorktreeLeases
    registry: ProcessRegistry
    custodian: WorktreeCustodian
    fake_os: FakeOs
    fake_info: FakeInfo

    def git(self, *args: str, cwd: Path) -> str:
        completed = subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        )
        return completed.stdout

    def lease_worktree(self) -> str:
        return self.leases.register(
            WorktreeLeaseInput(
                project_key="demo",
                issue_id="ENG-431",
                repo_path=str(self.repo),
                path=str(self.worktree),
                branch="feature/eng-431",
                remote="origin",
            )
        ).lease_id

    def lease_process(self) -> str:
        return self.registry.register(
            ProcessLeaseInput(
                pid=PID,
                pgid=PID,
                project_key="demo",
                kind="subagent",
                cwd=str(self.worktree),
            )
        ).lease_id


@pytest.fixture
def harness(tmp_path: Path) -> Iterator[Harness]:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }

    def git(*args: str, cwd: Path) -> None:
        subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )

    origin = tmp_path / "origin.git"
    origin.mkdir()
    git("init", "--bare", cwd=origin)
    repo = tmp_path / "repo"
    repo.mkdir()
    git("init", "-b", "main", cwd=repo)
    git("remote", "add", "origin", str(origin), cwd=repo)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    git("add", "-A", cwd=repo)
    git("commit", "-m", "initial", cwd=repo)
    git("push", "origin", "main", cwd=repo)
    worktree = tmp_path / "worktrees" / "eng-431"
    git(
        "worktree", "add", "-b", "feature/eng-431", str(worktree), "main", cwd=repo
    )

    database = Database.open(tmp_path / "state.db")
    events = EventStore(database)
    fake_info = FakeInfo(create_times={PID: 1000.0}, running={PID})
    fake_os = FakeOs(groups={PID: PID}, info=fake_info)
    registry = ProcessRegistry(
        database, events, os_port=fake_os, info=fake_info, grace_seconds=0.2
    )
    leases = WorktreeLeases(database, events)
    workspace = WorktreeGit(runner=SubprocessGitRunner(env=env))
    custodian = WorktreeCustodian(leases, registry, workspace)
    try:
        yield Harness(
            repo=repo,
            worktree=worktree,
            origin=origin,
            env=env,
            database=database,
            leases=leases,
            registry=registry,
            custodian=custodian,
            fake_os=fake_os,
            fake_info=fake_info,
        )
    finally:
        database.close()


def test_checkpoint_remote_proof_stop_and_reclaim(harness: Harness) -> None:
    lease_id = harness.lease_worktree()
    process_lease = harness.lease_process()
    (harness.worktree / "README.md").write_text("work in progress\n", "utf-8")
    (harness.worktree / "notes.txt").write_text("untracked\n", "utf-8")

    # Dirty state blocks any direct reclaim.
    with pytest.raises(CleanupBlocked, match="dirty"):
        harness.custodian.reclaim(lease_id, None)

    checkpoint = harness.custodian.checkpoint(lease_id, "ENG-431")
    assert checkpoint.commit_message == (
        "wip(ENG-431): checkpoint before resource cleanup"
    )

    proof = harness.custodian.verify_remote(checkpoint)
    assert proof.sha == checkpoint.sha
    # The exact commit is reachable on the bare remote's branch.
    remote_tip = harness.git(
        "rev-parse", "refs/heads/feature/eng-431", cwd=harness.origin
    ).strip()
    assert remote_tip == checkpoint.sha

    result = harness.custodian.reclaim(lease_id, proof)
    assert result.removed is True
    assert result.stopped_process_leases == (process_lease,)
    # The claimed stop path signaled exactly the recorded group.
    assert harness.fake_os.killpg_calls == [(PID, signal.SIGTERM)]
    assert harness.registry.get(process_lease).state == "stopped"
    # The worktree is gone from git metadata and from disk, immediately.
    listing = harness.git("worktree", "list", "--porcelain", cwd=harness.repo)
    assert str(harness.worktree) not in listing
    assert not harness.worktree.exists()
    assert harness.leases.get(lease_id).state == "reclaimed"

    # Recovery: a fresh clone of the remote restores the checkpointed work.
    recovered = harness.worktree.parent / "recovered"
    harness.git(
        "clone", "--branch", "feature/eng-431", str(harness.origin),
        str(recovered), cwd=harness.worktree.parent,
    )
    assert (recovered / "README.md").read_text("utf-8") == "work in progress\n"
    assert (recovered / "notes.txt").read_text("utf-8") == "untracked\n"


def test_new_work_after_proof_blocks_reclaim(harness: Harness) -> None:
    lease_id = harness.lease_worktree()
    (harness.worktree / "README.md").write_text("work in progress\n", "utf-8")
    checkpoint = harness.custodian.checkpoint(lease_id, "ENG-431")
    proof = harness.custodian.verify_remote(checkpoint)
    (harness.worktree / "fresh.txt").write_text("new work\n", "utf-8")
    with pytest.raises(CleanupBlocked, match="dirty"):
        harness.custodian.reclaim(lease_id, proof)
    assert harness.worktree.exists()
    assert harness.leases.get(lease_id).state == "checkpointed"


def test_cleanup_claim_blocks_new_process_attachment(harness: Harness) -> None:
    lease_id = harness.lease_worktree()
    (harness.worktree / "README.md").write_text("work in progress\n", "utf-8")
    checkpoint = harness.custodian.checkpoint(lease_id, "ENG-431")
    harness.custodian.verify_remote(checkpoint)
    harness.leases.claim_cleanup(lease_id, owner="cleanup-1")
    # The claimed worktree admits no new managed process; the real
    # registry refuses the attachment before any lease row is written.
    with pytest.raises(ValueError, match="cleanup"):
        harness.lease_process()
    assert harness.registry.active() == ()
    harness.leases.release_cleanup(lease_id, owner="cleanup-1", reason="test")
    assert harness.lease_process()


def test_relocation_claim_blocks_new_process_attachment(
    harness: Harness, tmp_path: Path
) -> None:
    """INFRA-385: a lease claimed for relocation is the same "no new
    writer here" boundary a ``'reclaiming'`` lease already is, held in
    the SAME ``cleanup_owner`` column with a ``relocate:`` owner.
    ``ProcessLeases.register`` must refuse a ``cwd`` at or under it
    while the REAL relocation holds it -- naming the relocation and the
    command that clears it, not "cleanup" -- and admit attachments again
    once the relocation commits.

    The claim is taken and released by the real service, at the real
    external action: nothing here edits the database by hand, because
    nothing an agent must do to this lane requires it."""

    lease_id = harness.lease_worktree()
    refusals: list[str] = []

    def inside_the_claim(phase: str) -> None:
        if phase == "intended":
            with pytest.raises(ValueError, match="relocation") as refused:
                harness.lease_process()
            refusals.append(str(refused.value))

    events = EventStore(harness.database)
    service = WorktreeRelocation(
        harness.database,
        events,
        git=WorktreeGit(),
        registry=harness.registry,
        phase_hook=inside_the_claim,
    )
    result = service.relocate(
        "demo", "ENG-431", worktree_root=tmp_path / "relocated"
    )

    assert result.state == "relocated"
    assert result.lease_id == lease_id
    assert len(refusals) == 1
    assert "reloc" in refusals[0] and "worktree-relocate" in refusals[0]
    # The claim is gone with phase 3, so attachment is admitted again.
    assert harness.lease_process()


class FakeCrash(RuntimeError):
    """Simulates the custodian process dying mid-pipeline."""


class CrashOnceGit(WorktreeGit):
    """Real git adapter that dies once at a chosen pipeline boundary."""

    def __init__(self, runner: SubprocessGitRunner, method: str) -> None:
        super().__init__(runner=runner)
        self._pending = {method}

    def push(self, path: Path, remote: str, branch: str) -> None:
        if "push" in self._pending:
            self._pending.discard("push")
            raise FakeCrash("crashed before push")
        super().push(path, remote, branch)

    def worktree_prune(self, repo_path: Path) -> None:
        if "worktree_prune" in self._pending:
            self._pending.discard("worktree_prune")
            raise FakeCrash("crashed after removal, before prune")
        super().worktree_prune(repo_path)


def test_crash_between_commit_and_push_recovers_single_wip_commit(
    harness: Harness,
) -> None:
    lease_id = harness.lease_worktree()
    (harness.worktree / "README.md").write_text("work in progress\n", "utf-8")
    crashing = WorktreeCustodian(
        harness.leases,
        harness.registry,
        CrashOnceGit(SubprocessGitRunner(env=harness.env), "push"),
    )
    with pytest.raises(FakeCrash):
        crashing.checkpoint(lease_id, "ENG-431")
    assert harness.leases.get(lease_id).state == "active"

    checkpoint = harness.custodian.checkpoint(lease_id, "ENG-431")
    assert checkpoint.commit_message == (
        "wip(ENG-431): checkpoint before resource cleanup"
    )
    # Exactly one WIP commit ahead of main: never committed twice.
    count = harness.git(
        "rev-list", "--count", "main..feature/eng-431", cwd=harness.repo
    ).strip()
    assert count == "1"
    remote_tip = harness.git(
        "rev-parse", "refs/heads/feature/eng-431", cwd=harness.origin
    ).strip()
    assert remote_tip == checkpoint.sha
    proof = harness.custodian.verify_remote(checkpoint)
    assert harness.custodian.reclaim(lease_id, proof).removed is True


def test_crash_after_removal_is_reconciled_without_duplicate_action(
    harness: Harness,
) -> None:
    lease_id = harness.lease_worktree()
    (harness.worktree / "README.md").write_text("work in progress\n", "utf-8")
    checkpoint = harness.custodian.checkpoint(lease_id, "ENG-431")
    proof = harness.custodian.verify_remote(checkpoint)
    crashing = WorktreeCustodian(
        harness.leases,
        harness.registry,
        CrashOnceGit(SubprocessGitRunner(env=harness.env), "worktree_prune"),
    )
    with pytest.raises(FakeCrash):
        crashing.reclaim(lease_id, proof)
    assert not harness.worktree.exists()
    assert harness.leases.get(lease_id).state == "reclaiming"
    # The crashed claim still refuses new managed attachments.
    with pytest.raises(ValueError, match="cleanup"):
        harness.lease_process()

    def later() -> datetime:
        return datetime.now(UTC) + timedelta(hours=1)

    resumed = WorktreeCustodian(
        harness.leases,
        harness.registry,
        WorktreeGit(runner=SubprocessGitRunner(env=harness.env)),
        now=later,
    )
    result = resumed.reconcile(lease_id)
    assert result.removed is True
    assert harness.leases.get(lease_id).state == "reclaimed"
    listing = harness.git("worktree", "list", "--porcelain", cwd=harness.repo)
    assert str(harness.worktree) not in listing


def test_unstoppable_process_blocks_reclaim_and_keeps_worktree(
    harness: Harness,
) -> None:
    lease_id = harness.lease_worktree()
    process_lease = harness.lease_process()
    harness.fake_os.ignore_signals = True
    (harness.worktree / "README.md").write_text("work in progress\n", "utf-8")
    checkpoint = harness.custodian.checkpoint(lease_id, "ENG-431")
    proof = harness.custodian.verify_remote(checkpoint)
    with pytest.raises(CleanupBlocked, match=process_lease):
        harness.custodian.reclaim(lease_id, proof)
    assert harness.worktree.exists()
    assert harness.leases.get(lease_id).state == "checkpointed"


# -- INFRA-386 S3: daemon tick / restart / lock retry / untracked sweep --
#
# The Harness above builds a lease whose worktree branch (``feature/
# eng-431``) was created directly off ``main`` with no new commits, so
# its HEAD is already reachable from the freshly fetched
# ``origin/main`` -- ``_resolve_retention``'s ``integration_contains``
# path -- with no review row and no push of the feature branch needed.
# These tests drive the SAME production entry points S3 wires: ``cli.
# _run_daemon``'s maintenance tick and ``WorktreeCustodian.
# reclaim_requested`` directly.


@pytest.mark.asyncio
async def test_daemon_tick_reclaims_a_requested_eligible_lease_and_repeats_harmlessly(
    harness: Harness,
) -> None:
    from types import SimpleNamespace

    from hermes_orchestrator.cli import _run_daemon
    from tests.test_supervisor import FakeService

    lease_id = harness.lease_worktree()
    assert harness.leases.request_cleanup(
        "demo", "ENG-431", reason="issue_done"
    ) == (lease_id,)

    project = SimpleNamespace(repo_path=harness.repo, integration_branch="main")
    await _run_daemon(
        FakeService(),
        once=True,
        interval=60,
        database=harness.database,
        worktree_custodian=harness.custodian,
        worktree_projects={"demo": project},
    )

    assert harness.leases.get(lease_id).state == "reclaimed"
    assert not harness.worktree.exists()

    # Repeated: the lease is no longer selected (already reclaimed), and
    # the untracked sweep finds nothing new either -- harmless.
    await _run_daemon(
        FakeService(),
        once=True,
        interval=60,
        database=harness.database,
        worktree_custodian=harness.custodian,
        worktree_projects={"demo": project},
    )
    assert harness.leases.get(lease_id).state == "reclaimed"


def test_restart_acts_on_a_cleanup_request_recorded_before_close(
    harness: Harness,
) -> None:
    import asyncio
    from types import SimpleNamespace

    from hermes_orchestrator.cli import _run_daemon
    from hermes_orchestrator.processes import ProcessRegistry
    from hermes_orchestrator.worktrees import WorktreeCustodian, WorktreeLeases
    from tests.test_supervisor import FakeService

    lease_id = harness.lease_worktree()
    harness.leases.request_cleanup("demo", "ENG-431", reason="issue_done")
    db_path = harness.database.path
    harness.database.close()

    reopened = Database.open(db_path)
    try:
        events = EventStore(reopened)
        leases = WorktreeLeases(reopened, events)
        registry = ProcessRegistry(reopened, events)
        custodian = WorktreeCustodian(
            leases, registry, WorktreeGit(runner=SubprocessGitRunner(env=harness.env))
        )
        project = SimpleNamespace(repo_path=harness.repo, integration_branch="main")

        asyncio.run(
            _run_daemon(
                FakeService(),
                once=True,
                interval=60,
                database=reopened,
                worktree_custodian=custodian,
                worktree_projects={"demo": project},
            )
        )

        assert leases.get(lease_id).state == "reclaimed"
    finally:
        reopened.close()


def test_transient_lock_is_survived_within_the_retry_budget(
    harness: Harness,
) -> None:
    """The S1 in-call retry (0.1/0.3/0.9 s, three attempts) transparently
    survives one injected transient lock: the CAS's SECOND attempt
    succeeds and the whole pipeline completes in this same call --
    S3 adds no retry layer of its own."""

    lease_id = harness.lease_worktree()
    harness.leases.request_cleanup("demo", "ENG-431", reason="issue_done")
    workspace = WorktreeGit(runner=SubprocessGitRunner(env=harness.env))

    survives_once = _LockOnceLeases(harness.leases, fail_times=1)
    surviving_custodian = WorktreeCustodian(
        survives_once, harness.registry, workspace, sleep=lambda seconds: None
    )

    result = surviving_custodian.reclaim_requested(
        "demo", limit=8, integration_branch="main"
    )

    assert [item["lease_id"] for item in result["reclaimed"]] == [lease_id]
    assert survives_once.attempts == 1
    assert harness.leases.get(lease_id).state == "reclaimed"


def test_transient_lock_past_budget_survives_to_the_next_tick(
    harness: Harness,
) -> None:
    """Past the retry budget, the per-lease attempt is reported deferred
    'database_locked' with no durable write, so the request stays
    queued -- the very next ``reclaim_requested`` call (the next daemon
    tick, no extra retry layer) reselects and completes it."""

    lease_id = harness.lease_worktree()
    harness.leases.request_cleanup("demo", "ENG-431", reason="issue_done")
    workspace = WorktreeGit(runner=SubprocessGitRunner(env=harness.env))

    exhausts_budget = _LockOnceLeases(harness.leases, fail_times=10)
    exhausted_custodian = WorktreeCustodian(
        exhausts_budget, harness.registry, workspace, sleep=lambda seconds: None
    )

    result = exhausted_custodian.reclaim_requested(
        "demo", limit=8, integration_branch="main"
    )

    assert result["reclaimed"] == []
    assert result["deferred"] and result["deferred"][0]["reason"] == "database_locked"
    assert harness.leases.get(lease_id).cleanup_requested_at is not None
    assert harness.leases.get(lease_id).state in ("active", "checkpointed")

    # The next call (the next daemon tick, with no injected fault) then
    # completes it -- proving the request survived to be retried.
    final_result = harness.custodian.reclaim_requested(
        "demo", limit=8, integration_branch="main"
    )
    assert [item["lease_id"] for item in final_result["reclaimed"]] == [lease_id]
    assert harness.leases.get(lease_id).state == "reclaimed"


class _LockOnceLeases:
    """Wraps a real ``WorktreeLeases`` and fails ``claim_requested_
    cleanup`` with a transient SQLite lock error the first ``fail_times``
    calls, then delegates for real (INFRA-386 S3). Every other attribute
    (``get``, ``active``, ``defer_cleanup``, ``database``, ...) passes
    straight through -- the custodian's own retry loop
    (:meth:`WorktreeCustodian._retry_locked`) is what is under test, not
    this fake."""

    def __init__(self, leases: WorktreeLeases, *, fail_times: int) -> None:
        self._leases = leases
        self._fail_times = fail_times
        self.attempts = 0

    def __getattr__(self, name: str):
        return getattr(self._leases, name)

    def claim_requested_cleanup(self, *args: object, **kwargs: object) -> object:
        import sqlite3

        if self.attempts < self._fail_times:
            self.attempts += 1
            raise sqlite3.OperationalError("database is locked")
        return self._leases.claim_requested_cleanup(*args, **kwargs)


class _CountingRunner:
    """Wraps the real subprocess runner and counts ``git fetch`` calls
    (INFRA-386 F1: the integration branch is fetched at most once per
    sweep)."""

    def __init__(self, inner: SubprocessGitRunner) -> None:
        self._inner = inner
        self.fetches = 0

    def run(self, args: tuple[str, ...], cwd: Path, *, input=None, env=None):
        if args[:2] == ("git", "fetch"):
            self.fetches += 1
        return self._inner.run(args, cwd, input=input, env=env)


def _nominate_through_packet_accept(
    database: Database, worktree: Path, *, issue_id: str
) -> str:
    """The production nomination path (INFRA-386 F1): an accepted packet
    whose ``worktree`` is not a lease path journals ONE durable
    ``worktree.cleanup_candidate`` event naming it. Returns the packet
    id. The packet's ``(cell_id, session_id)`` must be an active
    ``project_cells`` row (seeded once per test)."""

    from hermes_orchestrator.subagent_packets import SubagentPackets

    packets = SubagentPackets(
        database,
        events=EventStore(database),
        changed_paths=lambda worktree: frozenset(),
    )
    packet = packets.create(
        issue_id=issue_id,
        project_key="demo",
        cell_id="cell-demo",
        session_id=_SESSION,
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=("src/hermes_orchestrator/foo.py",),
        worktree=str(worktree),
        red_test="tests/test_foo.py::test_red",
        verification=("uv run pytest tests/test_foo.py -q",),
        invariants="never touch bar.py",
        resource_note="single worker",
    )
    tool_use_id = f"tu-{packet.packet_id}"
    packets.reserve(packet.packet_id, session_id=_SESSION, tool_use_id=tool_use_id)
    packets.settle(packet.packet_id, outcome="completed", tool_use_id=tool_use_id)
    packets.accept(packet.packet_id, evidence={"diff_scope": []})
    return packet.packet_id


_SESSION = "11111111-2222-4333-8444-555555555555"


def _seed_active_cell(database: Database) -> None:
    stamp = datetime.now(UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at) "
            "VALUES ('cell-demo', 'demo', 'active', 'max-a', ?, ?, ?)",
            (_SESSION, stamp, stamp),
        )


def _event_paths(database: Database, event_type: str) -> list[str]:
    return [
        str(row["aggregate_id"])
        for row in database.execute(
            "SELECT aggregate_id FROM events WHERE event_type = ? ORDER BY sequence",
            (event_type,),
        ).fetchall()
    ]


def _add_detached(harness: Harness, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    harness.git("worktree", "add", "--detach", str(path), "main", cwd=harness.repo)


def test_untracked_sweep_touches_only_nominated_candidates_and_fetches_once(
    harness: Harness,
) -> None:
    """INFRA-386 F1: the untracked sweep considers ONLY registered
    worktrees a durable ``worktree.cleanup_candidate`` event names
    (journaled here through the real ``SubagentPackets.accept``), hard-
    excludes ``repo_path``/``lead_cwd``/the main working tree/anything
    under the state dir even when nominated, reclaims a clean retained
    candidate with ``worktree.untracked_reclaimed``, defers a dirty one,
    and fetches the integration branch exactly once.

    INFRA-471 considered dropping the nomination requirement (the
    diagnosis's class 3) and rejected it: a first attempt was falsified
    immediately by this very test, whose never-nominated ``bystander``
    got swept up as collateral the moment the gate came off -- the exact
    risk the diagnosis itself named. See
    ``_reclaim_untracked_worktrees``'s docstring and
    ``docs/infra-471-candidate-notes.md``."""

    from hermes_orchestrator.cli import _reclaim_untracked_worktrees

    root = harness.repo.parent
    state_dir = root / "state"
    bystander = root / "operator-checkout"
    activation = state_dir / "checkouts" / ("f" * 40)
    lead = root / "lead"
    candidate_clean = root / "children" / "child-clean"
    candidate_dirty = root / "children" / "child-dirty"
    for path in (bystander, activation, lead, candidate_clean, candidate_dirty):
        _add_detached(harness, path)
    (candidate_dirty / "uncommitted.txt").write_text("wip\n", encoding="utf-8")

    _seed_active_cell(harness.database)
    for path, issue in (
        (activation, "ENG-1"),
        (lead, "ENG-2"),
        (candidate_clean, "ENG-3"),
        (candidate_dirty, "ENG-4"),
        (harness.repo, "ENG-5"),
    ):
        _nominate_through_packet_accept(harness.database, path, issue_id=issue)
    nominated = set(
        json.loads(str(row["payload_json"]))["path"]
        for row in harness.database.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'worktree.cleanup_candidate'"
        ).fetchall()
    )
    assert nominated == {
        str(activation),
        str(lead),
        str(candidate_clean),
        str(candidate_dirty),
        str(harness.repo),
    }
    assert str(bystander) not in nominated

    runner = _CountingRunner(SubprocessGitRunner(env=harness.env))
    result = _reclaim_untracked_worktrees(
        project_key="demo",
        repo_path=harness.repo,
        integration_branch="main",
        git=WorktreeGit(runner=runner),
        custodian=harness.custodian,
        database=harness.database,
        events=EventStore(harness.database),
        lead_cwd=lead,
        state_dir=state_dir,
    )

    assert [item["path"] for item in result["reclaimed"]] == [str(candidate_clean)]
    assert result["reclaimed"][0]["retained_kind"] == "integration_contains"
    # INFRA-585 (decision 15): an untracked file HEAD cannot regenerate
    # is real work in a not-done issue; it is deferred as dirty, never
    # archived and removed.
    assert {item["path"]: item["reason"] for item in result["deferred"]} == {
        str(candidate_dirty): "dirty"
    }
    assert runner.fetches == 1

    listing = harness.git("worktree", "list", "--porcelain", cwd=harness.repo)
    assert str(candidate_clean) not in listing
    assert not candidate_clean.exists()
    for untouched in (bystander, activation, lead, candidate_dirty, harness.repo):
        assert str(untouched) in listing
        assert untouched.exists()
    assert (candidate_dirty / "uncommitted.txt").exists()
    assert _event_paths(harness.database, "worktree.untracked_reclaimed") == [
        str(candidate_clean)
    ]
    assert _event_paths(harness.database, "worktree.cleanup_deferred") == [
        str(candidate_dirty)
    ]

    # Repeated (past the dirty one's backoff): the reclaimed candidate is
    # no longer registered, so nothing else is inspected; the dirty one
    # is deferred again (dirty) before any fetch is needed.
    again_runner = _CountingRunner(SubprocessGitRunner(env=harness.env))
    again = _reclaim_untracked_worktrees(
        project_key="demo",
        repo_path=harness.repo,
        integration_branch="main",
        git=WorktreeGit(runner=again_runner),
        custodian=harness.custodian,
        database=harness.database,
        events=EventStore(harness.database),
        lead_cwd=lead,
        state_dir=state_dir,
        now=datetime.now(UTC) + timedelta(hours=2),
    )
    assert again["reclaimed"] == []
    assert [item["path"] for item in again["deferred"]] == [str(candidate_dirty)]
    assert again_runner.fetches == 0
    for untouched in (bystander, activation, lead, harness.repo):
        assert untouched.exists()


def test_untracked_sweep_with_no_candidates_runs_no_git_at_all(
    harness: Harness,
) -> None:
    from hermes_orchestrator.cli import _reclaim_untracked_worktrees

    scratch = harness.repo.parent / "scratch-clean"
    _add_detached(harness, scratch)

    class _NeverRuns:
        def run(self, args, cwd, *, input=None, env=None):
            raise AssertionError(f"unexpected git invocation {args!r}")

    result = _reclaim_untracked_worktrees(
        project_key="demo",
        repo_path=harness.repo,
        integration_branch="main",
        git=WorktreeGit(runner=_NeverRuns()),  # type: ignore[arg-type]
        custodian=harness.custodian,
        database=harness.database,
        events=EventStore(harness.database),
    )

    assert result == {"reclaimed": [], "deferred": [], "archived": []}
    assert scratch.exists()


# -- INFRA-386 F3: dirty lease archived, verified, force-removed (real git) --


def _archive_port(harness: Harness, workspace: WorktreeGit, archive_dir: Path):
    """The production per-project archive adapter (``runtime.py``) over
    the real ``RecoveryArchiveWriter``."""

    from types import SimpleNamespace

    from hermes_orchestrator.runtime import _build_recovery_archive

    port = _build_recovery_archive(
        {
            "demo": SimpleNamespace(
                worktree_recovery_archive_dir=archive_dir, integration_branch="main"
            )
        },
        workspace,
    )
    assert port is not None
    return port


def _dirty_requested_lease(harness: Harness) -> str:
    lease_id = harness.lease_worktree()
    harness.leases.request_cleanup("demo", "ENG-431", reason="issue_done")
    (harness.worktree / "README.md").write_text("work in progress\n", "utf-8")
    (harness.worktree / "notes.txt").write_text("untracked\n", "utf-8")
    return lease_id


def _lease_events(harness: Harness, lease_id: str) -> list[tuple[str, dict]]:
    return [
        (str(row["event_type"]), json.loads(str(row["payload_json"])))
        for row in harness.database.execute(
            "SELECT event_type, payload_json FROM events WHERE aggregate_id = ? "
            "ORDER BY sequence",
            (lease_id,),
        ).fetchall()
    ]


def test_dirty_requested_lease_is_archived_verified_and_force_removed(
    harness: Harness,
) -> None:
    """A dirty Done lease (tracked edit + untracked file) whose HEAD is
    retained on the integration branch: the real bundle/patch/tar
    archive is written and journaled, re-verified on disk, and the tree
    is removed by the forced primitive in ONE attempt -- no push, no
    feature branch on origin, nothing left registered."""

    from hermes_orchestrator.worktree_recovery import verify_archive

    lease_id = _dirty_requested_lease(harness)
    workspace = WorktreeGit(runner=SubprocessGitRunner(env=harness.env))
    archive_dir = harness.repo.parent / "archives"
    custodian = WorktreeCustodian(
        harness.leases,
        harness.registry,
        workspace,
        recovery_archive=_archive_port(harness, workspace, archive_dir),
    )

    result = custodian.reclaim_requested("demo", limit=8, integration_branch="main")

    assert [item["lease_id"] for item in result["reclaimed"]] == [lease_id]
    assert result["deferred"] == []
    assert result["reclaimed"][0]["archived"] is True
    assert result["reclaimed"][0]["retained_kind"] == "integration_contains"
    assert len(result["archived"]) == 1
    archive_path = Path(result["archived"][0]["archive_path"])
    digest = result["archived"][0]["archive_digest"]
    assert archive_path.is_dir()
    assert verify_archive(archive_path, digest) is True
    assert "work in progress" in (archive_path / "worktree.patch").read_text("utf-8")
    assert (archive_path / "untracked.tar").is_file()

    assert not harness.worktree.exists()
    listing = harness.git("worktree", "list", "--porcelain", cwd=harness.repo)
    assert str(harness.worktree) not in listing
    assert harness.leases.get(lease_id).state == "reclaimed"
    assert "feature/eng-431" not in harness.git(
        "ls-remote", str(harness.origin), cwd=harness.repo
    )
    types = [event_type for event_type, _ in _lease_events(harness, lease_id)]
    assert types.count("worktree.recovery_archived") == 1
    assert types[-3:] == [
        "worktree.recovery_archived",
        "worktree.cleanup_claimed",
        "worktree.reclaimed",
    ]


class _RefuseForcedRemovalOnce:
    """Delegates to the real ``WorktreeGit`` except that the FIRST forced
    removal is refused -- the removal-refused shape that previously left
    a dirty lease re-journaling an archive on every attempt."""

    def __init__(self, inner: WorktreeGit) -> None:
        self._inner = inner
        self.refusals = 0

    def __getattr__(self, name: str):
        return getattr(self._inner, name)

    def worktree_remove_force(self, repo_path: Path, path: Path) -> None:
        from hermes_orchestrator.git import GitError

        if self.refusals == 0:
            self.refusals += 1
            raise GitError("simulated refusal")
        self._inner.worktree_remove_force(repo_path, path)


def test_second_attempt_on_the_same_dirty_lease_journals_no_second_archive(
    harness: Harness,
) -> None:
    lease_id = _dirty_requested_lease(harness)
    workspace = WorktreeGit(runner=SubprocessGitRunner(env=harness.env))
    archive_dir = harness.repo.parent / "archives"
    refusing = _RefuseForcedRemovalOnce(workspace)
    custodian = WorktreeCustodian(
        harness.leases,
        harness.registry,
        refusing,  # type: ignore[arg-type]
        recovery_archive=_archive_port(harness, workspace, archive_dir),
    )

    first = custodian.reclaim_requested("demo", limit=8, integration_branch="main")

    assert first["reclaimed"] == []
    assert first["deferred"][0]["reason"] == "remove_refused:GitError"
    assert len(first["archived"]) == 1
    assert refusing.refusals == 1
    assert harness.worktree.exists()
    assert (harness.worktree / "notes.txt").exists()
    assert harness.leases.get(lease_id).state == "active"

    second = custodian.reclaim_requested(
        "demo",
        limit=8,
        integration_branch="main",
        now=datetime.now(UTC) + timedelta(hours=1),
    )

    assert [item["lease_id"] for item in second["reclaimed"]] == [lease_id]
    assert second["archived"] == []
    assert not harness.worktree.exists()
    archived = [
        payload
        for event_type, payload in _lease_events(harness, lease_id)
        if event_type == "worktree.recovery_archived"
    ]
    assert len(archived) == 1
    assert archived[0]["archive_digest"] == first["archived"][0]["archive_digest"]
    assert Path(archived[0]["archive_path"]).is_dir()


class _TamperAfterArchive:
    """Delegates to the production archive port but corrupts the written
    patch right after ``archive`` returns, so the on-disk archive no
    longer matches its journaled digest when the custodian re-verifies."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self.verify_calls = 0

    def archive(self, lease, path: Path, head_sha: str):
        receipt = self._inner.archive(lease, path, head_sha)
        (Path(receipt.path) / "worktree.patch").write_text("tampered\n", "utf-8")
        return receipt

    def verify(self, receipt) -> bool:
        self.verify_calls += 1
        return self._inner.verify(receipt)


def test_unverifiable_archive_defers_and_removes_nothing(harness: Harness) -> None:
    lease_id = _dirty_requested_lease(harness)
    workspace = WorktreeGit(runner=SubprocessGitRunner(env=harness.env))
    archive_dir = harness.repo.parent / "archives"
    port = _TamperAfterArchive(_archive_port(harness, workspace, archive_dir))
    custodian = WorktreeCustodian(
        harness.leases, harness.registry, workspace, recovery_archive=port
    )

    result = custodian.reclaim_requested("demo", limit=8, integration_branch="main")

    assert result["reclaimed"] == []
    assert result["deferred"][0]["reason"] == "archive_unverified"
    assert port.verify_calls == 1
    assert harness.worktree.exists()
    assert (harness.worktree / "README.md").read_text("utf-8") == "work in progress\n"
    assert (harness.worktree / "notes.txt").read_text("utf-8") == "untracked\n"
    listing = harness.git("worktree", "list", "--porcelain", cwd=harness.repo)
    assert str(harness.worktree) in listing
    lease = harness.leases.get(lease_id)
    assert lease.state == "active"
    assert lease.cleanup_owner is None
    assert lease.cleanup_last_reason == "archive_unverified"
    types = [event_type for event_type, _ in _lease_events(harness, lease_id)]
    assert types[-4:] == [
        "worktree.recovery_archived",
        "worktree.cleanup_claimed",
        "worktree.cleanup_released",
        "worktree.cleanup_deferred",
    ]


# -- INFRA-428 slice C: a Builder scratch checkout, owned and reclaimable --
#
# Real git, a real bare remote, the real database and the real CLI
# handlers. The premise these prove is the one the diagnosis (§4)
# established and the Coordinator paid for twice on 2026-09-21: a
# scratch checkout HOLDS its branch, and until it is gone
# ``target-issue --branch <that branch>`` cannot check the branch out.


def _scratch_project(harness: Harness):
    """The ``demo`` project laid out the way slice A's rollout describes:
    a shared ``Work/harness/worktrees`` root with the project's folder
    under it, and the primary checkout outside it. The scratch root is
    derived from that one line -- ``Work/harness/scratch/demo``."""

    from hermes_orchestrator.config import ProjectConfig

    return ProjectConfig(
        linear_team="ENG",
        project_key="demo",
        repo_path=harness.repo,
        worktree_root=harness.repo.parent / "Work/harness/worktrees",
        integration_branch="main",
        github_repo="owner/demo",
    )


def _scratch_args(**overrides: object):
    from types import SimpleNamespace

    base = {
        "project": "demo",
        "name": "wt1",
        "branch": "prep/infra-428",
        "start_point": None,
        "issue_id": "ENG-428",
        "json": False,
        "scratch_worktree_action": "add",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _scratch_runtime(harness: Harness):
    from types import SimpleNamespace

    return SimpleNamespace(
        database=harness.database, worktree_custodian=harness.custodian
    )


def test_scratch_worktree_is_owned_reclaimable_and_frees_its_branch(
    harness: Harness,
) -> None:
    """INFRA-428 slice C acceptance, end to end.

    A scratch checkout created through the supported command lands under
    the project's owned scratch root and is NOMINATED -- the durable
    ``worktree.cleanup_candidate`` event that is the only thing admitting
    a registered worktree to the untracked sweep -- so the harness's own
    inventory reports it ``kind='scratch'``.

    While it exists it blocks ``target-issue`` onto its branch: the
    exact primitive ``prepare_issue_worktree`` calls
    (``worktree_add_branch``) fails. The automatic sweep will NOT free
    it, because a pushed-but-unmerged prep branch is not contained in
    the integration branch -- it defers ``no_retention_evidence``, which
    is precisely why the supported retirement step exists and is not
    just "wait for the sweep". ``scratch-worktree remove`` accepts the
    correct evidence for a scratch checkout (the remote carries its
    commits), refuses with the push command until then, and once it has
    run the branch is free and ``target-issue`` succeeds.
    """

    from hermes_orchestrator.cli import (
        _classify_worktree_kind,
        _reclaim_untracked_worktrees,
        _scratch_worktree_add,
        _scratch_worktree_path,
        _scratch_worktree_remove,
    )
    from hermes_orchestrator.git import GitError

    project = _scratch_project(harness)
    git = WorktreeGit(runner=SubprocessGitRunner(env=harness.env))
    runtime = _scratch_runtime(harness)
    settings = _scratch_settings(harness)
    path = _scratch_worktree_path(project, "wt1")
    assert path == harness.repo.parent / "Work/harness/scratch/demo/wt1"

    assert (
        _scratch_worktree_add(
            _scratch_args(), project, path=path, git=git, runtime=runtime
        )
        == 0
    )

    # (1) Owned: under the project's scratch root, registered with git,
    # and nominated for the existing sweep.
    assert (path / "README.md").exists()
    registered = git.worktree_list(harness.repo)
    assert str(path) in registered
    assert _event_paths(harness.database, "worktree.cleanup_candidate") == [str(path)]

    # (2) Inventoried: the operator report classifies it, with the same
    # hard exclusions the sweep applies.
    rows = harness.custodian.report_remaining(
        "demo",
        git_worktrees=registered,
        protected=_scratch_protected(harness, registered),
    )
    by_path = {str(row["path"]): row for row in rows}
    assert _classify_worktree_kind(by_path[str(path)], harness.database) == "scratch"
    assert by_path[str(path)]["protected_reason"] is None

    # (3) The cost this slice removes: the checkout holds the branch, so
    # the exact primitive ``prepare_issue_worktree`` uses fails.
    lane = harness.repo.parent / "lanes" / "demo-issue-ENG-428"
    lane.parent.mkdir(parents=True, exist_ok=True)
    with pytest.raises(GitError):
        git.worktree_add_branch(harness.repo, lane, "prep/infra-428")
    assert not lane.exists()

    # (4) Real work, committed but not yet pushed.
    (path / "slice-c.txt").write_text("work\n", encoding="utf-8")
    harness.git("add", "-A", cwd=path)
    harness.git("commit", "-m", "INFRA-428 slice C", cwd=path)
    head = git.head_sha(path)

    # (5) The automatic sweep cannot free the branch: a prep branch is
    # not in the integration branch, so it defers and removes nothing.
    swept = _reclaim_untracked_worktrees(
        project_key="demo",
        repo_path=harness.repo,
        integration_branch="main",
        git=git,
        custodian=harness.custodian,
        database=harness.database,
        events=EventStore(harness.database),
        lead_cwd=harness.repo,
        state_dir=harness.repo.parent / "state",
    )
    assert swept["reclaimed"] == []
    assert [item["reason"] for item in swept["deferred"]] == ["no_retention_evidence"]
    assert path.exists()

    # (6) Retirement refuses while the work is only local, and names the
    # one command that clears it.
    remove_args = _scratch_args(scratch_worktree_action="remove")
    assert (
        _scratch_worktree_remove(
            remove_args,
            project,
            path=path,
            git=git,
            settings=settings,
            runtime=runtime,
        )
        == 1
    )
    assert path.exists()
    assert str(path) in git.worktree_list(harness.repo)

    # (7) Pushed -- the correct retention evidence for a scratch
    # checkout -- and retirement succeeds through the same journal the
    # sweep writes.
    harness.git("push", "origin", "prep/infra-428", cwd=path)
    assert (
        _scratch_worktree_remove(
            remove_args,
            project,
            path=path,
            git=git,
            settings=settings,
            runtime=runtime,
        )
        == 0
    )
    assert not path.exists()
    assert str(path) not in git.worktree_list(harness.repo)
    assert _event_paths(harness.database, "worktree.untracked_reclaimed") == [str(path)]

    # (8) The acceptance: target-issue onto that branch now succeeds.
    git.worktree_add_branch(harness.repo, lane, "prep/infra-428")
    assert (lane / "slice-c.txt").read_text(encoding="utf-8") == "work\n"
    assert git.head_sha(lane) == head


def test_a_nominated_scratch_checkout_is_reclaimed_by_the_ordinary_sweep(
    harness: Harness,
) -> None:
    """The nomination is the WHOLE integration: once the branch has work
    of its own contained in the integration branch, the existing
    INFRA-386 sweep -- the one the daemon's maintenance tick already
    runs, changed only to skip a checkout still at its starting head --
    removes the scratch checkout with no command and no new removal
    path. The hand-made checkout this replaces was never reclaimed
    because it was never nominated, not because the sweep could not do
    it."""

    from hermes_orchestrator.cli import (
        _reclaim_untracked_worktrees,
        _scratch_worktree_add,
        _scratch_worktree_path,
    )

    project = _scratch_project(harness)
    git = WorktreeGit(runner=SubprocessGitRunner(env=harness.env))
    path = _scratch_worktree_path(project, "wt2")

    assert (
        _scratch_worktree_add(
            _scratch_args(name="wt2", branch="prep/infra-428-b"),
            project,
            path=path,
            git=git,
            runtime=_scratch_runtime(harness),
        )
        == 0
    )
    # The scratch branch gains work of its own and its head reaches the
    # integration branch: the exact retention evidence the sweep
    # requires (a head it merely started at is not -- correction
    # e93e66e1).
    _commit_scratch_work(harness, path)
    harness.git("push", "origin", "HEAD:main", cwd=path)

    result = _reclaim_untracked_worktrees(
        project_key="demo",
        repo_path=harness.repo,
        integration_branch="main",
        git=git,
        custodian=harness.custodian,
        database=harness.database,
        events=EventStore(harness.database),
        lead_cwd=harness.repo,
        state_dir=harness.repo.parent / "state",
    )

    assert [item["path"] for item in result["reclaimed"]] == [str(path)]
    assert result["reclaimed"][0]["retained_kind"] == "integration_contains"
    assert not path.exists()
    assert str(path) not in git.worktree_list(harness.repo)


def test_a_scratch_checkout_that_is_the_post_merge_ab_checkout_is_never_swept(
    harness: Harness,
) -> None:
    """INFRA-551 (correction 27ef2793 packet 3): the SAME nominated
    scratch checkout, with the SAME retention evidence the test above
    reclaims it on, is kept once a project configures it as its
    ``post_merge_ab.checkout`` -- the A/B runner force-checks it out on
    every run, so it is a runtime-owned checkout like the Reviewer's
    (``review_cwd``, INFRA-428), protected by the sweep's own rule."""

    from hermes_orchestrator.cli import (
        _reclaim_untracked_worktrees,
        _scratch_worktree_add,
        _scratch_worktree_path,
    )
    from hermes_orchestrator.config import PostMergeAbConfig
    from hermes_orchestrator.worktrees import post_merge_ab_checkouts

    project = _scratch_project(harness)
    git = WorktreeGit(runner=SubprocessGitRunner(env=harness.env))
    path = _scratch_worktree_path(project, "ab-checkout")
    assert (
        _scratch_worktree_add(
            _scratch_args(name="ab-checkout", branch="prep/infra-551-ab"),
            project,
            path=path,
            git=git,
            runtime=_scratch_runtime(harness),
        )
        == 0
    )
    _commit_scratch_work(harness, path)
    harness.git("push", "origin", "HEAD:main", cwd=path)
    configured = project.model_copy(
        update={
            "post_merge_ab": PostMergeAbConfig(
                checkout=path,
                capture_argv=("pnpm", "-s", "ab:capture"),
                diff_argv=("pnpm", "-s", "ab:diff"),
            )
        }
    )

    result = _reclaim_untracked_worktrees(
        project_key="demo",
        repo_path=harness.repo,
        integration_branch="main",
        git=git,
        custodian=harness.custodian,
        database=harness.database,
        events=EventStore(harness.database),
        lead_cwd=harness.repo,
        state_dir=harness.repo.parent / "state",
        post_merge_ab_checkouts=post_merge_ab_checkouts({"demo": configured}),
    )

    assert result["reclaimed"] == []
    assert path.exists()
    assert str(path) in git.worktree_list(harness.repo)
    assert _event_paths(harness.database, "worktree.untracked_reclaimed") == []


def _group_materializer(harness: Harness):
    from hermes_orchestrator.scratch_worktrees import GroupCheckoutMaterializer

    project = _scratch_project(harness)
    git = WorktreeGit(runner=SubprocessGitRunner(env=harness.env))
    return project, git, GroupCheckoutMaterializer(
        harness.database, git, {"demo": project}
    )


def _group_checkout(project, key: str, correction_id: str = "c" * 32):
    """The ``lead_outbox.GroupCheckout`` the planner names for ``key``."""

    from hermes_orchestrator.cli import _scratch_worktree_path
    from hermes_orchestrator.lead_outbox import (
        GroupCheckout,
        group_rework_packet_id,
    )

    name = f"ENG-431-rework-{correction_id[:8]}-{key}"
    return GroupCheckout(
        project_key="demo",
        issue_id="ENG-431",
        correction_id=correction_id,
        group_key=key,
        packet_id=group_rework_packet_id(correction_id, key),
        name=name,
        path=_scratch_worktree_path(project, name),
        branch=f"feature/eng-431-rework-{correction_id[:8]}-{key}",
        start_point="feature/eng-431",
    )


def _group_sweep(harness: Harness, git: WorktreeGit, now: datetime | None = None):
    from hermes_orchestrator.cli import _reclaim_untracked_worktrees

    return _reclaim_untracked_worktrees(
        project_key="demo",
        repo_path=harness.repo,
        integration_branch="main",
        git=git,
        custodian=harness.custodian,
        database=harness.database,
        events=EventStore(harness.database),
        lead_cwd=harness.repo,
        state_dir=harness.repo.parent / "state",
        now=now,
    )


def test_a_ci_group_scratch_checkout_is_idempotent_and_reclaimed_once_settled(
    harness: Harness,
) -> None:
    """INFRA-384: the settlement tick's group checkout goes through the
    SAME implementation ``scratch-worktree add`` uses, against real git.

    It branches off the issue lane's branch, is nominated once, a replay
    reuses it with zero writes. The production flow then runs: the group
    fix is committed in the checkout, the lead cherry-picks it onto the
    issue branch and the issue lands on ``main`` as a SQUASH merge -- so
    the checkout's own HEAD is never contained in ``main``. The sweep
    keeps the checkout while its packet is live and reclaims it (branch
    kept, no ``--force``) once the packet is accepted."""

    from hermes_orchestrator.scratch_worktrees import CLEANUP_CANDIDATE_EVENT
    from hermes_orchestrator.subagent_packets import SubagentPackets

    project, git, materializer = _group_materializer(harness)
    checkout = _group_checkout(project, "cafe")
    path = checkout.path
    lane_head = harness.git("rev-parse", "HEAD", cwd=harness.worktree).strip()

    created = materializer.record(checkout, materializer.prepare(checkout))
    assert (created.reused, created.created_branch, created.nominated) == (
        False,
        True,
        True,
    )
    assert created.head_sha == lane_head
    assert git.branch(path) == checkout.branch
    assert _event_paths(harness.database, CLEANUP_CANDIDATE_EVENT) == [
        str(path.resolve())
    ]
    events = harness.database.scalar("SELECT COUNT(*) FROM events")
    replay = materializer.record(checkout, materializer.prepare(checkout))
    assert (replay.reused, replay.nominated) == (True, False)
    assert harness.database.scalar("SELECT COUNT(*) FROM events") == events

    # The rework packet runs in the checkout (reserved: live).
    _seed_active_cell(harness.database)
    packets = SubagentPackets(
        harness.database,
        events=EventStore(harness.database),
        ids=lambda: checkout.packet_id,
        changed_paths=lambda worktree: frozenset(),
    )
    packets.create(
        issue_id="ENG-431",
        project_key="demo",
        cell_id="cell-demo",
        session_id=_SESSION,
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=("scratch.txt",),
        worktree=str(path),
        red_test="tests/test_foo.py::test_red",
        verification=("uv run pytest tests/test_foo.py -q",),
        invariants="group fix only",
        resource_note="isolated checkout",
    )
    tool_use_id = f"tu-{checkout.packet_id}"
    packets.reserve(checkout.packet_id, session_id=_SESSION, tool_use_id=tool_use_id)

    # The group fix; the lead cherry-picks it; the issue squash-merges.
    _commit_scratch_work(harness, path)
    fix = git.head_sha(path)
    harness.git("cherry-pick", fix, cwd=harness.worktree)
    harness.git("merge", "--squash", "feature/eng-431", cwd=harness.repo)
    harness.git("commit", "-m", "ENG-431 (squash)", cwd=harness.repo)
    harness.git("push", "origin", "main", cwd=harness.repo)
    harness.git("fetch", "origin", "main", cwd=harness.repo)
    assert not git.remote_contains(path, fix, "origin", "main")

    live = _group_sweep(harness, git)
    assert live["reclaimed"] == []
    [deferred] = live["deferred"]
    assert deferred["path"] == str(path.resolve())
    assert deferred["reason"] == f"packet_pending:{checkout.packet_id}"
    assert path.exists()

    packets.settle(checkout.packet_id, outcome="completed", tool_use_id=tool_use_id)
    packets.accept(checkout.packet_id, evidence={"diff_scope": []})
    settled = _group_sweep(harness, git, datetime.now(UTC) + timedelta(days=1))

    assert [item["path"] for item in settled["reclaimed"]] == [str(path.resolve())]
    assert settled["reclaimed"][0]["retained_kind"] == (
        "ci_failure_group:packet_accepted"
    )
    assert not path.exists()
    assert str(path) not in git.worktree_list(harness.repo)
    assert git.local_branch_exists(harness.repo, checkout.branch)


def test_a_shared_correction_checkout_is_reclaimed_only_after_every_group(
    harness: Harness,
) -> None:
    """INFRA-585: the tick nominates ONE checkout per correction
    (``ENG-431-rework-<corr8>``), shared by every group packet. The sweep
    keeps it while any of those packets is live -- ``packet_pending`` --
    and reclaims it (branch kept) once the last one is terminal."""

    from hermes_orchestrator.cli import _scratch_worktree_path
    from hermes_orchestrator.lead_outbox import GroupCheckout, group_rework_packet_id
    from hermes_orchestrator.scratch_worktrees import group_checkout_settled
    from hermes_orchestrator.subagent_packets import SubagentPackets

    project, git, materializer = _group_materializer(harness)
    correction_id = "e" * 32
    name = f"ENG-431-rework-{correction_id[:8]}"
    groups = [
        GroupCheckout(
            project_key="demo",
            issue_id="ENG-431",
            correction_id=correction_id,
            group_key=key,
            packet_id=group_rework_packet_id(correction_id, key),
            name=name,
            path=_scratch_worktree_path(project, name),
            branch=f"feature/eng-431-rework-{correction_id[:8]}",
            start_point="feature/eng-431",
        )
        for key in ("a1", "b2")
    ]
    path = groups[0].path
    materializer.record(groups[0], materializer.prepare(groups[0]))
    assert materializer.materialized(groups[1])
    resolved = str(path.resolve())

    _seed_active_cell(harness.database)
    ids = iter(group.packet_id for group in groups)
    packets = SubagentPackets(
        harness.database,
        events=EventStore(harness.database),
        ids=lambda: next(ids),
        changed_paths=lambda worktree: frozenset(),
    )
    for group in groups:
        packets.create(
            issue_id="ENG-431",
            project_key="demo",
            cell_id="cell-demo",
            session_id=_SESSION,
            generation=1,
            model_tier="sonnet",
            effort="medium",
            allowed_files=(f"{group.group_key}.txt",),
            worktree=str(path),
            red_test="tests/test_foo.py::test_red",
            verification=("uv run pytest tests/test_foo.py -q",),
            invariants="group fix only",
            resource_note="shared correction checkout",
        )
    assert group_checkout_settled(harness.database, resolved) is None

    first, second = (group.packet_id for group in groups)
    packets.reserve(first, session_id=_SESSION, tool_use_id=f"tu-{first}")
    packets.settle(first, outcome="completed", tool_use_id=f"tu-{first}")
    packets.accept(first, evidence={"diff_scope": []})
    assert group_checkout_settled(harness.database, resolved) is None
    live = _group_sweep(harness, git, datetime.now(UTC) + timedelta(days=1))
    assert live["reclaimed"] == []
    assert [item["reason"] for item in live["deferred"]] == [
        f"packet_pending:{second}"
    ]
    assert path.exists()

    packets.reserve(second, session_id=_SESSION, tool_use_id=f"tu-{second}")
    packets.settle(second, outcome="completed", tool_use_id=f"tu-{second}")
    packets.accept(second, evidence={"diff_scope": []})
    assert group_checkout_settled(harness.database, resolved) == "packet_accepted"
    # Past the deferral's backoff.
    settled = _group_sweep(harness, git, datetime.now(UTC) + timedelta(days=30))

    assert [item["path"] for item in settled["reclaimed"]] == [resolved]
    assert settled["reclaimed"][0]["retained_kind"] == (
        "ci_failure_group:packet_accepted"
    )
    assert not path.exists()
    assert git.local_branch_exists(harness.repo, groups[0].branch)


def test_a_ci_group_checkout_of_a_resolved_correction_is_reclaimed(
    harness: Harness,
) -> None:
    """A group whose packet was never planned (the correction resolved
    first -- superseded, or answered by a later candidate) still frees
    its untouched checkout: ``correction_resolved``. While the correction
    is pending, the same checkout stays (``no_new_work``)."""

    project, git, materializer = _group_materializer(harness)
    checkout = _group_checkout(project, "beef", correction_id="d" * 32)
    materializer.record(checkout, materializer.prepare(checkout))
    stamp = datetime.now(UTC).isoformat()
    with harness.database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_corrections(correction_id, project_key, "
            "issue_id, source, repository, branch, pr_number, reviewed_sha, "
            "packets_json, state, created_at) VALUES (?, 'demo', 'ENG-431', "
            "'ci_failure', 'owner/demo', 'feature/eng-431', 7, ?, '[]', "
            "'pending', ?)",
            (checkout.correction_id, "a" * 40, stamp),
        )

    pending = _group_sweep(harness, git)
    assert [item["reason"] for item in pending["deferred"]] == ["no_new_work"]
    assert checkout.path.exists()

    with harness.database.transaction() as connection:
        connection.execute(
            "UPDATE lead_corrections SET state = 'resolved' WHERE correction_id = ?",
            (checkout.correction_id,),
        )
    resolved = _group_sweep(harness, git, datetime.now(UTC) + timedelta(days=1))
    assert [item["retained_kind"] for item in resolved["reclaimed"]] == [
        "ci_failure_group:correction_resolved"
    ]
    assert not checkout.path.exists()
    assert git.local_branch_exists(harness.repo, checkout.branch)


def test_an_interrupted_group_checkout_is_recovered_or_nominated_and_refused(
    harness: Harness,
) -> None:
    """The two shapes an interrupted ``git worktree add`` (or a crash
    around it) leaves at a group checkout's path.

    1. An EMPTY directory whose registration is gone (and possibly the
       branch the add created): pruned, removed and created again --
       one checkout, one nomination.
    2. A NON-EMPTY path that is not its own clean checkout on the right
       branch (a stray directory, a checkout on another branch, a dirty
       one): refused with :class:`ScratchWorktreeConflict`, after ONE
       ``ci_failure_group.conflict`` nomination -- visible to the sweep and
       the operator report, but without the group's reclaim evidence, so
       the settled-group rule never removes it."""

    from hermes_orchestrator.scratch_worktrees import (
        CLEANUP_CANDIDATE_EVENT,
        ScratchWorktreeConflict,
    )

    project, git, materializer = _group_materializer(harness)

    # (1) Empty directory, branch already created by the interrupted add.
    empty = _group_checkout(project, "e1")
    harness.git("branch", empty.branch, "feature/eng-431", cwd=harness.repo)
    empty.path.mkdir(parents=True)
    prepared = materializer.prepare(empty)
    assert (prepared.recovered, prepared.conflict) == (True, None)
    recovered = materializer.record(empty, prepared)
    assert (recovered.nominated, recovered.created_branch) == (True, False)
    assert git.branch(empty.path) == empty.branch
    assert str(empty.path) in git.worktree_list(harness.repo)

    # A registered checkout whose directory was emptied out.
    wiped = _group_checkout(project, "e2")
    materializer.record(wiped, materializer.prepare(wiped))
    for child in wiped.path.iterdir():
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()
    again = materializer.prepare(wiped)
    assert (again.recovered, again.conflict) == (True, None)
    materializer.record(wiped, again)
    assert git.branch(wiped.path) == wiped.branch

    # (2) Non-empty paths that are not reusable.
    stray = _group_checkout(project, "s1")
    stray.path.mkdir(parents=True)
    (stray.path / "leftover.txt").write_text("partial\n", encoding="utf-8")
    wrong = _group_checkout(project, "s2")
    harness.git(
        "worktree", "add", "-b", "other/branch", str(wrong.path), "main",
        cwd=harness.repo,
    )
    dirty = _group_checkout(project, "s3")
    materializer.record(dirty, materializer.prepare(dirty))
    (dirty.path / "uncommitted.txt").write_text("x\n", encoding="utf-8")

    for refused in (stray, wrong, dirty):
        before = harness.database.scalar("SELECT COUNT(*) FROM events")
        for _ in range(2):
            with pytest.raises(ScratchWorktreeConflict):
                materializer.record(refused, materializer.prepare(refused))
        # One conflict nomination, however often it is retried.
        assert harness.database.scalar("SELECT COUNT(*) FROM events") == before + 1
        sources = [
            json.loads(str(row["payload_json"])).get("source")
            for row in harness.database.execute(
                "SELECT payload_json FROM events WHERE event_type = ? "
                "AND aggregate_id = ? ORDER BY sequence",
                (CLEANUP_CANDIDATE_EVENT, str(refused.path.resolve())),
            ).fetchall()
        ]
        assert sources[-1] == "ci_failure_group.conflict"
    assert (stray.path / "leftover.txt").exists()
    assert git.branch(wrong.path) == "other/branch"


def test_a_same_branch_clone_at_a_group_path_is_not_reused(
    harness: Harness,
) -> None:
    """Correction 804a4112: a clean checkout on the group's branch that
    is NOT a registered worktree of the project repo (here a separate
    clone) is refused by ``prepare_scratch_checkout``: reuse is proven
    by ``git worktree list`` membership, not by the branch name alone."""

    from hermes_orchestrator.scratch_worktrees import prepare_scratch_checkout

    project, git, _materializer = _group_materializer(harness)
    group = _group_checkout(project, "c1")
    group.path.parent.mkdir(parents=True, exist_ok=True)
    harness.git(
        "clone", str(harness.origin), str(group.path), cwd=harness.repo
    )
    harness.git("switch", "-c", group.branch, cwd=group.path)
    assert git.branch(group.path) == group.branch

    prepared = prepare_scratch_checkout(
        git,
        repo_path=harness.repo,
        integration_branch="main",
        path=group.path,
        branch=group.branch,
        start_point=group.start_point,
        project_key="demo",
    )

    assert prepared.conflict is not None
    assert prepared.conflict.startswith("unregistered directory:"), prepared
    assert str(group.path.resolve()) not in git.worktree_list(harness.repo)


def _commit_scratch_work(harness: Harness, path: Path) -> None:
    (path / "scratch.txt").write_text("scratch work\n", encoding="utf-8")
    harness.git("add", "-A", cwd=path)
    harness.git("commit", "-m", "scratch work", cwd=path)


def test_an_untouched_scratch_checkout_survives_the_sweep_until_it_has_work(
    harness: Harness,
) -> None:
    """INFRA-490 correction e93e66e1: a new-branch scratch checkout
    starts AT the fetched integration head, so it is contained in the
    integration branch by construction. Before the fix the very next
    sweep reclaimed it (``integration_contains``) while the Builder was
    still about to use it. The nomination now records the starting head
    and the sweep defers ``no_new_work`` while HEAD still equals it; once
    the checkout has its own commits merged, the same sweep reclaims it."""

    from hermes_orchestrator.cli import (
        _reclaim_untracked_worktrees,
        _scratch_worktree_add,
        _scratch_worktree_path,
    )

    project = _scratch_project(harness)
    git = WorktreeGit(runner=SubprocessGitRunner(env=harness.env))
    path = _scratch_worktree_path(project, "fresh")
    assert (
        _scratch_worktree_add(
            _scratch_args(name="fresh", branch="prep/fresh"),
            project,
            path=path,
            git=git,
            runtime=_scratch_runtime(harness),
        )
        == 0
    )

    def sweep(now: datetime) -> dict:
        return _reclaim_untracked_worktrees(
            project_key="demo",
            repo_path=harness.repo,
            integration_branch="main",
            git=git,
            custodian=harness.custodian,
            database=harness.database,
            events=EventStore(harness.database),
            lead_cwd=harness.repo,
            state_dir=harness.repo.parent / "state",
            now=now,
        )

    start = datetime.now(UTC)
    first = sweep(start)
    assert first["reclaimed"] == []
    assert first["deferred"] == [
        {"path": str(path.resolve()), "reason": "no_new_work"}
    ]
    assert path.exists()
    assert str(path.resolve()) in git.worktree_list(harness.repo)

    _commit_scratch_work(harness, path)
    harness.git("push", "origin", "HEAD:main", cwd=path)

    second = sweep(start + timedelta(hours=1))
    assert [item["path"] for item in second["reclaimed"]] == [str(path.resolve())]
    assert second["reclaimed"][0]["retained_kind"] == "integration_contains"
    assert not path.exists()


def test_scratch_add_of_a_leased_lanes_branch_routes_to_the_lease_not_raw_git(
    harness: Harness, capsys
) -> None:
    """INFRA-490 correction e93e66e1: ``scratch-worktree add --branch``
    naming a branch a live leased issue lane holds used to print git's
    "Clear it by removing the holding worktree: git ... worktree remove
    -- <lane>" with no routing, and that command succeeds on a clean
    lane and orphans its lease. The git layer now names the holder only,
    and the scratch add path routes it through ``holder_disposition_hint``
    with the holder's classification."""

    from hermes_orchestrator import command_names
    from hermes_orchestrator.cli import _scratch_worktree_add, _scratch_worktree_path

    lease_id = harness.lease_worktree()
    project = _scratch_project(harness)
    git = WorktreeGit(runner=SubprocessGitRunner(env=harness.env))
    path = _scratch_worktree_path(project, "wt1")

    code = _scratch_worktree_add(
        _scratch_args(branch="feature/eng-431"),
        project,
        path=path,
        git=git,
        runtime=_scratch_runtime(harness),
        state_dir=harness.repo.parent / "state",
    )
    err = capsys.readouterr().err

    assert code == 1
    lane = str(harness.worktree.resolve())
    assert lane in err
    assert "leased issue lane" in err
    assert "never remove it by hand" in err
    assert command_names.render("worktree-cleanup", "--project", "demo") in err
    assert "worktree remove -- " not in err
    assert "scratch-worktree remove" not in err
    assert harness.worktree.exists()
    assert harness.leases.get(lease_id).state == "active"
    assert not path.exists()
    assert _event_paths(harness.database, "worktree.cleanup_candidate") == []


def test_scratch_add_of_a_scratch_holders_branch_names_scratch_remove(
    harness: Harness, capsys
) -> None:
    """The other half of the routing on the scratch add path: a branch
    held by another scratch checkout is retired through
    ``scratch-worktree remove --name <that folder>``, never raw git."""

    from hermes_orchestrator import command_names
    from hermes_orchestrator.cli import _scratch_worktree_add, _scratch_worktree_path

    project = _scratch_project(harness)
    git = WorktreeGit(runner=SubprocessGitRunner(env=harness.env))
    runtime = _scratch_runtime(harness)
    first = _scratch_worktree_path(project, "wt1")
    assert (
        _scratch_worktree_add(
            _scratch_args(), project, path=first, git=git, runtime=runtime
        )
        == 0
    )
    capsys.readouterr()
    second = _scratch_worktree_path(project, "wt2")

    code = _scratch_worktree_add(
        _scratch_args(name="wt2"), project, path=second, git=git, runtime=runtime
    )
    err = capsys.readouterr().err

    assert code == 1
    assert (
        command_names.render(
            "scratch-worktree", "remove", "--project", "demo", "--name", "wt1"
        )
        in err
    )
    assert "worktree remove -- " not in err
    assert first.exists()
    assert not second.exists()


def _scratch_settings(harness: Harness):
    from types import SimpleNamespace

    return SimpleNamespace(
        state_dir=harness.repo.parent / "state", projects={}, policy=PolicyConfig()
    )


def _scratch_protected(harness: Harness, registered: tuple[str, ...]):
    from hermes_orchestrator.worktrees import protected_worktree_paths

    return protected_worktree_paths(
        repo_path=harness.repo,
        lead_cwd=harness.repo,
        main_worktree=registered[0] if registered else None,
        state_dir=harness.repo.parent / "state",
    )


# -- INFRA-490 (critique of slice C, C-1/C-2/C-3): ``scratch-worktree
# remove`` asks the sweep's own ``report_remaining`` and removes only an
# UNTRACKED path with no obligation. Each test below removed a checkout
# that was still leased or bound before that check existed.


def _push_lane(harness: Harness, lane: Path, branch: str) -> None:
    (lane / "lane.txt").write_text("lane work\n", encoding="utf-8")
    harness.git("add", "-A", cwd=lane)
    harness.git("commit", "-m", "lane work", cwd=lane)
    harness.git("push", "origin", branch, cwd=lane)


def _remove(harness: Harness, project, name: str, capsys) -> tuple[int, str]:
    from hermes_orchestrator.cli import _scratch_worktree_path, _scratch_worktree_remove

    code = _scratch_worktree_remove(
        _scratch_args(name=name, scratch_worktree_action="remove"),
        project,
        path=_scratch_worktree_path(project, name),
        git=WorktreeGit(runner=SubprocessGitRunner(env=harness.env)),
        settings=_scratch_settings(harness),
        runtime=_scratch_runtime(harness),
    )
    return code, capsys.readouterr().err


def test_scratch_remove_refuses_a_symlink_to_a_leased_issue_lane(
    harness: Harness, capsys
) -> None:
    """C-1: a symlink inside the scratch root whose TARGET is a leased,
    clean, pushed issue lane. The name resolves to the lane, which git
    registers; before the obligation check the lane was deleted while
    its lease still read ``active``."""

    lease_id = harness.lease_worktree()
    _push_lane(harness, harness.worktree, "feature/eng-431")
    project = _scratch_project(harness)
    project.scratch_worktree_root.mkdir(parents=True)
    (project.scratch_worktree_root / "evil").symlink_to(harness.worktree)

    code, err = _remove(harness, project, "evil", capsys)

    assert code == 1
    assert f"lease {lease_id}" in err
    assert harness.worktree.exists()
    assert str(harness.worktree) in WorktreeGit(
        runner=SubprocessGitRunner(env=harness.env)
    ).worktree_list(harness.repo)
    assert harness.leases.get(lease_id).state == "active"
    assert _event_paths(harness.database, "worktree.untracked_reclaimed") == []


def test_scratch_remove_refuses_a_leased_lane_when_scratch_equals_the_issue_root(
    harness: Harness, capsys
) -> None:
    """C-2: a ``worktree_root`` whose last folder is named ``scratch``
    derives the SAME folder for issue lanes and scratch checkouts (kept
    deliberately: the operator's decision is to rely on this check, not
    a layout validator). ``remove --name <repo>-issue-<ID>`` then names
    a leased lane, and must refuse."""

    from hermes_orchestrator.config import ProjectConfig
    from hermes_orchestrator.worktrees import WorktreeLeaseInput

    project = ProjectConfig(
        linear_team="ENG",
        project_key="demo",
        repo_path=harness.repo,
        worktree_root=harness.repo.parent / "x" / "scratch",
        integration_branch="main",
        github_repo="owner/demo",
    )
    assert project.scratch_worktree_root == project.issue_worktree_root
    lane = project.issue_worktree_root / "repo-issue-ENG-1"
    lane.parent.mkdir(parents=True)
    harness.git(
        "worktree", "add", "-b", "feature/eng-1", str(lane), "main", cwd=harness.repo
    )
    _push_lane(harness, lane, "feature/eng-1")
    lease_id = harness.leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="ENG-1",
            repo_path=str(harness.repo),
            path=str(lane),
            branch="feature/eng-1",
            remote="origin",
        )
    ).lease_id

    code, err = _remove(harness, project, "repo-issue-ENG-1", capsys)

    assert code == 1
    assert f"lease {lease_id}" in err
    assert lane.exists()
    assert harness.leases.get(lease_id).state == "active"
    assert _event_paths(harness.database, "worktree.untracked_reclaimed") == []


def test_scratch_remove_refuses_while_a_process_lease_is_bound_inside(
    harness: Harness, capsys
) -> None:
    """C-3: the sweep defers a checkout a live process lease is bound
    inside (``process_active``); ``remove`` must refuse it the same way
    and name the process lease, not delete it from under the process."""

    from hermes_orchestrator.cli import _scratch_worktree_add, _scratch_worktree_path

    project = _scratch_project(harness)
    git = WorktreeGit(runner=SubprocessGitRunner(env=harness.env))
    path = _scratch_worktree_path(project, "wt1")
    assert (
        _scratch_worktree_add(
            _scratch_args(),
            project,
            path=path,
            git=git,
            runtime=_scratch_runtime(harness),
        )
        == 0
    )
    harness.git("push", "origin", "prep/infra-428", cwd=path)
    process_lease = harness.registry.register(
        ProcessLeaseInput(
            pid=PID, pgid=PID, project_key="demo", kind="subagent", cwd=str(path)
        )
    ).lease_id
    capsys.readouterr()

    code, err = _remove(harness, project, "wt1", capsys)

    assert code == 1
    assert "process_active" in err
    assert str(process_lease) in err
    assert path.exists()
    assert str(path) in git.worktree_list(harness.repo)
    assert _event_paths(harness.database, "worktree.untracked_reclaimed") == []


def test_scratch_remove_protects_the_reviewer_checkout(
    harness: Harness, capsys
) -> None:
    """INFRA-490 M-1: slice B protects the Reviewer's own checkout in
    the sweep and the report; ``remove`` builds the same protected set,
    so a name that reaches it (here a symlink) is refused, even though
    the checkout is clean and carried by origin/main."""

    project = _scratch_project(harness)
    review = project.review_lane_cwd
    assert review != harness.repo
    review.parent.mkdir(parents=True)
    harness.git("worktree", "add", "--detach", str(review), "main", cwd=harness.repo)
    project.scratch_worktree_root.mkdir(parents=True)
    (project.scratch_worktree_root / "rv").symlink_to(review)

    code, err = _remove(harness, project, "rv", capsys)

    assert code == 1
    assert "review" in err
    assert review.exists()
    assert _event_paths(harness.database, "worktree.untracked_reclaimed") == []



def test_scratch_add_refuses_an_uncreatable_root_with_a_clearing_step(
    harness: Harness, capsys
) -> None:
    """INFRA-490 C-5: a derived scratch root whose folder cannot be made
    is a refusal naming the clearing step, not a traceback, and nothing
    is created or nominated."""

    from hermes_orchestrator.cli import _scratch_worktree_add, _scratch_worktree_path
    from hermes_orchestrator.config import ProjectConfig

    locked = harness.repo.parent / "locked"
    locked.mkdir()
    project = ProjectConfig(
        linear_team="ENG",
        project_key="demo",
        repo_path=harness.repo,
        worktree_root=locked / "worktrees",
        integration_branch="main",
        github_repo="owner/demo",
    )
    path = _scratch_worktree_path(project, "wt1")
    locked.chmod(0o500)
    try:
        code = _scratch_worktree_add(
            _scratch_args(),
            project,
            path=path,
            git=WorktreeGit(runner=SubprocessGitRunner(env=harness.env)),
            runtime=_scratch_runtime(harness),
        )
    finally:
        locked.chmod(0o700)
    err = capsys.readouterr().err

    assert code == 1
    assert "cannot be created" in err
    assert "worktree_root" in err
    assert not path.exists()
    assert _event_paths(harness.database, "worktree.cleanup_candidate") == []


def test_scratch_clearing_commands_name_this_cli_not_the_hermes_agent(
    harness: Harness, capsys
) -> None:
    """INFRA-490 C-4: bare ``hermes`` on this host is the Hermes agent,
    a different program. Every clearing command is spelled through
    ``command_names``, so it names the launcher that runs this CLI."""

    from hermes_orchestrator import command_names
    from hermes_orchestrator.cli import _scratch_worktree_add, _scratch_worktree_path

    project = _scratch_project(harness)
    git = WorktreeGit(runner=SubprocessGitRunner(env=harness.env))
    path = _scratch_worktree_path(project, "wt1")
    runtime = _scratch_runtime(harness)
    assert (
        _scratch_worktree_add(
            _scratch_args(), project, path=path, git=git, runtime=runtime
        )
        == 0
    )
    created = capsys.readouterr().out
    assert (
        _scratch_worktree_add(
            _scratch_args(), project, path=path, git=git, runtime=runtime
        )
        == 1
    )
    refused = capsys.readouterr().err

    expected = command_names.render(
        "scratch-worktree", "remove", "--project", "demo", "--name", "wt1"
    )
    for text in (created, refused):
        assert expected in text
        assert "hermes scratch-worktree" not in text


def test_a_scratch_root_reached_through_a_symlink_is_still_reclaimed(
    harness: Harness,
) -> None:
    """INFRA-490 C-7: git registers the realpath, and the sweep matches
    nominations against ``git worktree list`` exactly. The nomination
    therefore carries the resolved spelling, or a root reached through a
    symlink would leave the checkout silently never reclaimable."""

    from hermes_orchestrator.cli import (
        _reclaim_untracked_worktrees,
        _scratch_worktree_add,
        _scratch_worktree_path,
    )
    from hermes_orchestrator.config import ProjectConfig

    real = harness.repo.parent / "realroot"
    real.mkdir()
    link = harness.repo.parent / "linkroot"
    link.symlink_to(real)
    project = ProjectConfig(
        linear_team="ENG",
        project_key="demo",
        repo_path=harness.repo,
        worktree_root=link / "worktrees",
        integration_branch="main",
        github_repo="owner/demo",
    )
    git = WorktreeGit(runner=SubprocessGitRunner(env=harness.env))
    path = _scratch_worktree_path(project, "wt1")
    runtime = _scratch_runtime(harness)
    assert (
        _scratch_worktree_add(
            _scratch_args(), project, path=path, git=git, runtime=runtime
        )
        == 0
    )
    _commit_scratch_work(harness, path)
    harness.git("push", "origin", "HEAD:main", cwd=path)

    result = _reclaim_untracked_worktrees(
        project_key="demo",
        repo_path=harness.repo,
        integration_branch="main",
        git=git,
        custodian=harness.custodian,
        database=harness.database,
        events=EventStore(harness.database),
        lead_cwd=harness.repo,
        state_dir=harness.repo.parent / "state",
    )

    assert [item["path"] for item in result["reclaimed"]] == [str(path.resolve())]
    assert not path.exists()


def test_the_report_marks_a_never_nominated_registered_worktree_unnominated(
    harness: Harness, capsys
) -> None:
    """INFRA-471: the untracked sweep still acts only on NOMINATED
    registered worktrees (the widening was tried and rejected -- see
    ``_reclaim_untracked_worktrees``'s docstring), so a clean, unleased,
    never-nominated worktree (a hand-made ``git worktree add``, the live
    lead scratch ``wt424``, an operator's own ``jo-loans-hmx70-main``) is
    reported ``status='unnominated'`` instead of the misleading
    ``eligible`` it got before this issue -- the sweep really would
    never touch it. It still carries ``registered=True`` (it IS a ``git
    worktree list`` entry), distinguishing it from an unregistered
    directory (INFRA-471 shape 1, exercised in
    ``test_the_report_marks_an_unregistered_directory_registered_false``
    below, which IS a real reclaim target of its own pass). A nominated
    scratch checkout keeps its ordinary ``eligible`` status."""

    import json
    from types import SimpleNamespace

    from hermes_orchestrator.cli import (
        _scratch_worktree_add,
        _scratch_worktree_path,
        _worktree_cleanup_command,
    )

    project = _scratch_project(harness)
    git = WorktreeGit(runner=SubprocessGitRunner(env=harness.env))
    nominated = _scratch_worktree_path(project, "nominated")
    assert (
        _scratch_worktree_add(
            _scratch_args(name="nominated", branch="prep/nominated"),
            project,
            path=nominated,
            git=git,
            runtime=_scratch_runtime(harness),
        )
        == 0
    )
    hand_made = harness.repo.parent / "hand-made"
    harness.git("worktree", "add", "-b", "hand/made", str(hand_made), cwd=harness.repo)
    capsys.readouterr()

    code = _worktree_cleanup_command(
        SimpleNamespace(project="demo", report=True, json=True, limit=8),
        SimpleNamespace(
            projects={"demo": project},
            state_dir=harness.repo.parent / "state",
            policy=PolicyConfig(),
        ),
        _scratch_runtime(harness),
    )

    assert code == 0
    rows = {row["path"]: row for row in json.loads(capsys.readouterr().out)}
    assert rows[str(hand_made.resolve())]["state"] == "untracked"
    assert rows[str(hand_made.resolve())]["status"] == "unnominated"
    assert rows[str(hand_made.resolve())]["registered"] is True
    assert rows[str(nominated.resolve())]["status"] == "eligible"
    assert rows[str(nominated.resolve())]["registered"] is True


def test_the_report_marks_an_unregistered_directory_registered_false(
    harness: Harness, capsys
) -> None:
    """INFRA-471 shape 1: a plain directory under the project's scratch
    root that git does not register at all (the diagnosis's own
    ``wt398``/``wt399``/``wtstale`` example -- a checkout whose
    registration was lost while the directory itself survived) is
    inventoried by the report too, with ``registered=False``."""

    import json
    from types import SimpleNamespace

    from hermes_orchestrator.cli import _worktree_cleanup_command

    project = _scratch_project(harness)
    orphan = project.scratch_worktree_root / "orphan"
    orphan.mkdir(parents=True)
    (orphan / "junk.txt").write_text("not a git checkout\n", encoding="utf-8")
    capsys.readouterr()

    code = _worktree_cleanup_command(
        SimpleNamespace(project="demo", report=True, json=True, limit=8),
        SimpleNamespace(
            projects={"demo": project},
            state_dir=harness.repo.parent / "state",
            policy=PolicyConfig(),
        ),
        _scratch_runtime(harness),
    )

    assert code == 0
    rows = {row["path"]: row for row in json.loads(capsys.readouterr().out)}
    row = rows[str(orphan.resolve())]
    assert row["state"] == "untracked"
    assert row["registered"] is False


def test_reclaim_unregistered_worktrees_never_removes_a_standalone_clone(
    harness: Harness,
) -> None:
    """Merger correction 8033b88c on bf390835/0c4e8833: a directory
    whose ``.git`` is a DIRECTORY (a standalone clone) is never removed
    by this pass, clean or dirty, retained or not -- its own object
    database holds branches, stashes, tags and reflog entries nothing
    else references, and an ignored file lives only on this one disk.
    Both a clean, integration-retained clone and a dirty one defer
    ``standalone_clone`` and survive untouched; a directory whose
    ``.git`` is a FILE but unreadable (a former linked worktree whose
    admin metadata was lost) still defers ``git_unavailable`` -- the
    failure-mode test below."""

    from hermes_orchestrator.cli import _reclaim_unregistered_worktrees

    project = _scratch_project(harness)
    root = project.scratch_worktree_root
    root.mkdir(parents=True, exist_ok=True)
    clean = root / "clean-clone"
    dirty = root / "dirty-clone"
    # ``--branch main`` -- the bare origin's own ``HEAD`` symref still
    # points at the default branch name ``git init --bare`` picked, not
    # ``main`` (the harness's non-bare ``repo`` was made with ``-b
    # main`` explicitly; the bare ``origin`` was not), so a plain clone
    # cannot resolve what to check out.
    harness.git("clone", "--branch", "main", str(harness.origin), str(clean), cwd=root)
    harness.git("clone", "--branch", "main", str(harness.origin), str(dirty), cwd=root)
    (dirty / "uncommitted.txt").write_text("wip\n", encoding="utf-8")

    (clean / "clone-work.txt").write_text("clone work\n", encoding="utf-8")
    harness.git("add", "-A", cwd=clean)
    harness.git("commit", "-m", "clone work", cwd=clean)
    harness.git("push", "origin", "HEAD:main", cwd=clean)
    assert (clean / ".git").is_dir()
    assert (dirty / ".git").is_dir()

    result = _reclaim_unregistered_worktrees(
        project_key="demo",
        repo_path=harness.repo,
        worktree_roots=(
            project.project_worktree_root,
            project.scratch_worktree_root,
        ),
        integration_branch="main",
        git=WorktreeGit(runner=SubprocessGitRunner(env=harness.env)),
        custodian=harness.custodian,
        database=harness.database,
        events=EventStore(harness.database),
        lead_cwd=harness.repo,
        state_dir=harness.repo.parent / "state",
    )

    assert result["reclaimed"] == []
    assert {item["path"]: item["reason"] for item in result["deferred"]} == {
        str(clean.resolve()): "standalone_clone",
        str(dirty.resolve()): "standalone_clone",
    }
    assert clean.exists()
    assert dirty.exists()
    assert (dirty / "uncommitted.txt").exists()
    assert _event_paths(harness.database, "worktree.untracked_reclaimed") == []


def test_reclaim_unregistered_worktrees_defers_a_directory_with_no_git_identity(
    harness: Harness,
) -> None:
    """A plain directory with no ``.git`` at all carries no retention
    evidence a git command could ever produce, so it is left for an
    operator to judge (``no_git_identity``), never removed by
    inference. A directory whose ``.git`` is present but broken (the
    admin-metadata-lost shape of an orphaned linked worktree) fails its
    own git commands and defers ``git_unavailable`` the same
    fail-closed way."""

    from hermes_orchestrator.cli import _reclaim_unregistered_worktrees

    project = _scratch_project(harness)
    root = project.scratch_worktree_root
    root.mkdir(parents=True, exist_ok=True)
    no_git = root / "no-git"
    no_git.mkdir()
    (no_git / "mystery.txt").write_text("who knows\n", encoding="utf-8")
    broken = root / "broken-git"
    broken.mkdir()
    (broken / ".git").write_text(
        "gitdir: /nonexistent/admin/dir\n", encoding="utf-8"
    )

    result = _reclaim_unregistered_worktrees(
        project_key="demo",
        repo_path=harness.repo,
        worktree_roots=(
            project.project_worktree_root,
            project.scratch_worktree_root,
        ),
        integration_branch="main",
        git=WorktreeGit(runner=SubprocessGitRunner(env=harness.env)),
        custodian=harness.custodian,
        database=harness.database,
        events=EventStore(harness.database),
        lead_cwd=harness.repo,
        state_dir=harness.repo.parent / "state",
    )

    assert result["reclaimed"] == []
    assert {item["path"]: item["reason"] for item in result["deferred"]} == {
        str(no_git.resolve()): "no_git_identity",
        str(broken.resolve()): "git_unavailable:GitError",
    }
    assert no_git.exists()
    assert broken.exists()


def test_worktree_cleanup_never_removes_a_standalone_clones_local_only_state(
    harness: Harness, capsys
) -> None:
    """Merger correction 8033b88c, required test (a), through the real
    ``worktree-cleanup`` CLI entry point (not the lower-level
    ``_reclaim_unregistered_worktrees`` the unit-shaped tests above call
    directly). A standalone clone at the integration tip -- clean by
    every check ``git status`` can report -- also carries an unpushed
    local branch with its own commit, a stash entry, and an ignored
    file (`secret.env`) `git status` never lists at all. Before this
    correction every one of those three would have been destroyed by
    ``shutil.rmtree`` the moment the clone looked "clean and retained".
    The pass now defers it ``standalone_clone`` and touches nothing."""

    import json
    from types import SimpleNamespace

    from hermes_orchestrator.cli import _worktree_cleanup_command

    project = _scratch_project(harness)
    root = project.scratch_worktree_root
    root.mkdir(parents=True, exist_ok=True)
    clone = root / "operator-clone"
    harness.git(
        "clone", "--branch", "main", str(harness.origin), str(clone), cwd=root
    )

    # An unpushed local branch with a commit of its own.
    harness.git("checkout", "-b", "wip-feature", cwd=clone)
    (clone / "wip.txt").write_text("wip work\n", encoding="utf-8")
    harness.git("add", "-A", cwd=clone)
    harness.git("commit", "-m", "wip work", cwd=clone)
    harness.git("checkout", "main", cwd=clone)

    # A stash entry, only ever referenced by this clone's own refs/stash.
    (clone / "stashed.txt").write_text("stashed work\n", encoding="utf-8")
    harness.git("add", "-A", cwd=clone)
    harness.git("stash", "push", "-m", "stashed work", cwd=clone)

    # HEAD at the integration tip, contained -- what made the OLD code
    # call this "clean and retained".
    (clone / ".gitignore").write_text("secret.env\n", encoding="utf-8")
    harness.git("add", "-A", cwd=clone)
    harness.git("commit", "-m", "add gitignore", cwd=clone)
    harness.git("push", "origin", "HEAD:main", cwd=clone)

    # An ignored file ``git status`` never reports, committed nowhere.
    (clone / "secret.env").write_text("SECRET=1\n", encoding="utf-8")

    status = harness.git("status", "--porcelain=v2", "--branch", cwd=clone)
    assert "secret.env" not in status
    capsys.readouterr()

    code = _worktree_cleanup_command(
        SimpleNamespace(project="demo", report=False, json=True, limit=8),
        SimpleNamespace(
            projects={"demo": project},
            state_dir=harness.repo.parent / "state",
            policy=PolicyConfig(),
        ),
        _scratch_runtime(harness),
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["reclaimed"] == []
    deferred_reasons = {item["path"]: item["reason"] for item in payload["deferred"]}
    assert deferred_reasons[str(clone.resolve())] == "standalone_clone"

    assert clone.exists()
    assert (clone / "secret.env").read_text(encoding="utf-8") == "SECRET=1\n"
    branches = harness.git("branch", "--list", cwd=clone)
    assert "wip-feature" in branches
    assert (clone / "wip.txt").exists() is False  # main never had this commit
    stash_list = harness.git("stash", "list", cwd=clone)
    assert "stashed work" in stash_list


def test_worktree_cleanup_waits_for_the_retention_window_before_removing(
    harness: Harness, capsys
) -> None:
    """Merger correction 8033b88c, required test (b), through the real
    ``worktree-cleanup`` CLI entry point. The only shape this pass ever
    removes -- a ``.git``-FILE unregistered directory, whose refs,
    branches, stashes and tags all live in the ORIGINAL repository's
    shared object database, never this directory's own -- still needs a
    minimum age before removal. Realistic construction: a lead moved a
    linked worktree by hand (``mv``, not ``git worktree move`` or
    ``scratch-worktree remove``) -- ``git worktree list`` still names
    the OLD path (and marks it prunable), so the directory at its NEW
    path is "unregistered", while its ``.git`` file -- an absolute
    pointer, unaffected by the move -- still resolves every git command
    correctly against the shared repo. A just-moved (fresh) one defers
    ``retention_window``; an identical one whose mtime is set back past
    the window is reclaimed, with ``retained_kind``
    ``linked_worktree_integration_contains`` -- naming only what is
    proven, never the registered sweep's ``integration_contains``."""

    import json
    import os as os_module
    from types import SimpleNamespace

    from hermes_orchestrator.cli import (
        _UNREGISTERED_MIN_AGE_SECONDS,
        _worktree_cleanup_command,
    )

    project = _scratch_project(harness)
    root = project.scratch_worktree_root
    root.mkdir(parents=True, exist_ok=True)

    def moved_linked_worktree(name: str) -> Path:
        staging = harness.repo.parent / f"staging-{name}"
        _add_detached(harness, staging)
        moved = root / name
        staging.rename(moved)
        return moved

    fresh = moved_linked_worktree("fresh")
    old = moved_linked_worktree("old")
    old_mtime = (
        datetime.now(UTC) - timedelta(seconds=_UNREGISTERED_MIN_AGE_SECONDS + 120)
    ).timestamp()
    os_module.utime(old, (old_mtime, old_mtime))
    capsys.readouterr()

    code = _worktree_cleanup_command(
        SimpleNamespace(project="demo", report=False, json=True, limit=8),
        SimpleNamespace(
            projects={"demo": project},
            state_dir=harness.repo.parent / "state",
            policy=PolicyConfig(),
        ),
        _scratch_runtime(harness),
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    reclaimed = {item["path"]: item for item in payload["reclaimed"]}
    deferred = {item["path"]: item["reason"] for item in payload["deferred"]}

    assert deferred.get(str(fresh.resolve())) == "retention_window"
    assert fresh.exists()

    assert str(old.resolve()) in reclaimed
    assert reclaimed[str(old.resolve())]["retained_kind"] == (
        "linked_worktree_integration_contains"
    )
    assert not old.exists()


def test_the_unregistered_sweep_never_scans_the_legacy_root_fallback(
    harness: Harness, capsys
) -> None:
    """Critique on bf390835: ``ProjectConfig.project_worktree_root``
    falls back to :attr:`ProjectConfig.legacy_issue_worktree_root`
    (``repo_path.parent``) when ``worktree_root`` is unset -- every
    project on a host with no configured root, which was every project
    on the reporting host. Scanning that fallback for "unregistered
    directories" would enumerate every direct child of the operator's
    HOME and remove any clean, unobligated sibling whose HEAD happens to
    be reachable from the integration branch -- an operator's own clone
    of ANY repo sitting in their home directory, not just this
    project's. ``_unregistered_directory_roots`` (the one place all
    three callers -- the report branch, the ``worktree-cleanup`` CLI
    reclaim, and the daemon tick -- now compute this) excludes
    ``project_worktree_root`` unless ``worktree_root`` is explicitly
    configured.

    Through the real ``worktree-cleanup`` CLI entry point (not the
    lower-level ``_reclaim_unregistered_worktrees`` the other tests in
    this module call directly): the SAME removable shape (a linked
    worktree moved by hand, aged past the retention window -- never a
    standalone clone, which this pass never removes regardless of root,
    so using one here would leave the root exclusion itself unproven)
    directly under ``repo_path.parent`` survives untouched, while an
    identical one under ``scratch_worktree_root`` -- always scanned,
    because even its own unset-root fallback is a specific, named,
    project-scoped subdirectory rather than ``~`` itself -- is
    reclaimed."""

    import json
    import os as os_module
    from types import SimpleNamespace

    from hermes_orchestrator.cli import (
        _UNREGISTERED_MIN_AGE_SECONDS,
        _worktree_cleanup_command,
    )
    from hermes_orchestrator.config import ProjectConfig

    project = ProjectConfig(
        linear_team="ENG",
        project_key="demo",
        repo_path=harness.repo,
        integration_branch="main",
        github_repo="owner/demo",
    )
    assert project.worktree_root is None
    assert project.project_worktree_root == harness.repo.parent

    old_mtime = (
        datetime.now(UTC) - timedelta(seconds=_UNREGISTERED_MIN_AGE_SECONDS + 120)
    ).timestamp()

    def aged_moved_linked_worktree(destination: Path, name: str) -> Path:
        staging = harness.repo.parent / f"staging-{name}"
        _add_detached(harness, staging)
        moved = destination / name
        staging.rename(moved)
        os_module.utime(moved, (old_mtime, old_mtime))
        return moved

    home_sibling = aged_moved_linked_worktree(harness.repo.parent, "home-sibling")

    scratch_root = project.scratch_worktree_root
    scratch_root.mkdir(parents=True, exist_ok=True)
    scratch_sibling = aged_moved_linked_worktree(scratch_root, "scratch-sibling")
    capsys.readouterr()

    code = _worktree_cleanup_command(
        SimpleNamespace(project="demo", report=False, json=True, limit=8),
        SimpleNamespace(
            projects={"demo": project},
            state_dir=harness.repo.parent / "state",
            policy=PolicyConfig(),
        ),
        _scratch_runtime(harness),
    )

    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    reclaimed_paths = {item["path"] for item in payload["reclaimed"]}
    assert str(scratch_sibling.resolve()) in reclaimed_paths
    assert str(home_sibling.resolve()) not in reclaimed_paths
    assert home_sibling.exists()
    assert not scratch_sibling.exists()


def test_the_report_distinguishes_referenced_from_unreferenced_state_dir_checkouts(
    harness: Harness, capsys
) -> None:
    """INFRA-471 shape 3: every ``state_dir/checkouts/<sha>`` is
    hard-protected from the sweep (correction c44c5c49 P1) -- correct
    for the ACTIVE runtime's own checkout, but the diagnosis's section 4
    found 53 of 54 live entries reported identically ``protected``, with
    nothing distinguishing the one this host actually needs from one
    nothing references any more. The report now tells them apart, by
    the SAME two proofs :func:`_referenced_checkout_shas` checks: the
    ``runtimes/ACTIVE`` pointer's target, and any ``target_checkout``
    ``activation_applies`` has ever recorded (in any state). Neither
    checkout is reclaimed by anything here -- see
    ``docs/infra-471-candidate-notes.md`` for why this stays report-only.

    INFRA-585 S4 narrowed the second proof to a NON-terminal
    ``activation_applies`` state only (``_referenced_checkout_shas``'s
    own docstring): a ``verified`` apply's checkout is never reattempted
    from again, so it is unreferenced once outside the runtime keep
    window too. ``applied_checkout`` here is ``intended`` -- the daemon's
    post-merge advance still in flight -- to keep exercising that live
    proof."""

    import json
    from types import SimpleNamespace

    from hermes_orchestrator.cli import _worktree_cleanup_command

    project = _scratch_project(harness)
    state_dir = harness.repo.parent / "state"
    checkouts = state_dir / "checkouts"
    active_sha = "a" * 40
    applied_sha = "b" * 40
    unreferenced_sha = "c" * 40
    active_checkout = checkouts / active_sha
    applied_checkout = checkouts / applied_sha
    unreferenced_checkout = checkouts / unreferenced_sha
    for path in (active_checkout, applied_checkout, unreferenced_checkout):
        _add_detached(harness, path)

    runtimes_dir = state_dir / "runtimes"
    runtimes_dir.mkdir(parents=True, exist_ok=True)
    (runtimes_dir / "ACTIVE").write_text(str(active_checkout), encoding="utf-8")
    stamp = datetime.now(UTC).isoformat()
    with harness.database.transaction() as connection:
        connection.execute(
            "INSERT INTO activation_applies(apply_id, target_checkout, "
            "prior_generation, target_generation, state, reason, "
            "created_at, updated_at) VALUES (?, ?, NULL, 1, 'intended', "
            "'test', ?, ?)",
            ("apply-1", str(applied_checkout), stamp, stamp),
        )
    capsys.readouterr()

    code = _worktree_cleanup_command(
        SimpleNamespace(project="demo", report=True, json=True, limit=8),
        SimpleNamespace(
            projects={"demo": project}, state_dir=state_dir, policy=PolicyConfig()
        ),
        _scratch_runtime(harness),
    )

    assert code == 0
    rows = {row["path"]: row for row in json.loads(capsys.readouterr().out)}
    assert rows[str(active_checkout)]["protected_reason"] == "state_dir"
    assert rows[str(applied_checkout)]["protected_reason"] == "state_dir"
    assert (
        rows[str(unreferenced_checkout)]["protected_reason"]
        == "state_dir_unreferenced"
    )
    for path in (active_checkout, applied_checkout, unreferenced_checkout):
        assert rows[str(path)]["status"] == "protected"
        assert rows[str(path)]["state"] == "protected"
