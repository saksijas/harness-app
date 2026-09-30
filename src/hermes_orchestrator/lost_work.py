"""INFRA-592: a missing issue worktree is an issue-scoped hold, never a
closed daemon.

Startup reconciliation (``reconcile.Reconciler._stage_worktrees``) used to
report every live lease whose checkout vanished as a blocking
``lost_work_suspected`` finding, which kept admission closed for every
project until someone recreated the checkout by hand. This module holds
the two halves that replace it:

* **Restore when nothing can be lost.** Every head the lease durably
  recorded (its checkpoint sha and its submitted candidate sha), PLUS the
  tip of the local branch when it still survives (1ALL-3438: a lease that
  was never checkpointed can still be provably safe when its local
  branch is the one thing that did), is compared, by exact identity,
  against the remote branch fetched now: each must be an ancestor of, or
  equal to, ``<remote>/<branch>`` (``git merge-base --is-ancestor``).
  When a local branch survives, every RECORDED head must also be an
  ancestor of its tip -- otherwise the local branch is behind the last
  checkpoint and restoring it would leave a stale checkout. When all of
  that holds, the checkout is materialized again through
  :func:`worktrees.prepare_issue_worktree` -- the managed creation path
  ``target-issue`` uses -- at the lease's own path: the local branch when
  it still exists, else a new local branch at the fetched remote head.
  The lease row is not changed.
* **Hold only the issue otherwise.** A lease with no recorded head, a
  head the remote does not contain, or a checkout the managed path
  refuses to materialize raises one gating ``operator_decisions`` row
  for that issue (category :data:`LOST_WORK_CATEGORY`, request key bound
  to the lease id). That is the existing per-issue hold: dispatch,
  targeting and candidate submit already refuse on it, and admission for
  every other issue stays open. The row id is the finding id.

``worktree-restore`` (:func:`restore`) is the clear: after the vanished
checkout has been reviewed it rematerializes the checkout through the
same managed path and resolves exactly the named finding, compared on its
id and on the live lease it was raised for. When the lease's branch
survives neither locally nor on the remote (proven absent by a typed
``ls-remote``, never inferred from a failed fetch) the work is gone: the
checkout is recreated on a fresh lane branch of the same name from the
fetched integration branch -- the start point ``target-issue`` uses for
a first assignment -- and the restored event records
``started_fresh: true`` / ``recovered: false``. Startup never starts a
branch fresh; only the reviewed clear does.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hermes_orchestrator.command_names import render as render_command
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.git import GitError
from hermes_orchestrator.operator_decisions import (
    DecisionOption,
    DecisionRefused,
    DecisionRequest,
    OperatorDecision,
    OperatorDecisions,
)
from hermes_orchestrator.worktrees import (
    IssueWorktreeRefused,
    WorktreeLease,
    WorktreeLeases,
    dedicated_issue_path,
    prepare_issue_worktree,
)
from hermes_orchestrator.writer_roles import REVIEWER_WRITER, canonical_writer_role

#: The ``operator_decisions.category`` of a lost-work hold, and the
#: reconciliation finding kind it backs.
LOST_WORK_CATEGORY = "lost_work_suspected"
#: ``cell_id``/``session_id`` of a hold the daemon's startup pass raised
#: (the column is NOT NULL; there is no lane behind it).
RECONCILE_CELL_ID = "daemon"
RECONCILE_SESSION_ID = "startup-reconciliation"
#: Journaled once per restored checkout, by startup or by the clear.
RESTORED_EVENT = "worktree.restored"

REFUSED_STALE = "lost_work_finding_stale"
REFUSED_RESTORE = "lost_work_restore_failed"
REFUSED_LEASE_PATH_NOT_DERIVED = "lost_work_path_not_derived"


class LostWorkRestoreRefused(ValueError):
    """``worktree-restore`` refused; nothing was written."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


class LeasePathNotDerived(IssueWorktreeRefused):
    """:func:`materialize` refuses this way when the lease's registered
    path is not the derived issue path AND no worktree already sits
    there, correctly, on the lease's branch: the managed creation path
    can CONFIRM a checkout at a non-derived path, but never derives one
    to CREATE a checkout there. A distinct type from the generic
    :class:`IssueWorktreeRefused` so :func:`restore` can name this its
    own refusal, whose clear names a step that can actually succeed."""


