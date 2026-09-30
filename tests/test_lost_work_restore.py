"""INFRA-592: a missing issue checkout never closes admission.

Every case runs against a REAL git repository, a REAL bare remote and the
real :class:`WorktreeGit`: the decision is an exact ancestry comparison of
the lease's recorded heads against the FETCHED remote branch, and the
restore is a real ``git worktree add`` through the managed creation path.

* head on the remote -> daemon startup recreates the checkout, journals
  ``worktree.restored``, and admission stays open;
* head not on the remote (or none recorded) -> only that issue is held by
  a gating ``lost_work_suspected`` decision naming ``worktree-restore``,
  and admission stays open;
* ``worktree-restore`` through ``cli.main``: success, replay no-op, stale
  finding refusal, a fresh start when the branch is gone everywhere, and
  an unreachable-remote refusal with zero writes.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator import lost_work
from hermes_orchestrator.cli import main
from hermes_orchestrator.config import PolicyConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.git import GitError, WorktreeGit
from hermes_orchestrator.operator_decisions import (
    OperatorDecisions,
    issue_has_gating_pending_decision,
)
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.reconcile import Reconciler
from hermes_orchestrator.refusals import REFUSALS, render_clear
from hermes_orchestrator.scheduler import Scheduler
from hermes_orchestrator.service import OrchestratorService
from hermes_orchestrator.worktrees import (
    WorktreeCustodian,
    WorktreeLeaseInput,
    WorktreeLeases,
    dedicated_issue_path,
)
from tests.test_service import FakeSampler
from tests.test_worktrees import FakeRegistry

PROJECT = "demo"
ISSUE = "ENG-1"
OTHER = "ENG-2"
BRANCH = "feature/eng-1"
NOW = datetime(2026, 9, 28, 12, tzinfo=UTC)
STAMP = NOW.isoformat()


def _git(args: tuple[str, ...], cwd: Path) -> str:
    result = subprocess.run(
        ("git", *args), cwd=cwd, capture_output=True, text=True, check=True
    )
    return result.stdout.strip()


def _commit(path: Path, name: str) -> str:
    (path / name).write_text(f"{name}\n", encoding="utf-8")
    _git(("add", "-A"), path)
    _git(("commit", "-q", "-m", name), path)
    return _git(("rev-parse", "HEAD"), path)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    remote = tmp_path / "remote.git"
    _git(("init", "-q", "--bare", "-b", "main", str(remote)), tmp_path)
    path = tmp_path / "repo"
    path.mkdir()
    _git(("init", "-q", "-b", "main"), path)
    _git(("config", "user.email", "sol@example.com"), path)
    _git(("config", "user.name", "Sol"), path)
    _git(("remote", "add", "origin", str(remote)), path)
    _commit(path, "README.md")
    _git(("push", "-q", "origin", "main"), path)
    return path


@pytest.fixture
def checkout(repo: Path) -> Path:
    """The legacy derived issue checkout on its branch, with one commit
    pushed to ``origin/feature/eng-1``."""

    path = dedicated_issue_path(repo, ISSUE)
    _git(("worktree", "add", "-q", "-b", BRANCH, str(path)), repo)
    _commit(path, "work.txt")
    _git(("push", "-q", "origin", BRANCH), path)
    return path


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir()
    return path


@pytest.fixture
def database(state_dir: Path) -> Iterator[Database]:
    value = Database.open(state_dir / "state.db")
    try:
        yield value
    finally:
        value.close()


@contextmanager
def _db(state_dir: Path) -> Iterator[Database]:
    value = Database.open(state_dir / "state.db")
    try:
        yield value
    finally:
        value.close()


def _leases(database: Database) -> WorktreeLeases:
    return WorktreeLeases(database, EventStore(database), now=lambda: NOW)


def _register(database: Database, repo: Path, path: Path) -> str:
    return (
        _leases(database)
        .register(
            WorktreeLeaseInput(
                project_key=PROJECT,
                issue_id=ISSUE,
                repo_path=str(repo),
                path=str(path),
                branch=BRANCH,
                remote="origin",
            )
        )
        .lease_id
    )


def _checkpoint(database: Database, lease_id: str, sha: str) -> None:
    _leases(database).record_checkpoint(
        lease_id, checkpoint_id="ck-1", sha=sha, message="wip"
    )


def _vanish(repo: Path, path: Path, *, drop_branch: bool) -> None:
    """The checkout disappears out of band (deregistered, directory gone)."""

    _git(("worktree", "remove", "--force", str(path)), repo)
    if drop_branch:
        _git(("branch", "-D", BRANCH), repo)
    assert not path.exists()


class _FlakyFetchGit:
    """Wraps a real ``WorktreeGit``, raising on ``fetch`` a fixed number
    of times before delegating to it -- models a transient network
    failure without faking any other git operation."""

    def __init__(self, git: WorktreeGit, *, fail_times: int) -> None:
        self._git = git
        self._fail_times = fail_times

    def fetch(self, *args: object, **kwargs: object) -> None:
        if self._fail_times > 0:
            self._fail_times -= 1
            raise GitError("simulated transient fetch failure")
        self._git.fetch(*args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._git, name)


def _start(database: Database, *, git: Any | None = None) -> OrchestratorService:
    """Daemon startup: the real reconciler with the real git, composed the
    way ``runtime`` composes it, run by ``OrchestratorService.start``."""

    events = EventStore(database)
    git = git if git is not None else WorktreeGit()
    leases = _leases(database)
    reconciler = Reconciler(
        database,
        events,
        worktrees=leases,
        custodian=WorktreeCustodian(leases, FakeRegistry(), git, now=lambda: NOW),
        git=git,
        pid_exists=lambda _pid: False,
        now=lambda: NOW,
    )
    service = OrchestratorService(
        database,
        events,
        FakeSampler(),
        Scheduler(QueueService(database, events, {PROJECT}), mode="observe"),
        PolicyConfig(mode="active"),
        pid_exists=lambda _pid: False,
        reconciler=reconciler,
    )
    result = service.start()
    assert result.completed is True
    return service


def _findings(database: Database) -> list[dict]:
    row = database.execute(
        "SELECT findings_json FROM reconciliation_runs ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    return json.loads(row["findings_json"])


def _count(database: Database, sql: str, *params: object) -> int:
    return int(database.scalar(sql, params))


def _writes(database: Database) -> tuple[int, int, int]:
    return (
        _count(database, "SELECT count(*) FROM events"),
        _count(database, "SELECT count(*) FROM operator_decisions"),
        _count(
            database,
            "SELECT count(*) FROM operator_decisions WHERE status = 'pending'",
        ),
    )


# -- daemon startup ------------------------------------------------------


def test_startup_restores_a_missing_checkout_whose_head_is_on_the_remote(
    database: Database, repo: Path, checkout: Path
) -> None:
    head = _git(("rev-parse", "HEAD"), checkout)
    lease_id = _register(database, repo, checkout)
    _checkpoint(database, lease_id, head)
    # No local branch survives: the restore must come from the fetched
    # remote branch, never from the integration head.
    _vanish(repo, checkout, drop_branch=True)

    service = _start(database)

    assert service.admission_open is True
    assert checkout.is_dir()
    assert str(checkout) in WorktreeGit().worktree_list(repo)
    assert _git(("rev-parse", "HEAD"), checkout) == head
    assert _git(("branch", "--show-current"), checkout) == BRANCH
    [finding] = [f for f in _findings(database) if f["subsystem"] == "worktrees"]
    assert finding["kind"] == "worktree_restored"
    assert finding["severity"] == "info"
    assert finding["evidence"]["head_sha"] == head
    assert not issue_has_gating_pending_decision(database, ISSUE)
    restored = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ?",
        (lost_work.RESTORED_EVENT,),
    ).fetchall()
    assert [json.loads(r["payload_json"])["source"] for r in restored] == ["startup"]
    assert _leases(database).get(lease_id).state == "checkpointed"

    # A second start finds the checkout registered: nothing to do.
    _start(database)
    assert [f for f in _findings(database) if f["subsystem"] == "worktrees"] == []


def test_startup_holds_only_the_issue_whose_head_is_not_on_the_remote(
    database: Database, repo: Path, checkout: Path
) -> None:
    unpushed = _commit(checkout, "local-only.txt")
    lease_id = _register(database, repo, checkout)
    _checkpoint(database, lease_id, unpushed)
    _vanish(repo, checkout, drop_branch=False)

    service = _start(database)

    assert service.admission_open is True
    assert not checkout.exists()
    [finding] = [f for f in _findings(database) if f["subsystem"] == "worktrees"]
    assert finding["kind"] == "lost_work_suspected"
    assert finding["severity"] == "warning"
    assert (
        f"recorded head {unpushed[:12]} is not on origin/{BRANCH}"
        in (finding["evidence"]["reason"])
    )
    decision_id = finding["evidence"]["decision_id"]
    clear = lost_work.clear_command(PROJECT, ISSUE, decision_id)
    assert finding["evidence"]["clear"] == clear
    assert clear in finding["recommended_action"]
    assert clear == render_clear(
        "lost_work_suspected", project=PROJECT, issue=ISSUE, decision_id=decision_id
    )
    # The hold is the issue's own gating decision; no other issue is held.
    assert issue_has_gating_pending_decision(database, ISSUE)
    assert not issue_has_gating_pending_decision(database, OTHER)
    # A restart dedupes onto the same pending hold.
    _start(database)
    assert _count(database, "SELECT count(*) FROM operator_decisions") == 1
    assert _findings(database)[0]["evidence"]["decision_id"] == decision_id


def test_startup_restores_a_never_checkpointed_lease_whose_branch_is_pushed(
    database: Database, repo: Path, checkout: Path
) -> None:
    """1ALL-3438: the lease was never checkpointed, so it recorded no
    head to prove -- but its local branch survived the vanished
    checkout, and that branch's own tip is exactly what was pushed.
    Restorable from the surviving local branch tip alone."""

    head = _git(("rev-parse", "HEAD"), checkout)
    _register(database, repo, checkout)
    _vanish(repo, checkout, drop_branch=False)

    service = _start(database)

    assert service.admission_open is True
    assert checkout.is_dir()
    assert str(checkout) in WorktreeGit().worktree_list(repo)
    assert _git(("rev-parse", "HEAD"), checkout) == head
    assert _git(("branch", "--show-current"), checkout) == BRANCH
    [finding] = [f for f in _findings(database) if f["subsystem"] == "worktrees"]
    assert finding["kind"] == "worktree_restored"
    assert not issue_has_gating_pending_decision(database, ISSUE)


def test_startup_holds_a_never_checkpointed_lease_with_no_surviving_branch(
    database: Database, repo: Path, checkout: Path
) -> None:
    """The branch IS on the remote, but a never-checkpointed lease
    recorded no head to prove, and no local branch survives either:
    nothing proves the checkout held no more than the remote. Held,
    never auto-restored."""

    _register(database, repo, checkout)
    _vanish(repo, checkout, drop_branch=True)

    service = _start(database)

    assert service.admission_open is True
    [finding] = [f for f in _findings(database) if f["subsystem"] == "worktrees"]
    assert finding["kind"] == "lost_work_suspected"
    assert finding["evidence"]["reason"].startswith("never checkpointed")
    assert issue_has_gating_pending_decision(database, ISSUE)


def test_startup_holds_a_never_checkpointed_lease_whose_local_branch_is_ahead(
    database: Database, repo: Path, checkout: Path
) -> None:
    """The lease recorded no head, and although a local branch survives,
    its tip is an unpushed commit the remote does not have: still held,
    since restoring would resurrect exactly the work that needs
    review."""

    unpushed = _commit(checkout, "local-only.txt")
    _register(database, repo, checkout)
    _vanish(repo, checkout, drop_branch=False)

    service = _start(database)

    assert service.admission_open is True
    assert not checkout.exists()
    [finding] = [f for f in _findings(database) if f["subsystem"] == "worktrees"]
    assert finding["kind"] == "lost_work_suspected"
    assert finding["evidence"]["reason"] == (
        f"local branch {BRANCH} tip {unpushed[:12]} is not on origin/{BRANCH}"
    )
    assert issue_has_gating_pending_decision(database, ISSUE)


def test_startup_holds_a_lease_whose_local_branch_is_behind_the_checkpoint(
    database: Database, repo: Path, checkout: Path
) -> None:
    """The lease's recorded checkpoint was pushed, but the surviving
    local branch has since been reset behind it: the checkpoint is not
    an ancestor of the local tip, so restoring from the local branch
    would leave a stale checkout. Held, never auto-restored.

    The lease is "checkpointed", so ``_stage_worktrees`` tries
    ``converge_missing`` first; this lease's checkpoint was never
    durably remote-verified, so that raises its own, unrelated
    ``CleanupBlocked`` first, and ``_missing_checkout`` folds it in as
    the ``prior`` reason ahead of the ancestor-check reason below --
    hence a suffix check rather than exact equality."""

    stale = _git(("rev-parse", "HEAD"), checkout)
    checkpoint_sha = _commit(checkout, "checkpoint.txt")
    _git(("push", "-q", "origin", BRANCH), checkout)
    lease_id = _register(database, repo, checkout)
    _checkpoint(database, lease_id, checkpoint_sha)
    _git(("reset", "--hard", stale), checkout)
    _vanish(repo, checkout, drop_branch=False)

    service = _start(database)

    assert service.admission_open is True
    assert not checkout.exists()
    [finding] = [f for f in _findings(database) if f["subsystem"] == "worktrees"]
    assert finding["kind"] == "lost_work_suspected"
    assert finding["evidence"]["reason"].endswith(
        f"recorded head {checkpoint_sha[:12]} is not on the surviving local "
        f"branch {BRANCH} (tip {stale[:12]}); restoring it would leave a "
        "stale checkout"
    )
    assert issue_has_gating_pending_decision(database, ISSUE)


def test_startup_restore_resolves_the_hold_a_transient_fetch_failure_raised(
    database: Database, repo: Path, checkout: Path
) -> None:
    """A transient fetch failure proves nothing either way, so the pass
    raises the same hold an unproven lease always does. The NEXT startup,
    once the network is fine again, both restores the checkout and
    resolves that earlier hold -- in the same transaction as the restore
    event, actor ``harness`` (never ``operator``, which never touched
    it)."""

    head = _git(("rev-parse", "HEAD"), checkout)
    _register(database, repo, checkout)
    _vanish(repo, checkout, drop_branch=False)

    flaky = _FlakyFetchGit(WorktreeGit(), fail_times=1)
    service = _start(database, git=flaky)

    assert service.admission_open is True
    assert not checkout.exists()
    [finding] = [f for f in _findings(database) if f["subsystem"] == "worktrees"]
    assert finding["kind"] == "lost_work_suspected"
    assert "simulated transient fetch failure" in finding["evidence"]["reason"]
    decision_id = finding["evidence"]["decision_id"]
    assert issue_has_gating_pending_decision(database, ISSUE)

    service = _start(database)

    assert service.admission_open is True
    assert checkout.is_dir()
    assert _git(("rev-parse", "HEAD"), checkout) == head
    [restore_finding] = [
        f for f in _findings(database) if f["subsystem"] == "worktrees"
    ]
    assert restore_finding["kind"] == "worktree_restored"
    assert not issue_has_gating_pending_decision(database, ISSUE)
    row = database.execute(
        "SELECT status, actor, source_message FROM operator_decisions "
        "WHERE decision_id = ?",
        (decision_id,),
    ).fetchone()
    assert (row["status"], row["actor"], row["source_message"]) == (
        "approved",
        "harness",
        "startup-reconciliation",
    )
    [restored] = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ?",
        (lost_work.RESTORED_EVENT,),
    ).fetchall()
    assert json.loads(restored["payload_json"])["decision_id"] == decision_id


def test_startup_clears_a_pending_hold_once_the_checkout_is_registered_again(
    database: Database, repo: Path, checkout: Path
) -> None:
    """A hold raised on an earlier pass, whose checkout was later
    recreated out of band (``git worktree add`` by hand): the next start
    finds the path registered and resolves that hold, actor ``harness``.
    A path git still lists but whose directory is gone clears nothing."""

    head = _git(("rev-parse", "HEAD"), checkout)
    _register(database, repo, checkout)
    _vanish(repo, checkout, drop_branch=False)
    _start(database, git=_FlakyFetchGit(WorktreeGit(), fail_times=1))
    decision_id = _findings(database)[0]["evidence"]["decision_id"]
    assert issue_has_gating_pending_decision(database, ISSUE)

    # Registered again, but the directory is removed by hand: still held.
    _git(("worktree", "add", "-q", str(checkout), BRANCH), repo)
    shutil.rmtree(checkout)
    assert str(checkout) in WorktreeGit().worktree_list(repo)
    _start(database)
    assert issue_has_gating_pending_decision(database, ISSUE)

    _git(("worktree", "prune"), repo)
    _git(("worktree", "add", "-q", str(checkout), BRANCH), repo)
    assert _git(("rev-parse", "HEAD"), checkout) == head
    _start(database)

    assert not issue_has_gating_pending_decision(database, ISSUE)
    row = database.execute(
        "SELECT status, actor, source_message FROM operator_decisions "
        "WHERE decision_id = ?",
        (decision_id,),
    ).fetchone()
    assert (row["status"], row["actor"], row["source_message"]) == (
        "approved",
        "harness",
        "startup-reconciliation",
    )


# -- worktree-restore through cli.main -----------------------------------


def _write_config(tmp_path: Path, repo: Path) -> None:
    config = tmp_path / "config"
    config.mkdir()
    (config / "projects.yaml").write_text(
        "projects:\n"
        f"  {PROJECT}:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {repo}\n"
        "    integration_branch: main\n"
        "    github_repo: owner/demo\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    prompts = tmp_path / "prompts"
    prompts.mkdir(exist_ok=True)
    for name in ("claude-lead.md", "claude-harness.md", "codex-merger.md"):
        (prompts / name).write_text(f"# {name}\n", encoding="utf-8")


def _cli(tmp_path: Path, state_dir: Path, *arguments: str) -> tuple[int, dict]:
    stdout, stderr = StringIO(), StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = main(
            [
                "--repo-root",
                str(tmp_path),
                "--state-dir",
                str(state_dir),
                *arguments,
            ]
        )
    return code, json.loads(stdout.getvalue())


def _restore(tmp_path: Path, state_dir: Path, finding: str) -> tuple[int, dict]:
    return _cli(
        tmp_path,
        state_dir,
        "worktree-restore",
        "--project",
        PROJECT,
        "--issue",
        ISSUE,
        "--finding",
        finding,
        "--json",
    )


@pytest.fixture
def held(
    tmp_path: Path, state_dir: Path, repo: Path, checkout: Path
) -> tuple[str, str]:
    """An unpushed lease held by startup: (decision id, unpushed head)."""

    _write_config(tmp_path, repo)
    database = Database.open(state_dir / "state.db")
    try:
        unpushed = _commit(checkout, "local-only.txt")
        lease_id = _register(database, repo, checkout)
        _checkpoint(database, lease_id, unpushed)
        _vanish(repo, checkout, drop_branch=False)
        _start(database)
        decision_id = _findings(database)[0]["evidence"]["decision_id"]
    finally:
        database.close()
    return decision_id, unpushed


def test_worktree_restore_clears_the_finding_and_replays_as_a_no_op(
    tmp_path: Path, state_dir: Path, repo: Path, checkout: Path, held
) -> None:
    decision_id, unpushed = held
    with _db(state_dir) as database:
        events_before = _count(database, "SELECT count(*) FROM events")

    code, payload = _restore(tmp_path, state_dir, decision_id)

    assert code == 0, payload
    assert payload["state"] == "restored"
    assert payload["decision_id"] == decision_id
    assert payload["path"] == str(checkout)
    # The surviving local branch carries the unpushed head back.
    assert payload["head_sha"] == unpushed
    assert _git(("rev-parse", "HEAD"), checkout) == unpushed
    with _db(state_dir) as database:
        assert not issue_has_gating_pending_decision(database, ISSUE)
        row = database.execute(
            "SELECT status, source_message FROM operator_decisions "
            "WHERE decision_id = ?",
            (decision_id,),
        ).fetchone()
        assert (row["status"], row["source_message"]) == (
            "approved",
            "worktree-restore",
        )
        # Exactly one journaled write: the restore, bound to the finding.
        assert _count(database, "SELECT count(*) FROM events") == events_before + 1
        [restored] = database.execute(
            "SELECT payload_json FROM events WHERE event_type = ?",
            (lost_work.RESTORED_EVENT,),
        ).fetchall()
        body = json.loads(restored["payload_json"])
        assert (body["source"], body["decision_id"]) == (
            "worktree-restore",
            decision_id,
        )
        after = _writes(database)

    code, replay = _restore(tmp_path, state_dir, decision_id)

    assert code == 0
    assert replay["state"] == "already_restored"
    assert replay["head_sha"] == unpushed
    with _db(state_dir) as database:
        assert _writes(database) == after


def test_worktree_restore_refuses_a_stale_finding_with_zero_writes(
    tmp_path: Path, state_dir: Path, checkout: Path, held
) -> None:
    decision_id, _unpushed = held
    with _db(state_dir) as database:
        before = _writes(database)

    code, payload = _restore(tmp_path, state_dir, "0" * 32)

    assert code == 1
    assert payload["kind"] == "refused"
    assert payload["reason_code"] == lost_work.REFUSED_STALE
    assert lost_work.REFUSED_STALE in REFUSALS
    assert not checkout.exists()

    # The right id for the WRONG issue is just as stale.
    code, payload = _cli(
        tmp_path,
        state_dir,
        "worktree-restore",
        "--project",
        PROJECT,
        "--issue",
        OTHER,
        "--finding",
        decision_id,
        "--json",
    )
    assert code == 1
    assert payload["reason_code"] == lost_work.REFUSED_STALE
    with _db(state_dir) as database:
        assert _writes(database) == before
        assert issue_has_gating_pending_decision(database, ISSUE)


def _drop_both_branches(repo: Path) -> None:
    """Neither the local nor the remote lane branch survives."""

    _git(("branch", "-D", BRANCH), repo)
    _git(("push", "-q", "origin", "--delete", BRANCH), repo)
    _git(("fetch", "-q", "--prune", "origin"), repo)


def test_worktree_restore_starts_fresh_when_the_branch_is_gone_everywhere(
    tmp_path: Path, state_dir: Path, repo: Path, checkout: Path, held
) -> None:
    """The truly-lost case has one supported clear: worktree-restore
    recreates the lane on a fresh branch of the same name from the
    fetched integration branch (the ``target-issue`` start point),
    resolves the hold, journals that nothing was recovered, and the next
    startup raises nothing for that lease."""

    decision_id, unpushed = held
    _drop_both_branches(repo)
    main_head = _git(("rev-parse", "origin/main"), repo)
    with _db(state_dir) as database:
        events_before = _count(database, "SELECT count(*) FROM events")

    code, payload = _restore(tmp_path, state_dir, decision_id)

    assert code == 0, payload
    assert payload["state"] == "restored"
    assert payload["started_fresh"] is True
    assert payload["head_sha"] == main_head != unpushed
    assert _git(("rev-parse", "--abbrev-ref", "HEAD"), checkout) == BRANCH
    with _db(state_dir) as database:
        assert not issue_has_gating_pending_decision(database, ISSUE)
        row = database.execute(
            "SELECT status, answer FROM operator_decisions WHERE decision_id = ?",
            (decision_id,),
        ).fetchone()
        assert row["status"] == "approved"
        assert "nothing was recovered" in row["answer"]
        assert _count(database, "SELECT count(*) FROM events") == events_before + 1
        [restored] = database.execute(
            "SELECT payload_json FROM events WHERE event_type = ?",
            (lost_work.RESTORED_EVENT,),
        ).fetchall()
        body = json.loads(restored["payload_json"])
        assert body["decision_id"] == decision_id
        assert body["started_fresh"] is True
        assert body["recovered"] is False
        assert body["start_point"] == "origin/main"
        assert body["head_sha"] == main_head
        assert unpushed in body["recorded_heads"]
        decisions_before = _count(database, "SELECT count(*) FROM operator_decisions")

        _start(database)

        assert all(
            finding["kind"] != lost_work.LOST_WORK_CATEGORY
            for finding in _findings(database)
        )
        assert (
            _count(database, "SELECT count(*) FROM operator_decisions")
            == decisions_before
        )
        assert not issue_has_gating_pending_decision(database, ISSUE)

    # A replay is a no-op on the fresh checkout.
    with _db(state_dir) as database:
        after = _writes(database)
    code, replay = _restore(tmp_path, state_dir, decision_id)
    assert code == 0, replay
    assert replay["state"] == "already_restored"
    with _db(state_dir) as database:
        assert _writes(database) == after


def test_worktree_restore_refuses_with_zero_writes_when_the_remote_is_unreachable(
    tmp_path: Path, state_dir: Path, repo: Path, checkout: Path, held
) -> None:
    """No local branch and a remote that cannot be asked: absence is
    never inferred from a failure, so the clear refuses
    ``lost_work_restore_failed`` writing nothing -- and, as its clear
    text says, succeeds once the remote is reachable again."""

    decision_id, _unpushed = held
    _git(("branch", "-D", BRANCH), repo)
    remote_url = _git(("remote", "get-url", "origin"), repo)
    _git(("remote", "set-url", "origin", str(tmp_path / "gone.git")), repo)
    with _db(state_dir) as database:
        before = _writes(database)

    code, payload = _restore(tmp_path, state_dir, decision_id)

    assert code == 1, payload
    assert payload["reason_code"] == lost_work.REFUSED_RESTORE
    assert lost_work.REFUSED_RESTORE in REFUSALS
    assert not checkout.exists()
    assert str(checkout) not in WorktreeGit().worktree_list(repo)
    with _db(state_dir) as database:
        assert _writes(database) == before
        assert issue_has_gating_pending_decision(database, ISSUE)

    _git(("remote", "set-url", "origin", remote_url), repo)
    code, payload = _restore(tmp_path, state_dir, decision_id)

    assert code == 0, payload
    # The remote still held the branch: restored from it, not fresh.
    assert payload["started_fresh"] is False
    assert payload["head_sha"] == _git(("rev-parse", f"origin/{BRANCH}"), repo)
    with _db(state_dir) as database:
        assert not issue_has_gating_pending_decision(database, ISSUE)


class _Boom(Exception):
    """Simulates a crash between materialize() and resolving the hold."""


def test_worktree_restore_retry_after_a_crash_still_reports_started_fresh(
    tmp_path: Path,
    state_dir: Path,
    repo: Path,
    checkout: Path,
    held: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INFRA-592 fix2 (finding 1): a crash between :func:`materialize`
    and :meth:`OperatorDecisions.resolve_in` already left the checkout
    registered, on a fresh branch, before the first attempt raised. A
    retry that gated ``started_fresh``/``recovered`` on whether the
    checkout was ALREADY registered would report the retry as a plain
    restore -- wrong, since the branch really was, and still is, gone
    everywhere. The retry must report that ground truth -- in both the
    result and the journaled event -- exactly as the crashed attempt
    would have."""

    decision_id, unpushed = held
    _drop_both_branches(repo)
    real_resolve_in = OperatorDecisions.resolve_in

    def boom(self: OperatorDecisions, *args: object, **kwargs: object) -> None:
        raise _Boom()

    monkeypatch.setattr(OperatorDecisions, "resolve_in", boom)
    with pytest.raises(_Boom):
        _restore(tmp_path, state_dir, decision_id)
    monkeypatch.setattr(OperatorDecisions, "resolve_in", real_resolve_in)

    # The crash landed after materialize(): the checkout is already
    # registered, on the fresh branch, and the hold is still pending.
    assert checkout.exists()
    assert str(checkout) in WorktreeGit().worktree_list(repo)
    with _db(state_dir) as database:
        assert issue_has_gating_pending_decision(database, ISSUE)

    code, payload = _restore(tmp_path, state_dir, decision_id)

    assert code == 0, payload
    assert payload["state"] == "restored"
    assert payload["started_fresh"] is True
    assert payload["recovered"] is False
    with _db(state_dir) as database:
        assert not issue_has_gating_pending_decision(database, ISSUE)
        [restored] = database.execute(
            "SELECT payload_json FROM events WHERE event_type = ?",
            (lost_work.RESTORED_EVENT,),
        ).fetchall()
        body = json.loads(restored["payload_json"])
        assert body["started_fresh"] is True
        assert body["recovered"] is False
        assert unpushed in body["recorded_heads"]