def request_key(lease_id: str) -> str:
    """The hold's dedup key: one pending hold per lease."""

    return f"{LOST_WORK_CATEGORY}:{lease_id}"


def clear_command(project_key: str, issue_id: str, decision_id: str) -> str:
    return render_command(
        f"worktree-restore --project {project_key} --issue {issue_id} "
        f"--finding {decision_id}"
    )


def recorded_heads(lease: WorktreeLease) -> tuple[str, ...]:
    """Every head sha the lease durably recorded, oldest field first."""

    heads: list[str] = []
    for sha in (lease.checkpoint_sha, lease.submitted_candidate_sha):
        if sha and sha not in heads:
            heads.append(sha)
    return tuple(heads)


def heads_on_remote(git: Any, lease: WorktreeLease) -> tuple[bool, str]:
    """Whether every recorded head, plus the surviving local branch tip
    (if any), is contained in the fetched remote branch -- and, when a
    local branch survives, every recorded head is also an ancestor of
    its tip -- with the reason when not. Fetches through the parent
    repository (the checkout is gone)."""

    recorded = recorded_heads(lease)
    repo_path = Path(lease.repo_path)
    local_head = git.local_branch_head(repo_path, lease.branch)
    heads = list(recorded)
    if local_head and local_head not in heads:
        heads.append(local_head)
    if not heads:
        return False, (
            "never checkpointed: the lease recorded no head sha and no "
            "local branch survives"
        )
    try:
        git.fetch(repo_path, lease.remote, lease.branch)
        for sha in heads:
            if not git.remote_contains(repo_path, sha, lease.remote, lease.branch):
                if sha in recorded:
                    return False, (
                        f"recorded head {sha[:12]} is not on "
                        f"{lease.remote}/{lease.branch}"
                    )
                return False, (
                    f"local branch {lease.branch} tip {sha[:12]} is not on "
                    f"{lease.remote}/{lease.branch}"
                )
        if local_head:
            for sha in recorded:
                if git.merge_base(repo_path, sha, local_head) != sha:
                    return False, (
                        f"recorded head {sha[:12]} is not on the surviving "
                        f"local branch {lease.branch} (tip {local_head[:12]}); "
                        "restoring it would leave a stale checkout"
                    )
    except GitError as error:
        return False, (
            f"could not prove the recorded head on "
            f"{lease.remote}/{lease.branch}: {error}"
        )
    return True, ""


def materialize(
    git: Any, lease: WorktreeLease, *, fresh_from: str | None = None
) -> Path:
    """Recreate the lease's checkout at its own path through
    :func:`prepare_issue_worktree`, or raise :class:`IssueWorktreeRefused`.

    ``prepare_issue_worktree`` leaves an already-registered checkout on
    the right branch untouched, reuses a surviving local branch, and
    otherwise creates the branch from the FETCHED start point it is given
    -- the lease's own remote branch, or ``fresh_from`` (the project's
    integration branch) when :func:`restore` proved the lane branch gone
    locally and on the remote.

    ``prepare_issue_worktree`` always derives its OWN target path from
    ``issue_id`` -- it cannot be pointed at an arbitrary path -- so a
    lease whose registered path predates the derived-path convention can
    only be CONFIRMED here, never (re)created: a worktree already
    registered at that exact path, on the lease's own branch, is handed
    back untouched; otherwise :class:`LeasePathNotDerived` refuses (no
    live lease has this shape today; every registered path is derived).
    """

    path = Path(lease.path)
    repo_path = Path(lease.repo_path)
    if (
        dedicated_issue_path(repo_path, lease.issue_id, worktree_root=path.parent)
        != path
    ):
        if (
            path in git.worktree_list(repo_path)
            and path.is_dir()
            and git.branch(path) == lease.branch
        ):
            return path
        raise LeasePathNotDerived(
            f"lease {lease.lease_id} path {lease.path} is not a derived "
            "issue checkout path, and no worktree is registered there on "
            f"{lease.branch}; the managed path can confirm a checkout at "
            "a non-derived path but never create one"
        )
    prepare_issue_worktree(
        git,
        issue_id=lease.issue_id,
        repo_path=repo_path,
        branch=lease.branch,
        project_key=lease.project_key,
        remote=lease.remote,
        integration_branch=fresh_from or lease.branch,
        fetch_integration=True,
        worktree_root=path.parent,
    )
    return path


def restored_event(
    lease: WorktreeLease,
    *,
    head: str,
    source: str,
    decision_id: str | None,
    fresh_from: str | None = None,
    recovered: bool | None = None,
) -> EventInput:
    return EventInput(
        event_type=RESTORED_EVENT,
        aggregate_type="worktree_lease",
        aggregate_id=lease.lease_id,
        actor="daemon" if source == "startup" else "operator",
        payload={
            "issue_id": lease.issue_id,
            "project_key": lease.project_key,
            "path": lease.path,
            "branch": lease.branch,
            "head_sha": head,
            "recorded_heads": list(recorded_heads(lease)),
            "source": source,
            "decision_id": decision_id,
            "started_fresh": fresh_from is not None,
            # Ground truth from git, not from ``fresh_from`` alone: a
            # caller (:func:`restore`) that proved the checkout's HEAD
            # actually carries every recorded head passes it explicitly;
            # startup, which only ever materializes when
            # :func:`heads_on_remote` already proved that, leaves it
            # unset and gets the prior fresh_from-derived answer.
            "recovered": (fresh_from is None) if recovered is None else recovered,
            "start_point": (
                None if fresh_from is None else f"{lease.remote}/{fresh_from}"
            ),
        },
    )


def hold_request(lease: WorktreeLease, reason: str) -> DecisionRequest:
    placeholder = clear_command(lease.project_key, lease.issue_id, "<finding>")
    return DecisionRequest(
        issue_id=lease.issue_id,
        project_key=lease.project_key,
        cell_id=RECONCILE_CELL_ID,
        session_id=RECONCILE_SESSION_ID,
        requesting_role="daemon",
        question=(
            f"The checkout {lease.path} of issue {lease.issue_id} is missing "
            "and its work cannot be proven on the remote. Review it, then "
            "restore the checkout."
        ),
        authority_reason=(
            "work that exists only in a vanished checkout cannot be "
            "recovered by the harness; someone must confirm nothing is "
            "needed from it before the lane continues"
        ),
        facts=(
            f"lease: {lease.lease_id} ({lease.state})",
            f"branch: {lease.remote}/{lease.branch}",
            f"recorded heads: {', '.join(recorded_heads(lease)) or 'none'}",
            f"reason: {reason}",
            f"what clears it: {placeholder} (this decision id is the finding)",
        ),
        options=(
            DecisionOption(
                label="Restore the checkout",
                tradeoffs=(
                    "recreates the checkout from the local branch, or the "
                    "remote branch when no local branch survives, or a "
                    "fresh branch from the integration branch when neither "
                    "survives; anything only the vanished checkout held "
                    "stays lost"
                ),
            ),
        ),
        recommendation=f"review the branch, then run {placeholder}",
        delay_impact=(
            f"issue {lease.issue_id} is held; admission for every other "
            "issue stays open"
        ),
        paused_scope=f"issue {lease.issue_id}",
        category=LOST_WORK_CATEGORY,
        request_key=request_key(lease.lease_id),
    )


def raise_hold(
    database: Database,
    lease: WorktreeLease,
    reason: str,
    *,
    now: Callable[[], datetime] | None = None,
) -> OperatorDecision:
    """Raise (or return the pending) lost-work hold for ``lease``."""

    decisions = OperatorDecisions(database, now=now)
    decision, _created = decisions.raise_request(hold_request(lease, reason))
    return decision


@dataclass(frozen=True, slots=True)
class RestoreResult:
    state: str  # restored | already_restored
    decision_id: str
    lease_id: str
    issue_id: str
    path: str
    head_sha: str
    #: True only when the lane was recreated on a fresh branch from the
    #: integration branch: nothing was recovered.
    started_fresh: bool = False
    #: Ground truth from git: every head the lease recorded is an
    #: ancestor of (or equal to) the checkout's HEAD. False whenever
    #: nothing was recorded, even if the restore reused a surviving
    #: local branch -- its tip was never a recorded head.
    recovered: bool = True

    def as_dict(self) -> dict[str, str | bool]:
        return {
            "started_fresh": self.started_fresh,
            "recovered": self.recovered,
            "state": self.state,
            "decision_id": self.decision_id,
            "lease_id": self.lease_id,
            "issue_id": self.issue_id,
            "path": self.path,
            "head_sha": self.head_sha,
        }