def test_worktree_restore_reports_recovered_false_when_survivor_lacks_recorded_head(
    tmp_path: Path, state_dir: Path, repo: Path, checkout: Path
) -> None:
    """INFRA-592 fix2 (finding 1): the local branch survives and
    worktree-restore reuses it as-is, but its tip predates the lease's
    recorded checkpoint -- still on the remote too, just not this
    branch's current tip. Something is restored, yet the recorded head
    was never recovered: ``recovered`` reports that honestly from git,
    never from the mere existence of a surviving local branch."""

    _write_config(tmp_path, repo)
    database = Database.open(state_dir / "state.db")
    try:
        recorded = _commit(checkout, "checkpoint.txt")
        _git(("push", "-q", "origin", BRANCH), checkout)
        lease_id = _register(database, repo, checkout)
        _checkpoint(database, lease_id, recorded)
        # The local branch rewinds behind the recorded checkpoint --
        # still survives, but no longer carries it -- while the remote
        # still holds it.
        _git(("reset", "-q", "--hard", "HEAD~1"), checkout)
        _vanish(repo, checkout, drop_branch=False)
        _start(database)
        decision_id = _findings(database)[0]["evidence"]["decision_id"]
    finally:
        database.close()

    code, payload = _restore(tmp_path, state_dir, decision_id)

    assert code == 0, payload
    assert payload["state"] == "restored"
    assert payload["started_fresh"] is False
    assert payload["recovered"] is False
    assert payload["head_sha"] != recorded
    with _db(state_dir) as database:
        [restored] = database.execute(
            "SELECT payload_json FROM events WHERE event_type = ?",
            (lost_work.RESTORED_EVENT,),
        ).fetchall()
        body = json.loads(restored["payload_json"])
        assert body["started_fresh"] is False
        assert body["recovered"] is False
        assert recorded in body["recorded_heads"]