def _live_lease(
    leases: WorktreeLeases, project_key: str, issue_id: str
) -> WorktreeLease | None:
    live = [
        lease
        for lease in leases.active(project_key)
        if lease.issue_id == issue_id and lease.state in ("active", "checkpointed")
    ]
    return live[0] if len(live) == 1 else None


def _branch_gone(git: Any, lease: WorktreeLease) -> bool:
    """Whether the lease's branch provably exists neither locally nor on
    its remote. An unreachable remote is never read as absence: it
    refuses (retryable), so a transient failure can never start a lane
    fresh over work the remote still holds.

    The remote is checked FIRST, and is decisive whenever it has the
    branch: this must be idempotent across a crash between
    :func:`materialize` and resolving the hold, and :func:`materialize`
    itself never touches the remote, only local git state. When the
    remote lacks the branch AND a local branch survives, the local
    branch is ambiguous on retry -- it may be a genuine survivor, or it
    may be the very branch a crashed, earlier call to this function
    already created fresh from the integration branch (materialize's
    fresh path names its new local branch after the lease's own branch,
    so a retry finds "a local branch exists" either way). A genuine
    survivor's tip carries every head the lease recorded, by
    construction (that is what recording a checkpoint from it means); a
    self-created fresh branch carries none of them. Nothing recorded at
    all (1ALL-3438) counts the local survivor, same as everywhere else
    in this module."""

    repo_path = Path(lease.repo_path)
    try:
        remote_head = git.remote_head(repo_path, lease.remote, lease.branch)
    except GitError as error:
        raise LostWorkRestoreRefused(
            REFUSED_RESTORE,
            f"could not ask {lease.remote} whether {lease.branch} exists: {error}",
        ) from error
    if remote_head is not None:
        return False
    if not git.local_branch_exists(repo_path, lease.branch):
        return True
    heads = recorded_heads(lease)
    if not heads:
        return False
    local_head = git.local_branch_head(repo_path, lease.branch)
    return not all(git.merge_base(repo_path, sha, local_head) == sha for sha in heads)


def _registered(git: Any, lease: WorktreeLease) -> bool:
    return (
        lease.path in git.worktree_list(Path(lease.repo_path))
        and Path(lease.path).is_dir()
    )


def _recovered(git: Any, lease: WorktreeLease, head: str) -> bool:
    """Ground truth from git, never from registration state: every head
    the lease recorded is an ancestor of (or equal to) ``head``. A crash
    between :func:`materialize` and resolving the hold must not change
    this answer on retry -- registering the checkout earlier changes
    nothing about which heads its content actually carries. ``False``
    when nothing was recorded (a surviving local branch with no
    checkpoint restored its own tip, not a recorded head)."""

    heads = recorded_heads(lease)
    if not heads:
        return False
    repo_path = Path(lease.repo_path)
    return all(git.merge_base(repo_path, sha, head) == sha for sha in heads)