def test_worktree_restore_refuses_a_fresh_start_when_the_lease_is_in_reviewer_custody(
    tmp_path: Path,
    state_dir: Path,
    repo: Path,
    checkout: Path,
    held: tuple[str, str],
) -> None:
    """INFRA-592 fix2 (finding 3): the branch is gone everywhere, but the
    lease is in reviewer custody with a submitted candidate still under
    review -- starting the lane fresh would silently abandon that
    review. worktree-restore refuses instead; the existing custodian
    reclaim is the real recovery once the review settles and hands the
    writer back to the builder."""

    decision_id, unpushed = held
    with _db(state_dir) as database:
        leases = _leases(database)
        [lease] = [ls for ls in leases.active(PROJECT) if ls.issue_id == ISSUE]
        leases.transfer_writer(
            lease.lease_id,
            expected_writer_role="fable",
            expected_writer_ref=None,
            to_writer_role="sol",
            to_writer_ref="sol-1",
            observed_head=unpushed,
            tree_clean=True,
            submitted_candidate_sha=unpushed,
        )
    _drop_both_branches(repo)
    with _db(state_dir) as database:
        before = _writes(database)

    code, payload = _restore(tmp_path, state_dir, decision_id)

    assert code == 1, payload
    assert payload["kind"] == "refused"
    assert payload["reason_code"] == lost_work.REFUSED_RESTORE
    assert lost_work.REFUSED_RESTORE in REFUSALS
    assert "review" in REFUSALS[lost_work.REFUSED_RESTORE].clear
    assert not checkout.exists()
    with _db(state_dir) as database:
        assert _writes(database) == before
        assert issue_has_gating_pending_decision(database, ISSUE)


def test_worktree_restore_replay_refuses_when_the_registered_path_has_no_directory(
    tmp_path: Path, state_dir: Path, repo: Path, checkout: Path, held
) -> None:
    """A worktree ``git`` still lists as registered but whose directory
    was removed by hand -- never through ``git worktree remove``, which
    would deregister it too, and never pruned -- is not a restored
    checkout: a replay must refuse rather than report
    ``already_restored``."""

    decision_id, _unpushed = held
    code, payload = _restore(tmp_path, state_dir, decision_id)
    assert code == 0, payload
    assert payload["state"] == "restored"
    assert str(checkout) in WorktreeGit().worktree_list(repo)

    shutil.rmtree(checkout)
    assert not checkout.exists()
    assert str(checkout) in WorktreeGit().worktree_list(repo)
    with _db(state_dir) as database:
        before = _writes(database)

    code, payload = _restore(tmp_path, state_dir, decision_id)

    assert code == 1, payload
    assert payload["reason_code"] == lost_work.REFUSED_STALE
    with _db(state_dir) as database:
        assert _writes(database) == before


def test_apply_operator_decision_refuses_a_lost_work_hold(
    tmp_path: Path, state_dir: Path, held
) -> None:
    """The generic ``apply_operator_decision`` intent -- reachable by an
    operator or an agent through ``hermes-command`` -- never clears a
    lost-work hold; only ``worktree-restore`` may, since it recreates the
    checkout in the same transaction as the resolve."""

    decision_id, _unpushed = held
    with _db(state_dir) as database:
        before = _writes(database)

    code, payload = _cli(
        tmp_path,
        state_dir,
        "hermes-command",
        "--json",
        json.dumps(
            {
                "intent": "apply_operator_decision",
                "decision_id": decision_id,
                "status": "approved",
                "source_message": "clear it directly",
            }
        ),
    )

    assert code == 0, payload
    assert payload["code"] == "rejected"
    assert payload["state"]["refusal"]["code"] == "lost_work_suspected"
    assert "worktree-restore" in payload["state"]["refusal"]["clear"]
    assert (
        lost_work.clear_command(PROJECT, ISSUE, decision_id)
        in (payload["state"]["reason"])
    )
    with _db(state_dir) as database:
        assert _writes(database) == before
        assert issue_has_gating_pending_decision(database, ISSUE)