def restore(
    database: Database,
    git: Any,
    *,
    project_key: str,
    issue_id: str,
    finding_id: str,
    integration_branch: str,
    now: Callable[[], datetime] | None = None,
) -> RestoreResult:
    """``worktree-restore``: clear one reviewed lost-work finding.

    Identity: ``finding_id`` must name a lost-work hold for exactly this
    issue whose request key binds the issue's one live lease. A pending
    hold materializes the checkout (idempotent: a registered checkout is
    kept) -- on a fresh lane branch from the fetched
    ``integration_branch`` when the lease's branch exists neither locally
    nor on the remote -- journals :data:`RESTORED_EVENT` and resolves the
    hold in one transaction, compare-and-set on ``status = 'pending'``. A
    replay of a resolved hold whose checkout is registered returns
    ``already_restored`` and writes nothing. Every refusal writes nothing.

    Retry/recovery: whether the branch is gone (``started_fresh``) is
    decided from git each call, never from whether an earlier, crashed
    attempt already materialized the checkout -- so a retry after a
    crash between :func:`materialize` and resolving the hold reports the
    same answer the crashed attempt would have. ``recovered`` is
    independent ground truth: every head the lease recorded is an
    ancestor of the checkout's HEAD (:func:`_recovered`), so a surviving
    local branch that lacks the recorded heads reports ``recovered:
    false`` even though it was not started fresh. A lease in reviewer
    custody with a submitted candidate still under review refuses a
    fresh start (:data:`REFUSED_RESTORE`) rather than abandon the
    review; it clears once the custodian's automatic reclaim returns the
    writer to the builder.
    """

    clock = now or (lambda: datetime.now(UTC))
    decisions = OperatorDecisions(database, now=clock)
    leases = WorktreeLeases(database, EventStore(database))
    try:
        decision = decisions.get(finding_id)
    except KeyError:
        decision = None
    lease = _live_lease(leases, project_key, issue_id)
    if (
        decision is None
        or decision.category != LOST_WORK_CATEGORY
        or decision.issue_id != issue_id
        or decision.project_key != project_key
        or lease is None
        or decision.request_key != request_key(lease.lease_id)
    ):
        raise LostWorkRestoreRefused(
            REFUSED_STALE,
            f"{finding_id} is not the lost-work finding of issue {issue_id}'s "
            "live lease",
        )

    def result(state: str, *, started_fresh: bool = False) -> RestoreResult:
        head = git.head_sha(Path(lease.path))
        return RestoreResult(
            started_fresh=started_fresh,
            recovered=_recovered(git, lease, head),
            state=state,
            decision_id=decision.decision_id,
            lease_id=lease.lease_id,
            issue_id=issue_id,
            path=lease.path,
            head_sha=head,
        )

    if decision.status != "pending":
        if _registered(git, lease):
            return result("already_restored")
        raise LostWorkRestoreRefused(
            REFUSED_STALE,
            f"{finding_id} is already {decision.status} and the checkout is "
            "missing again; the next startup reconciliation raises a new "
            "finding",
        )
    # Ground truth from git, never from whether a crashed prior attempt
    # already registered the checkout: registration state must never
    # change what actually happened to the branch.
    fresh_from = integration_branch if _branch_gone(git, lease) else None
    if fresh_from is not None and (
        canonical_writer_role(lease.writer_role) == REVIEWER_WRITER
        and lease.submitted_candidate_sha
    ):
        raise LostWorkRestoreRefused(
            REFUSED_RESTORE,
            f"lease {lease.lease_id} is in reviewer custody with submitted "
            f"candidate {lease.submitted_candidate_sha} still under review; "
            "starting the lane fresh would abandon that review",
        )
    try:
        materialize(git, lease, fresh_from=fresh_from)
    except LeasePathNotDerived as error:
        raise LostWorkRestoreRefused(
            REFUSED_LEASE_PATH_NOT_DERIVED, str(error)
        ) from error
    except IssueWorktreeRefused as error:
        raise LostWorkRestoreRefused(REFUSED_RESTORE, str(error)) from error
    head = git.head_sha(Path(lease.path))
    recovered = _recovered(git, lease, head)
    answer = (
        f"checkout restored at {lease.path} on {head}"
        if fresh_from is None
        else (
            f"checkout started fresh at {lease.path} on {head} from "
            f"{lease.remote}/{fresh_from}; the lease's branch existed neither "
            "locally nor on the remote, so nothing was recovered"
        )
    )
    events = EventStore(database)
    try:
        with database.transaction() as connection:
            decisions.resolve_in(
                connection,
                decision.decision_id,
                status="approved",
                answer=answer,
                source_message="worktree-restore",
                actor="harness",
            )
            events.append(
                connection,
                restored_event(
                    lease,
                    head=head,
                    source="worktree-restore",
                    decision_id=decision.decision_id,
                    fresh_from=fresh_from,
                    recovered=recovered,
                ),
            )
    except DecisionRefused:
        # A competing clear resolved it first; its checkout is the one
        # just proven registered.
        return result("already_restored")
    return result("restored", started_fresh=fresh_from is not None)