class _ThreadLocalStdout:
    """One stand-in ``sys.stdout`` that routes each thread's writes to
    its own buffer. ``contextlib.redirect_stdout`` swaps the single
    process-wide ``sys.stdout``, so two ``cli.main`` calls racing on
    separate threads must share ONE installed target rather than each
    doing its own redirect (which would clobber the other's capture)."""

    def __init__(self) -> None:
        self._local = threading.local()

    def bind(self) -> StringIO:
        buffer = StringIO()
        self._local.buffer = buffer
        return buffer

    def write(self, text: str) -> int:
        buffer = getattr(self._local, "buffer", None)
        return buffer.write(text) if buffer is not None else len(text)

    def flush(self) -> None:
        pass


def test_worktree_restore_race_resolves_exactly_once(
    tmp_path: Path, state_dir: Path, repo: Path, checkout: Path, held
) -> None:
    """Two concurrent ``worktree-restore`` calls for the same finding, on
    two separate database connections: exactly one materializes and
    resolves the hold (``restored``); WAL + ``busy_timeout`` serializes
    the pending-only compare-and-set rather than corrupting it, so the
    other simply observes the checkout already registered
    (``already_restored``). This also covers the interrupted case (a
    crash between materialize and resolve): the checkout is already
    registered by the time either thread's ``restore()`` reaches
    ``materialize``, which is exactly what a crash right after
    materializing but before resolving would leave behind."""

    decision_id, unpushed = held
    # Pre-materialize the checkout out-of-band, exactly as a crash right
    # after ``materialize`` but before the resolve would leave it: both
    # threads' own ``materialize`` calls are then a same verify-only
    # no-op, so the ONLY thing that actually races is the pending-only
    # compare-and-set in ``resolve_in`` -- never a real ``git worktree
    # add`` against the same path from two processes at once.
    with _db(state_dir) as database:
        lease = next(
            lease
            for lease in WorktreeLeases(database, EventStore(database)).active(PROJECT)
            if lease.issue_id == ISSUE
        )
    lost_work.materialize(WorktreeGit(), lease)
    assert checkout.is_dir()

    barrier = threading.Barrier(2)
    stdout = _ThreadLocalStdout()
    results: list[tuple[int, dict]] = [(0, {}), (0, {})]

    def run(index: int) -> None:
        buffer = stdout.bind()
        barrier.wait(timeout=10)
        code = main(
            [
                "--repo-root",
                str(tmp_path),
                "--state-dir",
                str(state_dir),
                "worktree-restore",
                "--project",
                PROJECT,
                "--issue",
                ISSUE,
                "--finding",
                decision_id,
                "--json",
            ]
        )
        results[index] = (code, json.loads(buffer.getvalue()))

    with redirect_stdout(stdout), redirect_stderr(StringIO()):
        threads = [threading.Thread(target=run, args=(i,)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

    states = sorted(payload.get("state") for _code, payload in results)
    assert states == ["already_restored", "restored"], results
    for code, payload in results:
        assert code == 0, payload
        assert payload["head_sha"] == unpushed

    with _db(state_dir) as database:
        assert not issue_has_gating_pending_decision(database, ISSUE)
        # Exactly one resolve, one restore event: the race never
        # double-wrote either.
        assert (
            _count(
                database,
                "SELECT count(*) FROM operator_decisions WHERE decision_id = ? "
                "AND status = 'approved'",
                decision_id,
            )
            == 1
        )
        assert (
            _count(
                database,
                "SELECT count(*) FROM events WHERE event_type = ?",
                lost_work.RESTORED_EVENT,
            )
            == 1
        )


def test_explain_names_worktree_restore_for_a_held_issue(
    tmp_path: Path, state_dir: Path, held
) -> None:
    decision_id, _unpushed = held
    with _db(state_dir) as database:
        database.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, "
            "state, instruction_id, dependency_ready, overlap_risk, "
            "admitted_at, updated_at) VALUES (?, ?, 2, 'in_development', "
            "'instr-1', 1, 0, ?, ?)",
            (ISSUE, PROJECT, STAMP, STAMP),
        )

    code, payload = _cli(tmp_path, state_dir, "explain", "issue", ISSUE, "--json")

    assert code == 0
    clear = lost_work.clear_command(PROJECT, ISSUE, decision_id)
    assert payload["next"]["stage"] == "blocked"
    assert payload["next"]["code"] == "lost_work_suspected"
    assert payload["next"]["decision_id"] == decision_id
    assert payload["next"]["command"] == clear
    assert payload["decisions"][0]["answer_command"] == clear
