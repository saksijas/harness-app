"""Checkpoint-verified worktree reclamation (INFRA-171).

A leased worktree is reclaimed only after its pending work is committed
as one clearly labeled WIP checkpoint, pushed to the configured remote,
and proven reachable there (fetch plus ancestry against the exact SHA).
Managed processes bound to the worktree are stopped only through the
``ProcessRegistry`` claimed-stop path carrying the checkpoint id; nothing
is ever signaled by name or path. Removal is ``git worktree remove``
(never ``--force``) followed by ``git worktree prune`` and a verification
that the path is no longer registered; ``rm`` is never invoked. There is
no retention delay: a proven checkpoint makes reclaim immediate.

Crash reconciliation (INFRA-172): every step with an external effect is
either repeat-safe (push, fetch, prune) or guarded by durable evidence
before it can repeat (an already-committed WIP is recognized by its HEAD
message, a recorded checkpoint identity is reused instead of re-minted,
a removal is proven complete via ``git worktree list`` before it could
run again, and signals stay behind the registry's journaled claims). A
cleanup claim whose owner crashed is taken over in place once its TTL
expires — the lease never leaves ``reclaiming`` mid-resume, so the
registry keeps refusing new attachments — and ``reconcile`` drives the
lease to convergence: converging an already-removed path, resuming a
still-authorized removal, or releasing the claim when the durable proof
went stale or new work appeared. A checkpointed lease whose worktree
vanished out of band is converged by ``converge_missing`` only after its
durable verified identity is re-proven reachable on the remote right
now; absent that fresh proof the lease is left untouched for the startup
Reconciler to report as suspected lost work.

Fail-closed remote cleanup (INFRA-234): ``reclaim_completed`` is lenient
— it processes leases sequentially and can reclaim an earlier one before
skipping a later unproven one, which is correct for the unattended
daemon but wrong for a single confirmed operator command. A confirmed
``request_cleanup`` instead goes through ``reclaim_completed_strict``,
which never trusts a fresh fetch as proof: it resolves each targeted
lease's already-durable ``RemoteProof`` straight off its row, validates
live tree/HEAD/claim/process state against that proof, reserves the
complete validated set atomically in one transaction, re-validates every
reserved target inside that reserved window, and only then checkpoints,
stops, and removes — releasing every reservation instead of mutating
anything if one target changed underneath. One unproven or unreservable
lease refuses the whole request before anything — including an
otherwise-eligible earlier lease — is touched.

Automatic reclamation of completed work (INFRA-386): a completion,
cancellation or child integration enqueues an idempotent cleanup REQUEST
on the lease row itself (``WorktreeLeases.request_cleanup_in``, migration
0126) and the daemon drains that queue with ``WorktreeCustodian.
reclaim_requested``. A checkout is kept only while a concrete active
obligation needs it (``resolve_obligations``: registered process leases,
INFRA-432's live processes nobody registered, writer custody,
pending reviews/wakes/corrections/gates, live assignments, claims, packets,
children, work nodes and CI-repair rows; never an ``admitted_issues`` flag
alone), is removed only against truthful retention evidence for its HEAD
(``resolve_retention``: a merged review, the lease's own remote
verification, or containment in the freshly fetched integration branch;
the feature branch is never fetched, pushed, recreated or deleted), and a
dirty or unretained tree is first preserved through the injected
``RecoveryArchivePort``. Every held attempt is a typed deferral with a
1..60 minute backoff; nothing on this path stops a process, mutates a
review or force-pushes.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sqlite3
import stat
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from hermes_orchestrator import command_names
from hermes_orchestrator.db import Database, is_lock_wait_timeout
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.git import (
    ArtifactPruneError,
    GitError,
    TombstoneSweep,
    WorktreeBranchHeld,
    WorktreeDirt,
    WorktreeStatus,
    path_listed,
    sweep_reclaim_tombstones,
)
from hermes_orchestrator.graph_lifecycle import (
    CHECKOUT_MOVED,
    EXCLUSIVE_HOLDER_KINDS,
    WORKTREE_HELD_BY_BINDING,
    WORKTREE_HELD_BY_LEASE,
    WORKTREE_HELD_BY_PACKET,
    WORKTREE_IDENTITY_UNPROVABLE,
    CheckoutMoved,
    ExclusiveHolderConflict,
    WorktreeIdentityUnprovable,
    _append_identity_reseeded,
    compute_worktree_identity,
    resolve_checkout_for_write,
    revalidate_resolved_checkout,
)
from hermes_orchestrator.intent_revision import issue_intent, seat_intent
from hermes_orchestrator.red_run import LIVE_REPAIR_WAKE_STATES
from hermes_orchestrator.review_custody import (
    _settlement_authorized_in,
    active_review_custody_in,
    outstanding_review_custody_in,
)
from hermes_orchestrator.writer_roles import (
    BUILDER_WRITER,
    RELINQUISHED_WRITER,
    REVIEWER_WRITER,
    WRITER_ROLES,
    canonical_writer_role,
    minted_writer_role,
    writer_role_spellings,
    writer_role_sql_in,
)

if TYPE_CHECKING:  # the runtime import lives in _default_process_candidates
    from hermes_orchestrator.process_identity import ProcessCandidate

# Team-key shape mirrors manifests.LINEAR_ISSUE_PATTERN (INFRA-346): a
# numeric-leading key (e.g. the installed "1ALL" team) is accepted as long
# as it isn't all-digit, so a purely numeric "team key" like "123-4" still
# refuses. Not imported from manifests.py because this file's number-part
# grammar (bare "[0-9]+", no leading-zero restriction) differs from the
# manifest's and must stay unchanged.
_ISSUE_PATTERN = re.compile(r"^(?![0-9]+-)[A-Z0-9]+-[0-9]+$")

WIP_MESSAGE_TEMPLATE = "wip({issue}): checkpoint before resource cleanup"

#: TTL for a ``checkpoint:``-prefixed cleanup-column claim (Sol INFRA-180
#: packet 1). Reuses the existing ``cleanup_owner``/``cleanup_claimed_at``
#: columns as the one shared ownership boundary between a writer transfer
#: and a checkpoint's git mutation, so a crashed checkpoint claim is
#: recoverable exactly like a crashed cleanup claim rather than wedging
#: the lease forever. ``WorktreeLeases`` carries no TTL setting of its
#: own to reuse, so this is the module constant the correction calls for.
#:
#: INFRA-385 correction packet 3: an INFRA-385 relocation claim
#: (``relocate:`` below) is held in the SAME columns and ages out on the
#: same TTL, so this is the one claim TTL of the ownership boundary.
CHECKPOINT_CLAIM_TTL_SECONDS = 600.0

#: The ``cleanup_owner`` prefix one relocation of an issue lane's
#: checkout (INFRA-385, ``worktree_relocation.WorktreeRelocation``)
#: holds the lease with, from phase 1 until phase 3 commits.
#:
#: It is deliberately the SAME ownership boundary ``checkpoint:`` uses
#: rather than a second claim mechanism: :meth:`WorktreeLeases.claim_cleanup`,
#: :meth:`WorktreeLeases.claim_checkpoint`, :meth:`WorktreeLeases.transfer_writer_in`
#: and :meth:`WorktreeLeases.advance_submitted_candidate_in` already
#: refuse a lease whose ``cleanup_owner`` is set, so they fence a
#: relocation with no new code. The one asymmetry with ``checkpoint:``
#: is spelled out in :meth:`WorktreeLeases.transfer_writer_in`: an
#: EXPIRED relocation claim may be superseded by a writer transfer only
#: while the lease's own path is still a real directory (nothing moved).
RELOCATION_OWNER_PREFIX = "relocate:"

#: The ``project_cells.state`` values a live development seat can be in
#: (INFRA-375 correction 558fe7f6, finding F1). Must stay in exact sync
#: with ``ReviewService._fable_writer_live_seat_in``'s
#: ``_LIVE_CELL_STATES`` in ``reviews.py`` -- deliberately duplicated
#: rather than imported (this module never imports ``reviews.py``) --
#: because the quiesce request that ``restore_escalated_ci_repair_
#: founder_in`` addresses to a session is built from THAT set: a cell
#: this module refused to recognize as live (e.g. ``'paused'`` or
#: ``'handoff_required'``) would still receive a quiesce request it
#: can never honour, and its relinquish would wrongly refuse
#: ``CleanupBlocked`` with "no live development seat" for a seat that
#: is, in fact, still live.
LIVE_DEVELOPMENT_CELL_STATES = ("starting", "active", "handoff_required", "paused")


class WriterTransferRefused(RuntimeError):
    """A caller-supplied transaction-local guard refused a writer transfer
    (INFRA-358 correction 07d8cd8b): evaluated on the SAME ``BEGIN
    IMMEDIATE`` connection as the compare-and-swap, so the fact it proves
    cannot change between the proof and the custody mutation."""


class CleanupBlocked(RuntimeError):
    """A reclaim lacks its required safety evidence and changes nothing."""


class RemoteVerificationFailed(RuntimeError):
    """The checkpoint could not be proven reachable on the remote."""


class CleanupClaimRefused(CleanupBlocked):
    """The automatic cleanup claim's compare-and-set missed (INFRA-386).

    ``reason`` names the single durable fact that defeated it, re-read
    from the row inside the same transaction -- never a guess from the
    caller's stale snapshot.
    """

    def __init__(self, lease_id: str, reason: str) -> None:
        super().__init__(
            f"worktree lease {lease_id} cannot be claimed for the requested "
            f"cleanup: {reason}"
        )
        self.lease_id = lease_id
        self.reason = reason


class GitPort(Protocol):
    """Worktree git evidence and mutation boundary."""

    def status_of(self, path: Path) -> WorktreeStatus: ...

    def head_sha(self, path: Path) -> str: ...

    def branch(self, path: Path) -> str | None: ...

    def head_message(self, path: Path) -> str: ...

    def ahead(self, path: Path) -> int | None: ...

    def add_all(self, path: Path) -> None: ...

    def commit(self, path: Path, message: str) -> str: ...

    def push(self, path: Path, remote: str, branch: str) -> None: ...

    def fetch(self, path: Path, remote: str, branch: str) -> None: ...

    def remote_contains(
        self, path: Path, sha: str, remote: str, branch: str
    ) -> bool: ...

    def worktree_remove(self, repo_path: Path, path: Path) -> None: ...

    def worktree_remove_force(self, repo_path: Path, path: Path) -> None:
        """``git worktree remove --force`` (INFRA-386 F3): reached ONLY
        from :meth:`WorktreeCustodian._remove_under_requested_claim` for
        a dirty checkout whose recovery archive was re-verified
        immediately before the call."""
        ...
    def worktree_move(self, repo_path: Path, old: Path, new: Path) -> None: ...

    def worktree_prune(self, repo_path: Path) -> None: ...

    def worktree_list(self, repo_path: Path) -> tuple[str, ...]: ...

    def local_branch_head(self, repo_path: Path, branch: str) -> str | None: ...

    def classify_dirt(self, path: Path) -> WorktreeDirt:
        """INFRA-585; INFRA-610 shape (b): which pending changes HEAD
        regenerates."""
        ...

    def repair_worktree_link(self, repo_path: Path, path: Path) -> bool:
        """INFRA-610 shape (a): recreate and PROVE a registered checkout's
        missing ``.git`` link; ``False`` leaves the directory as found."""
        ...

    def classify_unlinked_dirt(
        self, repo_path: Path, path: Path, head_sha: str
    ) -> WorktreeDirt:
        """INFRA-610 shape (a), registration gone: the directory against
        ``head_sha`` through a temporary index."""
        ...

    def remove_unlinked_checkout(self, repo_path: Path, path: Path) -> None:
        """INFRA-610 shape (a): move aside, prune, delete a directory with
        no ``.git`` entry."""
        ...


#: INFRA-610 critique (Important 1): journaled once per tombstone path and
#: failure reason when :func:`sweep_reclaim_tombstones` cannot delete it.
WORKTREE_TOMBSTONE_STUCK_EVENT = "worktree.tombstone_stuck"


def journal_tombstone_failures(
    database: Database, sweep: TombstoneSweep, *, project_key: str
) -> int:
    """Record each tombstone ``sweep`` could not delete as one
    ``worktree.tombstone_stuck`` event (aggregate: the tombstone path),
    at most once per path and failure reason -- the sweep retries it
    every pass and must not flood the journal. The directory stays for
    the operator (typically an immutable or foreign-owned file inside
    it); later tombstones are no longer starved by it. Returns how many
    events were appended. Best-effort: a journal failure is swallowed,
    it never blocks the reclaim."""

    appended = 0
    if not sweep.failed:
        return appended
    events = EventStore(database)
    try:
        with database.transaction() as connection:
            for path, reason in sweep.failed:
                seen = connection.execute(
                    "SELECT 1 FROM events WHERE event_type = ? "
                    "AND aggregate_type = 'worktree_tombstone' "
                    "AND aggregate_id = ? "
                    "AND json_extract(payload_json, '$.reason') = ? LIMIT 1",
                    (WORKTREE_TOMBSTONE_STUCK_EVENT, path, reason),
                ).fetchone()
                if seen:
                    continue
                events.append(
                    connection,
                    EventInput(
                        event_type="worktree.tombstone_stuck",
                        aggregate_type="worktree_tombstone",
                        aggregate_id=path,
                        payload={
                            "project_key": project_key,
                            "path": path,
                            "reason": reason,
                        },
                    ),
                )
                appended += 1
    except Exception:
        return 0
    return appended

def checkout_unworked(
    git: GitPort,
    *,
    path: Path,
    remote: str,
    branches: Sequence[str],
) -> str | None:
    """``None`` when the checkout at ``path`` provably holds no work, else
    why not: ``checkout_modified`` or ``checkout_unprovable``.

    Leases record no start head, so "unworked" is proven from the git
    evidence the custodian itself trusts: a clean tree, and a HEAD that
    is already on the remote (reachable from ``<remote>/<branch>`` for one
    of ``branches`` -- the integration branch the lane was cut from, or
    the remote lane branch). Nothing is fetched: a stale tracking ref can
    only make pushed work look unpushed, which refuses. An advanced HEAD,
    a dirty tree, or any git failure is not proof. Shared by INFRA-594's
    ``issue-release`` and INFRA-593's target expiry.
    """

    try:
        if not git.status_of(path).clean:
            return "checkout_modified"
        head_of = getattr(git, "verified_head_sha", git.head_sha)
        head = head_of(path)
        for branch in branches:
            try:
                if git.remote_contains(path, head, remote, branch):
                    return None
            except Exception:  # a missing remote ref is not proof
                continue
    except Exception:  # unprovable is not unworked
        return "checkout_unprovable"
    return "checkout_modified"


class RegistryPort(Protocol):
    """Exact leased-process boundary; stops go through the claimed path."""

    def active(self, project_key: str | None = None) -> tuple[Any, ...]: ...

    def request_stop(self, lease_id: str, checkpoint_id: str) -> Any: ...


#: INFRA-294: the only lease states a target may attach to. A lease in
#: ``reclaiming`` is already reserved for removal (``claim_cleanup``), so
#: composing a target on it -- or consuming an ACK against it -- would let
#: cleanup delete the checkout right after the assignment is consumed.
#: ``reclaimed`` is terminal. Matches the states ``resolve_lane`` and the
#: writer transfer treat as a usable lane.
ATTACHABLE_LEASE_STATES: tuple[str, ...] = ("active", "checkpointed")


class IssueWorktreeRefused(RuntimeError):
    """A checkout that may never carry an issue lane's durable lease."""


class CheckoutProofRefused(IssueWorktreeRefused):
    """:func:`_prove_registered_checkout`'s refusal, naming its ``cause``:
    ``unregistered`` (``path`` is not a registered worktree of the
    repository) or ``wrong_branch`` (it is, on another branch)."""

    def __init__(self, message: str, *, cause: str) -> None:
        super().__init__(message)
        self.cause = cause


#: The strictly read-only listing that says WHO owns the checkout holding
#: a branch, and therefore which clearing route applies (INFRA-428 slice
#: D). ``worktree-cleanup --report`` lists every live lease of the
#: project plus every registered git worktree no lease names, each
#: classified ``protected``/``issue``/``child``/``scratch`` with its
#: owning obligations. Spelled through :func:`command_names.render`
#: (INFRA-490 correction e93e66e1) so the INFRA-394 stage-5 launcher
#: rename reaches it; ``{project}`` is filled shell-quoted.
HOLDER_REPORT_COMMAND = command_names.render(
    "worktree-cleanup", "--project", "{project}", "--report"
)

#: The bounded reclaim the daemon's maintenance tick also runs; it drains
#: the cleanup REQUEST queue, so it clears a harness-owned lane only once
#: that lane's work is finished or cancelled and the request is queued.
HOLDER_RECLAIM_COMMAND = command_names.render(
    "worktree-cleanup", "--project", "{project}"
)


#: The supported retirement of a checkout ``scratch-worktree add`` made
#: (INFRA-428 slice C): it refuses unpushed or in-use work and journals
#: the reclaim, which a raw ``git worktree remove`` skips.
HOLDER_SCRATCH_REMOVE_WORDS = (
    "scratch-worktree",
    "remove",
    "--project",
    "{project}",
    "--name",
    "{name}",
)

#: The ``holder_kind`` values :func:`holder_disposition_hint` routes on:
#: the ``worktree-cleanup --report`` kinds, plus ``unmanaged`` for a
#: registered checkout nothing in the harness owns (a hand-made one).
HOLDER_KINDS = ("issue", "child", "scratch", "protected", "unmanaged")


def holder_disposition_hint(
    project_key: str,
    holder: Path | None = None,
    *,
    repo_path: Path | None = None,
    holder_kind: str | None = None,
) -> str:
    """The ONE place that chooses the route which clears the checkout
    holding a branch (INFRA-428 slice D; INFRA-490 correction e93e66e1).

    :class:`~hermes_orchestrator.git.WorktreeBranchHeld` names the holder
    only. Which command clears it depends on who owns it, and the wrong
    answer is expensive: a raw ``git worktree remove`` of a clean leased
    issue lane succeeds and orphans its lease. So:

    * a holder whose directory is gone -> ``git worktree prune`` (the
      registry entry is stale; ``remove`` would clear nothing);
    * ``issue``/``child`` -> never removed by hand: finishing or
      cancelling that work queues the cleanup ``worktree-cleanup``
      drains, and the report shows its lease;
    * ``scratch`` -> ``scratch-worktree remove --name <holder folder>``;
    * ``protected`` -> never removed; check the branch out elsewhere;
    * ``unmanaged`` -> the raw ``git worktree remove``;
    * ``None`` (the caller could not classify the holder) -> the report
      that classifies it, and the route for each row it can show.

    Every path in a printed command is shell-quoted. Per the operator
    rule, every branch here is a command that clears its own case.
    """

    quoted_project = shlex.quote(project_key)
    report = HOLDER_REPORT_COMMAND.format(project=quoted_project)
    reclaim = HOLDER_RECLAIM_COMMAND.format(project=quoted_project)
    repo = "<repo>" if repo_path is None else shlex.quote(str(repo_path))
    if holder is not None and not holder.exists():
        return (
            f"The holding directory {holder} no longer exists, so the "
            f"registry entry is stale; clear it with: "
            f"`git -C {repo} worktree prune`."
        )
    scratch_remove = command_names.render(
        *(
            word.format(
                project=quoted_project,
                name=(
                    "<its folder name>"
                    if holder is None
                    else shlex.quote(holder.name)
                ),
            )
            for word in HOLDER_SCRATCH_REMOVE_WORDS
        )
    )
    raw_remove = (
        f"git -C {repo} worktree remove -- "
        + ("<its path>" if holder is None else shlex.quote(str(holder)))
    )
    lane_route = (
        "finishing or cancelling that work, which queues the cleanup "
        f"`{reclaim}` drains; `{report}` shows its lease"
    )
    if holder_kind in ("issue", "child"):
        owner = "a leased issue lane" if holder_kind == "issue" else (
            "a child packet's checkout"
        )
        return (
            f"The holder is {owner}; never remove it by hand. It is cleared "
            f"by {lane_route}."
        )
    if holder_kind == "scratch":
        return (
            f"The holder is a scratch checkout; retire it with "
            f"`{scratch_remove}` (not raw `git worktree remove`, which skips "
            "its pushed-work check and its cleanup journal)."
        )
    if holder_kind == "protected":
        return (
            "The holder is a protected checkout and is never removed; check "
            "that branch out somewhere else."
        )
    if holder_kind == "unmanaged":
        return (
            "The holder is a hand-made checkout nothing in the harness owns; "
            f"clear it with `{raw_remove}`."
        )
    return (
        f"Which route clears it depends on who owns the holder -- run "
        f"`{report}`: an `issue` or `child` row is another lane's checkout, "
        f"never removed by hand and cleared by {lane_route}; a `scratch` "
        f"row made by `scratch-worktree add` is retired by "
        f"`{scratch_remove}`; a `protected` row is never removed, and that "
        f"branch has to be checked out somewhere else; only a hand-made "
        f"checkout (a path the report does not list, or lists as `scratch` "
        f"outside the scratch root) is cleared by `{raw_remove}`."
    )


def branch_holder_kind(
    database: Any,
    project: Any,
    holder: Path,
    *,
    git: object,
    state_dir: Path | None,
    projects: Mapping[str, Any],
) -> str | None:
    """Who owns the checkout holding a branch, as a
    :data:`HOLDER_KINDS` value for
    :func:`holder_disposition_hint`, or ``None`` when it cannot be read.

    A live lease of ANY project naming the path makes it ``issue`` (three
    projects can share one ``repo_path``); then the sweep's own hard
    exclusions (``protected``); then any packet ever naming it
    (``child``); then a checkout directly under this project's scratch
    root (``scratch``); anything else is ``unmanaged``. ``project`` is
    the holder's ``ProjectConfig``; ``projects`` is every configured
    project, whose ``post_merge_ab`` checkouts are all protected (see
    :func:`post_merge_ab_checkouts`). Shared by ``scratch-worktree add``
    and the CI settlement tick's group checkout (INFRA-384).
    """

    forms = _path_forms(holder)
    try:
        live = database.execute(
            "SELECT path FROM worktree_leases WHERE state IN ("
            + ", ".join("?" for _ in LIVE_LEASE_STATES)
            + ")",
            tuple(sorted(LIVE_LEASE_STATES)),
        ).fetchall()
        if any(_path_forms(str(row["path"])) & forms for row in live):
            return "issue"
        try:
            registered = git.worktree_list(project.repo_path)  # type: ignore[attr-defined]
        except GitError:
            registered = ()
        protected = protected_worktree_paths(
            repo_path=project.repo_path,
            lead_cwd=project.lead_cwd,
            review_cwd=project.review_lane_cwd,
            main_worktree=registered[0] if registered else None,
            state_dir=state_dir,
            post_merge_ab_checkouts=post_merge_ab_checkouts(projects),
        )
        if _untracked_sweep_excluded(str(holder), protected=protected) is not None:
            return "protected"
        named = database.execute(
            "SELECT worktree FROM subagent_packets WHERE worktree IS NOT NULL"
        ).fetchall()
        if any(_path_forms(str(row["worktree"])) & forms for row in named):
            return "child"
    except sqlite3.Error:
        return None
    root_forms = _path_forms(project.scratch_worktree_root)
    if _path_forms(holder.parent) & root_forms:
        return "scratch"
    return "unmanaged"



class WorktreeIdentityUnprovableRefusal(ValueError):
    """Typed refusal (finding 6, pre-submission critique correction
    18656c91) for :meth:`WorktreeLeases.register_in`/:meth:`register`
    translating a raw :class:`~hermes_orchestrator.graph_lifecycle.
    WorktreeIdentityUnprovable` into a durable, zero-write refusal. A
    plain ``ValueError`` subclass (never a ``WorktreeIdentityUnprovable``
    itself), so an existing ``except ValueError`` catcher keeps working
    unchanged; ``code`` is the stable, string-match-free member a caller
    branches on instead, always :data:`WORKTREE_IDENTITY_UNPROVABLE`."""

    code = WORKTREE_IDENTITY_UNPROVABLE


class WorktreeCheckoutMovedRefusal(WorktreeIdentityUnprovableRefusal):
    """Typed, zero-write refusal (INFRA-371 correction 34c0d70b, Sol
    packet 1, critical) for :meth:`WorktreeLeases.register_in` when
    :func:`hermes_orchestrator.graph_lifecycle.revalidate_resolved_
    checkout` proves, immediately before the INSERT, that the checkout
    ``request.path`` named at resolution time no longer stands behind
    it (a symlink retarget, a rename swap, or a changed/removed identity
    marker in between). A :class:`WorktreeIdentityUnprovableRefusal`
    subclass, so every existing ``except ValueError``/``except
    WorktreeIdentityUnprovableRefusal`` catcher keeps working; ``code``
    is :data:`~hermes_orchestrator.graph_lifecycle.CHECKOUT_MOVED`. A
    retry resolves the path afresh."""

    code = CHECKOUT_MOVED


class WorktreeBackfillRefusal(WorktreeIdentityUnprovableRefusal):
    """Typed, zero-write refusal (pre-submission critique of correction
    34c0d70b, finding 2) for :meth:`WorktreeLeases.register_in` when the
    composed :func:`hermes_orchestrator.graph_lifecycle.backfill_
    worktree_identities_in` call -- converting the project's still-NULL
    lease/packet identities before the exclusive-holder read, exactly
    as :func:`~hermes_orchestrator.graph_lifecycle.bind_node_in` and
    :func:`~hermes_orchestrator.graph_lifecycle.transfer_resources_in`
    compose it -- raises for ANOTHER row's checkout:
    :class:`~hermes_orchestrator.graph_lifecycle.
    WorktreeIdentityOperationalRefusal`, :class:`~hermes_orchestrator.
    graph_lifecycle.CheckoutMoved`, or one of the durable-seed refusals
    (every one a :class:`~hermes_orchestrator.graph_lifecycle.
    WorktreeIdentityUnprovable`). Before this, only the identity
    resolution of ``request.path`` itself and the exclusive-holder read
    that follows it were translated -- this composed call ran
    unwrapped, so a broken ``.git`` on a wholly unrelated legacy row
    surfaced as a raw exception past this write boundary instead of the
    project's typed refusal vocabulary. A
    :class:`WorktreeIdentityUnprovableRefusal` subclass, so every
    existing ``except ValueError``/``except
    WorktreeIdentityUnprovableRefusal`` catcher keeps working unchanged;
    ``row_id``/``checkout_path`` name the offending row when the wrapped
    error carried them (:class:`WorktreeIdentityOperationalRefusal`
    does; a bare :class:`CheckoutMoved` from the per-row revalidation
    inside the backfill does not, so both are ``None`` there). The
    caller's own transaction (this write boundary's ``BEGIN IMMEDIATE``)
    rolls back on the refusal, so nothing the backfill wrote for any row
    -- including rows it converted before hitting this one -- survives:
    zero durable writes, exactly like every other refusal in
    ``register_in``."""

    def __init__(
        self, message: str, *, row_id: str | None, checkout_path: str | None
    ) -> None:
        super().__init__(message)
        self.row_id = row_id
        self.checkout_path = checkout_path


class WorktreeHeldRefusal(ValueError):
    """Typed, zero-write refusal (INFRA-371 correction 34c0d70b, packet
    2; extended by the pre-submission critique correction on
    285893f, finding 1) for :meth:`WorktreeLeases.register_in`/
    :meth:`register`: the checkout's durable ``wt:phys`` identity is
    ALREADY held, as an exclusive claim, by another issue's live
    (non-terminal) binding, by another issue's live worktree lease, or
    by a reserved/returned packet -- decided by the one shared
    authority :func:`hermes_orchestrator.graph_lifecycle.
    _exclusive_holders_in` on the caller's own transaction, before the
    lease row or its event is written. A plain ``ValueError`` subclass
    so an existing ``except ValueError`` catcher keeps working
    unchanged; ``code`` is the stable member a caller branches on
    (``worktree_held_by_binding``, ``worktree_held_by_lease`` or
    ``worktree_held_by_packet``, the FIRST holder's kind in
    :data:`~hermes_orchestrator.graph_lifecycle.EXCLUSIVE_HOLDER_KINDS`
    order) and ``holders`` names every conflicting holder."""

    def __init__(
        self,
        *,
        path: str,
        worktree_identity: str,
        holders: Sequence[ExclusiveHolderConflict],
    ) -> None:
        assert holders
        self.holders = tuple(holders)
        self.worktree_identity = worktree_identity
        first = self.holders[0]
        self.code = (
            WORKTREE_HELD_BY_BINDING
            if first.kind == "binding"
            else WORKTREE_HELD_BY_LEASE
            if first.kind == "lease"
            else WORKTREE_HELD_BY_PACKET
        )
        described = ", ".join(
            f"{holder.kind} {holder.holder_id!r} (issue {holder.issue_id!r})"
            for holder in self.holders
        )
        super().__init__(
            f"{self.code}: worktree {path!r} ({worktree_identity}) is already "
            f"held by {described}; settle or release that holder, then retry"
        )


def dedicated_issue_path(
    repo_path: Path, issue_id: str, *, worktree_root: Path | None = None
) -> Path:
    """The one path an issue lane's checkout may occupy.

    INFRA-214 / reopened INFRA-219: the path is DERIVED from the project
    repository and the issue id, never discovered by looking for a
    checkout that happens to hold the issue's branch. That derivation is
    what makes the safety rule structural rather than a check that could
    be forgotten: the coordinator's own working directory, the harness
    lane's checkout and the stable primary checkout can never equal a
    per-issue derived path, so they can never be leased by construction.

    INFRA-385: ``worktree_root`` is the one configured project worktree
    root (``ProjectConfig.issue_worktree_root``) a caller threads through
    from its project config; ``None`` (the default) keeps the original
    ``repo_path.parent`` derivation byte-for-byte. Only the PARENT
    changes -- the derived directory name (``{repo_path.name}-issue-
    {issue_id}``) is untouched, so relocating a project to a configured
    root is a pure parent change, never a rename.
    """

    root = worktree_root if worktree_root is not None else repo_path.parent
    return root / f"{repo_path.name}-issue-{issue_id}"


def _prove_registered_checkout(
    git: object, *, repo_path: Path, path: Path, branch: str
) -> None:
    """Prove ``path`` is a registered worktree of ``repo_path`` on
    ``branch``, or raise :class:`IssueWorktreeRefused`."""

    resolved = path.resolve()
    try:
        registered = {
            str(Path(entry).resolve())
            for entry in git.worktree_list(repo_path)  # type: ignore[attr-defined]
        }
    except Exception as error:  # pragma: no cover - port guard
        raise IssueWorktreeRefused(
            f"could not enumerate worktrees of {repo_path}: {error}"
        ) from error
    if str(resolved) not in registered:
        raise CheckoutProofRefused(
            f"{resolved} already exists but is not a registered "
            f"worktree of {repo_path}; refusing to lease it",
            cause="unregistered",
        )
    actual = git.branch(path)  # type: ignore[attr-defined]
    if actual != branch:
        raise CheckoutProofRefused(
            f"{resolved} is on branch {actual!r}, not the issue's "
            f"branch {branch!r}; refusing to lease a mismatched lane",
            cause="wrong_branch",
        )


def validate_issue_worktree_lease(
    git: object,
    lease: WorktreeLease,
    *,
    issue_id: str,
    repo_path: Path,
    branch: str,
    forbidden: Sequence[Path] = (),
    worktree_root: Path | None = None,
) -> None:
    """Prove an EXISTING lease names the one readable dedicated checkout
    (INFRA-294, reviewer correction 5f7de24f packet 4).

    An existing ``worktree_leases`` row is validated with exactly the
    constraints a newly prepared lane must satisfy -- the same
    repository, the derived dedicated path, the expected branch, none
    of the forbidden shared checkouts, and a checkout that actually
    exists as a registered worktree of the repository sitting on that
    branch -- instead of being trusted for its state and branch
    columns alone. Raises :class:`IssueWorktreeRefused` on any drift.

    INFRA-385: ``worktree_root`` is the project's configured issue
    worktree root, threaded through to :func:`dedicated_issue_path`. A
    lease is accepted at EITHER the configured-root path derived from
    ``worktree_root`` OR the legacy default-root path derived from
    ``repo_path.parent`` (``dedicated_issue_path`` with no
    ``worktree_root``) -- a lease created before ``worktree_root`` was
    configured for this project still validates, unmoved, until a
    relocation actually moves it. A lease at any OTHER path still
    refuses.
    """

    if not branch.strip():
        raise IssueWorktreeRefused(
            f"issue {issue_id!r} has no branch; a detached or branchless "
            "checkout can never satisfy the publication branch check"
        )
    if lease.issue_id != issue_id:
        raise IssueWorktreeRefused(
            f"lease {lease.lease_id!r} belongs to issue {lease.issue_id!r}, "
            f"not {issue_id!r}"
        )
    if Path(lease.repo_path).resolve() != Path(repo_path).resolve():
        raise IssueWorktreeRefused(
            f"lease {lease.lease_id!r} names repository {lease.repo_path!r}, "
            f"not {str(repo_path)!r}"
        )
    expected = dedicated_issue_path(repo_path, issue_id, worktree_root=worktree_root)
    legacy_expected = dedicated_issue_path(repo_path, issue_id)
    path = Path(lease.path)
    resolved_path = path.resolve()
    if resolved_path not in (expected.resolve(), legacy_expected.resolve()):
        raise IssueWorktreeRefused(
            f"lease {lease.lease_id!r} names path {lease.path!r}, not the "
            f"issue's dedicated path {str(expected)!r} (nor its legacy "
            f"default-root path {str(legacy_expected)!r})"
        )
    if lease.branch != branch:
        raise IssueWorktreeRefused(
            f"lease {lease.lease_id!r} is on branch {lease.branch!r}, not "
            f"{branch!r}"
        )
    for denied in (repo_path, *forbidden):
        if denied is not None and Path(denied).resolve() == path.resolve():
            raise IssueWorktreeRefused(
                f"{path.resolve()} is not leaseable as an issue lane: the "
                "coordinator, harness and primary checkouts are never "
                "bound to an issue"
            )
    if not path.exists():
        raise IssueWorktreeRefused(
            f"lease {lease.lease_id!r}'s checkout {lease.path!r} does not "
            "exist; refusing a lane with no readable checkout"
        )
    _prove_registered_checkout(git, repo_path=repo_path, path=path, branch=branch)


def prepare_issue_worktree(
    git: object,
    *,
    issue_id: str,
    repo_path: Path,
    branch: str,
    project_key: str,
    forbidden: Sequence[Path] = (),
    remote: str = "origin",
    integration_branch: str = "main",
    fetch_integration: bool = True,
    worktree_root: Path | None = None,
) -> WorktreeLeaseInput:
    """Idempotent git-side half of :func:`bind_issue_worktree` (INFRA-294).

    ``fetch_integration=False`` skips the ``git fetch`` of the
    integration head on the first-assignment path: a caller that must
    run the worktree add under a database write lock (the composed
    target transaction) fetches BEFORE taking the lock and then creates
    the lane from the already-fetched ``<remote>/<integration>`` here.

    Derives the one path an issue lane may occupy, applies the
    fail-closed forbidden-path check, and materializes the checkout: an
    already-materialized correct path is left untouched (no worktree
    add), a validated existing local branch is reused, and a brand new
    issue branch is created from the FETCHED integration head. Returns
    the :class:`WorktreeLeaseInput` a caller registers itself — inside
    its own transaction, atomically with other writes — via
    :meth:`WorktreeLeases.register_in`.

    A blank branch is refused before any git call, exactly as
    :func:`bind_issue_worktree` always refused it, because a detached
    checkout can never satisfy the publication guard's branch
    comparison.

    INFRA-385: ``worktree_root`` is the project's configured issue
    worktree root, threaded through unchanged to
    :func:`dedicated_issue_path` -- the NEW lane is materialized only
    under the configured root (or, unset, the unchanged
    ``repo_path.parent`` default).
    """

    if not branch.strip():
        raise IssueWorktreeRefused(
            f"issue {issue_id!r} has no branch; a detached or branchless "
            "checkout can never satisfy the publication branch check"
        )
    path = dedicated_issue_path(repo_path, issue_id, worktree_root=worktree_root)
    resolved = path.resolve()
    for denied in (repo_path, *forbidden):
        if denied is not None and Path(denied).resolve() == resolved:
            raise IssueWorktreeRefused(
                f"{resolved} is not leaseable as an issue lane: the "
                "coordinator, harness and primary checkouts are never "
                "bound to an issue"
            )
    # INFRA-428 slice D: every git failure of the materialization below
    # becomes the TYPED refusal this function's callers already handle.
    # Before this, a ``GitError`` escaped raw: ``compose_issue_target``
    # catches only ``IssueWorktreeRefused`` and ``ValueError`` and the
    # ``target-issue`` CLI catches only ``IssueTargetingRefused``, so a
    # branch held by another checkout came out as an uncaught
    # ``git worktree failed with exit code 128`` with no holder and no
    # way forward. Translating here rather than adding a ``GitError``
    # arm at each of the three call sites keeps one conversion point and
    # covers the ``fetch`` in this block too.
    try:
        if path.exists():
            # INFRA-214: a directory already standing at the deterministic
            # path is NOT evidence of a usable lane. Leasing it blind would
            # bind a candidate freeze to whatever happens to be there — an
            # abandoned checkout, a stale branch, or a plain directory — so
            # it must prove it is a registered worktree of THIS repository
            # sitting on the expected branch, or be refused fail-closed.
            _prove_registered_checkout(
                git, repo_path=repo_path, path=path, branch=branch
            )
        elif git.local_branch_exists(repo_path, branch):
            # A validated existing issue branch is reused as-is.
            git.worktree_add_branch(repo_path, path, branch)
        else:
            # INFRA-214 first-assignment case: the issue has no branch yet.
            # Base it on the project's FETCHED integration head, never a
            # stale local main — a lane based on an old head would produce
            # candidates whose base is silently behind the remote.
            if fetch_integration:
                git.fetch(repo_path, remote, integration_branch)
            git.worktree_add_new_branch(
                repo_path, path, branch, f"{remote}/{integration_branch}"
            )
    except IssueWorktreeRefused:
        # Already the typed refusal, already carrying its own reason
        # (``_prove_registered_checkout``); never re-wrapped.
        raise
    except WorktreeBranchHeld as error:
        raise IssueWorktreeRefused(
            f"issue {issue_id!r} lane cannot be created at {path}: {error} "
            f"{holder_disposition_hint(project_key, error.holder, repo_path=repo_path)}"
        ) from error
    except GitError as error:
        raise IssueWorktreeRefused(
            f"issue {issue_id!r} lane cannot be created at {path}: {error}"
        ) from error
    return WorktreeLeaseInput(
        project_key=project_key,
        issue_id=issue_id,
        repo_path=str(repo_path),
        path=str(path),
        branch=branch,
        remote=remote,
    )


def bind_issue_worktree(
    leases: WorktreeLeases,
    git: object,
    *,
    project_key: str,
    issue_id: str,
    repo_path: Path,
    branch: str,
    forbidden: Sequence[Path] = (),
    remote: str = "origin",
    integration_branch: str = "main",
    worktree_root: Path | None = None,
) -> WorktreeLease:
    """Create-or-reuse an issue's dedicated checkout and lease it.

    INFRA-214 / reopened INFRA-219. ``resolve_lane`` needs exactly one
    live lease per issue — zero refuses and more than one refuses just
    as hard — so this is idempotent: an existing live lease for the
    issue is returned unchanged, and the derived path is reused when it
    already exists rather than duplicated.

    Two designs were rejected before this one and must not creep back:
    leasing the shared project checkout (``worktree_leases_live_path_idx``
    is UNIQUE on live ``path``, so one shared checkout admits ONE lease
    per project and every lane would resolve the same path), and
    ADOPTING whichever worktree happens to hold the issue's branch (that
    binds the lease to the coordinator's own working directory, whose
    branch and HEAD move as the lead changes lanes, so a candidate could
    freeze an unrelated issue's head).

    Every ``forbidden`` path — the coordinator CWD, the harness lane
    checkout, the stable primary checkout — is refused FAIL-CLOSED with
    a reason, never silently skipped, and a blank branch is refused
    before any git call because a detached checkout cannot satisfy the
    publication guard's branch comparison.

    INFRA-294: the git-side materialization and the lease registration
    are split into :func:`prepare_issue_worktree` and
    :meth:`WorktreeLeases.register_in` so a caller that needs the lease
    row written atomically with its own other writes can drive those two
    steps itself, inside its own transaction. This function is left as
    the simple, non-transactional convenience wrapper.

    INFRA-385: ``worktree_root`` threads unchanged to
    :func:`prepare_issue_worktree`.
    """

    for existing in leases.active(project_key):
        if existing.issue_id == issue_id:
            return existing
    request = prepare_issue_worktree(
        git,
        issue_id=issue_id,
        repo_path=repo_path,
        branch=branch,
        project_key=project_key,
        forbidden=forbidden,
        remote=remote,
        integration_branch=integration_branch,
        worktree_root=worktree_root,
    )
    return leases.register(request)


@dataclass(frozen=True, slots=True)
class WorktreeLeaseInput:
    project_key: str
    issue_id: str
    repo_path: str
    path: str
    branch: str
    remote: str


@dataclass(frozen=True, slots=True)
class WorktreeLease:
    lease_id: str
    project_key: str
    issue_id: str
    repo_path: str
    path: str
    branch: str
    remote: str
    state: str
    checkpoint_id: str | None
    checkpoint_sha: str | None
    checkpoint_message: str | None
    checkpointed_at: str | None
    remote_verified_at: str | None
    verified_remote: str | None
    verified_branch: str | None
    verified_sha: str | None
    verified_checkpoint_id: str | None
    cleanup_owner: str | None
    cleanup_claimed_at: str | None
    reclaimed_at: str | None
    acquired_at: str
    writer_role: str
    writer_ref: str | None
    writer_generation: int
    submitted_candidate_sha: str | None
    transferred_at: str | None
    #: INFRA-371 correction db630835 (resume decision): the typed,
    #: durable identity (``wt:phys:``, or ``wt:legacy:`` for a
    #: pre-correction row unclassifiable at backfill) established at
    #: ``register_in`` or backfilled on first comparison read; ``None``
    #: only for a pre-0120 row nothing has compared yet.
    worktree_identity: str | None = None
    #: INFRA-386 cleanup request queue and retention evidence (migration
    #: 0126); defaulted so every existing constructor call stays valid.
    cleanup_requested_at: str | None = None
    cleanup_reason: str | None = None
    cleanup_attempts: int = 0
    cleanup_last_reason: str | None = None
    cleanup_next_after: str | None = None
    retained_kind: str | None = None
    retained_ref: str | None = None


@dataclass(frozen=True, slots=True)
class WorktreeInspection:
    path: str
    branch: str | None
    head_sha: str
    modified: tuple[str, ...]
    untracked: tuple[str, ...]
    ahead: int | None
    process_lease_ids: tuple[str, ...]

    @property
    def clean(self) -> bool:
        return not self.modified and not self.untracked


@dataclass(frozen=True, slots=True)
class Checkpoint:
    checkpoint_id: str
    lease_id: str
    issue_id: str
    path: str
    branch: str
    remote: str
    sha: str
    commit_message: str | None
    created_at: str
    #: INFRA-327: the intent revision durably stamped on the
    #: ``worktree.checkpointed`` event this checkpoint produced;
    #: ``None`` for a repeat-safe read of an already-recorded
    #: checkpoint (no new event) or an issue not (or no longer)
    #: admitted.
    intent_revision: str | None = None


@dataclass(frozen=True, slots=True)
class RemoteProof:
    lease_id: str
    checkpoint_id: str
    remote: str
    branch: str
    sha: str
    fetched_at: str


@dataclass(frozen=True, slots=True)
class CleanupResult:
    lease_id: str
    path: str
    removed: bool
    pruned: bool
    stopped_process_leases: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LeaseReclaimRefusal:
    """Why one targeted lease is not safe to reclaim; never a path."""

    lease_id: str
    issue_id: str
    reason: str


#: ``worktree_leases.state`` values that are not 'reclaimed' and not the
#: synthetic 'untracked' inventory state -- i.e. a real, still-owned lease
#: row, whether or not it happens to be claimed for cleanup right now.
LIVE_LEASE_STATES = frozenset({"active", "checkpointed", "reclaiming"})

#: Bound on :func:`_measure_worktree_size`'s entry count (INFRA-298 slice
#: W1, P5): size is informational only, never a safety input, so a huge
#: tree reports ``None`` rather than walking indefinitely. Counts BOTH
#: directories and files, not files alone.
_MAX_SIZE_MEASURE_FILES = 200_000

#: The repository's shared nonterminal ``subagent_packets.state``
#: vocabulary (INFRA-298 slice W1, P3/P2 of the Merger's packet):
#: 'planned' (never reserved or bound to an invocation -- see
#: ``subagent_packets.SubagentPackets.retire``, which refuses anything
#: but 'planned'), 'reserved' and 'returned' (both "non-terminal, still
#: holding a live claim" per ``subagent_packets.SubagentPackets.adopt``'s
#: own docstring) all still hold the packet's worktree; only 'accepted',
#: 'rejected' and 'failed' release it. ``subagent_packets`` itself has no
#: single exported constant for this, so this mirrors the identical
#: local tuple every other reader of the ledger already defines the same
#: way: ``project_decommission.PACKET_NONTERMINAL_STATES``,
#: ``terminal_ownership._PACKET_NONTERMINAL_STATES``,
#: ``residual_completion._PACKET_NONTERMINAL_STATES`` and
#: ``failed_launch_residue._PACKET_NONTERMINAL_STATES``.
_PACKET_NONTERMINAL_STATES = ("planned", "reserved", "returned")

#: INFRA-610: the ``cleanup_last_reason`` kinds (the text before the first
#: ``:``) that record a WAIT, not a failure: an obligation still holding
#: the checkout (:meth:`WorktreeCustodian.resolve_obligations`), the same
#: obligation re-found by the claim, or the claim's review-custody fence.
#: ``WorktreeLeases.defer_cleanup`` bumps ``cleanup_attempts`` for these
#: too (the backoff paces the re-check), so the stuck fence counts only
#: deferrals whose reason is NOT one of these. ``ports_unavailable`` is
#: deliberately absent: an unreadable process registry is a failure.
CLEANUP_WAIT_REASON_KINDS = frozenset(
    {
        "process_active",
        "live_process",
        "lease_missing",
        "cleanup_claimed",
        "sol_writer",
        "review_pending",
        "review_custody",
        "review_custody_active",
        "wake_pending",
        "review_open",
        "acceptance_pending",
        "correction_pending",
        "assignment_live",
        "claim_active",
        "packet_pending",
        "child_started",
        "work_node_active",
        "ci_repair_wake",
        "ci_repair_custody",
    }
)


def cleanup_reason_is_wait(reason: str | None) -> bool:
    """Whether a deferral ``reason`` records an obligation wait
    (:data:`CLEANUP_WAIT_REASON_KINDS`) rather than a failed attempt."""

    return reason is not None and reason.split(":", 1)[0] in CLEANUP_WAIT_REASON_KINDS


@dataclass(frozen=True, slots=True)
class Obligation:
    """One concrete, currently-active reason a checkout must be kept
    (INFRA-386). ``kind`` is the typed vocabulary
    :meth:`WorktreeCustodian.resolve_obligations` documents, ``identity``
    the exact durable row (an id, a sha, an owner token) holding the
    checkout, ``detail`` a human sentence. ``reason`` -- ``<kind>:
    <identity>`` -- is what a deferral records in ``cleanup_last_reason``.
    """

    kind: str
    identity: str
    detail: str

    @property
    def reason(self) -> str:
        return f"{self.kind}:{self.identity}"


@dataclass(frozen=True, slots=True)
class Retention:
    """Truthful evidence that a checkout's HEAD is retained elsewhere
    (INFRA-386), so removing the checkout loses nothing. ``kind`` is one
    of ``review_merged`` (a merged review of exactly HEAD, ``ref`` = its
    merge sha), ``integration_contains`` (HEAD reachable from the freshly
    fetched integration branch, ``ref`` = ``<remote>/<integration>``) or
    ``remote_verified`` (the lease's own durable remote verification
    names HEAD, ``ref`` = ``<remote>/<branch>@<sha>``)."""

    kind: str
    ref: str


@dataclass(frozen=True, slots=True)
class ArchiveReceipt:
    """What a :class:`RecoveryArchivePort` proves it wrote: the archive's
    own path and a content digest a later operator can verify."""

    path: str
    digest: str


class RecoveryArchivePort(Protocol):
    """Preserve a checkout's uncommitted and unretained work before removal
    (INFRA-386). Declared here; implemented by ``worktree_recovery`` with
    ``git bundle`` plus a verified digest. ``archive`` must either return
    a verified receipt or raise -- a receipt is the custodian's only
    permission to remove a dirty or unretained checkout."""

    def archive(
        self, lease: WorktreeLease, path: Path, head_sha: str
    ) -> ArchiveReceipt: ...

    def archive_committed(
        self, lease: WorktreeLease, repo_path: Path, head_sha: str
    ) -> ArchiveReceipt:
        """INFRA-610: bundle the lease branch's commits from the MAIN
        repository ``repo_path`` (the checkout may have no ``.git``)."""
        ...

    def verify(self, receipt: ArchiveReceipt) -> bool:
        """Whether the archive ``receipt`` names is still intact on disk
        (INFRA-386 F3): the manifest hashes to ``receipt.digest`` and
        every file it lists still hashes as recorded. Read-only; the
        custodian calls it immediately before the receipt-gated forced
        removal, and a ``False`` (or an exception) defers
        ``archive_unverified`` with zero removal."""
        ...


#: ``worktree_leases.state`` values a cleanup request may attach to and
#: the automatic attempt may act on (INFRA-386): the same live, unclaimed
#: set as :data:`ATTACHABLE_LEASE_STATES`. A 'reclaiming' lease is already
#: reserved for removal and a 'reclaimed' one is terminal.
CLEANUP_REQUESTABLE_STATES: tuple[str, ...] = ("active", "checkpointed")
#: INFRA-610 (correction 8364c2c5 F): how old a git-ignored test-output
#: folder in a live checkout must be (nothing in it modified for this
#: long) before the reclaim pass deletes it. A run in progress, or one a
#: lead may still inspect, is well inside it.
TEST_ARTIFACT_MAX_AGE = timedelta(hours=24)
WORKTREE_TEST_ARTIFACTS_PRUNED_EVENT = "worktree.test_artifacts_pruned"

#: Deferral backoff cap (INFRA-386): attempts back off 1, 2, 4, ... minutes
#: and never wait longer than this between automatic attempts.
CLEANUP_BACKOFF_CAP_MINUTES = 60

#: Sleeps, in seconds, between retries of ONE per-lease compare-and-set
#: that hit a transient SQLite lock (INFRA-386): three retries after the
#: first attempt, then the attempt is reported as ``database_locked`` and
#: the lease stays requested for the next tick.
_LOCK_RETRY_DELAYS: tuple[float, ...] = (0.1, 0.3, 0.9)

#: ``wake_deliveries.state`` values in which the issue's candidate is
#: queued for, claimed by, handed to or admitted by the reviewer
#: (``review_custody.CUSTODY_WAKE_STATES`` plus the two pre-delivery
#: states); the terminal/parked ``completed``/``deferred``/``rejected``/
#: ``review_held`` never hold the checkout.
_WAKE_PENDING_STATES: tuple[str, ...] = (
    "pending",
    "claimed",
    "delivered",
    "admitted",
)

#: ``reviews.state`` dead-end vocabulary -- identical to
#: ``terminal_ownership._REVIEW_TERMINAL_STATES`` (mirrored, never
#: imported, per this module's existing style).
_REVIEW_TERMINAL_STATES: tuple[str, ...] = (
    "merged",
    "superseded",
    "qa_rejected",
    "stale",
)

#: ``reviews.state`` values that still own the issue's review slot --
#: identical to ``reviews._LIVE_STATES`` (mirrored, never imported: importing
#: ``reviews`` here would cycle back through
#: ``reviews -> completion_barrier -> residual_dispositions -> worktrees``).
#: INFRA-585 correction: only a NEWER row in one of these states (which
#: already includes ``merged``) supersedes an older open review --
#: ``review_open`` must not treat a newer terminal ``stale`` or
#: ``qa_rejected`` row as superseding an older row that is still live.
_REVIEW_LIVE_OR_MERGED_STATES: tuple[str, ...] = (
    "approved",
    "corrections_required",
    "merged",
    "blocked",
    "reconciliation_required",
)

#: The review states that no longer own their candidate (every terminal
#: state except ``merged``, whose settlement still returns the writer).
_REVIEW_DEAD_STATES: tuple[str, ...] = tuple(
    state for state in _REVIEW_TERMINAL_STATES if state != "merged"
)

#: INFRA-558: the review states that no longer own a TERMINAL issue's
#: Sol-held lease (:meth:`WorktreeLeases.return_reviewer_writers_in`).
#: Every dead state, plus ``reconciliation_required``: that hold is owned
#: by ``merge-reconcile --resolve`` / ``integration-reconcile``, which
#: read GitHub and settle the review row; neither writes the checkout,
#: and their writer return (``_return_merged_writer_to_fable_in``)
#: tolerates a lease already back with the Builder or gone. On a done
#: issue nothing else ever moves such a review, so it held the lease
#: ``sol_writer`` forever (live INFRA-469).
_REVIEW_TERMINAL_ISSUE_RELEASED_STATES: tuple[str, ...] = (
    *_REVIEW_DEAD_STATES,
    "reconciliation_required",
)

#: migration 0039's live ``lead_assignments.state`` values.
_ASSIGNMENT_LIVE_STATES: tuple[str, ...] = ("published", "acknowledged")

#: migration 0114's ``lead_children.state`` values that count as a live
#: worker (a reservation counts from the moment it is written).
_CHILD_LIVE_STATES: tuple[str, ...] = ("reserved", "started")

#: ``work_nodes.state`` values that are live execution, identical to
#: ``terminal_ownership._WORK_NODE_ACTIVE_STATES``.
_WORK_NODE_ACTIVE_STATES: tuple[str, ...] = ("running", "blocked")

#: migration 0081's ``ci_repair_wakes.state`` values still awaiting a
#: corrective landing on the candidate branch (the shared live set).
_CI_REPAIR_WAKE_PENDING_STATES: tuple[str, ...] = LIVE_REPAIR_WAKE_STATES

#: migration 0116's live ``ci_repair_custody.state`` values (identical to
#: ``ci_repair_custody.LIVE_STATES``).
_CI_REPAIR_CUSTODY_LIVE_STATES: tuple[str, ...] = ("accepting", "finalizing")


def _sql_in(values: Sequence[str]) -> str:
    return ",".join(f"'{value}'" for value in values)


#: The exact-path exclusions in precedence order: the first that matches
#: names a protected row (correction c44c5c49 P1).
_PROTECTED_EXACT_PRECEDENCE: tuple[str, ...] = (
    "repo_path",
    "lead_cwd",
    "review_cwd",
    "main_worktree",
)

#: INFRA-551: the reason naming a configured ``post_merge_ab.checkout``,
#: last in precedence (after every :data:`_PROTECTED_EXACT_PRECEDENCE`).
POST_MERGE_AB_CHECKOUT = "post_merge_ab_checkout"


#: The hard exclusions the untracked sweep and the operator report
#: BOTH resolve through :func:`_untracked_sweep_excluded` (INFRA-386
#: correction c44c5c49 P1). ``exact`` maps every spelling of a protected
#: checkout (normalized-absolute and, when resolvable, symlink-resolved)
#: to the reason that protects it; ``roots`` does the same for a
#: protected *prefix*. Reasons are the exclusion's own name --
#: ``repo_path``, ``lead_cwd``, ``review_cwd``, ``main_worktree``,
#: ``state_dir`` -- so a report row says which rule kept the path, not
#: merely that one did.
@dataclass(frozen=True)
class ProtectedPaths:
    exact: Mapping[str, str]
    roots: tuple[tuple[frozenset[str], str], ...]


def _path_forms(path: Path | str) -> frozenset[str]:
    """The normalized-absolute and (when resolvable) symlink-resolved
    spellings of ``path``, so an exclusion matches a git-reported path
    whichever form either side recorded."""

    text = os.path.normpath(os.path.abspath(str(path)))
    forms = {text}
    with suppress(OSError):
        forms.add(str(Path(text).resolve()))
    return frozenset(forms)


def post_merge_ab_checkouts(projects: Mapping[str, Any]) -> tuple[Path, ...]:
    """INFRA-551: every project's configured ``post_merge_ab.checkout``.

    ALL projects', not only the sweeping one's: projects sharing a
    ``repo_path`` share its worktree list, so another project's sweep
    sees the same checkout.
    """

    return tuple(
        Path(project.post_merge_ab.checkout)
        for project in projects.values()
        if getattr(project, "post_merge_ab", None) is not None
    )


def protected_worktree_paths(
    *,
    repo_path: Path | str,
    lead_cwd: Path | str | None = None,
    review_cwd: Path | str | None = None,
    main_worktree: Path | str | None = None,
    state_dir: Path | str | None = None,
    post_merge_ab_checkouts: Iterable[Path | str] = (),
) -> ProtectedPaths:
    """Resolve the sweep's hard exclusions once, in precedence order.

    ``repo_path`` (the project checkout), ``lead_cwd`` (the project's
    ``lead_worktree`` or, absent one, ``repo_path``), ``review_cwd``
    (the managed Reviewer's own checkout), ``main_worktree`` (the first
    entry ``git worktree list`` prints) and ``state_dir`` (whose
    ``checkouts/<sha>`` activation checkouts are runtime artifacts,
    never cleanup candidates). The first rule that matches names the
    row, so a path that is both ``repo_path`` and the main working tree
    reports ``repo_path``.

    INFRA-428 slice B added ``review_cwd``. Until then the Reviewer's
    checkout WAS ``repo_path``, so the first rule covered it and no
    second one was needed; once a project configures ``worktree_root``
    the Reviewer runs in its own worktree inside the project folder,
    which the untracked sweep would otherwise be free to classify as
    eligible and remove out from under a live Reviewer. It is ordered
    after ``lead_cwd`` so an unconfigured project -- where the three
    paths coincide -- still reports ``repo_path``, exactly as before.

    INFRA-551 added ``post_merge_ab_checkouts`` (every project's
    configured ``post_merge_ab.checkout``, :func:`post_merge_ab_checkouts`)
    on the same precedent: the A/B runner force-checks-out that checkout
    on every run, so it is a runtime-owned checkout the sweep never
    reclaims -- even when it was provisioned as a nominated scratch
    worktree. Ordered last, so every earlier rule keeps its name.
    """

    exact: dict[str, str] = {}
    for candidate, reason in zip(
        (repo_path, lead_cwd, review_cwd, main_worktree),
        _PROTECTED_EXACT_PRECEDENCE,
        strict=True,
    ):
        if candidate is None:
            continue
        for form in _path_forms(candidate):
            exact.setdefault(form, reason)
    for checkout in post_merge_ab_checkouts:
        for form in _path_forms(checkout):
            exact.setdefault(form, POST_MERGE_AB_CHECKOUT)
    roots: tuple[tuple[frozenset[str], str], ...] = (
        () if state_dir is None else ((_path_forms(state_dir), "state_dir"),)
    )
    return ProtectedPaths(exact=exact, roots=roots)


def _untracked_sweep_excluded(
    path: str, *, protected: ProtectedPaths
) -> str | None:
    """The ONE hard-exclusion predicate (INFRA-386 F1; correction
    c44c5c49 P1 made it the report's too): the name of the rule that
    protects ``path``, or ``None`` when nothing does.

    ``path`` is protected when it is one of ``protected.exact``
    spellings, or lies at or under one of ``protected.roots``. The
    untracked sweep never inspects, fetches for or removes a protected
    path, and :meth:`WorktreeCustodian.report_remaining` never reports
    one as ``eligible`` -- both ask this function, so the report and the
    sweep cannot disagree about what would be acted on.
    """

    forms = _path_forms(path)
    # Two spellings of one path can hit two rules (a symlinked lead cwd
    # whose target is ``repo_path``); answer in the documented
    # precedence, never in set-iteration order.
    hits = {protected.exact[form] for form in forms if form in protected.exact}
    for reason in (*_PROTECTED_EXACT_PRECEDENCE, POST_MERGE_AB_CHECKOUT):
        if reason in hits:
            return reason
    for root, reason in protected.roots:
        for form in forms:
            for base in root:
                if form == base or form.startswith(base.rstrip(os.sep) + os.sep):
                    return reason
    return None


#: INFRA-531: the ``done`` exclusion ``assignment_live`` introduced
#: (INFRA-471), shared by every issue-keyed obligation a finished issue
#: can leave behind. ``alias`` is the obligation row's table alias.
_ISSUE_NOT_DONE = (
    "NOT EXISTS (SELECT 1 FROM admitted_issues i "
    "WHERE i.issue_id = {alias}.issue_id AND i.state = 'done')"
)


#: The exact durable query behind every database-derived obligation kind
#: :meth:`WorktreeCustodian.resolve_obligations` reports (INFRA-386).
#: These strings ARE what the custodian executes -- the report and the
#: decision can never disagree. Parameter order is documented per entry.
#: ``process_active`` (registry ``active()`` filtered by cwd inside the
#: path, :meth:`WorktreeCustodian._bound_processes`), ``live_process``
#: (the INFRA-432 live-process gate,
#: :meth:`WorktreeCustodian._live_process_obligation` -- an OS process
#: listing, not a table), ``cleanup_claimed``,
#: ``sol_writer`` and ``review_custody`` (``review_custody.
#: outstanding_review_custody_in``) are derived from the lease row and
#: the shared custody predicate rather than a query of their own.
OBLIGATION_QUERIES: Mapping[str, str] = {
    # (project_key, issue_id, submitted_candidate_sha)
    "review_pending": (
        "SELECT review_id FROM reviews WHERE project_key = ? AND issue_id = ? "
        "AND reviewed_sha = ? "
        f"AND state NOT IN ({_sql_in(_REVIEW_TERMINAL_STATES)}) "
        "ORDER BY created_at ASC, rowid ASC"
    ),
    # (project_key, issue_id). INFRA-531: like ``assignment_live``, a
    # record of a ``done`` issue holds nothing here. A wake that still
    # holds the Reviewer is reported by ``review_custody`` on its own.
    "wake_pending": (
        "SELECT w.event_id AS event_id FROM wake_deliveries w "
        "WHERE w.project_key = ? "
        f"AND w.issue_id = ? AND w.state IN ({_sql_in(_WAKE_PENDING_STATES)}) "
        f"AND {_ISSUE_NOT_DONE.format(alias='w')} "
        "ORDER BY w.created_at ASC, w.rowid ASC"
    ),
    # (project_key, issue_id). INFRA-558: a ``reconciliation_required``
    # review of a ``done`` issue holds nothing here, exactly as it no
    # longer holds the writer (``_REVIEW_TERMINAL_ISSUE_RELEASED_STATES``).
    # INFRA-585 S2: a review a NEWER review of the SAME issue has
    # replaced holds nothing either, whether or not that newer row's own
    # verdict ran the ordinary supersede UPDATE (external reconciliation
    # inserts a fresh row directly, without one). "Newer" is the same
    # durable order ``current_review`` and ``_newer_review_projection``
    # already use for this -- ``(created_at, rowid)`` -- not a new
    # notion. INFRA-585 correction: only a newer row that is itself LIVE
    # or ``merged`` (``_REVIEW_LIVE_OR_MERGED_STATES``, the same set
    # ``current_review`` selects on) supersedes -- a newer ``stale`` or
    # ``qa_rejected`` row is a dead end of its own and must not close out
    # an older row that is still open.
    "review_open": (
        "SELECT r.review_id AS review_id FROM reviews r "
        "WHERE r.project_key = ? AND r.issue_id = ? "
        f"AND r.state NOT IN ({_sql_in(_REVIEW_TERMINAL_STATES)}) "
        "AND NOT (r.state = 'reconciliation_required' "
        f"AND NOT {_ISSUE_NOT_DONE.format(alias='r')}) "
        "AND NOT EXISTS (SELECT 1 FROM reviews newer "
        "WHERE newer.project_key = r.project_key "
        "AND newer.issue_id = r.issue_id "
        "AND newer.review_id != r.review_id "
        f"AND newer.state IN ({_sql_in(_REVIEW_LIVE_OR_MERGED_STATES)}) "
        "AND (newer.created_at > r.created_at "
        "OR (newer.created_at = r.created_at AND newer.rowid > r.rowid))) "
        "ORDER BY r.created_at ASC, r.rowid ASC"
    ),
    # (issue_id,)
    "acceptance_pending": (
        "SELECT issue_id FROM acceptance_gates WHERE issue_id = ? "
        "AND state = 'pending'"
    ),
    # (project_key, issue_id). INFRA-531: ignored on a ``done`` issue. A
    # correction that reopens the issue makes it non-done first, and the
    # obligation holds again from then on.
    "correction_pending": (
        "SELECT l.correction_id AS correction_id FROM lead_corrections l "
        "WHERE l.project_key = ? AND l.issue_id = ? AND l.state = 'pending' "
        f"AND {_ISSUE_NOT_DONE.format(alias='l')} "
        "ORDER BY l.created_at ASC, l.rowid ASC"
    ),
    # (lease_id, project_key, issue_id). INFRA-471: an assignment of a
    # ``done`` issue holds nothing. Only a merged, settled review's
    # finalizer ever retires it, so after an operator completion it
    # stayed live forever and deferred the lease forever. A continuation
    # still holds through its own ``claim_active``, and a live process,
    # dirty tree or unretained HEAD holds on its own.
    "assignment_live": (
        "SELECT a.assignment_id FROM lead_assignments a "
        f"WHERE a.state IN ({_sql_in(_ASSIGNMENT_LIVE_STATES)}) "
        "AND (a.worktree_lease_id = ? OR (a.project_key = ? AND a.issue_id = ?)) "
        "AND NOT EXISTS (SELECT 1 FROM admitted_issues i "
        "WHERE i.issue_id = a.issue_id AND i.state = 'done') "
        "ORDER BY a.created_at ASC, a.rowid ASC"
    ),
    # (project_key, issue_id)
    "claim_active": (
        "SELECT claim_id FROM work_claims WHERE project_key = ? "
        "AND issue_id = ? AND state = 'active' "
        "ORDER BY opened_at ASC, rowid ASC"
    ),
    # (path, <escaped path> || '/%'). INFRA-531: a packet of a ``done``
    # issue holds nothing here, whatever its state. A child still running
    # it holds the lease through ``child_started``, which keeps every
    # nonterminal packet.
    "packet_pending": (
        "SELECT p.packet_id AS packet_id FROM subagent_packets p "
        f"WHERE p.state IN ({_sql_in(_PACKET_NONTERMINAL_STATES)}) "
        "AND (p.worktree = ? OR p.worktree LIKE ? ESCAPE '\\') "
        f"AND {_ISSUE_NOT_DONE.format(alias='p')} "
        "ORDER BY p.created_at ASC, p.rowid ASC"
    ),
    # (checkout_key, path, <escaped path> || '/%') -- INFRA-386/371: a
    # packet already carrying the lease's own ``checkout_key`` (migration
    # 0123) is matched by that typed, alias-proof identity; a packet not
    # yet backfilled (``checkout_key IS NULL``) still falls back to the
    # path comparison, so nothing the old path-only query found is ever
    # lost. Only used when the LEASE's own ``checkout_key`` is set -- see
    # ``_packet_pending_obligations``.
    "packet_pending_by_checkout_key": (
        "SELECT p.packet_id AS packet_id FROM subagent_packets p "
        f"WHERE p.state IN ({_sql_in(_PACKET_NONTERMINAL_STATES)}) "
        "AND (p.checkout_key = ? OR (p.checkout_key IS NULL "
        "AND (p.worktree = ? OR p.worktree LIKE ? ESCAPE '\\'))) "
        f"AND {_ISSUE_NOT_DONE.format(alias='p')} "
        "ORDER BY p.created_at ASC, p.rowid ASC"
    ),
    # (project_key, issue_id): a live child execution bound by the exact
    # (session_id, tool_use_id) pair to a nonterminal packet of the issue
    # -- the same pairing rule terminal_ownership._child_hold applies.
    "child_started": (
        "SELECT c.session_id AS session_id, c.child_id AS child_id "
        "FROM lead_children c JOIN subagent_packets p "
        "ON p.session_id = c.session_id AND p.tool_use_id = c.tool_use_id "
        "WHERE p.project_key = ? AND p.issue_id = ? "
        f"AND p.state IN ({_sql_in(_PACKET_NONTERMINAL_STATES)}) "
        f"AND c.state IN ({_sql_in(_CHILD_LIVE_STATES)}) "
        "AND c.tool_use_id IS NOT NULL "
        "ORDER BY c.started_at ASC, c.rowid ASC"
    ),
    # (project_key, issue_id, 'issue:' || issue_id)
    "work_node_active": (
        "SELECT n.node_id AS node_id FROM work_nodes n WHERE n.project_key = ? "
        f"AND n.state IN ({_sql_in(_WORK_NODE_ACTIVE_STATES)}) "
        "AND (n.issue_id = ? OR n.node_id IN ("
        "SELECT b.node_id FROM work_node_bindings b WHERE b.execution_node = ?"
        ")) ORDER BY n.created_at ASC, n.rowid ASC"
    ),
    # (project_key, branch)
    "ci_repair_wake": (
        "SELECT merge_sha FROM ci_repair_wakes WHERE project_key = ? "
        "AND candidate_branch = ? "
        f"AND state IN ({_sql_in(_CI_REPAIR_WAKE_PENDING_STATES)}) "
        "ORDER BY created_at ASC, rowid ASC"
    ),
    # (project_key, branch)
    "ci_repair_custody": (
        "SELECT custody_id FROM ci_repair_custody WHERE project_key = ? "
        f"AND branch = ? AND state IN ({_sql_in(_CI_REPAIR_CUSTODY_LIVE_STATES)}) "
        "ORDER BY bound_at ASC, rowid ASC"
    ),
}


def _like_prefix(path: str) -> str:
    """``path`` as a ``LIKE ... ESCAPE '\\'`` pattern matching every
    strict descendant path (``%`` and ``_`` in the path itself escaped)."""

    escaped = path.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"{escaped}/%"


def _packet_pending_query(
    path: str, checkout_key: str | None
) -> tuple[str, tuple[Any, ...]]:
    """The ``packet_pending`` obligation query and its parameters for
    ``path``/``checkout_key`` (INFRA-386/371).

    When the lease/observation carries a ``checkout_key`` (migration
    0123 -- always ``None`` for an unprovable ``wt:legacy:`` identity,
    see ``resolve_legacy_row_checkout_in``), packets are matched by
    that typed, alias-proof key first, falling back to the path
    comparison only for a packet not yet backfilled with one
    (``checkout_key IS NULL``) -- never losing a match the prior
    path-only query found. When the lease's OWN ``checkout_key`` is
    ``None`` -- unbackfilled, or a legacy identity unprovable equal
    (or unequal) to anything -- this deliberately does NOT attempt any
    identity-based comparison and falls back to the plain path query
    exactly as before migration 0123: a checkout this uncertain about
    is one the cleanup path must keep, never one it clears more
    aggressively than it used to.
    """

    like_prefix = _like_prefix(path)
    if checkout_key is not None:
        return (
            OBLIGATION_QUERIES["packet_pending_by_checkout_key"],
            (checkout_key, path, like_prefix),
        )
    return (OBLIGATION_QUERIES["packet_pending"], (path, like_prefix))


class _LockBudgetExhausted(RuntimeError):
    """One per-lease compare-and-set stayed locked past every retry."""


class _RequestedCleanupHalted(RuntimeError):
    """The automatic removal chain stopped under its claim; ``removed``
    says whether ``git worktree remove`` had already succeeded (the claim
    is then kept for ``reconcile`` to converge, never released)."""

    def __init__(self, reason: str, *, removed: bool) -> None:
        super().__init__(reason)
        self.reason = reason
        self.removed = removed


@dataclass(frozen=True, slots=True)
class ArtifactObservation:
    """One read-only fact about a managed worktree artifact (INFRA-298
    slice B1).

    Produced only by :meth:`WorktreeLeases.inventory`: one observation per
    ``worktree_leases`` row (every state, including 'reclaimed' -- never
    filtered to "live" leases, since the whole point is to inventory what
    durably exists) plus one per path :meth:`WorktreeLeases.inventory`'s
    caller-supplied ``git_worktrees`` names that no lease row names at
    all. Identity is ``(lease_id, path)`` — ``lease_id`` is ``None`` only
    for a synthetic 'untracked' observation.

    ``symlink`` is not in the field list the INFRA-298 brief spelled out,
    but is required to carry the fact :func:`keep_set_decision`'s
    'symlink' reason needs while staying a PURE function of one
    observation; see the worktrees.py-scoped caveat in the slice B1
    report. It is populated exactly like ``dirty``: ``None`` when the
    path was not inspected (no custodian supplied), a real ``bool``
    otherwise.
    """

    artifact_class: str
    path: str
    lease_id: str | None
    project_key: str | None
    issue_id: str | None
    branch: str | None
    #: The lease's own ``state`` column, or 'untracked' for a git worktree
    #: no lease row names.
    state: str
    writer_role: str | None
    writer_ref: str | None
    submitted_candidate_sha: str | None
    cleanup_owner: str | None
    #: ``True`` iff the lease carries a durably recorded checkpoint.
    #: ``None`` for a synthetic 'untracked' observation, where the
    #: concept does not apply.
    checkpointed: bool | None
    #: ``True`` iff the lease's ``verified_*`` columns durably match its
    #: current checkpoint (the same identity :meth:`WorktreeCustodian.
    #: _resolve_durable_proof` requires). ``None`` for 'untracked'.
    remote_verified: bool | None
    #: From :meth:`WorktreeCustodian.observe` when a custodian is
    #: supplied and the path exists; ``None`` when not inspected.
    dirty: bool | None
    #: See the class docstring: populated alongside ``dirty``/``exists``.
    symlink: bool | None
    #: ``True`` iff :meth:`WorktreeCustodian.observe` could not prove the
    #: path is its own exact registered git worktree root (a plain
    #: directory nested inside another repository, a foreign repository,
    #: or a path absent from the registered repo's own
    #: :meth:`GitPort.worktree_list`) -- INFRA-298 slice W1, P4. ``dirty``
    #: is always ``None`` alongside ``True`` here: no status read is
    #: trusted once identity is unproven. Always ``False`` when not
    #: inspected (no custodian) or when the path does not exist at all.
    path_reuse: bool
    #: ``exists`` reflects the directory ENTRY itself (lexists semantics,
    #: never following the leaf symlink), separate from whether a
    #: symlink's TARGET exists -- a dangling symlink left behind by a
    #: reclaim is ``exists=True`` (the entry is still there) with
    #: ``symlink=True``, never silently reported as fully gone.
    #: ``None`` (correction 10d9a51d, P1) when a symlinked ANCESTOR
    #: short-circuited the check before the leaf was ever touched --
    #: existence is genuinely UNKNOWN, never guessed, in that case.
    exists: bool | None
    #: Measured only when the caller passes ``measure_size=True``.
    size_bytes: int | None
    #: Reserved/returned ``subagent_packets`` rows naming this exact path.
    pending_packets: int
    #: Whether the observation's issue is in exact review custody
    #: (:func:`hermes_orchestrator.review_custody.active_review_custody_in`).
    #: ``None`` for 'untracked' (no issue to check).
    review_pending: bool | None
    observed_at: str


@dataclass(frozen=True, slots=True)
class KeepDecision:
    """The pure, deterministic keep-set verdict for one
    :class:`ArtifactObservation` (INFRA-298 slice B1).

    ``keep=None`` means UNKNOWN and MUST be treated as keep by every
    consumer -- this dataclass never distinguishes "safe to remove" from
    "cleanup mechanism only reads this later"; it exists purely to
    inventory and reason about ownership. Nothing here removes anything.
    """

    #: ``True``: keep, with a reason. ``None``: unknown -- treat as keep.
    #: ``False``: ONLY a 'reclaimed' lease whose path is durably gone.
    keep: bool | None
    reasons: tuple[str, ...]
    decided_at: str


def keep_set_decision(observation: ArtifactObservation) -> KeepDecision:
    """The one reusable keep-set rule every consumer of the inventory
    shares (INFRA-298 slice B1; reordered in slice W1, P4). Pure: the
    same observation always produces the same decision, and nothing is
    read or written.

    Evaluated in five tiers, each one only reached when the tier above it
    did not already decide:

    1. **Symlink ambiguity wins over everything, including reclaimed**
       (INFRA-298 slice W1, P4). A path resolving through a symlink --
       leaf or any ancestor -- might not even be this artifact's own
       tree, so it pre-empts every other rule. This is why a RECLAIMED
       lease whose leftover path is now a dangling symlink is reported
       ``keep=None`` with ``'symlink'``, never the old bug's
       ``keep=False``: the symlink ENTRY itself is still there
       (``exists`` is lexists-true), it is simply not proof of nothing.
    2. **Path-reuse ambiguity also wins over reclaimed**
       (INFRA-298 slice W1, P4): :meth:`WorktreeCustodian.observe`
       could not prove the path is its own exact registered git
       worktree root (a plain directory nested inside another
       repository, a foreign repository, or a path missing from the
       registered repo's own worktree list). Reported ``keep=None``
       with ``'path_reuse'`` -- the tree beneath it is never trusted,
       reclaimed-and-gone or not.
    3. **Reclaimed** -- the only place ``keep=False`` can ever come
       from, and decided from the lease's OWN durable state, not
       inferred from anything else, now that symlink/path-reuse
       ambiguity has already been ruled out above. A 'reclaimed' lease
       whose directory ENTRY does not exist at all (lexists false) is
       the one case this function ever reports as safe to have
       removed: ``keep=False``, no reasons (there is nothing left to
       explain). A 'reclaimed' lease whose entry still exists is a
       durable/physical mismatch -- the record says the artifact is
       gone but it is not -- so this is reported ``keep=None`` with
       ``'path_mismatch'``, never inferred safe.
    4. **Missing entry** -- a non-reclaimed lease (or an 'untracked'
       entry) whose directory entry does not exist (``'missing_path'``)
       cannot be inspected for dirt, custody, or anything else.
    5. **Operational risk signals** -- concrete, individually
       sufficient reasons to keep: an active sol writer or a recorded
       submitted candidate (``'active_writer'`` / ``'review_pending'``,
       review custody), an unclean tree (``'dirty'``), a lease that is
       not both checkpointed AND freshly remote-verified
       (``'unverified_checkpoint'`` -- checked only for a real lease
       row; the concept does not apply to 'untracked'), a live cleanup
       claim (``'cleanup_claimed'``), a packet still reserved or
       returned against this exact path (``'pending_packet'``), or
       durable review custody on the issue (``'review_pending'``). ANY
       number of these may apply at once; every applicable one is
       reported, and ``keep=True``.
    6. **Baseline classification** -- reached only when NONE of the
       above fired. If the tree's dirt is simply unknown (no custodian
       was supplied to inspect it), this is reported ``keep=None`` with
       ``'not_inspected'`` -- an explicit "no data" rather than a guess.
       Otherwise the artifact is known-clean, unclaimed and carries no
       open custody or packet, so the only remaining fact is that its
       lease (or its untracked entry) has not been reclaimed at all:
       ``keep=True`` with ``'live_lease'`` (a real lease row) or
       ``'untracked_path'`` (a git worktree no lease names). A
       'foreign_project_lease' row (P3: a path another project durably
       leases, surfaced only with ``include_foreign=True``) has no
       vocabulary of its own here -- it falls through to the closing
       ``keep=None`` below, since this reader has no authority to judge
       another project's lease absent a concrete risk signal above.
    """

    decided_at = observation.observed_at

    if observation.symlink:
        return KeepDecision(keep=None, reasons=("symlink",), decided_at=decided_at)

    if observation.path_reuse:
        return KeepDecision(
            keep=None, reasons=("path_reuse",), decided_at=decided_at
        )

    if observation.state == "reclaimed":
        if not observation.exists:
            return KeepDecision(keep=False, reasons=(), decided_at=decided_at)
        return KeepDecision(
            keep=None, reasons=("path_mismatch",), decided_at=decided_at
        )

    if not observation.exists:
        return KeepDecision(
            keep=None, reasons=("missing_path",), decided_at=decided_at
        )

    reasons: list[str] = []
    if observation.lease_id is not None:
        if canonical_writer_role(observation.writer_role) == REVIEWER_WRITER:
            reasons.append("active_writer")
        if (
            observation.checkpointed is not True
            or observation.remote_verified is not True
        ):
            reasons.append("unverified_checkpoint")
        if observation.cleanup_owner is not None:
            reasons.append("cleanup_claimed")
    if observation.dirty is True:
        reasons.append("dirty")
    if observation.pending_packets > 0:
        reasons.append("pending_packet")
    if (
        observation.review_pending is True
        or observation.submitted_candidate_sha is not None
    ):
        reasons.append("review_pending")
    if reasons:
        return KeepDecision(keep=True, reasons=tuple(reasons), decided_at=decided_at)

    if observation.dirty is None:
        return KeepDecision(
            keep=None, reasons=("not_inspected",), decided_at=decided_at
        )

    if observation.state in LIVE_LEASE_STATES:
        return KeepDecision(
            keep=True, reasons=("live_lease",), decided_at=decided_at
        )
    if observation.state == "untracked":
        return KeepDecision(
            keep=True, reasons=("untracked_path",), decided_at=decided_at
        )
    # Reached for the closed vocabulary of real lease states this
    # function otherwise has no risk signal for, and for the synthetic
    # 'foreign_project_lease' marker (P3): never invent a keep answer for
    # a state this function does not own an opinion about.
    return KeepDecision(keep=None, reasons=(), decided_at=decided_at)


def _measure_worktree_size(path: Path) -> int | None:
    """A bounded, read-only byte count for ``path`` (INFRA-298 slice W1,
    P5). Size is informational only, never a safety input:

    * Traversal is non-following throughout -- :func:`os.scandir` with
      ``follow_symlinks=False`` stat calls -- so a symlink is never
      walked into, whether it is the root itself, a directory entry, or
      a file entry; a symlinked root reports ``None`` outright (nothing
      safe to measure), and a symlink encountered inside the tree is
      simply skipped, neither counted nor sized.
    * The entry budget (:data:`_MAX_SIZE_MEASURE_FILES`) counts BOTH
      directories and files as they are discovered; exceeding it reports
      ``None`` (fail-closed) rather than the partial sum so far.
    * ``.git`` -- the object store for an ordinary checkout, or the
      linked-worktree pointer FILE for one materialized via
      ``git worktree add`` -- is excluded by name at every depth: never
      counted, never traversed.
    * Any :class:`OSError` -- from the root stat, from opening a
      directory, or from stat'ing one entry -- reports ``None``, never a
      partial integer.
    """

    try:
        root_stat = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(root_stat.st_mode) or not stat.S_ISDIR(root_stat.st_mode):
        return None

    total = 0
    count = 0
    stack: list[Path] = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if entry.name == ".git":
                        continue
                    count += 1
                    if count > _MAX_SIZE_MEASURE_FILES:
                        return None
                    try:
                        entry_stat = entry.stat(follow_symlinks=False)
                    except OSError:
                        return None
                    if stat.S_ISLNK(entry_stat.st_mode):
                        continue
                    if stat.S_ISDIR(entry_stat.st_mode):
                        stack.append(Path(entry.path))
                    elif stat.S_ISREG(entry_stat.st_mode):
                        total += entry_stat.st_size
        except OSError:
            return None
    return total


class WorktreeLeases:
    """Durable worktree leases; every transition is journaled."""

    def __init__(
        self,
        database: Database,
        events: EventStore,
        *,
        now: Callable[[], datetime] | None = None,
        ids: Callable[[], str] | None = None,
        worktree_identity: Callable[[str], str] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._now = now or (lambda: datetime.now(UTC))
        self._ids = ids or (lambda: uuid.uuid4().hex)
        # INFRA-371 correction 18656c91 (P0): the ONE write-boundary
        # identity reader. Production always uses the real
        # :func:`compute_worktree_identity` -- a real checkout (a
        # bounded ``git rev-parse`` call right after the
        # ``git worktree add`` that just created it) or an existing
        # non-git directory both get the ONE minted ``wt:phys:<uuid>``
        # identity; a path that does not exist yet raises typed
        # ``WorktreeIdentityUnprovable``, translated by ``register_in``
        # into a zero-write ``ValueError``. Injectable only so a test
        # driving this store through a fake git port can supply a
        # deterministic identity for a checkout that fake never
        # materialized.
        self._worktree_identity = worktree_identity or compute_worktree_identity

    @property
    def database(self) -> Database:
        """The store's database, for a custodian that needs one committed
        read snapshot across every obligation query (INFRA-386)."""

        return self._database

    def register(self, request: WorktreeLeaseInput) -> WorktreeLease:
        with self._database.transaction() as connection:
            return self.register_in(connection, request)

    def register_in(
        self, connection: sqlite3.Connection, request: WorktreeLeaseInput
    ) -> WorktreeLease:
        """``register``, on the caller's own transaction (INFRA-294).

        Lets a caller register the lease INSIDE its own ``BEGIN
        IMMEDIATE`` transaction, atomically with other writes it is
        making on the same ``sqlite3.Connection`` — e.g. one opened via
        ``Database.transaction()`` elsewhere. Behaviour (validation,
        the INSERT, the ``worktree.registered`` event, and the
        already-leased-path error) is byte-for-byte what ``register``
        always did; the lease is built directly from ``request`` and
        this store's defaults rather than re-read, since a re-read
        would use a different connection than the one still mid
        transaction.

        INFRA-371 correction 18656c91 (P0, the minted physical
        identity): this is the authoritative write boundary for the
        lease's durable, typed, filesystem-independent
        ``worktree_identity``, computed exactly once here -- while
        ``prepare_issue_worktree`` just materialized (or, for a non-git
        double, whatever ``request.path`` names right now) provably is
        or is not -- and stored beside the path, never recomputed from
        the path afterwards. A real git checkout, or an existing
        non-git directory, both get the ONE minted ``wt:phys:<uuid>``
        identity (:func:`hermes_orchestrator.graph_lifecycle.
        compute_worktree_identity`). A ``request.path`` that does not
        exist AT ALL right now is refused typed, with ZERO writes --
        the identity read raises before the INSERT is even attempted --
        naming the recovery in its message: materialize the checkout
        (e.g. ``git worktree add``) and retry ``register``/
        ``register_in``.

        Correction 4bb79c5b (Sol packet 1, critical): before this
        identity read is allowed to MINT a fresh marker for a checkout
        that has none, it consults durable live evidence on THIS SAME
        ``connection`` first (:func:`hermes_orchestrator.graph_
        lifecycle.resolve_and_compute_worktree_identity_in`) -- every
        other live lease/packet row already naming ``request.path``'s
        own realpath under a typed ``wt:phys:`` identity. More than one
        distinct durable identity refuses typed with zero writes, naming
        every conflicting row, rather than mint a THIRD identity and
        risk two live owners of the identical checkout -- exactly the
        collision Sol's packet 1 found in the documented
        historical-marker recovery.

        Correction 45505909 (Sol packet 1, critical): exactly one such
        durable identity reseeds the fresh marker with it instead of an
        ungrounded new uuid, and this method appends ONE
        ``worktree.identity_reseeded`` event -- ever, per identity, no
        matter how many ordinary lease registrations against the
        identical already-reconciled checkout follow -- in this SAME
        transaction as the INSERT below, naming the reconciled identity
        and the durable rows it came from
        (:func:`hermes_orchestrator.graph_lifecycle.
        _append_identity_reseeded`, ``dedupe_by_identity=True``). This
        fires ONLY when ``resolve_and_compute_worktree_identity_in``
        reports actual reseed evidence (this call's own fresh mint from
        the durable seed, or a durable reseed-evidence sidecar surviving
        a rolled-back earlier attempt) -- an ORDINARY read of an
        already-established marker that merely happens to equal a live
        durable seed (every subsequent lease registration against a
        checkout some earlier write already reconciled, say) is NEVER
        treated as reconciliation and appends nothing: an ordinary read
        of an already-established marker, or a fresh mint with no
        durable evidence at all (a genuinely new checkout), is
        unaffected.
        """

        for label, value in (
            ("project key", request.project_key),
            ("issue id", request.issue_id),
            ("repo path", request.repo_path),
            ("path", request.path),
            ("branch", request.branch),
            ("remote", request.remote),
        ):
            if not value.strip():
                raise ValueError(f"a worktree lease requires a {label}")
        # INFRA-371 correction 34c0d70b (Sol packet 1, critical): ONE
        # resolution of ``request.path`` -- ``checkout_key`` (the
        # canonical comparison key ``durable_live_worktree_identity_
        # matches_in`` indexes on, migration 0123) AND the marker-backed
        # ``worktree_identity`` both derive from that single
        # ``os.path.realpath`` observation, never two (the prior code
        # realpath'd the path here, then let the identity read resolve
        # it AGAIN -- a symlink retarget in between persisted checkout
        # A's key beside checkout B's identity). The result is consumed
        # verbatim below and re-proven right before the INSERT.
        try:
            resolved = resolve_checkout_for_write(
                connection, request.path, self._worktree_identity
            )
        except WorktreeIdentityUnprovable as error:
            raise WorktreeIdentityUnprovableRefusal(
                f"{WORKTREE_IDENTITY_UNPROVABLE}: {error}"
            ) from error
        worktree_identity = resolved.identity
        checkout_key = resolved.checkout_key
        reconciled_from = resolved.reconciled_from
        reseed_evidence = resolved.reseed_evidence_path
        # INFRA-371 correction 34c0d70b (Sol packet 2; extended by the
        # pre-submission critique of 285893f, finding 1): the symmetric
        # half of ``transfer_resources_in``'s lease check -- BEFORE this
        # lease is written, prove the identity it would hold is not
        # already an exclusive claim of ANOTHER issue's live
        # (non-terminal) binding, of ANOTHER issue's live worktree
        # lease, or of a reserved/returned packet, through the ONE
        # shared authority ``graph_lifecycle._exclusive_holders_in`` on
        # THIS connection, inside the caller's own ``BEGIN IMMEDIATE``
        # (the same terminal classification and typed identity
        # vocabulary ``bind_node_in``/``transfer_resources_in``/
        # ``build_graph`` use). ``holder_kinds`` is the FULL
        # ``EXCLUSIVE_HOLDER_KINDS`` -- not just ``("binding",
        # "packet")`` -- because identity reconciliation above only
        # ever refuses a checkout with MORE THAN ONE distinct durable
        # seed; a checkout whose alias resolves to the SAME identity
        # another issue's live lease already names is a seed MATCH, not
        # a conflict, and passes that resolution cleanly. Without the
        # ``"lease"`` holder class here, two issues could each register
        # a lease naming a different alias (e.g. two symlinks) of the
        # identical physical checkout: neither alias's resolution ever
        # disagrees with the other, so nothing upstream of this read
        # would refuse either registration. Only the registering
        # issue's own bindings and leases are excluded (its lane IS the
        # checkout its binding/lease holds, via ``except_execution_node``
        # for bindings and ``except_issue`` for leases); a packet is
        # never excluded by issue (INFRA-371 packet 1: no same-issue
        # exemption from an exclusive worktree conflict). A
        # ``wt:legacy:`` holder that cannot be proven distinct refuses
        # typed exactly like every other comparison in the project --
        # so, exactly as ``bind_node_in`` and ``transfer_resources_in``
        # do, the bounded composed backfill converts the project's
        # still-NULL lease/packet identities on this same transaction
        # first, never leaving a merely-unconverted holder to block
        # registration; a refusal it raises for ANOTHER row's checkout
        # is translated the same way the identity resolution above and
        # the holder read below are. Every refusal here happens with
        # ZERO writes: no lease row, no ``worktree.registered`` event,
        # no reseed event.
        from hermes_orchestrator.graph_lifecycle import (
            _COMPOSED_BACKFILL_LIMIT,
            _exclusive_holders_in,
            backfill_worktree_identities_in,
        )

        try:
            backfill_worktree_identities_in(
                connection, request.project_key, limit=_COMPOSED_BACKFILL_LIMIT
            )
        except WorktreeIdentityUnprovable as error:
            raise WorktreeBackfillRefusal(
                f"{WORKTREE_IDENTITY_UNPROVABLE}: {error}",
                row_id=getattr(error, "row_id", None),
                checkout_path=getattr(error, "checkout_path", None),
            ) from error
        try:
            held_by = _exclusive_holders_in(
                connection,
                request.project_key,
                (worktree_identity,),
                except_execution_node=f"issue:{request.issue_id}",
                except_issue=request.issue_id,
                holder_kinds=EXCLUSIVE_HOLDER_KINDS,
            )
        except WorktreeIdentityUnprovable as error:
            raise WorktreeIdentityUnprovableRefusal(
                f"{WORKTREE_IDENTITY_UNPROVABLE}: {error}"
            ) from error
        if held_by:
            raise WorktreeHeldRefusal(
                path=request.path,
                worktree_identity=worktree_identity,
                holders=held_by,
            )
        lease_id = self._ids()
        stamp = self._now().isoformat()
        # Revalidated at the write boundary, inside this same open
        # transaction: the path still resolves to the checkout the
        # identity/key pair describes, or nothing is written.
        try:
            revalidate_resolved_checkout(resolved)
        except CheckoutMoved as error:
            raise WorktreeCheckoutMovedRefusal(str(error)) from error
        try:
            connection.execute(
                "INSERT INTO worktree_leases("
                "lease_id, project_key, issue_id, repo_path, path, branch, "
                "remote, state, acquired_at, updated_at, worktree_identity, "
                "checkout_key, writer_role"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?)",
                (
                    lease_id,
                    request.project_key,
                    request.issue_id,
                    request.repo_path,
                    request.path,
                    request.branch,
                    request.remote,
                    stamp,
                    stamp,
                    worktree_identity,
                    checkout_key,
                    # INFRA-518: explicit, never the column DEFAULT, so
                    # the minted spelling is decided in one place.
                    minted_writer_role(BUILDER_WRITER),
                ),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type="worktree.registered",
                    aggregate_type="worktree_lease",
                    aggregate_id=lease_id,
                    payload={
                        "project_key": request.project_key,
                        "issue_id": request.issue_id,
                        "path": request.path,
                        "worktree_identity": worktree_identity,
                        "branch": request.branch,
                        "remote": request.remote,
                    },
                ),
            )
        except sqlite3.IntegrityError as error:
            raise ValueError(
                f"worktree path {request.path} is already leased"
            ) from error
        if reconciled_from:
            appended = _append_identity_reseeded(
                connection,
                event_type="worktree.identity_reseeded",
                aggregate_type="worktree_lease",
                aggregate_id=lease_id,
                path=request.path,
                identity=worktree_identity,
                sources=reconciled_from,
                dedupe_by_identity=True,
            )
            # Correction 45505909 (Sol packet 1, critical): the durable
            # event is the ONE thing that must ever be committed exactly
            # once per identity -- the sidecar itself is disposable
            # evidence. Not appended means an earlier operation already
            # committed the identical identity's event, so removing the
            # sidecar now is safe; appended means THIS transaction is
            # the one that finally committed it, so the sidecar is left
            # for a later crash-recovery retry to find (harmless if none
            # ever comes -- a future operation's own dedupe check finds
            # the now-durable event and removes it then).
            if not appended and reseed_evidence is not None:
                with suppress(FileNotFoundError):
                    os.remove(reseed_evidence)
        return WorktreeLease(
            lease_id=lease_id,
            project_key=request.project_key,
            issue_id=request.issue_id,
            repo_path=request.repo_path,
            path=request.path,
            branch=request.branch,
            remote=request.remote,
            state="active",
            checkpoint_id=None,
            checkpoint_sha=None,
            checkpoint_message=None,
            checkpointed_at=None,
            remote_verified_at=None,
            verified_remote=None,
            verified_branch=None,
            verified_sha=None,
            verified_checkpoint_id=None,
            cleanup_owner=None,
            cleanup_claimed_at=None,
            reclaimed_at=None,
            acquired_at=stamp,
            writer_role=minted_writer_role(BUILDER_WRITER),
            writer_ref=None,
            writer_generation=1,
            submitted_candidate_sha=None,
            transferred_at=None,
            worktree_identity=worktree_identity,
        )

    def get(self, lease_id: str) -> WorktreeLease:
        row = self._database.execute(
            "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
        ).fetchone()
        if row is None:
            raise KeyError(lease_id)
        return _row_to_lease(row)

    def active(self, project_key: str | None = None) -> tuple[WorktreeLease, ...]:
        if project_key is None:
            rows = self._database.execute(
                "SELECT * FROM worktree_leases WHERE state != 'reclaimed' "
                "ORDER BY acquired_at ASC, rowid ASC"
            ).fetchall()
        else:
            rows = self._database.execute(
                "SELECT * FROM worktree_leases WHERE state != 'reclaimed' "
                "AND project_key = ? ORDER BY acquired_at ASC, rowid ASC",
                (project_key,),
            ).fetchall()
        return tuple(_row_to_lease(row) for row in rows)

    def live_leases_for_issue_in(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        issue_id: str,
    ) -> tuple[WorktreeLease, ...]:
        """EVERY non-reclaimed lease for the issue, on the caller's
        connection (INFRA-294 packet 4: a caller must refuse more than
        one rather than select the first)."""

        rows = connection.execute(
            "SELECT * FROM worktree_leases WHERE state != 'reclaimed' "
            "AND project_key = ? AND issue_id = ? "
            "ORDER BY acquired_at ASC, rowid ASC",
            (project_key, issue_id),
        ).fetchall()
        return tuple(_row_to_lease(row) for row in rows)

    def live_for_issue_in(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        issue_id: str,
    ) -> WorktreeLease | None:
        """The issue's one live (non-reclaimed) lease, on ``connection``.

        Reads through the caller's own transaction rather than this
        store's connection (INFRA-294), so a caller preparing to call
        :meth:`register_in` can check for an existing live lease inside
        the very same ``BEGIN IMMEDIATE`` transaction it will register
        into.
        """

        row = connection.execute(
            "SELECT * FROM worktree_leases WHERE state != 'reclaimed' "
            "AND project_key = ? AND issue_id = ? "
            "ORDER BY acquired_at ASC, rowid ASC LIMIT 1",
            (project_key, issue_id),
        ).fetchone()
        if row is None:
            return None
        return _row_to_lease(row)

    def record_checkpoint(
        self,
        lease_id: str,
        *,
        checkpoint_id: str,
        sha: str,
        message: str | None,
    ) -> str | None:
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE worktree_leases SET state = 'checkpointed', "
                "checkpoint_id = ?, checkpoint_sha = ?, checkpoint_message = ?, "
                "checkpointed_at = ?, remote_verified_at = NULL, "
                "verified_remote = NULL, verified_branch = NULL, "
                "verified_sha = NULL, verified_checkpoint_id = NULL, "
                "updated_at = ? "
                "WHERE lease_id = ? AND state IN ('active', 'checkpointed')",
                (checkpoint_id, sha, message, stamp, stamp, lease_id),
            )
            if cursor.rowcount != 1:
                raise CleanupBlocked(
                    f"worktree lease {lease_id} cannot be checkpointed"
                )
            # INFRA-327: the intent revision for this exact lease's issue
            # at the moment of the checkpoint -- ``None`` when the issue
            # is not (or no longer) admitted.
            checkpoint_intent = self._checkpoint_intent(connection, lease_id)
            intent_revision = checkpoint_intent["intent_revision"]
            self._events.append(
                connection,
                EventInput(
                    event_type="worktree.checkpointed",
                    aggregate_type="worktree_lease",
                    aggregate_id=lease_id,
                    payload={
                        "checkpoint_id": checkpoint_id,
                        "sha": sha,
                        "message": message,
                        **checkpoint_intent,
                    },
                ),
            )
        return intent_revision

    def _checkpoint_intent(
        self, connection: sqlite3.Connection, lease_id: str
    ) -> dict[str, object]:
        """The CONTROLLING intent a checkpoint receipt names, read on the
        caller's own transaction (INFRA-327, correction 86cf9b6c C05).

        The owner is the seat holding the issue's live (non-superseded)
        assignment; the receipt carries that owner's issue revision --
        the same one orientation reports -- plus the seat-wide revision,
        the owner session and the assignment id, so a native human
        correction or an assignment supersede moves the checkpoint stamp
        exactly as it moves ``work-context``. Every key is ``None`` when
        the lease is unknown or its issue is not admitted; the owner
        keys are ``None`` when no live assignment exists yet.
        """

        empty: dict[str, object] = {
            "intent_revision": None,
            "seat_revision": None,
            "owner_session_id": None,
            "assignment_id": None,
        }
        lease_row = connection.execute(
            "SELECT project_key, issue_id FROM worktree_leases "
            "WHERE lease_id = ?",
            (lease_id,),
        ).fetchone()
        if lease_row is None:
            return empty
        project_key = str(lease_row["project_key"])
        issue_id = str(lease_row["issue_id"])
        owner = connection.execute(
            "SELECT session_id, cell_id FROM lead_assignments "
            "WHERE project_key = ? AND issue_id = ? AND state != 'superseded' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (project_key, issue_id),
        ).fetchone()
        owner_session = None if owner is None else str(owner["session_id"])
        intent = issue_intent(
            connection,
            project_key=project_key,
            issue_id=issue_id,
            session_id=owner_session,
        )
        if intent is None:
            return empty
        seat_revision = None
        if owner is not None and owner_session is not None:
            seat_revision = seat_intent(
                connection,
                project_key=project_key,
                cell_id=str(owner["cell_id"]),
                session_id=owner_session,
            ).revision
        return {
            "intent_revision": intent.revision,
            "seat_revision": seat_revision,
            "owner_session_id": owner_session,
            "assignment_id": intent.assignment_id,
        }

    def _checkpoint_intent_revision(
        self, connection: sqlite3.Connection, lease_id: str
    ) -> str | None:
        value = self._checkpoint_intent(connection, lease_id)["intent_revision"]
        return None if value is None else str(value)

    def record_checkpoint_claimed(
        self,
        lease_id: str,
        *,
        checkpoint_id: str,
        sha: str,
        message: str | None,
        owner: str,
        writer_role: str,
        writer_generation: int,
    ) -> str | None:
        """``record_checkpoint`` for a claim-fenced checkpoint (INFRA-180).

        The CAS ALSO re-proves ``cleanup_owner = owner`` and the exact
        ``writer_role``/``writer_generation`` the claim was taken under,
        and clears the claim columns in the very same UPDATE — so the
        interval between the checkpoint claim and the durable record
        carries no separate window a writer transfer could land in.
        """

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE worktree_leases SET state = 'checkpointed', "
                "checkpoint_id = ?, checkpoint_sha = ?, checkpoint_message = ?, "
                "checkpointed_at = ?, remote_verified_at = NULL, "
                "verified_remote = NULL, verified_branch = NULL, "
                "verified_sha = NULL, verified_checkpoint_id = NULL, "
                "cleanup_owner = NULL, cleanup_claimed_at = NULL, "
                "updated_at = ? "
                "WHERE lease_id = ? AND state IN ('active', 'checkpointed') "
                "AND cleanup_owner = ? AND writer_role IN (?, ?) "
                "AND writer_generation = ?",
                (
                    checkpoint_id,
                    sha,
                    message,
                    stamp,
                    stamp,
                    lease_id,
                    owner,
                    *writer_role_spellings(writer_role),
                    writer_generation,
                ),
            )
            if cursor.rowcount != 1:
                raise CleanupBlocked(
                    f"worktree lease {lease_id} cannot be checkpointed: "
                    "its checkpoint claim or writer identity changed"
                )
            checkpoint_intent = self._checkpoint_intent(connection, lease_id)
            intent_revision = checkpoint_intent["intent_revision"]
            self._events.append(
                connection,
                EventInput(
                    event_type="worktree.checkpointed",
                    aggregate_type="worktree_lease",
                    aggregate_id=lease_id,
                    payload={
                        "checkpoint_id": checkpoint_id,
                        "sha": sha,
                        "message": message,
                        **checkpoint_intent,
                    },
                ),
            )
        return intent_revision

    def record_remote_verified(
        self, lease_id: str, *, checkpoint_id: str, sha: str
    ) -> None:
        """Bind the verification to the lease's own recorded identity.

        The verified remote, branch, SHA, and checkpoint are copied from
        the lease row inside the compare-and-swap, and the timestamp is
        this store's clock: nothing here is caller-supplied evidence.
        """

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE worktree_leases SET remote_verified_at = ?, "
                "verified_remote = remote, verified_branch = branch, "
                "verified_sha = checkpoint_sha, "
                "verified_checkpoint_id = checkpoint_id, updated_at = ? "
                "WHERE lease_id = ? AND state = 'checkpointed' "
                "AND checkpoint_sha = ? AND checkpoint_id = ?",
                (stamp, stamp, lease_id, sha, checkpoint_id),
            )
            if cursor.rowcount != 1:
                raise RemoteVerificationFailed(
                    f"worktree lease {lease_id} has no current checkpoint {sha}"
                )
            self._events.append(
                connection,
                EventInput(
                    event_type="worktree.remote_verified",
                    aggregate_type="worktree_lease",
                    aggregate_id=lease_id,
                    payload={"sha": sha, "checkpoint_id": checkpoint_id},
                ),
            )

    def _refuse_under_review_custody_in(
        self, connection: sqlite3.Connection, lease_id: str
    ) -> None:
        """Refuse a cleanup claim while the lease's issue is in EXACT
        review custody (INFRA-361, Sol correction 0d222b2c packet 2).

        Reclaiming a lease is the third terminal authority the INFRA-284
        incident exercised: the lease behind candidate
        521447e1... was authorized for reclamation while that candidate's
        ``corrections_required`` verdict was still ``submitted`` and its
        wake still ``delivered``, so the correction had nowhere to be
        applied and the verdict could not be settled the ordinary way.

        The lease's OWN durable row supplies the identity -- its
        ``project_key`` and ``issue_id``, never a caller argument -- and
        the custody predicate is evaluated on the CALLER'S connection,
        inside the very transaction that would write ``state =
        'reclaiming'``, so there is no pre-write read to race. A refusal
        raises :class:`CleanupBlocked` before the compare-and-set, and
        the caller's transaction (``claim_cleanup``'s own, or the
        batch caller's for :meth:`claim_cleanup_set_in`) rolls back:
        zero writes, every prior claim in a batch undone.

        A lease whose row has vanished is left to the ordinary CAS below
        to refuse -- this never invents a custody answer for an identity
        it cannot read.
        """

        row = connection.execute(
            "SELECT project_key, issue_id FROM worktree_leases WHERE lease_id = ?",
            (lease_id,),
        ).fetchone()
        if row is None:
            return
        custody = active_review_custody_in(
            connection,
            project_key=str(row["project_key"]),
            issue_id=str(row["issue_id"]),
        )
        if custody is not None:
            raise CleanupBlocked(
                f"worktree lease {lease_id} cannot be claimed for cleanup: "
                + custody.detail("lease reclamation")
            )

    def claim_cleanup(self, lease_id: str, *, owner: str) -> None:
        """Atomically claim a checkpointed lease for cleanup.

        While the lease is 'reclaiming' no new worker or process may
        attach to its path; the registry refuses such registrations.

        INFRA-180: a live ``checkpoint:``-prefixed claim (taken by
        :meth:`claim_checkpoint`) holds the same ``cleanup_owner`` column
        without changing ``state``, so this also refuses while such a
        claim is live -- mirroring :meth:`recover_cleanup`'s own
        stale-claim TTL rule -- so a checkpoint claim and a cleanup claim
        can never coexist. A checkpoint claim whose owner crashed (past
        the TTL) is still takeable here, exactly as a crashed cleanup
        claim is.
        """

        if not owner.strip():
            raise ValueError("a cleanup claim requires an owner token")
        stamp = self._now().isoformat()
        stale_before = (
            self._now() - timedelta(seconds=CHECKPOINT_CLAIM_TTL_SECONDS)
        ).isoformat()
        with self._database.transaction() as connection:
            # INFRA-361: the review-custody fence, on THIS connection,
            # before the compare-and-set. See
            # :meth:`_refuse_under_review_custody_in`.
            self._refuse_under_review_custody_in(connection, lease_id)
            cursor = connection.execute(
                "UPDATE worktree_leases SET state = 'reclaiming', "
                "cleanup_owner = ?, cleanup_claimed_at = ?, updated_at = ? "
                "WHERE lease_id = ? AND state = 'checkpointed' "
                "AND (cleanup_owner IS NULL OR ("
                "cleanup_owner LIKE 'checkpoint:%' "
                "AND cleanup_claimed_at < ?"
                "))",
                (owner, stamp, stamp, lease_id, stale_before),
            )
            if cursor.rowcount != 1:
                raise CleanupBlocked(
                    f"worktree lease {lease_id} cannot be claimed for cleanup"
                )
            self._events.append(
                connection,
                EventInput(
                    event_type="worktree.cleanup_claimed",
                    aggregate_type="worktree_lease",
                    aggregate_id=lease_id,
                    payload={"owner": owner},
                ),
            )

    def claim_cleanup_set_in(
        self,
        connection: sqlite3.Connection,
        lease_ids: Sequence[str],
        *,
        owner: str,
    ) -> None:
        """Claim every lease in ``lease_ids`` atomically, inside ``connection``.

        Every lease must currently be 'checkpointed' or the whole set is
        refused; the caller's own transaction rolls every prior claim in
        this call back, so either all of ``lease_ids`` end up 'reclaiming'
        under ``owner`` or none of them change at all.
        """

        if not owner.strip():
            raise ValueError("a cleanup claim requires an owner token")
        stamp = self._now().isoformat()
        # INFRA-180: the same live-checkpoint-claim guard claim_cleanup
        # applies, so a batch cleanup claim can never coexist with a
        # checkpoint claim either; a stale (crashed) checkpoint claim past
        # its TTL stays takeable exactly as there.
        stale_before = (
            self._now() - timedelta(seconds=CHECKPOINT_CLAIM_TTL_SECONDS)
        ).isoformat()
        for lease_id in lease_ids:
            # INFRA-361: every lease in the set is fenced on the
            # caller's own connection before its CAS, so one lease under
            # review custody refuses the WHOLE batch with zero writes.
            self._refuse_under_review_custody_in(connection, lease_id)
            cursor = connection.execute(
                "UPDATE worktree_leases SET state = 'reclaiming', "
                "cleanup_owner = ?, cleanup_claimed_at = ?, updated_at = ? "
                "WHERE lease_id = ? AND state = 'checkpointed' "
                "AND (cleanup_owner IS NULL OR ("
                "cleanup_owner LIKE 'checkpoint:%' "
                "AND cleanup_claimed_at < ?"
                "))",
                (owner, stamp, stamp, lease_id, stale_before),
            )
            if cursor.rowcount != 1:
                raise CleanupBlocked(
                    f"worktree lease {lease_id} cannot be claimed for cleanup"
                )
            self._events.append(
                connection,
                EventInput(
                    event_type="worktree.cleanup_claimed",
                    aggregate_type="worktree_lease",
                    aggregate_id=lease_id,
                    payload={"owner": owner},
                ),
            )

    def claim_cleanup_set(self, lease_ids: Sequence[str], owner: str) -> None:
        """Claim every lease in ``lease_ids`` in one atomic transaction."""

        with self._database.transaction() as connection:
            self.claim_cleanup_set_in(connection, lease_ids, owner=owner)

    def release_cleanup(self, lease_id: str, *, owner: str, reason: str) -> None:
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE worktree_leases SET state = 'checkpointed', "
                "cleanup_owner = NULL, cleanup_claimed_at = NULL, "
                "updated_at = ? WHERE lease_id = ? AND state = 'reclaiming' "
                "AND cleanup_owner = ?",
                (stamp, lease_id, owner),
            )
            if cursor.rowcount != 1:
                raise CleanupBlocked(
                    f"cleanup claim on worktree lease {lease_id} was lost"
                )
            self._events.append(
                connection,
                EventInput(
                    event_type="worktree.cleanup_released",
                    aggregate_type="worktree_lease",
                    aggregate_id=lease_id,
                    payload={"owner": owner, "reason": reason},
                ),
            )

    def claim_checkpoint(
        self,
        lease_id: str,
        *,
        owner: str,
        expected_writer_role: str,
        expected_writer_generation: int,
    ) -> WorktreeLease:
        """Fence a checkpoint's git mutation against a writer transfer.

        Sol INFRA-180 packet 1: ``cli.py`` validated the session and the
        expected writer, then released its read boundary, before this
        correction -- leaving a window in which a writer transfer could
        land between that validation and the custodian's git mutation.
        This claim closes it: it reuses the existing ``cleanup_owner`` /
        ``cleanup_claimed_at`` columns as the one shared ownership
        boundary, WITHOUT touching ``state`` (unlike :meth:`claim_cleanup`,
        which moves the lease to 'reclaiming'), and its single CAS
        re-proves ``writer_role``/``writer_generation`` at the exact
        moment of the claim -- not merely at some earlier read. A live
        claim held here is what makes :meth:`WorktreeLeases.transfer_writer_in`
        refuse a concurrent writer transfer, and what makes
        :meth:`claim_cleanup` refuse to coexist with it.

        Every refusal raises ``CleanupBlocked``, changes nothing, and
        names which single fact failed -- never a phone or a path.
        """

        if not owner.strip():
            raise ValueError("a checkpoint claim requires an owner token")
        stamp = self._now().isoformat()
        stale_before = (
            self._now() - timedelta(seconds=CHECKPOINT_CLAIM_TTL_SECONDS)
        ).isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE worktree_leases SET cleanup_owner = ?, "
                "cleanup_claimed_at = ?, updated_at = ? "
                "WHERE lease_id = ? AND state IN ('active', 'checkpointed') "
                "AND writer_role IN (?, ?) AND writer_generation = ? "
                "AND (cleanup_owner IS NULL OR ("
                "cleanup_owner LIKE 'checkpoint:%' "
                "AND cleanup_claimed_at < ?"
                "))",
                (
                    owner,
                    stamp,
                    stamp,
                    lease_id,
                    *writer_role_spellings(expected_writer_role),
                    expected_writer_generation,
                    stale_before,
                ),
            )
            if cursor.rowcount != 1:
                row = connection.execute(
                    "SELECT * FROM worktree_leases WHERE lease_id = ?",
                    (lease_id,),
                ).fetchone()
                raise CleanupBlocked(
                    _checkpoint_claim_refusal(
                        lease_id,
                        row,
                        expected_writer_role,
                        expected_writer_generation,
                    )
                )
            self._events.append(
                connection,
                EventInput(
                    event_type="worktree.checkpoint_claimed",
                    aggregate_type="worktree_lease",
                    aggregate_id=lease_id,
                    payload={"owner": owner},
                ),
            )
            refreshed = connection.execute(
                "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
            ).fetchone()
        return _row_to_lease(refreshed)

    def release_checkpoint(self, lease_id: str, *, owner: str) -> None:
        """Clear a checkpoint claim; a no-op if it was already cleared.

        ``WorktreeCustodian.checkpoint`` calls this unconditionally from
        a ``finally`` block, including on the success path where
        :meth:`record_checkpoint_claimed` already cleared the same claim
        in its own CAS -- so this must never raise on a claim that is
        simply gone.
        """

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE worktree_leases SET cleanup_owner = NULL, "
                "cleanup_claimed_at = NULL, updated_at = ? "
                "WHERE lease_id = ? AND cleanup_owner = ?",
                (stamp, lease_id, owner),
            )
            if cursor.rowcount != 1:
                return
            self._events.append(
                connection,
                EventInput(
                    event_type="worktree.checkpoint_released",
                    aggregate_type="worktree_lease",
                    aggregate_id=lease_id,
                    payload={"owner": owner},
                ),
            )

    def recover_cleanup(
        self, lease_id: str, *, owner: str, stale_before: str
    ) -> bool:
        """Take over a crashed cleanup's claim once it has provably expired.

        The lease stays 'reclaiming' throughout — new attachments remain
        refused — and only the owner token and claim time change, inside
        one compare-and-swap against the expired claim.
        """

        if not owner.strip():
            raise ValueError("a cleanup recovery requires an owner token")
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT cleanup_owner FROM worktree_leases WHERE lease_id = ?",
                (lease_id,),
            ).fetchone()
            cursor = connection.execute(
                "UPDATE worktree_leases SET cleanup_owner = ?, "
                "cleanup_claimed_at = ?, updated_at = ? "
                "WHERE lease_id = ? AND state = 'reclaiming' "
                "AND cleanup_claimed_at <= ?",
                (owner, stamp, stamp, lease_id, stale_before),
            )
            if cursor.rowcount != 1:
                return False
            self._events.append(
                connection,
                EventInput(
                    event_type="worktree.cleanup_recovered",
                    aggregate_type="worktree_lease",
                    aggregate_id=lease_id,
                    payload={
                        "owner": owner,
                        "recovered_from": (
                            row["cleanup_owner"] if row is not None else None
                        ),
                        "stale_before": stale_before,
                    },
                ),
            )
        return True

    def record_reclaimed(self, lease_id: str, *, owner: str) -> None:
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE worktree_leases SET state = 'reclaimed', "
                "reclaimed_at = ?, cleanup_owner = NULL, "
                "cleanup_claimed_at = NULL, updated_at = ? "
                "WHERE lease_id = ? AND state = 'reclaiming' "
                "AND cleanup_owner = ?",
                (stamp, stamp, lease_id, owner),
            )
            if cursor.rowcount != 1:
                raise CleanupBlocked(
                    f"worktree lease {lease_id} cannot be marked reclaimed"
                )
            self._events.append(
                connection,
                EventInput(
                    event_type="worktree.reclaimed",
                    aggregate_type="worktree_lease",
                    aggregate_id=lease_id,
                    payload={"owner": owner},
                ),
            )


    # -- INFRA-386: durable cleanup request queue -------------------------

    def request_cleanup_in(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        issue_id: str,
        *,
        reason: str,
    ) -> tuple[str, ...]:
        """Enqueue an idempotent automatic cleanup attempt for every live
        lease of ``(project_key, issue_id)``, on the caller's own
        transaction (INFRA-386).

        Entry points: ``QueueService.complete`` / the DONE transition and
        packet acceptance (sibling S2) and the daemon tick (S3) compose
        this inside their own ``BEGIN IMMEDIATE`` so the request commits
        atomically with the completion that justifies it, or rolls back
        with it.

        State change: per live lease (``state IN ('active',
        'checkpointed')``) not yet requested, ONE compare-and-set
        ``UPDATE worktree_leases SET cleanup_requested_at, cleanup_reason,
        updated_at WHERE lease_id = ? AND project_key = ? AND issue_id = ?
        AND state IN ('active', 'checkpointed') AND cleanup_requested_at
        IS NULL`` and ONE ``worktree.cleanup_requested`` event
        (aggregate ``worktree_lease``/``lease_id``, payload
        ``{project_key, issue_id, path, reason}``). A row the CAS misses
        writes nothing. Replay of the identical input returns ``()`` and
        writes nothing: the request is idempotent by
        ``cleanup_requested_at IS NULL``. Returns the lease ids newly
        requested, in acquisition order.
        """

        if not reason.strip():
            raise ValueError("a cleanup request requires a reason")
        placeholders = _sql_in(CLEANUP_REQUESTABLE_STATES)
        rows = connection.execute(
            "SELECT lease_id, path FROM worktree_leases WHERE project_key = ? "
            f"AND issue_id = ? AND state IN ({placeholders}) "
            "AND cleanup_requested_at IS NULL "
            "ORDER BY acquired_at ASC, rowid ASC",
            (project_key, issue_id),
        ).fetchall()
        requested: list[str] = []
        for row in rows:
            lease_id = str(row["lease_id"])
            if self._request_cleanup_row_in(
                connection,
                lease_id=lease_id,
                project_key=project_key,
                issue_id=issue_id,
                path=str(row["path"]),
                reason=reason,
            ):
                requested.append(lease_id)
        return tuple(requested)

    def request_cleanup(
        self, project_key: str, issue_id: str, *, reason: str
    ) -> tuple[str, ...]:
        """:meth:`request_cleanup_in` under its own transaction."""

        with self._database.transaction() as connection:
            return self.request_cleanup_in(
                connection, project_key, issue_id, reason=reason
            )

    def return_reviewer_writers_in(
        self, connection: sqlite3.Connection, project_key: str, issue_id: str
    ) -> tuple[str, ...]:
        """Hand every live Reviewer-held lease of a terminal issue back to
        the Builder, on the caller's transaction (INFRA-531).

        A ``sol``/``reviewer`` writer on a done issue defers its lease
        forever (``sol_writer``) unless an owner returns it. Leases that
        HAVE an owner are left alone, with zero writes:

        * the issue is under review custody (``active_review_custody_in``);
        * a review of the lease's ``submitted_candidate_sha`` is merged
          (``ReviewService.reconcile_merged_leases`` or, under CI policy,
          ``settle_ci_outcomes`` returns it) or still open (the Reviewer
          still owns the candidate). INFRA-558 narrows both: a merged
          review whose own ``ci_merge_ledger`` row is ``resolved`` or
          ``corrected`` by a ``successful_successor`` owns nothing (CI
          custody waits on another merge's CI; only the receipt is still
          owed), and a ``reconciliation_required`` review is not open
          (see ``_REVIEW_TERMINAL_ISSUE_RELEASED_STATES``);
        * CI repair custody or a pending CI repair wake names the lease's
          branch;
        * the lease has no recorded candidate sha (nothing to fence on).

        Every other one returns through the ordinary
        ``transfer_writer_in`` CAS, exactly as
        ``ReviewService.return_rejected_candidate_lease`` does (one
        ``worktree.writer_transferred`` event, candidate sha cleared). A
        refusal of that CAS (a live cleanup or relocation claim) skips the
        lease; a later pass retries. Returns the lease ids returned.
        """

        rows = connection.execute(
            "SELECT * FROM worktree_leases WHERE project_key = ? "
            f"AND issue_id = ? AND state IN ({_sql_in(CLEANUP_REQUESTABLE_STATES)}) "
            "AND writer_role IN (?, ?) ORDER BY acquired_at ASC, rowid ASC",
            (project_key, issue_id, *writer_role_spellings(REVIEWER_WRITER)),
        ).fetchall()
        if not rows or (
            active_review_custody_in(
                connection, project_key=project_key, issue_id=issue_id
            )
            is not None
        ):
            return ()
        returned: list[str] = []
        for row in rows:
            lease = _row_to_lease(row)
            sha = lease.submitted_candidate_sha
            if sha is None:
                continue
            owned = connection.execute(
                "SELECT 1 FROM reviews r WHERE r.project_key = ? "
                "AND r.issue_id = ? AND r.reviewed_sha = ? AND r.state NOT IN "
                f"({_sql_in(_REVIEW_TERMINAL_ISSUE_RELEASED_STATES)}) "
                # INFRA-558: a merged review under CI custody whose OWN
                # merge is past its own CI outcome -- resolved, or
                # corrected by a successful successor (that successor's
                # failure is owned by its own review, never routed back
                # here) -- no longer needs the writer. Only its
                # ``review.settled`` receipt is still owed, and
                # ``settle_ci_outcomes`` writes that independently of
                # the lease (``receipt_missing``). Live 1ALL-3546.
                # KEEP IN SYNC with ``ci_window._binding_successor``: the
                # ``kind`` literal below is the one it decodes. Any other
                # ``corrected`` binding (reviewer_ci_repair, a Fable
                # rework with no kind) still holds the writer.
                "AND NOT (r.state = 'merged' AND EXISTS ("
                "SELECT 1 FROM ci_merge_ledger l "
                "WHERE l.project_key = r.project_key "
                "AND l.merge_sha = r.merge_sha AND (l.state = 'resolved' "
                "OR (l.state = 'corrected' AND CASE WHEN "
                "json_valid(l.correction_json) THEN "
                "json_extract(l.correction_json, '$.kind') END "
                "= 'successful_successor')))) "
                "UNION ALL SELECT 1 FROM ci_repair_custody WHERE project_key = ? "
                "AND branch = ? AND state IN "
                f"({_sql_in(_CI_REPAIR_CUSTODY_LIVE_STATES)}) "
                "UNION ALL SELECT 1 FROM ci_repair_wakes WHERE project_key = ? "
                "AND candidate_branch = ? AND state IN "
                f"({_sql_in(_CI_REPAIR_WAKE_PENDING_STATES)}) LIMIT 1",
                (
                    project_key,
                    issue_id,
                    sha,
                    project_key,
                    lease.branch,
                    project_key,
                    lease.branch,
                ),
            ).fetchone()
            if owned is not None:
                continue
            try:
                self.transfer_writer_in(
                    connection,
                    lease.lease_id,
                    expected_writer_role=REVIEWER_WRITER,
                    expected_writer_ref=lease.writer_ref,
                    to_writer_role=BUILDER_WRITER,
                    to_writer_ref=None,
                    observed_head=sha,
                    tree_clean=True,
                    clear_submitted_candidate=True,
                )
            except CleanupBlocked:
                continue
            returned.append(lease.lease_id)
        return tuple(returned)

    def settle_done_issues(self, project_key: str) -> tuple[str, ...]:
        """Settle every ``done`` issue of ``project_key`` that still holds
        an open record, under ONE transaction (INFRA-471, widened by
        INFRA-531).

        The Done write settles its issue through
        ``queue.settle_terminal_issue_in``, but only when the row CHANGES
        to done. A done issue can still hold an open record: one written
        after its Done (a rework packet planned, a claim opened), or an
        issue written done before a settle step existed. Each such
        record deferred the issue's lease forever (``packet_pending``,
        ``claim_active``) or left it unrequested. This calls the SAME
        settle for each of them, with reason ``issue.done``, so the
        cleanup pass converges them instead of retrying.

        Candidates: a done issue with a live lease never requested, an
        active ``work_claims`` row, a ``planned`` rework packet, a
        ``pending``/``acknowledged`` correction the settle may resolve
        (INFRA-596: the same historical-residue class -- a correction
        whose issue went done before ``settle_terminal_issue_in`` resolved
        corrections; a correction ``lead_outbox.
        terminal_correction_hold_sql`` holds is NOT a candidate, the SAME
        SQL the settle reads, so a held one never re-selects its issue
        every tick), or a live Reviewer-held lease
        (INFRA-531: the settle returns it to the Builder unless review,
        merge or CI custody still owns it; an owned one is re-selected
        each pass and the settle writes nothing for it). Returned and
        reserved packets and wakes need no write: the obligation queries
        ignore them on a done issue. An issue under review custody
        (``active_review_custody_in``) is skipped with zero writes: its
        lease stays held by the ``review_custody`` obligation, and the
        settle's node step would refuse it. The done state is read on
        this transaction, and the settle re-proves it, so a reactivation
        that commits first is never settled. Replay finds no candidate
        and writes nothing.

        Returns the lease ids newly requested.
        """

        from hermes_orchestrator.lead_outbox import (
            REWORK_PACKET_ID_PREFIX,
            UNRESOLVED_CORRECTION_STATES,
            terminal_correction_hold_sql,
        )
        from hermes_orchestrator.queue import settle_terminal_issue_in
        from hermes_orchestrator.work_claims import WorkClaims

        placeholders = _sql_in(CLEANUP_REQUESTABLE_STATES)
        correction_placeholders = _sql_in(UNRESOLVED_CORRECTION_STATES)
        claims = WorkClaims(self._database, events=self._events, now=self._now)
        requested: list[str] = []
        with self._database.transaction() as connection:
            rows = connection.execute(
                "SELECT i.issue_id FROM admitted_issues i "
                "WHERE i.project_key = ? AND i.state = 'done' AND ("
                "EXISTS (SELECT 1 FROM worktree_leases w "
                "WHERE w.project_key = i.project_key AND w.issue_id = i.issue_id "
                f"AND w.state IN ({placeholders}) "
                "AND w.cleanup_requested_at IS NULL) "
                "OR EXISTS (SELECT 1 FROM work_claims c "
                "WHERE c.issue_id = i.issue_id AND c.state = 'active') "
                "OR EXISTS (SELECT 1 FROM worktree_leases r "
                "WHERE r.project_key = i.project_key AND r.issue_id = i.issue_id "
                f"AND r.state IN ({placeholders}) "
                f"AND r.writer_role IN {writer_role_sql_in(REVIEWER_WRITER)}) "
                "OR EXISTS (SELECT 1 FROM subagent_packets p "
                "WHERE p.project_key = i.project_key AND p.issue_id = i.issue_id "
                "AND p.state = 'planned' AND p.packet_id LIKE ?) "
                "OR EXISTS (SELECT 1 FROM lead_corrections k "
                "WHERE k.project_key = i.project_key AND k.issue_id = i.issue_id "
                f"AND k.state IN ({correction_placeholders}) "
                f"AND {terminal_correction_hold_sql('k')} IS NULL)"
                ") ORDER BY i.updated_at ASC, i.rowid ASC",
                (project_key, f"{REWORK_PACKET_ID_PREFIX}%"),
            ).fetchall()
            for row in rows:
                issue_id = str(row["issue_id"])
                if (
                    active_review_custody_in(
                        connection, project_key=project_key, issue_id=issue_id
                    )
                    is not None
                ):
                    continue
                # One issue's failure must not halt the project's pass: a
                # savepoint per issue rolls back only that issue's writes.
                # A transient lock still propagates, so the caller's lock
                # retry reruns the whole (idempotent) pass.
                connection.execute("SAVEPOINT settle_done_issue")
                try:
                    settlement = settle_terminal_issue_in(
                        connection,
                        self._events,
                        claims=claims,
                        worktree_leases=self,
                        project_key=project_key,
                        issue_id=issue_id,
                        now=self._now(),
                        reason="issue.done",
                        evidence="issue.done",
                        cleanup_reason="issue.done",
                    )
                except Exception as error:
                    connection.execute("ROLLBACK TO SAVEPOINT settle_done_issue")
                    connection.execute("RELEASE SAVEPOINT settle_done_issue")
                    if isinstance(
                        error, sqlite3.OperationalError
                    ) and is_lock_wait_timeout(error):
                        raise
                    print(
                        f"done-issue settle for {issue_id!r} will retry: "
                        f"{type(error).__name__}: {error}",
                        file=sys.stderr,
                    )
                    continue
                connection.execute("RELEASE SAVEPOINT settle_done_issue")
                requested.extend(settlement.cleanup_requested)
        return tuple(requested)

    def request_cleanup_for_lease_in(
        self, connection: sqlite3.Connection, lease_id: str, *, reason: str
    ) -> bool:
        """:meth:`request_cleanup_in` for ONE exact lease (a path-specific
        caller such as child integration naming the packet's checkout).
        The lease's own row supplies project and issue; the same
        compare-and-set and event apply. ``True`` iff newly requested."""

        if not reason.strip():
            raise ValueError("a cleanup request requires a reason")
        row = connection.execute(
            "SELECT project_key, issue_id, path FROM worktree_leases "
            "WHERE lease_id = ?",
            (lease_id,),
        ).fetchone()
        if row is None:
            return False
        return self._request_cleanup_row_in(
            connection,
            lease_id=lease_id,
            project_key=str(row["project_key"]),
            issue_id=str(row["issue_id"]),
            path=str(row["path"]),
            reason=reason,
        )

    def _request_cleanup_row_in(
        self,
        connection: sqlite3.Connection,
        *,
        lease_id: str,
        project_key: str,
        issue_id: str,
        path: str,
        reason: str,
    ) -> bool:
        stamp = self._now().isoformat()
        placeholders = _sql_in(CLEANUP_REQUESTABLE_STATES)
        cursor = connection.execute(
            "UPDATE worktree_leases SET cleanup_requested_at = ?, "
            "cleanup_reason = ?, updated_at = ? "
            "WHERE lease_id = ? AND project_key = ? AND issue_id = ? "
            f"AND state IN ({placeholders}) AND cleanup_requested_at IS NULL",
            (stamp, reason, stamp, lease_id, project_key, issue_id),
        )
        if cursor.rowcount != 1:
            return False
        self._events.append(
            connection,
            EventInput(
                event_type="worktree.cleanup_requested",
                aggregate_type="worktree_lease",
                aggregate_id=lease_id,
                payload={
                    "project_key": project_key,
                    "issue_id": issue_id,
                    "path": path,
                    "reason": reason,
                },
            ),
        )
        return True

    def defer_cleanup(
        self, lease_id: str, *, path: str, reason: str, now: datetime
    ) -> tuple[int, str] | None:
        """Record one deferred automatic attempt (INFRA-386): a
        compare-and-set on the row's current ``cleanup_attempts`` that
        bumps it, stores ``reason`` as ``cleanup_last_reason`` and sets
        ``cleanup_next_after = now + min(2 ** (attempts - 1),
        CLEANUP_BACKOFF_CAP_MINUTES) minutes``, plus ONE
        ``worktree.cleanup_deferred`` event. Nothing else changes. Returns
        ``(attempts, next_after)``, or ``None`` (zero writes) when the row
        is no longer a live requested lease at ``path``."""

        stamp = self._now().isoformat()
        placeholders = _sql_in(CLEANUP_REQUESTABLE_STATES)
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT cleanup_attempts FROM worktree_leases WHERE lease_id = ? "
                f"AND path = ? AND state IN ({placeholders}) "
                "AND cleanup_requested_at IS NOT NULL",
                (lease_id, path),
            ).fetchone()
            if row is None:
                return None
            previous = int(row["cleanup_attempts"])
            attempts = previous + 1
            backoff = timedelta(
                minutes=min(2 ** (attempts - 1), CLEANUP_BACKOFF_CAP_MINUTES)
            )
            next_after = (now + backoff).isoformat()
            cursor = connection.execute(
                "UPDATE worktree_leases SET cleanup_attempts = ?, "
                "cleanup_last_reason = ?, cleanup_next_after = ?, updated_at = ? "
                "WHERE lease_id = ? AND path = ? AND cleanup_attempts = ? "
                f"AND state IN ({placeholders}) AND cleanup_requested_at IS NOT NULL",
                (attempts, reason, next_after, stamp, lease_id, path, previous),
            )
            if cursor.rowcount != 1:
                return None
            self._events.append(
                connection,
                EventInput(
                    event_type="worktree.cleanup_deferred",
                    aggregate_type="worktree_lease",
                    aggregate_id=lease_id,
                    payload={
                        "path": path,
                        "reason": reason,
                        "attempts": attempts,
                        "next_after": next_after,
                    },
                ),
            )
        return attempts, next_after

    def record_retention(
        self, lease_id: str, *, path: str, retention: Retention | None
    ) -> bool:
        """Persist resolved retention evidence on the lease (INFRA-386):
        one compare-and-set on ``lease_id`` and the current ``path`` that
        writes only when the stored ``retained_kind``/``retained_ref``
        differ. ``True`` iff a row changed.

        ``retention=None`` (F4) CLEARS both columns to NULL under the
        same rowcount-gated compare-and-set: an attempt that finds no
        evidence for the current HEAD must not leave a previous attempt's
        ``integration_contains``/``review_merged`` on the row, because
        :meth:`claim_requested_cleanup` binds ``retained_kind IS ? AND
        retained_ref IS ?`` to what THIS attempt resolved -- stale
        columns would refuse ``retention_changed`` on every later
        attempt once HEAD moved past the evidence.
        """

        kind = None if retention is None else retention.kind
        ref = None if retention is None else retention.ref
        stamp = self._now().isoformat()
        placeholders = _sql_in(CLEANUP_REQUESTABLE_STATES)
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE worktree_leases SET retained_kind = ?, retained_ref = ?, "
                "updated_at = ? WHERE lease_id = ? AND path = ? "
                f"AND state IN ({placeholders}) "
                "AND (retained_kind IS NOT ? OR retained_ref IS NOT ?)",
                (kind, ref, stamp, lease_id, path, kind, ref),
            )
            return cursor.rowcount == 1

    def record_recovery_archived(
        self,
        lease_id: str,
        *,
        path: str,
        head_sha: str,
        dirty: bool,
        retention: Retention | None,
        receipt: ArchiveReceipt,
    ) -> bool:
        """Journal a verified recovery archive (INFRA-386): ONE
        ``worktree.recovery_archived`` event carrying the receipt, the
        exact HEAD it preserves and why (dirty tree and/or unretained
        HEAD). Written BEFORE the cleanup claim, so a crash between the
        archive and the removal leaves the receipt durable.

        Deduplicated by digest (F3): when the latest
        ``worktree.recovery_archived`` event already journaled for this
        lease carries exactly ``receipt.digest`` -- the archive port is
        idempotent per lease head, so a deferred attempt re-archiving
        the same tree gets the same receipt back -- nothing is written
        and ``False`` is returned. ``True`` iff the event was appended.
        """

        with self._database.transaction() as connection:
            latest = connection.execute(
                "SELECT payload_json FROM events WHERE aggregate_type = "
                "'worktree_lease' AND aggregate_id = ? AND event_type = "
                "'worktree.recovery_archived' ORDER BY sequence DESC LIMIT 1",
                (lease_id,),
            ).fetchone()
            if latest is not None:
                try:
                    previous = json.loads(str(latest["payload_json"]))
                except ValueError:
                    previous = {}
                if (
                    isinstance(previous, dict)
                    and previous.get("archive_digest") == receipt.digest
                ):
                    return False
            self._events.append(
                connection,
                EventInput(
                    event_type="worktree.recovery_archived",
                    aggregate_type="worktree_lease",
                    aggregate_id=lease_id,
                    payload={
                        "path": path,
                        "head_sha": head_sha,
                        "dirty": dirty,
                        "retained_kind": None if retention is None else retention.kind,
                        "retained_ref": None if retention is None else retention.ref,
                        "archive_path": receipt.path,
                        "archive_digest": receipt.digest,
                    },
                ),
            )
            return True

    def claim_requested_cleanup(
        self,
        lease_id: str,
        *,
        owner: str,
        path: str,
        retention: Retention | None,
        archived: bool,
        absent: bool = False,
        obligations: Callable[[sqlite3.Connection], Sequence[Obligation]]
        | None = None,
    ) -> str:
        """Claim a REQUESTED live lease for the automatic cleanup
        (INFRA-386), binding the exact evidence that authorizes removal.

        ``obligations`` (F5) is re-run on THIS connection, inside the
        ``BEGIN IMMEDIATE`` and before the compare-and-set -- the
        custodian passes ``_resolve_obligations_in`` bound to the lease
        -- so an assignment, correction, pending wake or any other
        obligation committed after the caller's snapshot read refuses
        the claim typed (``reason`` = the first obligation's
        ``<kind>:<identity>``) with zero writes, exactly like the
        review-custody fence below.

        Unlike :meth:`claim_cleanup` (which requires a 'checkpointed'
        lease and a verified WIP checkpoint on the feature branch), this
        never pushes or checkpoints: the authorization is the retention
        evidence :meth:`record_retention` persisted (bound here by
        ``retained_kind IS ? AND retained_ref IS ?``) and/or the durable
        ``worktree.recovery_archived`` receipt the caller journaled first
        (``archived``). At least one must hold -- or, third, ``absent``
        (correction c44c5c49 P2): the caller proved the leased path is
        registered in NEITHER ``git worktree list`` NOR the filesystem,
        so this claim authorizes no removal at all, only the settlement
        of a row whose directory is already gone. There is nothing left
        to retain evidence about and nothing to archive; the claim is
        taken so the convergence runs under the same compare-and-set
        boundary every other automatic reclaim does. The INFRA-361
        review-custody fence runs on this connection before the CAS
        exactly as in :meth:`claim_cleanup`; the CAS itself requires the
        lease still be at ``path``, ``state IN ('active',
        'checkpointed')``, ``cleanup_requested_at IS NOT NULL`` and
        unclaimed (a crashed ``checkpoint:`` claim past its TTL is
        takeable, as everywhere else). Refuses typed
        (:class:`CleanupClaimRefused`, ``reason`` from a re-read of the
        row inside the same transaction) with zero writes. Returns the
        lease's state BEFORE the claim so a release can restore it.
        """

        if not owner.strip():
            raise ValueError("a cleanup claim requires an owner token")
        if retention is None and not archived and not absent:
            raise ValueError(
                "a requested cleanup claim needs retention evidence, a "
                "recovery archive receipt, or a proven-absent checkout"
            )
        stamp = self._now().isoformat()
        stale_before = (
            self._now() - timedelta(seconds=CHECKPOINT_CLAIM_TTL_SECONDS)
        ).isoformat()
        placeholders = _sql_in(CLEANUP_REQUESTABLE_STATES)
        kind = None if retention is None else retention.kind
        ref = None if retention is None else retention.ref
        with self._database.transaction() as connection:
            self._refuse_under_review_custody_in(connection, lease_id)
            if obligations is not None:
                competing = tuple(obligations(connection))
                if competing:
                    raise CleanupClaimRefused(lease_id, competing[0].reason)
            before = connection.execute(
                "SELECT state, path, cleanup_owner, cleanup_claimed_at, "
                "cleanup_requested_at, retained_kind, retained_ref "
                "FROM worktree_leases WHERE lease_id = ?",
                (lease_id,),
            ).fetchone()
            cursor = connection.execute(
                "UPDATE worktree_leases SET state = 'reclaiming', "
                "cleanup_owner = ?, cleanup_claimed_at = ?, updated_at = ? "
                "WHERE lease_id = ? AND path = ? "
                f"AND state IN ({placeholders}) "
                "AND cleanup_requested_at IS NOT NULL "
                "AND retained_kind IS ? AND retained_ref IS ? "
                "AND (cleanup_owner IS NULL OR ("
                "cleanup_owner LIKE 'checkpoint:%' "
                "AND cleanup_claimed_at < ?"
                "))",
                (owner, stamp, stamp, lease_id, path, kind, ref, stale_before),
            )
            if cursor.rowcount != 1:
                raise CleanupClaimRefused(
                    lease_id,
                    _requested_claim_refusal(
                        before,
                        path=path,
                        retained_kind=kind,
                        retained_ref=ref,
                        stale_before=stale_before,
                    ),
                )
            assert before is not None
            self._events.append(
                connection,
                EventInput(
                    event_type="worktree.cleanup_claimed",
                    aggregate_type="worktree_lease",
                    aggregate_id=lease_id,
                    payload={
                        "owner": owner,
                        "requested": True,
                        "retained_kind": kind,
                        "retained_ref": ref,
                        "archived": archived,
                        "absent": absent,
                    },
                ),
            )
            return str(before["state"])

    def release_requested_cleanup(
        self, lease_id: str, *, owner: str, restore_state: str, reason: str
    ) -> None:
        """Release an automatic cleanup claim back to the exact live state
        it was taken from (INFRA-386). :meth:`release_cleanup` always
        restores 'checkpointed', which is wrong for a never-checkpointed
        'active' lease; this compare-and-set on ``(lease_id, 'reclaiming',
        owner)`` restores ``restore_state`` instead. The request columns
        are untouched, so the lease stays queued."""

        if restore_state not in CLEANUP_REQUESTABLE_STATES:
            raise ValueError(f"cannot restore a lease to {restore_state!r}")
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE worktree_leases SET state = ?, cleanup_owner = NULL, "
                "cleanup_claimed_at = NULL, updated_at = ? "
                "WHERE lease_id = ? AND state = 'reclaiming' AND cleanup_owner = ?",
                (restore_state, stamp, lease_id, owner),
            )
            if cursor.rowcount != 1:
                raise CleanupBlocked(
                    f"cleanup claim on worktree lease {lease_id} was lost"
                )
            self._events.append(
                connection,
                EventInput(
                    event_type="worktree.cleanup_released",
                    aggregate_type="worktree_lease",
                    aggregate_id=lease_id,
                    payload={
                        "owner": owner,
                        "reason": reason,
                        "restored_state": restore_state,
                    },
                ),
            )

    def writer_of(
        self, issue_id: str
    ) -> tuple[str, str | None, int] | None:
        """The (writer_role, writer_ref, writer_generation) of the issue's
        live lease, or ``None`` when it has no live lease.

        "Live" here means 'active' or 'checkpointed' — the same states a
        writer transfer may act on; a lease claimed for cleanup or
        already reclaimed has no live writer to report.
        """

        row = self._database.execute(
            "SELECT writer_role, writer_ref, writer_generation "
            "FROM worktree_leases WHERE issue_id = ? "
            "AND state IN ('active', 'checkpointed') "
            "ORDER BY acquired_at DESC, rowid DESC LIMIT 1",
            (issue_id,),
        ).fetchone()
        if row is None:
            return None
        return (
            str(row["writer_role"]),
            row["writer_ref"],
            int(row["writer_generation"]),
        )

    def transfer_writer_in(
        self,
        connection: sqlite3.Connection,
        lease_id: str,
        *,
        expected_writer_role: str,
        expected_writer_ref: str | None,
        to_writer_role: str,
        to_writer_ref: str | None,
        observed_head: str,
        tree_clean: bool,
        submitted_candidate_sha: str | None = None,
        clear_submitted_candidate: bool = False,
    ) -> WorktreeLease:
        """Atomically move exclusive writer custody of one lease (INFRA-222).

        A single compare-and-swap on ``(lease_id, writer_role,
        writer_generation)`` moves the lease's writer role and bumps its
        generation; a concurrent transfer racing on the same starting
        generation loses. The row is otherwise never touched — the
        recorded ``submitted_candidate_sha`` is the immutable review
        artifact, not the directory, so a fable -> sol hand-over records
        it. A correction return preserves it; a completed merge may clear
        it while returning the writer so the lane can accept new work.

        Every refusal raises ``CleanupBlocked`` and changes nothing:
        the lease is not 'active' or 'checkpointed'; the current writer
        role or ref does not match what the caller expected; the tree
        is not clean; ``to_writer_role`` is not a recognized role or is
        the lease's current role; a fable -> sol hand-over's observed
        HEAD does not equal the candidate SHA being submitted; or a
        sol -> fable return's observed HEAD does not equal the SHA
        already recorded on the lease.
        """

        row = connection.execute(
            "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
        ).fetchone()
        if row is None:
            raise KeyError(lease_id)
        lease = _row_to_lease(row)
        if lease.state not in ("active", "checkpointed"):
            raise CleanupBlocked(
                f"worktree lease {lease_id} is {lease.state}; a writer "
                "transfer requires a live (active or checkpointed) lease"
            )
        if lease.cleanup_owner is not None:
            # INFRA-180 Sol correction: a checkpoint claim holds this
            # column without moving ``state`` away from 'active' or
            # 'checkpointed', so the state check above cannot see it.
            # Refusing here is what fences a writer transfer out of the
            # window between a checkpoint's callback validation and its
            # git mutation.
            #
            # Sol correction 8577cc63: a checkpoint claim whose owner
            # died must not strand the lane forever. The SAME TTL and
            # claim-identity rule ``claim_checkpoint``/``claim_cleanup``
            # apply decides liveness here: a live claim refuses; an
            # expired ``checkpoint:`` claim is superseded atomically in
            # this transaction (a CAS on the exact owner and stale
            # timestamp) before the writer CAS below. An ordinary
            # cleanup claim is never taken over.
            owner = str(lease.cleanup_owner)
            stale_before = (
                self._now() - timedelta(seconds=CHECKPOINT_CLAIM_TTL_SECONDS)
            ).isoformat()
            expired = (
                lease.cleanup_claimed_at is not None
                and str(lease.cleanup_claimed_at) < stale_before
            )
            expired_checkpoint = owner.startswith("checkpoint:") and expired
            # INFRA-385 correction packet 3: an expired RELOCATION claim
            # is superseded here only while NOTHING has moved yet -- the
            # lease's own path is still a real directory. Before the
            # move, the claim reserves a checkout that is exactly where
            # the lease says it is, so handing it to another writer is
            # safe and the relocation simply starts over. After `git
            # worktree move` has run, that path is gone: transferring
            # would hand the next writer a checkout that is not there,
            # so the claim stands and the relocation's own next run
            # finishes the move (the hint below names it).
            expired_relocation = (
                owner.startswith(RELOCATION_OWNER_PREFIX)
                and expired
                and Path(lease.path).exists()
            )
            if not (expired_checkpoint or expired_relocation):
                prefix = owner.split(":", 1)[0]
                raise CleanupBlocked(
                    f"worktree lease {lease_id} is claimed by {prefix}; a "
                    "writer transfer requires an unclaimed lease"
                    + claim_refusal_hint(lease)
                )
            superseded = connection.execute(
                "UPDATE worktree_leases SET cleanup_owner = NULL, "
                "cleanup_claimed_at = NULL, updated_at = ? "
                "WHERE lease_id = ? AND cleanup_owner = ? "
                "AND cleanup_claimed_at < ?",
                (self._now().isoformat(), lease_id, owner, stale_before),
            )
            if superseded.rowcount != 1:
                raise CleanupBlocked(
                    f"worktree lease {lease_id} checkpoint claim changed "
                    "underneath the writer transfer; retry"
                )
            self._events.append(
                connection,
                EventInput(
                    event_type=(
                        "worktree.relocation_claim_expired"
                        if expired_relocation
                        else "worktree.checkpoint_claim_expired"
                    ),
                    aggregate_type="worktree_lease",
                    aggregate_id=lease_id,
                    payload={"superseded_by": "writer_transfer", "owner": owner},
                ),
            )
        if canonical_writer_role(lease.writer_role) != canonical_writer_role(
            expected_writer_role
        ):
            raise CleanupBlocked(
                f"worktree lease {lease_id} writer is "
                f"{lease.writer_role!r}, not the expected "
                f"{expected_writer_role!r}"
            )
        if (
            expected_writer_ref is not None
            and lease.writer_ref != expected_writer_ref
        ):
            raise CleanupBlocked(
                f"worktree lease {lease_id} writer ref is "
                f"{lease.writer_ref!r}, not the expected "
                f"{expected_writer_ref!r}"
            )
        if not tree_clean:
            raise CleanupBlocked(
                f"worktree lease {lease_id} has a dirty tree; a writer "
                "transfer requires a clean tree"
            )
        to_role = canonical_writer_role(to_writer_role)
        if to_role not in WRITER_ROLES:
            raise CleanupBlocked(
                f"{to_writer_role!r} is not a recognized writer role"
            )
        if to_role == canonical_writer_role(lease.writer_role):
            raise CleanupBlocked(
                f"worktree lease {lease_id} is already writer role "
                f"{to_writer_role!r}"
            )
        if to_role == REVIEWER_WRITER:
            if (
                submitted_candidate_sha is None
                or observed_head != submitted_candidate_sha
            ):
                raise CleanupBlocked(
                    f"worktree lease {lease_id} hand-over to sol requires "
                    "the observed HEAD to equal the submitted candidate sha"
                )
            next_candidate_sha = submitted_candidate_sha
        else:
            if observed_head != lease.submitted_candidate_sha:
                raise CleanupBlocked(
                    f"worktree lease {lease_id} return to fable requires "
                    "the observed HEAD to equal the recorded submitted "
                    "candidate sha, unchanged"
                )
            next_candidate_sha = (
                None if clear_submitted_candidate else lease.submitted_candidate_sha
            )
        stamp = self._now().isoformat()
        cursor = connection.execute(
            "UPDATE worktree_leases SET writer_role = ?, writer_ref = ?, "
            "writer_generation = writer_generation + 1, "
            "submitted_candidate_sha = ?, transferred_at = ?, "
            "updated_at = ? "
            "WHERE lease_id = ? AND writer_role IN (?, ?) "
            "AND writer_generation = ?",
            (
                minted_writer_role(to_role),
                to_writer_ref,
                next_candidate_sha,
                stamp,
                stamp,
                lease_id,
                *writer_role_spellings(lease.writer_role),
                lease.writer_generation,
            ),
        )
        if cursor.rowcount != 1:
            raise CleanupBlocked(
                f"worktree lease {lease_id} writer changed concurrently; "
                "transfer refused"
            )
        self._events.append(
            connection,
            EventInput(
                event_type="worktree.writer_transferred",
                aggregate_type="worktree_lease",
                aggregate_id=lease_id,
                payload={
                    "from_writer_role": lease.writer_role,
                    "from_writer_ref": lease.writer_ref,
                    "to_writer_role": minted_writer_role(to_role),
                    "to_writer_ref": to_writer_ref,
                    "writer_generation": lease.writer_generation + 1,
                    "submitted_candidate_sha": next_candidate_sha,
                },
            ),
        )
        refreshed = connection.execute(
            "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
        ).fetchone()
        return _row_to_lease(refreshed)

    def transfer_writer(
        self,
        lease_id: str,
        *,
        expected_writer_role: str,
        expected_writer_ref: str | None,
        to_writer_role: str,
        to_writer_ref: str | None,
        observed_head: str,
        tree_clean: bool,
        submitted_candidate_sha: str | None = None,
        clear_submitted_candidate: bool = False,
        guard: Callable[[sqlite3.Connection], bool] | None = None,
    ) -> WorktreeLease:
        """Transaction-wrapped ``transfer_writer_in`` for standalone callers.

        ``guard`` (INFRA-358 correction 07d8cd8b) is evaluated on the
        transaction's own connection BEFORE the compare-and-swap: a
        ``False`` refuses :class:`WriterTransferRefused`, and an exception
        it raises propagates -- either way the transaction rolls back and
        custody never moves. This is how the candidate emitter makes its
        correction-reservation proof atomic with the fable -> sol
        hand-over instead of an unlocked read a withdrawal can overtake.
        """

        with self._database.transaction() as connection:
            if guard is not None and not guard(connection):
                raise WriterTransferRefused(
                    f"writer transfer of lease {lease_id!r} refused: the "
                    "transaction-local guard did not hold"
                )
            self.transfer_writer_in(
                connection,
                lease_id,
                expected_writer_role=expected_writer_role,
                expected_writer_ref=expected_writer_ref,
                to_writer_role=to_writer_role,
                to_writer_ref=to_writer_ref,
                observed_head=observed_head,
                tree_clean=tree_clean,
                submitted_candidate_sha=submitted_candidate_sha,
                clear_submitted_candidate=clear_submitted_candidate,
            )
        return self.get(lease_id)

    def relinquish_writer_in(
        self,
        connection: sqlite3.Connection,
        lease_id: str,
        *,
        expected_writer_generation: int,
        session_id: str,
    ) -> WorktreeLease:
        """Durably relinquish the incumbent FABLE writer's authority
        (INFRA-375 correction f7b36ebc), on the caller's own connection.

        This is the ONE supported way a live Fable session gives up
        write authority over a lease's checkout BEFORE a real exclusion
        proof is required elsewhere (the escalated-recovery fence in
        ``ReviewService.restore_escalated_ci_repair_founder_in``): a
        durable ``worktree.writer_relinquished`` event bound to the
        exact ``lease_id``, the writer generation it fired under, and
        the relinquishing ``session_id`` -- never a bare SQLite row
        update a caller could forge without that identity.

        INFRA-375 correction 558fe7f6 (packet 4): a caller-supplied
        ``session_id`` proves nothing by itself -- it must be the exact
        session the durable ``work_claims -> project_cells ->
        worker_bindings`` chain names as the LIVE development seat
        owner for this lease's ``issue_id``, re-proved on THIS
        connection, inside THIS transaction, immediately before the
        writer CAS below. There is no window between that proof and
        the CAS a concurrent seat rotation (``WorkerBindings.swap_in``)
        or another relinquish could land in: this method's caller
        already holds the ``BEGIN IMMEDIATE`` write lock for the whole
        call, so a competing writer's own ``BEGIN IMMEDIATE`` blocks
        until this one commits or rolls back, then re-reads the fresh
        row. Refused typed ``CleanupBlocked``, zero writes, when no
        active development claim/cell/binding names a live seat at all
        for this issue, or when one does but names a DIFFERENT session
        than ``session_id`` -- a caller can never establish ownership
        merely by asserting a session string.

        A single compare-and-swap on ``(lease_id, writer_role='fable',
        writer_generation=expected_writer_generation)`` moves the
        lease's writer role to ``'relinquished'``, records
        ``session_id`` as ``writer_ref`` (the identity a later fence
        re-proves), and bumps the generation -- ``submitted_candidate_
        sha`` is untouched, since this is not a submission. Every
        refusal raises :class:`CleanupBlocked` and changes nothing:
        the lease is not ``'active'``/``'checkpointed'``, the current
        writer is not ``'fable'`` at all, or it IS ``'fable'`` but at a
        different generation than ``expected_writer_generation``.

        **Idempotent on replay**: when the lease is ALREADY
        ``'relinquished'`` with ``writer_ref == session_id`` at
        ``writer_generation == expected_writer_generation + 1`` --
        exactly the row this same call would have produced -- this
        returns the current row with no new write and no new event,
        rather than refusing a caller that detected the earlier commit
        some other way and retried. A lease already ``'relinquished'``
        under a DIFFERENT identity (a different session, or the wrong
        resulting generation) still refuses: that is a genuine
        mismatch, never a replay of this caller's own call. The live-
        seat proof below runs on EVERY call, replay included -- a
        replay is only ever reachable by the same authenticated
        session that owned the seat when it first committed, never a
        bare row match a foreign session could trigger.
        """

        row = connection.execute(
            "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
        ).fetchone()
        if row is None:
            raise KeyError(lease_id)
        lease = _row_to_lease(row)
        # INFRA-375 correction 558fe7f6 (finding F2): work_claims_active
        # is unique on (issue_id, cell_id, role, child_lane), never on
        # issue_id alone, so two cells can each hold an active
        # development claim for the same issue_id under two different
        # project_keys (or, in principle, two cells of the same
        # project). Filtering by the lease's own project_key and
        # requiring EXACTLY ONE matching row -- never a bare
        # ``fetchone()`` that silently picks whichever row SQLite
        # returns first -- is what makes this proof name a single,
        # unambiguous seat rather than an arbitrary one.
        seat_rows = connection.execute(
            "SELECT wb.session_id AS session_id "
            "FROM work_claims AS wc "
            "JOIN project_cells AS pc ON pc.cell_id = wc.cell_id "
            "JOIN worker_bindings AS wb ON wb.cell_id = wc.cell_id "
            "WHERE wc.project_key = ? AND wc.issue_id = ? "
            "AND wc.role = 'development' AND wc.state = 'active' "
            f"AND pc.lane_role = 'development' AND pc.state IN "
            f"({','.join('?' for _ in LIVE_DEVELOPMENT_CELL_STATES)}) "
            "AND wb.state = 'active'",
            (
                lease.project_key,
                lease.issue_id,
                *LIVE_DEVELOPMENT_CELL_STATES,
            ),
        ).fetchall()
        if not seat_rows:
            raise CleanupBlocked(
                f"issue {lease.issue_id!r} has no live development seat "
                "(an active work_claims -> project_cells -> "
                "worker_bindings chain); relinquish refused"
            )
        if len(seat_rows) > 1:
            raise CleanupBlocked(
                f"issue {lease.issue_id!r} has {len(seat_rows)} live "
                "development seats for project_key "
                f"{lease.project_key!r}; relinquish refused "
                "(ambiguous seat)"
            )
        live_session_id = str(seat_rows[0]["session_id"])
        if live_session_id != session_id:
            raise CleanupBlocked(
                f"session {session_id!r} is not the live development "
                f"seat owner ({live_session_id!r}) for issue "
                f"{lease.issue_id!r}; relinquish refused"
            )
        if (
            canonical_writer_role(lease.writer_role) == RELINQUISHED_WRITER
            and lease.writer_ref == session_id
            and lease.writer_generation == expected_writer_generation + 1
        ):
            return lease
        if lease.state not in ("active", "checkpointed"):
            raise CleanupBlocked(
                f"worktree lease {lease_id} is {lease.state}; relinquishing "
                "the writer requires a live (active or checkpointed) lease"
            )
        if canonical_writer_role(lease.writer_role) != BUILDER_WRITER:
            raise CleanupBlocked(
                f"worktree lease {lease_id} writer is {lease.writer_role!r}, "
                "not fable; relinquish refused"
            )
        if lease.writer_generation != expected_writer_generation:
            raise CleanupBlocked(
                f"worktree lease {lease_id} is writer generation "
                f"{lease.writer_generation}, not the expected "
                f"{expected_writer_generation}; relinquish refused"
            )
        stamp = self._now().isoformat()
        cursor = connection.execute(
            "UPDATE worktree_leases SET writer_role = ?, "
            "writer_ref = ?, writer_generation = writer_generation + 1, "
            "updated_at = ? "
            "WHERE lease_id = ? AND writer_role IN (?, ?) "
            "AND writer_generation = ?",
            (
                minted_writer_role(RELINQUISHED_WRITER),
                session_id,
                stamp,
                lease_id,
                *writer_role_spellings(BUILDER_WRITER),
                expected_writer_generation,
            ),
        )
        if cursor.rowcount != 1:
            raise CleanupBlocked(
                f"worktree lease {lease_id} writer changed concurrently; "
                "relinquish refused"
            )
        self._events.append(
            connection,
            EventInput(
                event_type="worktree.writer_relinquished",
                aggregate_type="worktree_lease",
                aggregate_id=lease_id,
                payload={
                    "session_id": session_id,
                    "from_writer_generation": expected_writer_generation,
                    "to_writer_generation": expected_writer_generation + 1,
                },
            ),
        )
        refreshed = connection.execute(
            "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
        ).fetchone()
        return _row_to_lease(refreshed)

    def relinquish_writer(
        self,
        lease_id: str,
        *,
        expected_writer_generation: int,
        session_id: str,
    ) -> WorktreeLease:
        """Transaction-wrapped :meth:`relinquish_writer_in` for standalone
        callers -- the hermes-command ``relinquish_worktree_writer``
        intent handler (``cli.py``) uses this."""

        with self._database.transaction() as connection:
            return self.relinquish_writer_in(
                connection,
                lease_id,
                expected_writer_generation=expected_writer_generation,
                session_id=session_id,
            )

    def prove_writer(
        self,
        lease_id: str,
        *,
        expected_writer_role: str,
        submitted_candidate_sha: str | None,
        guard: Callable[[sqlite3.Connection], bool] | None = None,
    ) -> WorktreeLease:
        """Prove custody under the write lock WITHOUT moving it (INFRA-358
        correction 07d8cd8b, consolidated boundary).

        The replay of a corrected-candidate submission finds the lease
        already sol-owned for its candidate. An unlocked snapshot saying
        so proves nothing about the instant the emitter goes on to wake
        the Merger: a withdrawal may have returned custody to fable in
        between. This opens ``BEGIN IMMEDIATE``, evaluates ``guard`` on
        that connection exactly as :meth:`transfer_writer` does, then
        re-reads the row and requires ``state = 'active'``, the expected
        writer role and the expected recorded candidate; any disagreement
        raises :class:`WriterTransferRefused`. Nothing is written.
        """

        with self._database.transaction() as connection:
            if guard is not None and not guard(connection):
                raise WriterTransferRefused(
                    f"custody proof of lease {lease_id!r} refused: the "
                    "transaction-local guard did not hold"
                )
            row = connection.execute(
                "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
            ).fetchone()
            if row is None:
                raise KeyError(lease_id)
            if (
                str(row["state"]) != "active"
                or canonical_writer_role(str(row["writer_role"]))
                != canonical_writer_role(expected_writer_role)
                or row["submitted_candidate_sha"] != submitted_candidate_sha
            ):
                raise WriterTransferRefused(
                    f"custody proof of lease {lease_id!r} refused: writer is "
                    f"{row['writer_role']!r} for candidate "
                    f"{row['submitted_candidate_sha']!r} (state {row['state']!r}), "
                    f"not {expected_writer_role!r} for {submitted_candidate_sha!r}"
                )
            return _row_to_lease(row)

    def advance_submitted_candidate_in(
        self,
        connection: sqlite3.Connection,
        lease_id: str,
        *,
        expected_writer_role: str = REVIEWER_WRITER,
        expected_writer_ref: str | None,
        expected_submitted_sha: str,
        final_sha: str,
        observed_head: str,
    ) -> WorktreeLease:
        """Advance the recorded submitted candidate sha (INFRA-312).

        A bounded reviewer fix moves the branch head -- and the durable
        wake/verdict identity coupled to it -- from a submitted
        candidate to a later final sha WITHOUT changing who holds the
        worktree writer lease. This is that one compare-and-set,
        deliberately NOT a custody transfer: ``writer_role``,
        ``writer_ref`` and ``writer_generation`` are read back unchanged
        (the CAS predicate pins the generation so a concurrent writer
        transfer still defeats it), only ``submitted_candidate_sha``
        moves, from ``expected_submitted_sha`` to ``final_sha``, guarded
        by ``observed_head == final_sha`` -- the same shape
        :meth:`transfer_writer_in`'s sol -> fable return uses for its
        own observed-HEAD guard, just proving the NEW identity rather
        than the old one.

        Idempotent: when the lease already records ``final_sha`` under
        the expected writer (role, and ref when supplied), this returns
        the lease unchanged with zero writes -- a crash/retry after a
        committed advance never re-advances and never re-journals.

        Every other refusal raises :class:`CleanupBlocked` and changes
        nothing: the lease is not live (``active``/``checkpointed``);
        it is claimed (the same ``cleanup_owner`` rule
        :meth:`transfer_writer_in` uses, including taking over an
        expired ``checkpoint:`` claim atomically before the CAS below);
        the current writer role or ref does not match what the caller
        expected; the recorded ``submitted_candidate_sha`` is not
        ``expected_submitted_sha``; the observed HEAD does not equal
        ``final_sha``; or the writer changed concurrently underneath
        (the generation- and sha-keyed CAS below affects no row).
        """

        row = connection.execute(
            "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
        ).fetchone()
        if row is None:
            raise KeyError(lease_id)
        lease = _row_to_lease(row)
        if lease.state not in ("active", "checkpointed"):
            raise CleanupBlocked(
                f"worktree lease {lease_id} is {lease.state}; advancing the "
                "submitted candidate requires a live (active or "
                "checkpointed) lease"
            )
        if (
            canonical_writer_role(lease.writer_role)
            == canonical_writer_role(expected_writer_role)
            and (
                expected_writer_ref is None
                or lease.writer_ref == expected_writer_ref
            )
            and lease.submitted_candidate_sha == final_sha
        ):
            return lease
        if lease.cleanup_owner is not None:
            # Sol correction 8577cc63 (mirrored from transfer_writer_in):
            # a live claim refuses outright; an expired ``checkpoint:``
            # claim is superseded atomically in this transaction before
            # the CAS below; an ordinary cleanup claim is never taken
            # over.
            owner = str(lease.cleanup_owner)
            stale_before = (
                self._now() - timedelta(seconds=CHECKPOINT_CLAIM_TTL_SECONDS)
            ).isoformat()
            expired_checkpoint = (
                owner.startswith("checkpoint:")
                and lease.cleanup_claimed_at is not None
                and str(lease.cleanup_claimed_at) < stale_before
            )
            if not expired_checkpoint:
                prefix = owner.split(":", 1)[0]
                raise CleanupBlocked(
                    f"worktree lease {lease_id} is claimed by {prefix}; "
                    "advancing the submitted candidate requires an "
                    "unclaimed lease" + claim_refusal_hint(lease)
                )
            superseded = connection.execute(
                "UPDATE worktree_leases SET cleanup_owner = NULL, "
                "cleanup_claimed_at = NULL, updated_at = ? "
                "WHERE lease_id = ? AND cleanup_owner = ? "
                "AND cleanup_claimed_at < ?",
                (self._now().isoformat(), lease_id, owner, stale_before),
            )
            if superseded.rowcount != 1:
                raise CleanupBlocked(
                    f"worktree lease {lease_id} checkpoint claim changed "
                    "underneath the submitted-candidate advance; retry"
                )
            self._events.append(
                connection,
                EventInput(
                    event_type="worktree.checkpoint_claim_expired",
                    aggregate_type="worktree_lease",
                    aggregate_id=lease_id,
                    payload={"superseded_by": "submitted_candidate_advance"},
                ),
            )
        if canonical_writer_role(lease.writer_role) != canonical_writer_role(
            expected_writer_role
        ):
            raise CleanupBlocked(
                f"worktree lease {lease_id} writer is "
                f"{lease.writer_role!r}, not the expected "
                f"{expected_writer_role!r}"
            )
        if (
            expected_writer_ref is not None
            and lease.writer_ref != expected_writer_ref
        ):
            raise CleanupBlocked(
                f"worktree lease {lease_id} writer ref is "
                f"{lease.writer_ref!r}, not the expected "
                f"{expected_writer_ref!r}"
            )
        if lease.submitted_candidate_sha != expected_submitted_sha:
            raise CleanupBlocked(
                f"worktree lease {lease_id} submitted candidate sha is "
                f"{lease.submitted_candidate_sha!r}, not the expected "
                f"{expected_submitted_sha!r}"
            )
        if observed_head != final_sha:
            raise CleanupBlocked(
                f"worktree lease {lease_id} submitted-candidate advance "
                "requires the observed HEAD to equal the final sha"
            )
        stamp = self._now().isoformat()
        cursor = connection.execute(
            "UPDATE worktree_leases SET submitted_candidate_sha = ?, "
            "updated_at = ? "
            "WHERE lease_id = ? AND writer_role IN (?, ?) "
            "AND writer_generation = ? "
            "AND submitted_candidate_sha = ?",
            (
                final_sha,
                stamp,
                lease_id,
                *writer_role_spellings(lease.writer_role),
                lease.writer_generation,
                expected_submitted_sha,
            ),
        )
        if cursor.rowcount != 1:
            raise CleanupBlocked(
                f"worktree lease {lease_id} changed concurrently; "
                "submitted-candidate advance refused"
            )
        self._events.append(
            connection,
            EventInput(
                event_type="worktree.submitted_candidate_advanced",
                aggregate_type="worktree_lease",
                aggregate_id=lease_id,
                payload={
                    # Sol correction cfa06077 packet 3: the lease's own
                    # durable scope, recorded in the SAME atomic event,
                    # so a project/issue-scoped reader can tell whose
                    # ``submitted_candidate_sha`` just advanced without
                    # re-resolving a ``lease_id`` that names neither.
                    "project_key": lease.project_key,
                    "issue_id": lease.issue_id,
                    "from_submitted_candidate_sha": expected_submitted_sha,
                    "to_submitted_candidate_sha": final_sha,
                    "writer_role": lease.writer_role,
                    "writer_ref": lease.writer_ref,
                    "writer_generation": lease.writer_generation,
                },
            ),
        )
        refreshed = connection.execute(
            "SELECT * FROM worktree_leases WHERE lease_id = ?", (lease_id,)
        ).fetchone()
        return _row_to_lease(refreshed)

    def advance_submitted_candidate(
        self,
        lease_id: str,
        *,
        expected_writer_role: str = REVIEWER_WRITER,
        expected_writer_ref: str | None,
        expected_submitted_sha: str,
        final_sha: str,
        observed_head: str,
    ) -> WorktreeLease:
        """Transaction-wrapped ``advance_submitted_candidate_in``."""

        with self._database.transaction() as connection:
            self.advance_submitted_candidate_in(
                connection,
                lease_id,
                expected_writer_role=expected_writer_role,
                expected_writer_ref=expected_writer_ref,
                expected_submitted_sha=expected_submitted_sha,
                final_sha=final_sha,
                observed_head=observed_head,
            )
        return self.get(lease_id)

    def inventory(
        self,
        *,
        custodian: WorktreeCustodian | None = None,
        git_worktrees: Sequence[str] = (),
        project_key: str | None = None,
        measure_size: bool = False,
        include_foreign: bool = False,
        now: Callable[[], datetime] | None = None,
    ) -> tuple[ArtifactObservation, ...]:
        """A read-only inventory of every worktree artifact this store
        knows about (INFRA-298 slice B1; exact ownership fixed in W1,
        P3).

        Strictly read-only: the whole pass runs inside one
        :meth:`hermes_orchestrator.db.Database.read_snapshot`, so every
        constituent read -- EVERY project's lease rows, EVERY
        nonterminal packet row, every custody check -- shares one
        committed cut, no writer lock is taken (a concurrent B2 writer
        on ``runtime.py`` is never blocked), and nothing is ever
        journaled -- this is inventory, never cleanup, deletion,
        migration or a resource-policy change.

        One :class:`ArtifactObservation` per ``worktree_leases`` row
        scoped to ``project_key`` (``None`` scopes to every project) --
        EVERY state, including already-'reclaimed' rows, never filtered
        to only-live leases -- plus one more observation per path in
        ``git_worktrees`` (the caller's own ``GitPort.worktree_list``
        output) that no IN-SCOPE lease row names.

        P3 (Merger correction 4910ab66): exact path ownership is
        resolved against EVERY lease row on this one snapshot cut,
        BEFORE the caller's ``project_key`` filters the OUTPUT -- never
        against the already-scoped rows. A ``git_worktrees`` path
        durably leased to a DIFFERENT project is never synthesized as
        the caller's own 'untracked' artifact: by default it is simply
        omitted from a scoped result, and only when the caller passes
        ``include_foreign=True`` is it emitted at all, under its exact
        OWNER's ``project_key`` and ``lease_id`` with the synthetic
        ``state='foreign_project_lease'`` marker -- never the caller's
        project, never 'untracked'. An unscoped inventory
        (``project_key=None``) already sees every exact lease identity
        once, so this branch never fires for it.

        ``pending_packets`` counts every ``subagent_packets`` row in the
        shared nonterminal vocabulary (:data:`_PACKET_NONTERMINAL_STATES`
        -- 'planned', 'reserved', 'returned'; the terminal 'accepted',
        'rejected' and 'failed' rows are excluded) naming the exact
        path, grouped once and shared by every observation naming that
        path. ``review_pending`` reuses the existing INFRA-361
        :func:`hermes_orchestrator.review_custody.active_review_custody_in`
        predicate per ``(project_key, issue_id)`` pair (cached so a
        repeated issue across leases -- e.g. one reclaimed row and one
        live row for the same issue -- is only checked once); ``None``
        for an 'untracked' observation, which has no issue to check.

        ``dirty``/``exists``/``symlink``/``path_reuse`` come from
        :meth:`WorktreeCustodian.observe` when ``custodian`` is
        supplied; without one, ``exists``/``symlink`` are still read
        directly off the filesystem via the same non-following
        lstat-based check :meth:`WorktreeCustodian.observe` uses (no
        git call needed), ``path_reuse`` stays ``False`` (identity is
        never proven without a custodian), and ``dirty`` stays ``None``
        -- "not inspected" is an explicit fact, never a guess.
        ``size_bytes`` is measured only when ``measure_size=True`` (see
        :func:`_measure_worktree_size`).
        """

        clock = now or self._now
        observed_at = clock().isoformat()
        with self._database.read_snapshot() as snapshot:
            # P3: read EVERY project's lease rows on this one cut, before
            # any project scoping is applied to the OUTPUT below.
            all_lease_rows = snapshot.execute(
                "SELECT * FROM worktree_leases ORDER BY acquired_at ASC, rowid ASC"
            ).fetchall()
            all_leases = [_row_to_lease(row) for row in all_lease_rows]
            # Exact-path global ownership: the durable owner (if any) of
            # every path this snapshot knows about, regardless of which
            # project the caller asked about.
            owner_by_path: dict[str, WorktreeLease] = {
                lease.path: lease for lease in all_leases
            }

            if project_key is None:
                observed_leases = all_leases
            else:
                observed_leases = [
                    lease for lease in all_leases if lease.project_key == project_key
                ]

            placeholders = ",".join("?" for _ in _PACKET_NONTERMINAL_STATES)
            pending_by_path: dict[str, int] = {}
            for row in snapshot.execute(
                "SELECT worktree, count(*) AS n FROM subagent_packets "
                f"WHERE state IN ({placeholders}) GROUP BY worktree",
                _PACKET_NONTERMINAL_STATES,
            ).fetchall():
                pending_by_path[str(row["worktree"])] = int(row["n"])

            custody_cache: dict[tuple[str, str], bool] = {}

            def review_pending_for(owner_project: str, issue_id: str) -> bool:
                key = (owner_project, issue_id)
                if key not in custody_cache:
                    custody_cache[key] = (
                        active_review_custody_in(
                            snapshot, project_key=owner_project, issue_id=issue_id
                        )
                        is not None
                    )
                return custody_cache[key]

            def observe(
                path: Path, repo_path: Path | None
            ) -> tuple[bool | None, bool | None, bool, bool]:
                if custodian is not None:
                    return custodian.observe(path, repo_path=repo_path)
                lexists, symlink = _lstat_entry_and_ancestors(path)
                return (lexists, None, symlink, False)

            def observation_for_lease(
                lease: WorktreeLease, *, state_override: str | None = None
            ) -> ArtifactObservation:
                path = Path(lease.path)
                exists, dirty, symlink, path_reuse = observe(
                    path, Path(lease.repo_path)
                )
                return ArtifactObservation(
                    artifact_class="worktree",
                    path=lease.path,
                    lease_id=lease.lease_id,
                    project_key=lease.project_key,
                    issue_id=lease.issue_id,
                    branch=lease.branch,
                    state=state_override if state_override is not None else lease.state,
                    writer_role=lease.writer_role,
                    writer_ref=lease.writer_ref,
                    submitted_candidate_sha=lease.submitted_candidate_sha,
                    cleanup_owner=lease.cleanup_owner,
                    checkpointed=lease.checkpoint_id is not None,
                    remote_verified=_lease_remote_verified(lease),
                    dirty=dirty,
                    symlink=symlink,
                    path_reuse=path_reuse,
                    exists=exists,
                    size_bytes=(
                        _measure_worktree_size(path) if measure_size else None
                    ),
                    pending_packets=pending_by_path.get(lease.path, 0),
                    review_pending=review_pending_for(
                        lease.project_key, lease.issue_id
                    ),
                    observed_at=observed_at,
                )

            observations: list[ArtifactObservation] = []
            named_paths: set[str] = set()
            for lease in observed_leases:
                named_paths.add(lease.path)
                observations.append(observation_for_lease(lease))

            for candidate_path in git_worktrees:
                if candidate_path in named_paths:
                    continue
                owner = owner_by_path.get(candidate_path)
                if owner is not None:
                    # P3: durably leased to a project OUTSIDE this
                    # scoped result (an in-scope owner would already be
                    # in ``named_paths`` above) -- never synthesized as
                    # the caller's own 'untracked' artifact.
                    if not include_foreign:
                        continue
                    observations.append(
                        observation_for_lease(
                            owner, state_override="foreign_project_lease"
                        )
                    )
                    continue
                path = Path(candidate_path)
                exists, dirty, symlink, path_reuse = observe(path, None)
                observations.append(
                    ArtifactObservation(
                        artifact_class="worktree",
                        path=candidate_path,
                        lease_id=None,
                        project_key=project_key,
                        issue_id=None,
                        branch=None,
                        state="untracked",
                        writer_role=None,
                        writer_ref=None,
                        submitted_candidate_sha=None,
                        cleanup_owner=None,
                        checkpointed=None,
                        remote_verified=None,
                        dirty=dirty,
                        symlink=symlink,
                        path_reuse=path_reuse,
                        exists=exists,
                        size_bytes=(
                            _measure_worktree_size(path) if measure_size else None
                        ),
                        pending_packets=pending_by_path.get(candidate_path, 0),
                        review_pending=None,
                        observed_at=observed_at,
                    )
                )
        return tuple(observations)


def _lease_remote_verified(lease: WorktreeLease) -> bool:
    """Whether ``lease``'s ``verified_*`` columns durably match its
    current checkpoint (the same identity :meth:`WorktreeCustodian.
    _resolve_durable_proof` requires). Factored out of
    :meth:`WorktreeLeases.inventory` (INFRA-298 slice W1, P3) so it can
    be reused for both an in-scope lease row and a foreign-project
    lease's observation.
    """

    return bool(
        lease.checkpoint_id is not None
        and lease.remote_verified_at is not None
        and lease.verified_sha == lease.checkpoint_sha
        and lease.verified_checkpoint_id == lease.checkpoint_id
        and lease.verified_remote == lease.remote
        and lease.verified_branch == lease.branch
    )


def _path_components(path: Path) -> tuple[Path, ...]:
    """Every filesystem component of ``path`` from its root down to the
    leaf, inclusive, WITHOUT resolving any symlink (INFRA-298 slice W1,
    P4) -- e.g. ``/a/b/c`` -> ``(Path('/'), Path('/a'), Path('/a/b'),
    Path('/a/b/c'))``. Deliberately ``os.path.normpath``-based, never
    :meth:`Path.resolve`, which would follow the very symlinks this
    check exists to detect.
    """

    absolute = path if path.is_absolute() else Path.cwd() / path
    normalized = os.path.normpath(str(absolute))
    parts = Path(normalized).parts
    components: list[Path] = [Path(parts[0])]
    for part in parts[1:]:
        components.append(components[-1] / part)
    return tuple(components)


def _lstat_entry_and_ancestors(path: Path) -> tuple[bool | None, bool]:
    """``(lexists, symlink)`` for ``path`` (INFRA-298 slice W1, P4;
    corrected in Merger correction 10d9a51d).

    ``lexists`` reflects the directory ENTRY itself, never the symlink
    TARGET -- :func:`os.path.exists`/:meth:`Path.exists` follow symlinks
    and so conflate "entry gone" with "target unreachable"; a reclaimed
    lease's leftover DANGLING symlink is therefore ``lexists=True``
    (the entry is still there), not silently reported as fully gone.
    ``lexists`` is ``None`` -- existence genuinely UNKNOWN, never
    guessed -- whenever an ancestor symlink short-circuits this check
    (see below): the leaf was never inspected at all in that case.

    ``symlink`` is ``True`` the moment the leaf OR ANY ANCESTOR
    component is itself a symlink -- :meth:`Path.is_symlink` alone only
    inspects the leaf and misses a symlinked ancestor directory (a
    replacement worktree materialized underneath a symlinked parent
    would otherwise pass through this check unnoticed).

    Correction 10d9a51d (P1): a symlinked ancestor STOPS this check
    immediately -- the leaf is NEVER ``lstat``'d in that case, not even
    to merely learn whether it exists. The previous version detected
    the symlinked ancestor, ``break``'d out of the ancestor loop, but
    then fell through to ``os.lstat(leaf)`` regardless -- and ``lstat``
    on the leaf still means the OS must physically traverse every
    INTERMEDIATE path component to get there (only the FINAL component
    is not followed), so that fall-through silently touched whatever
    the symlinked ancestor actually points to. A leaf beneath a
    symlinked ancestor is therefore never touched at all now, and its
    existence is reported ``None`` (unknown), not inferred from a read
    that should never have happened.
    """

    components = _path_components(path)
    # Ancestors are checked FIRST: a symlinked ancestor means nothing
    # beneath it -- including the leaf's own existence -- may be
    # observed at all, so this returns IMMEDIATELY, before any attempt
    # to reach the leaf.
    for ancestor in components[:-1]:
        try:
            ancestor_stat = os.lstat(ancestor)
        except OSError:
            # A genuinely missing (non-symlink) ancestor: nothing
            # further down this chain, including the leaf, can exist
            # either -- the leaf's own lstat below raises identically,
            # without ever crossing anything unproven.
            break
        if stat.S_ISLNK(ancestor_stat.st_mode):
            return (None, True)
    leaf = components[-1]
    try:
        leaf_stat = os.lstat(leaf)
    except OSError:
        return (False, False)
    return (True, stat.S_ISLNK(leaf_stat.st_mode))


#: Environment overlay for every raw, read-only git evidence subprocess
#: this module runs directly (INFRA-298 slice W1, P4): ``GIT_OPTIONAL_
#: LOCKS=0`` stops git from taking the index lock or writing a refreshed
#: index as a side effect of a read (the documented mechanism -- see
#: git(1) -- behind ``--no-optional-locks``, applied here as a belt-and-
#: braces pair), and ``GIT_CONFIG_NOSYSTEM=1`` keeps a shared machine-
#: wide gitconfig from influencing what is meant to be a pure evidence
#: read.
def _git_evidence_env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


@dataclass(frozen=True, slots=True)
class GitEvidenceResult:
    """One completed read-only git evidence subprocess (INFRA-298 slice
    W1, correction 12af188c P3)."""

    returncode: int
    stdout: str
    stderr: str


class GitEvidenceRunner(Protocol):
    """Execution boundary for the git evidence subprocesses this module
    runs directly, never through :class:`GitPort` (correction 12af188c
    P3). Every call carries its OWN ``env`` argument -- never process-
    global state -- so two overlapping calls can never observe or leak
    each other's environment overlay. Tests inject a fake implementation
    (e.g. to synchronize overlapping calls with a
    :class:`threading.Barrier` and assert each one's own ``env``)."""

    def run(
        self, args: tuple[str, ...], cwd: Path, *, env: Mapping[str, str]
    ) -> GitEvidenceResult: ...


class _SubprocessGitEvidenceRunner:
    """The real implementation: one bounded ``subprocess.run`` per call,
    no shell, and the caller's ``env`` passed through verbatim -- never
    ``os.environ`` read or written here."""

    def run(
        self, args: tuple[str, ...], cwd: Path, *, env: Mapping[str, str]
    ) -> GitEvidenceResult:
        try:
            completed = subprocess.run(
                args,
                cwd=cwd,
                env=dict(env),
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return GitEvidenceResult(returncode=1, stdout="", stderr="")
        return GitEvidenceResult(
            completed.returncode, completed.stdout, completed.stderr
        )


def _git_show_toplevel(path: Path) -> str | None:
    """A read-only, lock-free ``git rev-parse --show-toplevel`` probe
    for ``path`` (INFRA-298 slice W1, P4), run directly via
    :mod:`subprocess` rather than through :class:`GitPort`: the port is
    a caller-supplied double in tests, and its real implementation
    (:class:`hermes_orchestrator.git.WorktreeGit`) has no method for
    this probe at all -- see the P4 report for the exact
    :mod:`hermes_orchestrator.git` addition that would let this move
    behind the port. ``None`` on any failure -- no repository, a
    timeout, a missing git binary, or any other error -- never raised
    into inventory; a mismatch is exactly as safe a default as a proven
    one, since the caller treats "unknown" and "proven foreign" the
    same way (identity UNKNOWN).
    """

    try:
        result = subprocess.run(
            (
                "git",
                "--no-optional-locks",
                "-C",
                str(path),
                "rev-parse",
                "--show-toplevel",
            ),
            capture_output=True,
            text=True,
            timeout=10.0,
            env=_git_evidence_env(),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    toplevel = result.stdout.strip()
    return toplevel or None


#: How many of the processes using a checkout the refusal names before it
#: stops listing them. Enough to recognise what is running, short enough
#: that the message stays one readable line.
_LIVE_PROCESS_REPORT_LIMIT = 5

#: How much of one process's command line the refusal shows.
_LIVE_PROCESS_COMMAND_LIMIT = 80

#: The existing command that re-lists whatever still holds a checkout and
#: retries the cleanup: ``hermes-command`` (argparse, ``--json``) with the
#: ``request_cleanup`` intent, whose only other field is the project key.
#: It runs :meth:`WorktreeCustodian.reclaim_completed`, which reports this
#: very message in its ``skipped`` detail -- so the refusal names a
#: command that shows the same facts again rather than a new surface.
LIVE_PROCESS_LISTING_COMMAND = command_names.render(
    "hermes-command",
    "--json",
    '\'{"intent": "request_cleanup", "project_key": "<project>"}\'',
)

#: The supported way out of a live-process defer. Named in every refusal
#: this check raises, so the message always carries its own clearing
#: action (operator rule: every fail-closed state has a clearing command
#: an agent can RUN). Where the pids are known the refusal also spells
#: out the concrete ``kill`` for exactly those pids.
LIVE_PROCESS_CLEARING_ACTION = (
    "stop those processes or wait for them to exit, then rerun the cleanup "
    f"({LIVE_PROCESS_LISTING_COMMAND}), which re-lists whatever still "
    "holds the checkout"
)

#: The typed refusal reason the strict, sanitized reclaim path reports for
#: a checkout something is still running out of.
LIVE_PROCESS_REASON = "live_process"


@dataclass(frozen=True)
class SeatHolder:
    """A pid the harness itself BOUND -- a seat, or a process it holds a
    lease on -- as a live-process refusal has to name it (INFRA-432
    correction 4f3c7412).

    ``kill`` is the right suggestion for a stray shell nobody registered.
    It is the wrong suggestion for this harness's own lead, its sidecar
    or a leased worker: those have supported release paths, and a
    refusal that prints ``kill <that pid>`` is telling an agent to take
    down a seat the harness is responsible for. Evidence from the live
    process table: the refusal read ``kill 819 872 1143 1380 44023``,
    where 1143 was the live lead and 1380 its sidecar.
    """

    #: How the holder is named: what it IS, not what to do about it.
    seat: str
    #: The supported way to clear it -- a command that exists, or a
    #: plain statement of the boundary when no command clears it.
    release: str


#: Reads ``pid -> SeatHolder`` for every seat this harness has bound.
#: Injected, because :class:`WorktreeCustodian` holds no database of its
#: own; :func:`channel_registration_seats` is the production reader and
#: is wired in at the two places the custodian is constructed.
SeatBindingsPort = Callable[[], Mapping[int, SeatHolder]]


def channel_registration_seats(database: Database) -> dict[int, SeatHolder]:
    """Every pid an ACTIVE channel registration binds, as a seat.

    ``channel_registrations`` is the one place this codebase records a
    seat BY PID: ``seat_pid`` is the role-owning ``claude`` root and
    ``peer_pid`` is the sidecar process that registered on its behalf
    (migration 0072). Both are the pids the live evidence caught the
    refusal offering to ``kill``.

    Read-only and best-effort by construction: a missing column or an
    unreadable database raises, and the caller treats that as "cannot
    classify" -- which withholds the ``kill`` suffix rather than
    inventing one.
    """

    from hermes_orchestrator.reviewer_seats import REVIEWER_SEAT_CELL_PREFIX

    rows = database.execute(
        "SELECT cell_id, session_id, project_key, generation, seat_pid, "
        "peer_pid FROM channel_registrations WHERE state = 'active'"
    ).fetchall()
    holders: dict[int, SeatHolder] = {}
    for row in rows:
        cell_id = str(row["cell_id"])
        session_id = str(row["session_id"])
        project_key = str(row["project_key"])
        generation = row["generation"]
        if str(cell_id).startswith(REVIEWER_SEAT_CELL_PREFIX):
            release = command_names.render(
                "reviewer-seat",
                "rotate",
                f"--project {project_key} --session {session_id}",
                f"--expected-generation {generation}",
            )
        else:
            release = command_names.render("rotate-lead", f"--cell {cell_id}")
        for pid, what in ((row["seat_pid"], "seat"), (row["peer_pid"], "sidecar")):
            if pid is None:
                continue
            holders[int(pid)] = SeatHolder(
                seat=(
                    f"the registered {what} of cell {cell_id!r} "
                    f"session {session_id!r}"
                ),
                release=(
                    f"rotate that seat (`{release}`) rather than killing it"
                ),
            )
    return holders


def _with_seat_ancestors(
    holders: Mapping[int, SeatHolder], table: Sequence[Any]
) -> dict[int, SeatHolder]:
    """``holders`` plus every live ANCESTOR of each bound pid (INFRA-465).

    INFRA-432 kept a registered seat's own pid out of the ``kill`` line,
    but not its parent shell or the wrapper shim between that shell and
    the seat: killing either takes the seat down with it. The whole
    ``ppid`` chain in ``table`` (the same listing the gate matched) is
    walked, not just up to the surface -- nothing above a seat is ever a
    safe ``kill``, so excluding more is the safe direction. A pid already
    bound in its own right keeps its own rendering.
    """

    parents = {
        int(candidate.pid): int(ppid)
        for candidate in table
        if (ppid := getattr(candidate, "ppid", None))
    }
    extended = dict(holders)
    for pid, holder in holders.items():
        seen = {pid}
        current = parents.get(pid)
        while current and current not in seen:
            seen.add(current)
            extended.setdefault(
                current,
                SeatHolder(
                    seat=f"an ancestor of pid {pid}, {holder.seat}",
                    release=holder.release,
                ),
            )
            current = parents.get(current)
    return extended


def _default_process_candidates() -> tuple[ProcessCandidate, ...]:
    """The production process listing: the psutil scan
    :mod:`hermes_orchestrator.process_identity` already performs for seat
    identity, reused verbatim. Each candidate carries ``pid``, ``argv``,
    ``cwd`` and ``executable``, which is everything this check needs --
    no new dependency, no ``lsof``, no extra subprocess."""

    from hermes_orchestrator.process_identity import default_processes

    return tuple(default_processes())


def _command_summary(candidate: ProcessCandidate) -> str:
    """One short, printable command for ``candidate``."""

    argv = tuple(str(token) for token in candidate.argv)
    command = " ".join(argv) if argv else str(candidate.executable or "?")
    command = " ".join(command.split())
    if len(command) > _LIVE_PROCESS_COMMAND_LIMIT:
        command = command[: _LIVE_PROCESS_COMMAND_LIMIT - 1] + "\u2026"
    return command


def _resolved(value: str | Path) -> Path:
    try:
        return Path(value).resolve()
    except OSError:
        return Path(value)


def _resolved_container(value: str | Path) -> Path:
    """``value`` with everything ABOVE its last component resolved, and
    that last component left exactly as written (INFRA-432 correction
    4f3c7412).

    A venv's ``bin/python`` is a SYMLINK to the interpreter it was built
    from -- on this host every worktree venv points at
    ``/opt/homebrew/opt/python@3.13/bin/python3.13`` -- so
    :func:`_resolved` on ``<checkout>/.venv/bin/python`` lands outside
    the checkout and the checkout's own interpreter stops looking like
    the checkout's. Resolving only the DIRECTORY keeps the normalisation
    that matters (``/tmp`` -> ``/private/tmp``, ``/var`` ->
    ``/private/var``, a relocated worktree root) while refusing to follow
    the one link that hides the answer.
    """

    raw = Path(value)
    parent = raw.parent
    if parent == raw:  # "/" or a bare, unqualified name
        return _resolved(raw)
    return _resolved(parent) / raw.name


def _unresolved_locations(
    candidate: ProcessCandidate,
) -> tuple[str, ...]:
    """The paths that still name ``candidate``'s interpreter as it was
    WRITTEN, before the OS resolved it.

    Needed because the two obvious observations are already resolved by
    the time anything can read them:

    * ``psutil.Process.exe()`` reads the kernel's resolved executable.
    * ``cmdline()[0]`` is not a substitute on macOS: a framework CPython
      RE-EXECS itself into
      ``Python.framework/.../Python.app/Contents/MacOS/Python`` and
      rewrites its own argv, so a process started as
      ``<checkout>/.venv/bin/python`` reports the framework binary in
      argv[0] too (measured on this host).

    ``venv_launcher`` (``__PYVENV_LAUNCHER__``/``VIRTUAL_ENV``, captured
    by the scan) survives that re-exec and still names
    ``<checkout>/.venv/bin/python``. ``argv[0]`` is kept alongside it
    because it is free and it IS the unresolved path on platforms with
    no re-exec, and for any non-python binary launched through a link
    inside the checkout.
    """

    argv0 = candidate.argv[0] if candidate.argv else None
    return tuple(
        value
        # Plain attribute access, like the rest of this check: a renamed
        # field must raise, never quietly yield "nothing is using this
        # checkout".
        for value in (argv0, candidate.venv_launcher)
        # A relative argv[0] resolves against the process's own cwd,
        # which the cwd half already covers; only an absolute path is
        # evidence on its own.
        if value and Path(value).is_absolute()
    )


def processes_using_checkout(
    path: Path, candidates: Sequence[ProcessCandidate]
) -> tuple[tuple[int, str], ...]:
    """``(pid, command)`` for every candidate live process USING ``path``.

    "Using" is one simple, cheap rule: the process's own executable path
    or its current working directory lies inside ``path``. Both are
    compared as PATH COMPONENTS (``Path.is_relative_to``), never as
    string prefixes, so a sibling checkout whose name merely starts with
    this one's (``...-INFRA-38`` beside ``...-INFRA-388``) is never
    mistaken for it.

    The ``.venv/bin/python`` case the INFRA-432 incident was about is the
    executable half: six test runners were executing
    ``<worktree>/.venv/bin/python`` when the checkout was removed under
    them, and every later run failed with "no such file or directory".
    That half only works if the venv python is still recognisable as the
    checkout's, and a venv python is a SYMLINK: fully resolving it lands
    on the Homebrew framework binary, outside every checkout, so the
    incident's own shape went undetected whenever the process's cwd was
    elsewhere (correction 4f3c7412). Hence
    :func:`_unresolved_locations`, compared through
    :func:`_resolved_container`, which resolves the directory but not the
    link.

    The CHECKING process itself is excluded: "stop those processes or
    wait for them to exit" is not an action a process can take against
    its own pid. Only its own pid -- the custodian's git subprocesses
    are synchronous children that have already exited by the time this
    runs, and any other descendant that is still running out of the
    checkout is a real reason to defer.
    """

    root = _resolved(path)
    own_pid = os.getpid()
    found: dict[int, str] = {}
    for candidate in candidates:
        if int(candidate.pid) == own_pid:
            continue
        resolved_locations = (candidate.executable, candidate.cwd)
        hit = any(
            location and _resolved(location).is_relative_to(root)
            for location in resolved_locations
        ) or any(
            _resolved_container(location).is_relative_to(root)
            for location in _unresolved_locations(candidate)
        )
        if hit:
            found[int(candidate.pid)] = _command_summary(candidate)
    return tuple(sorted(found.items()))


class WorktreeCustodian:
    """Checkpoint, prove, and only then reclaim one leased worktree."""

    def __init__(
        self,
        leases: WorktreeLeases,
        registry: RegistryPort,
        git: GitPort,
        *,
        now: Callable[[], datetime] | None = None,
        ids: Callable[[], str] | None = None,
        max_proof_age_seconds: float = 900.0,
        cleanup_claim_ttl_seconds: float = 900.0,
        evidence_runner: GitEvidenceRunner | None = None,
        recovery_archive: RecoveryArchivePort | None = None,
        sleep: Callable[[float], None] | None = None,
        processes: Callable[[], Sequence[Any]] | None = None,
        seat_bindings: SeatBindingsPort | None = None,
    ) -> None:
        if max_proof_age_seconds <= 0:
            raise ValueError("max_proof_age_seconds must be positive")
        if cleanup_claim_ttl_seconds <= 0:
            raise ValueError("cleanup_claim_ttl_seconds must be positive")
        self._leases = leases
        self._registry = registry
        self._git = git
        self._now = now or (lambda: datetime.now(UTC))
        self._ids = ids or (lambda: uuid.uuid4().hex)
        self._max_proof_age = max_proof_age_seconds
        self._cleanup_claim_ttl = cleanup_claim_ttl_seconds
        #: The read-only dirty-status probe's execution boundary
        #: (correction 12af188c P3) -- defaults to the real subprocess
        #: runner; a test injects a fake to observe per-call ``env``
        #: under concurrency. Never :attr:`_git`: the production
        #: :class:`hermes_orchestrator.git.WorktreeGit` cannot accept a
        #: per-call environment override (see :meth:`_read_only_dirty`),
        #: so this probe is never routed through the injected
        #: :class:`GitPort` at all.
        self._evidence_runner = evidence_runner or _SubprocessGitEvidenceRunner()
        #: INFRA-386: the recovery-archive boundary (``worktree_recovery``
        #: implements it with ``git bundle``); ``None`` means a dirty or
        #: unretained checkout is deferred ``archive_unavailable`` rather
        #: than removed. ``sleep`` is the lock-retry pause, injectable so
        #: tests never wait.
        self._recovery_archive = recovery_archive
        self._sleep = sleep or time.sleep
        #: INFRA-432: the live process listing the pre-removal check
        #: reads. Defaults to the psutil scan
        #: ``process_identity.default_processes`` already performs
        #: elsewhere; a test injects a fake lister.
        self._processes = processes or _default_process_candidates
        #: INFRA-432 correction 4f3c7412: ``pid -> SeatHolder`` for the
        #: seats this harness bound, so a live-process refusal never
        #: offers ``kill`` for one of them. ``None`` means the only
        #: binding surface consulted is the process-lease registry the
        #: custodian already holds -- production wires
        #: :func:`channel_registration_seats` on top of it.
        self._seat_bindings = seat_bindings

    @property
    def recovery_archive(self) -> RecoveryArchivePort | None:
        """The archive port this custodian was wired with (INFRA-585).

        Read-only. The untracked and unregistered cleanup sweeps archive
        a dirty nominated checkout through the SAME port the leased
        removal path uses, so there is one archive root and one receipt
        format for every forced removal the harness performs.
        """

        return self._recovery_archive

    def inspect(self, path: Path) -> WorktreeInspection:
        status = self._git.status_of(path)
        return WorktreeInspection(
            path=str(path),
            branch=self._git.branch(path),
            head_sha=self._git.head_sha(path),
            modified=status.modified,
            untracked=status.untracked,
            ahead=self._git.ahead(path),
            process_lease_ids=tuple(
                lease.lease_id for lease in self._bound_processes(path)
            ),
        )

    def observe(
        self, path: Path, *, repo_path: Path | None = None
    ) -> tuple[bool | None, bool | None, bool, bool]:
        """``(exists, dirty-or-None, is_symlink, path_reuse)`` for
        ``path`` (INFRA-298 slice B1; exact-identity proof added in W1,
        P4), used by :meth:`WorktreeLeases.inventory`.

        Strictly read-only. Evaluated in order, each step only reached
        when the one before it did not already decide:

        1. **Non-following existence/symlink proof** -- every path
           component from the filesystem root down to the leaf is
           ``lstat``'d (:func:`_lstat_entry_and_ancestors`), never
           following a symlink. A SYMLINKED ANCESTOR short-circuits
           immediately, before the leaf is ever touched:
           ``(None, None, True, False)`` -- both ``exists`` and
           ``dirty`` are UNKNOWN, never guessed, and no git call is
           made at all (correction 10d9a51d, P1). A leaf that is
           itself a symlink (no ancestor was) IS safely inspected --
           the OS never follows the FINAL component of an ``lstat`` --
           and returns ``(True, None, True, False)``. A leaf that does
           not durably exist (neither case above applied) returns
           ``(False, None, False, False)``.
        2. **Exact-root proof** -- a read-only
           ``git -C <path> rev-parse --show-toplevel``
           (:func:`_git_show_toplevel`, run directly via ``subprocess``
           rather than through :class:`GitPort`, which has no such probe
           -- see :func:`_git_show_toplevel`'s own docstring) must
           return exactly ``path`` itself (compared via
           :func:`os.path.normpath` on both sides
           -- realpath-free, since symlinks were already ruled out
           above). A missing/failed probe or a mismatched toplevel (a
           plain directory nested inside another repository, a foreign
           repository entirely) means the rest of this observation
           cannot be trusted to describe the leased artifact at all:
           ``(True, None, False, True)`` -- identity UNKNOWN, reason
           ``'path_reuse'``.
        3. **Registered-worktree proof** -- when ``repo_path`` (the
           lease's own ``repo_path``) is known, the proven root must
           also appear in ``GitPort.worktree_list(repo_path)`` of that
           registered repository. Absent -> the same identity-UNKNOWN
           result as step 2.
        4. **Status, only now** -- :meth:`_read_only_dirty` runs a
           direct, read-only ``git status`` probe (never through
           :class:`GitPort`) with index refresh/locking disabled via a
           per-call ``env=`` argument (see that method), never writing
           an index lock and never touching process-global
           ``os.environ``. A probe failure here still reports
           ``dirty=None`` rather than raising.
        """

        lexists, symlink = _lstat_entry_and_ancestors(path)
        if symlink:
            return (lexists, None, True, False)
        if not lexists:
            return (False, None, False, False)

        normalized_path = os.path.normpath(str(path))
        toplevel = _git_show_toplevel(path)
        if toplevel is None or os.path.normpath(toplevel) != normalized_path:
            return (True, None, False, True)

        if repo_path is not None:
            try:
                known_worktrees = self._git.worktree_list(repo_path)
            except Exception:
                return (True, None, False, True)
            normalized_known = {
                os.path.normpath(entry) for entry in known_worktrees
            }
            if normalized_path not in normalized_known:
                return (True, None, False, True)

        return (True, self._read_only_dirty(path), False, False)

    def _read_only_dirty(self, path: Path) -> bool | None:
        """A read-only, lock-free ``git status`` probe for ``path``
        (INFRA-298 slice W1; corrected in 12af188c P3).

        Run directly via :attr:`_evidence_runner`, never through
        :class:`GitPort`/:attr:`_git`: an earlier version of this method
        disabled index locking by mutating PROCESS-GLOBAL
        ``os.environ`` around the injected port's ``status_of`` call,
        restoring it afterwards -- but two overlapping calls from an
        initially unset environment race that shared mutable state (the
        second observes the first's overlay mid-flight, and a crash or
        interleaving between the ``try``/``finally`` boundaries of two
        threads can even leave the process with a leaked, never-restored
        ``GIT_OPTIONAL_LOCKS=0``). This method instead builds one fresh,
        request-scoped environment mapping per call
        (:func:`_git_evidence_env`, itself already a *copy* of
        ``os.environ`` -- never the dict itself) and passes it straight
        through as an ``env=`` ARGUMENT: ``os.environ`` is never read
        for mutation and never written, so no call can ever observe or
        leak another's overlay, concurrent or not.

        The production :class:`hermes_orchestrator.git.WorktreeGit` has
        no per-call ``env`` parameter on ``status_of`` (its
        ``SubprocessGitRunner`` only fixes ``env`` once, at
        construction) -- so even the FIRST version of this fix (the
        env-mutation one) only ever worked by relying on that runner's
        default ``env=None`` inheriting whatever process environment
        happened to be current, which is exactly the unsafe coupling
        this rewrite removes. Running the probe directly, independently
        of whatever ``GitPort`` was injected, is what makes a per-call
        environment override actually reach the real git invocation in
        production; see the P3 report for the exact
        :mod:`hermes_orchestrator.git` addition that would let this
        move behind the port instead.

        ``None`` (not inspected) on any runner failure, never raised.
        """

        result = self._evidence_runner.run(
            (
                "git",
                "--no-optional-locks",
                "-c",
                "core.fsmonitor=false",
                "status",
                "--porcelain=v1",
                "--untracked-files=all",
            ),
            path,
            env=_git_evidence_env(),
        )
        if result.returncode != 0:
            return None
        return bool(result.stdout.strip())

    def reclaim_completed(
        self, project_key: str, completed_issue_ids: set[str]
    ) -> dict[str, list[dict[str, str]]]:
        """Reclaim clean, fully pushed leases for completed issues only."""

        reclaimed: list[dict[str, str]] = []
        skipped: list[dict[str, str]] = []
        # INFRA-432: one process listing for the whole sweep.
        scan = self._batch_process_scan()
        for lease in self._leases.active(project_key):
            item = {
                "issue_id": lease.issue_id,
                "lease_id": lease.lease_id,
                "path": lease.path,
            }
            if lease.issue_id not in completed_issue_ids:
                skipped.append({**item, "reason": "issue_not_done"})
                continue
            try:
                inspection = self.inspect(Path(lease.path))
                if inspection.modified or inspection.untracked:
                    skipped.append({**item, "reason": "dirty"})
                    continue
                path = Path(lease.path)
                # INFRA-432: skip a checkout something is running out of
                # BEFORE this sweep checkpoints it -- a defer here costs
                # no write at all, and the detail names the pids.
                in_use = self._checkout_in_use(path, scan)
                if in_use is not None:
                    skipped.append(
                        {**item, "reason": LIVE_PROCESS_REASON, "detail": in_use}
                    )
                    continue
                self._git.fetch(path, lease.remote, lease.branch)
                if not self._git.remote_contains(
                    path,
                    self._git.head_sha(path),
                    lease.remote,
                    lease.branch,
                ):
                    skipped.append({**item, "reason": "unpushed"})
                    continue
                checkpoint = self.checkpoint(lease.lease_id, lease.issue_id)
                proof = self.verify_remote(checkpoint)
                self.reclaim(lease.lease_id, proof)
            except Exception as error:
                skipped.append(
                    {
                        **item,
                        "reason": "cleanup_blocked",
                        "detail": f"{type(error).__name__}: {error}",
                    }
                )
                continue
            reclaimed.append(item)
        return {"reclaimed": reclaimed, "skipped": skipped}

    def _resolve_durable_proof(self, lease: WorktreeLease) -> RemoteProof | None:
        """Build a proof from the lease's own durable row, or ``None``.

        Never fetches, never checks ``remote_contains``, never mints a
        checkpoint: a target is provably safe only when its already
        recorded verification exactly matches its already recorded
        checkpoint.
        """

        if (
            lease.checkpoint_id is None
            or lease.checkpoint_sha is None
            or lease.verified_sha is None
            or lease.verified_checkpoint_id is None
            or lease.verified_remote is None
            or lease.verified_branch is None
            or lease.remote_verified_at is None
            or lease.verified_sha != lease.checkpoint_sha
            or lease.verified_checkpoint_id != lease.checkpoint_id
            or lease.verified_remote != lease.remote
            or lease.verified_branch != lease.branch
        ):
            return None
        return RemoteProof(
            lease_id=lease.lease_id,
            checkpoint_id=lease.checkpoint_id,
            remote=lease.verified_remote,
            branch=lease.verified_branch,
            sha=lease.verified_sha,
            fetched_at=lease.remote_verified_at,
        )

    def _validate_target(
        self,
        lease: WorktreeLease,
        *,
        reserved_by: str | None = None,
        candidates: Sequence[ProcessCandidate] | None = None,
    ) -> str | None:
        """Re-read live state against the durable proof; a reason or ``None``.

        Never mutates: a clean tree, a HEAD still equal to the lease's
        own ``verified_sha``, no cleanup claim held by anyone else, and
        no live process bound to the path. Used both before reservation
        (``reserved_by`` is ``None``, so any 'reclaiming' state at all is
        a refusal) and again, inside the reserved window, immediately
        before apply (``reserved_by`` is this call's own owner token, so
        the claim this method's own caller just took is not mistaken for
        someone else's).
        """

        if lease.state == "reclaiming" and lease.cleanup_owner != reserved_by:
            return "cleanup_claimed"
        path = Path(lease.path)
        try:
            status = self._git.status_of(path)
        except Exception:
            return "git_unavailable"
        if status.modified or status.untracked:
            return "dirty"
        try:
            head = self._git.head_sha(path)
        except Exception:
            return "git_unavailable"
        if head != lease.verified_sha:
            return "head_moved"
        try:
            bound = self._bound_processes(path)
        except Exception:
            return "ports_unavailable"
        if bound:
            return "process_active"
        # INFRA-432: a live process using the checkout that no lease
        # knows about. Sanitized like every other reason here (never a
        # path or a command line); the detailed, pid-naming message
        # belongs to the unsanitized ``reclaim`` path.
        if self._checkout_in_use(path, candidates) is not None:
            return LIVE_PROCESS_REASON
        return None

    @staticmethod
    def _cleanup_refused(
        project_key: str, refused: Sequence[LeaseReclaimRefusal]
    ) -> CleanupBlocked:
        detail = "; ".join(f"{item.lease_id}:{item.reason}" for item in refused)
        return CleanupBlocked(
            f"cleanup refused for project {project_key}: {detail}"
        )

    def reclaim_claimed(
        self, lease_id: str, proof: RemoteProof, *, owner: str
    ) -> CleanupResult:
        """Finish a reclaim whose lease is already claimed by ``owner``.

        Used only from inside :meth:`reclaim_completed_strict`, once the
        whole target set has been reserved atomically: this method never
        claims anything itself, so a failure partway through a multi-lease
        apply never touches a sibling lease this call has not already
        reserved.
        """

        lease = self._leases.get(lease_id)
        if lease.state != "reclaiming" or lease.cleanup_owner != owner:
            raise CleanupBlocked(
                f"worktree lease {lease_id} is not held by cleanup owner "
                f"{owner}"
            )
        if (
            proof.lease_id != lease_id
            or lease.checkpoint_id != proof.checkpoint_id
            or lease.checkpoint_sha != proof.sha
            or proof.remote != lease.remote
            or proof.branch != lease.branch
        ):
            raise CleanupBlocked(
                "remote proof does not match the recorded checkpoint"
            )
        self._authorize_durable(lease)
        return self._finish_cleanup(lease, owner)

    def reclaim_completed_strict(
        self, project_key: str, completed_issue_ids: set[str]
    ) -> dict[str, list[dict[str, str]]]:
        """Fail-closed reclaim built entirely on already-durable proof.

        RESOLVE: every active/checkpointed lease of ``project_key`` whose
        issue is in ``completed_issue_ids`` must already carry a durable
        ``RemoteProof`` on its own row — no fetch, no ``remote_contains``,
        no checkpoint is performed here. VALIDATE: each resolved target's
        live tree, HEAD, cleanup claim, and bound processes are re-read
        and must still agree with that durable proof. Any refusal at
        either step mutates nothing. RESERVE: the complete validated set
        is claimed for cleanup atomically, in one transaction — either
        every target becomes 'reclaiming' under one owner or none do.
        RE-VALIDATE: every reserved target is checked again inside that
        reserved window; if any of them changed, every reservation in
        the set is released and nothing is checkpointed, stopped, or
        removed. APPLY: only a fully re-validated set is stopped,
        removed, pruned, and recorded reclaimed, through
        :meth:`reclaim_claimed`.

        Refusal reasons (sanitized as ``lease_id:reason``, never a path
        or branch name): ``no_remote_proof``, ``dirty``, ``head_moved``,
        ``cleanup_claimed``, ``process_active``, ``live_process``
        (INFRA-432: an UNREGISTERED live process is executing out of, or
        sitting in, the checkout), ``git_unavailable``,
        ``ports_unavailable``, ``reservation_failed``, and
        ``revalidation_failed``.
        """

        completed = frozenset(completed_issue_ids)
        targeted = tuple(
            lease
            for lease in self._leases.active(project_key)
            if lease.issue_id in completed
        )
        if not targeted:
            return {"reclaimed": [], "skipped": []}
        by_id = {lease.lease_id: lease for lease in targeted}

        # RESOLVE: durable proof only, from the lease row.
        refused: list[LeaseReclaimRefusal] = []
        proofs: dict[str, RemoteProof] = {}
        for lease in targeted:
            proof = self._resolve_durable_proof(lease)
            if proof is None:
                refused.append(
                    LeaseReclaimRefusal(
                        lease.lease_id, lease.issue_id, "no_remote_proof"
                    )
                )
            else:
                proofs[lease.lease_id] = proof

        # VALIDATE: live state must still agree with the durable proof.
        try:
            self._registry.active(project_key)
        except Exception:
            for lease_id in list(proofs):
                lease = by_id[lease_id]
                refused.append(
                    LeaseReclaimRefusal(
                        lease_id, lease.issue_id, "ports_unavailable"
                    )
                )
            proofs = {}
        else:
            # INFRA-432: one process listing for the whole VALIDATE pass.
            scan = self._batch_process_scan()
            for lease_id in list(proofs):
                reason = self._validate_target(by_id[lease_id], candidates=scan)
                if reason is not None:
                    refused.append(
                        LeaseReclaimRefusal(
                            lease_id, by_id[lease_id].issue_id, reason
                        )
                    )
                    del proofs[lease_id]

        if refused:
            raise self._cleanup_refused(project_key, refused)

        # RESERVE: claim the complete validated set atomically.
        owner = f"strict-{self._ids()}"
        lease_ids = tuple(proofs)
        try:
            self._leases.claim_cleanup_set(lease_ids, owner)
        except CleanupBlocked:
            raise self._cleanup_refused(
                project_key,
                [
                    LeaseReclaimRefusal(
                        lease_id, by_id[lease_id].issue_id, "reservation_failed"
                    )
                    for lease_id in lease_ids
                ],
            ) from None

        # RE-VALIDATE inside the reserved window before any mutation.
        revalidation_failed: list[str] = []
        # A FRESH listing: this pass exists to catch what changed since
        # VALIDATE, so it must never reuse that pass's scan.
        scan = self._batch_process_scan()
        for lease_id in lease_ids:
            lease = self._leases.get(lease_id)
            if (
                self._validate_target(lease, reserved_by=owner, candidates=scan)
                is not None
            ):
                revalidation_failed.append(lease_id)

        if revalidation_failed:
            for lease_id in lease_ids:
                self._leases.release_cleanup(
                    lease_id,
                    owner=owner,
                    reason=f"revalidation_failed:{lease_id}",
                )
            raise self._cleanup_refused(
                project_key,
                [
                    LeaseReclaimRefusal(
                        lease_id, by_id[lease_id].issue_id, "revalidation_failed"
                    )
                    for lease_id in revalidation_failed
                ],
            )

        # APPLY: only now stop, remove, prune, and record each target.
        reclaimed: list[dict[str, str]] = []
        for lease_id in lease_ids:
            lease = by_id[lease_id]
            self.reclaim_claimed(lease_id, proofs[lease_id], owner=owner)
            reclaimed.append(
                {
                    "issue_id": lease.issue_id,
                    "lease_id": lease_id,
                    "path": lease.path,
                }
            )
        return {"reclaimed": reclaimed, "skipped": []}

    def checkpoint(
        self,
        lease_id: str,
        issue_id: str,
        *,
        expected_writer: tuple[str, int] | None = None,
    ) -> Checkpoint:
        """Checkpoint the worktree; safe to repeat after any crash.

        A clean tree whose HEAD is already the durably recorded checkpoint
        returns that recorded identity — no second push, no new id, and
        an existing remote verification survives. A clean tree whose HEAD
        commit carries this issue's WIP message is a checkpoint whose push
        or record crashed: the commit is recognized, never repeated, and
        the repeat-safe push and record run again.

        Sol correction (INFRA-180 packet 1): a caller that already
        validated a specific expected writer -- then released whatever
        boundary it read that under -- passes it as ``expected_writer =
        (writer_role, writer_generation)``. This takes a ``checkpoint:``
        claim on the lease BEFORE any git call, re-proving that exact
        writer identity in the claim's own compare-and-swap, and only
        then runs the git mutation; ``transfer_writer_in`` refuses a
        live checkpoint claim, so a writer transfer that would otherwise
        land in the gap between the caller's validation and this git
        mutation is fenced out. The claim is released in a ``finally``
        on every path -- success, refusal, or a git port exception --
        and releasing an already-cleared claim is a no-op. Existing
        callers (``reclaim_completed``, ``linear_reconcile``, ``reviews``)
        omit ``expected_writer`` and see behaviour byte-identical to
        before this correction.
        """

        if expected_writer is None:
            return self._checkpoint(lease_id, issue_id, claim=None)
        writer_role, writer_generation = expected_writer
        token = f"checkpoint:{self._ids()}"
        self._leases.claim_checkpoint(
            lease_id,
            owner=token,
            expected_writer_role=writer_role,
            expected_writer_generation=writer_generation,
        )
        try:
            return self._checkpoint(
                lease_id,
                issue_id,
                claim=(token, writer_role, writer_generation),
            )
        finally:
            self._leases.release_checkpoint(lease_id, owner=token)

    def _checkpoint(
        self,
        lease_id: str,
        issue_id: str,
        *,
        claim: tuple[str, str, int] | None,
    ) -> Checkpoint:
        lease = self._leases.get(lease_id)
        if lease.state == "reclaimed":
            raise CleanupBlocked(f"worktree lease {lease_id} is reclaimed")
        if lease.state == "reclaiming":
            raise CleanupBlocked(
                f"worktree lease {lease_id} is claimed for cleanup"
            )
        if _ISSUE_PATTERN.match(issue_id) is None:
            raise ValueError(
                "issue id must be an identifier like ENG-431"
            )
        path = Path(lease.path)
        status = self._git.status_of(path)
        wip_message = WIP_MESSAGE_TEMPLATE.format(issue=issue_id)
        if status.clean:
            sha = self._git.head_sha(path)
            if (
                lease.state == "checkpointed"
                and lease.checkpoint_id is not None
                and lease.checkpoint_sha == sha
            ):
                return Checkpoint(
                    checkpoint_id=lease.checkpoint_id,
                    lease_id=lease_id,
                    issue_id=issue_id,
                    path=lease.path,
                    branch=lease.branch,
                    remote=lease.remote,
                    sha=sha,
                    commit_message=lease.checkpoint_message,
                    created_at=lease.checkpointed_at or self._now().isoformat(),
                )
            message = (
                wip_message
                if self._git.head_message(path).strip() == wip_message
                else None
            )
        else:
            message = wip_message
            self._git.add_all(path)
            sha = self._git.commit(path, message)
        self._git.push(path, lease.remote, lease.branch)
        checkpoint_id = f"wtck-{self._ids()}"
        if claim is None:
            intent_revision = self._leases.record_checkpoint(
                lease_id, checkpoint_id=checkpoint_id, sha=sha, message=message
            )
        else:
            owner, writer_role, writer_generation = claim
            intent_revision = self._leases.record_checkpoint_claimed(
                lease_id,
                checkpoint_id=checkpoint_id,
                sha=sha,
                message=message,
                owner=owner,
                writer_role=writer_role,
                writer_generation=writer_generation,
            )
        return Checkpoint(
            checkpoint_id=checkpoint_id,
            lease_id=lease_id,
            issue_id=issue_id,
            path=lease.path,
            branch=lease.branch,
            remote=lease.remote,
            sha=sha,
            commit_message=message,
            created_at=self._now().isoformat(),
            intent_revision=intent_revision,
        )

    def verify_remote(self, checkpoint: Checkpoint) -> RemoteProof:
        lease = self._leases.get(checkpoint.lease_id)
        if (
            lease.checkpoint_id != checkpoint.checkpoint_id
            or lease.checkpoint_sha != checkpoint.sha
        ):
            raise RemoteVerificationFailed(
                f"checkpoint {checkpoint.checkpoint_id} is not the recorded "
                f"checkpoint for lease {checkpoint.lease_id}"
            )
        path = Path(lease.path)
        try:
            self._git.fetch(path, lease.remote, lease.branch)
        except GitError as error:
            raise RemoteVerificationFailed(
                f"fetch of {lease.remote}/{lease.branch} failed: {error}"
            ) from error
        if not self._git.remote_contains(
            path, checkpoint.sha, lease.remote, lease.branch
        ):
            raise RemoteVerificationFailed(
                f"commit {checkpoint.sha[:12]} is not reachable on "
                f"{lease.remote}/{lease.branch}"
            )
        self._leases.record_remote_verified(
            lease.lease_id,
            checkpoint_id=checkpoint.checkpoint_id,
            sha=checkpoint.sha,
        )
        return RemoteProof(
            lease_id=lease.lease_id,
            checkpoint_id=checkpoint.checkpoint_id,
            remote=lease.remote,
            branch=lease.branch,
            sha=checkpoint.sha,
            fetched_at=self._now().isoformat(),
        )

    def reclaim(self, lease_id: str, proof: RemoteProof | None) -> CleanupResult:
        lease = self._leases.get(lease_id)
        if lease.state == "reclaimed":
            raise CleanupBlocked(f"worktree lease {lease_id} is reclaimed")
        if lease.state == "reclaiming":
            # A claim whose owner crashed is resumed in place; the caller's
            # proof object stays routing-only and the durable record alone
            # authorizes whatever the resume still has to do.
            return self._resume_cleanup(lease)
        path = Path(lease.path)
        status = self._git.status_of(path)
        if not status.clean:
            raise CleanupBlocked(
                f"worktree {lease.path} is dirty "
                f"({len(status.modified)} modified, "
                f"{len(status.untracked)} untracked); checkpoint it first"
            )
        # INFRA-432: before anything is claimed or stopped, refuse a
        # checkout a live process is still running out of.
        in_use = self._checkout_in_use(path)
        if in_use is not None:
            raise CleanupBlocked(in_use)
        if proof is None:
            raise CleanupBlocked(
                "a reclaim requires a verified remote proof"
            )
        if proof.lease_id != lease_id:
            raise CleanupBlocked(
                f"remote proof belongs to lease {proof.lease_id}, "
                f"not {lease_id}"
            )
        if (
            lease.checkpoint_id != proof.checkpoint_id
            or lease.checkpoint_sha != proof.sha
        ):
            raise CleanupBlocked(
                "remote proof does not match the recorded checkpoint"
            )
        if proof.remote != lease.remote:
            raise CleanupBlocked(
                f"remote proof names remote {proof.remote}, "
                f"not the leased remote {lease.remote}"
            )
        if proof.branch != lease.branch:
            raise CleanupBlocked(
                f"remote proof names branch {proof.branch}, "
                f"not the leased branch {lease.branch}"
            )
        # Authorization comes only from the durable verification record
        # written by verify_remote; the caller's proof object is routing.
        self._authorize_durable(lease)
        head = self._git.head_sha(path)
        if head != lease.checkpoint_sha:
            raise CleanupBlocked(
                f"HEAD moved after the remote proof "
                f"({head[:12]} != {lease.checkpoint_sha[:12]})"
            )
        owner = self._ids()
        self._leases.claim_cleanup(lease_id, owner=owner)
        return self._finish_cleanup(lease, owner)

    def reconcile(self, lease_id: str) -> CleanupResult:
        """Drive a crashed cleanup to convergence with no repeated effect.

        Only a 'reclaiming' lease whose claim TTL has expired is touched.
        An already-removed path is converged (prune, then the durable
        reclaimed record); a still-present path resumes the full safety
        chain under the recorded checkpoint; a stale durable proof or new
        work releases the claim back to 'checkpointed' instead.
        """

        lease = self._leases.get(lease_id)
        if lease.state != "reclaiming":
            raise CleanupBlocked(
                f"worktree lease {lease_id} is {lease.state}, "
                f"not claimed for cleanup"
            )
        return self._resume_cleanup(lease)

    def converge_missing(self, lease_id: str) -> CleanupResult:
        """Converge a checkpointed lease whose worktree vanished out of band.

        Authorization never grandfathers the stored proof timestamp: the
        recorded checkpoint must carry its durable verified identity and
        must be re-proven reachable on the leased remote branch right now,
        fetched through the parent repository. Only then is the lease
        claimed and converged through the same journaled transitions as a
        crashed cleanup — nothing is removed, and no process is signaled.
        A lease that fails any check is left exactly as found.
        """

        lease = self._leases.get(lease_id)
        if lease.state != "checkpointed":
            raise CleanupBlocked(
                f"worktree lease {lease_id} is {lease.state}, not checkpointed"
            )
        repo_path = Path(lease.repo_path)
        if path_listed(lease.path, self._git.worktree_list(repo_path)):
            raise CleanupBlocked(
                f"worktree {lease.path} is still registered; reclaim it "
                f"through the checkpointed path instead"
            )
        if (
            lease.remote_verified_at is None
            or lease.verified_checkpoint_id != lease.checkpoint_id
            or lease.verified_sha != lease.checkpoint_sha
            or lease.verified_remote != lease.remote
            or lease.verified_branch != lease.branch
        ):
            raise CleanupBlocked(
                f"worktree {lease.path} is missing without a durable remote "
                f"verification for its recorded checkpoint"
            )
        assert lease.checkpoint_sha is not None
        try:
            self._git.fetch(repo_path, lease.remote, lease.branch)
        except GitError as error:
            raise CleanupBlocked(
                f"fetch of {lease.remote}/{lease.branch} failed: {error}"
            ) from error
        if not self._git.remote_contains(
            repo_path, lease.checkpoint_sha, lease.remote, lease.branch
        ):
            raise CleanupBlocked(
                f"commit {lease.checkpoint_sha[:12]} is no longer reachable "
                f"on {lease.remote}/{lease.branch}"
            )
        lingering = self._bound_processes(Path(lease.path))
        if lingering:
            names = ", ".join(item.lease_id for item in lingering)
            raise CleanupBlocked(
                f"process leases still bound to missing worktree "
                f"{lease.path}: {names}"
            )
        owner = self._ids()
        self._leases.claim_cleanup(lease_id, owner=owner)
        try:
            return self._converge_removed(lease, owner)
        except BaseException as error:
            self._leases.release_cleanup(
                lease_id, owner=owner, reason=type(error).__name__
            )
            raise

    def _authorize_durable(self, lease: WorktreeLease) -> None:
        """Require a fresh durable verification for the recorded checkpoint."""

        if (
            lease.remote_verified_at is None
            or lease.verified_checkpoint_id != lease.checkpoint_id
            or lease.verified_sha != lease.checkpoint_sha
            or lease.verified_remote != lease.remote
            or lease.verified_branch != lease.branch
        ):
            raise CleanupBlocked(
                f"worktree lease {lease.lease_id} has no durable remote "
                f"verification for its recorded checkpoint"
            )
        now = self._now()
        verified_at = datetime.fromisoformat(lease.remote_verified_at)
        if verified_at > now:
            raise CleanupBlocked(
                f"durable remote verification is in the future "
                f"({lease.remote_verified_at})"
            )
        age = (now - verified_at).total_seconds()
        if age > self._max_proof_age:
            raise CleanupBlocked(
                f"remote proof is stale ({age:.0f}s old)"
            )

    def _resume_cleanup(self, lease: WorktreeLease) -> CleanupResult:
        lease_id = lease.lease_id
        stale_before = (
            self._now() - timedelta(seconds=self._cleanup_claim_ttl)
        ).isoformat()
        owner = self._ids()
        if not self._leases.recover_cleanup(
            lease_id, owner=owner, stale_before=stale_before
        ):
            raise CleanupBlocked(
                f"worktree lease {lease_id} is claimed for cleanup "
                f"by {lease.cleanup_owner}"
            )
        lease = self._leases.get(lease_id)
        repo_path = Path(lease.repo_path)
        if not os.path.lexists(lease.path):
            # INFRA-610: a removal that died between its move-aside and
            # its ``git worktree prune`` left the registration of a path
            # that no longer exists. We hold the claim and nothing is at
            # the path, so finish that prune (it drops only records whose
            # checkout is gone) and let the registration read decide.
            with suppress(GitError):
                self._git.worktree_prune(repo_path)
        if not path_listed(lease.path, self._git.worktree_list(repo_path)):
            # The crashed cleanup already removed the worktree; converge
            # without inspecting or removing the vanished path again.
            return self._converge_removed(lease, owner)
        if lease.checkpoint_id is None:
            # INFRA-386: a crashed AUTOMATIC claim on a never-checkpointed
            # lease. There is no WIP checkpoint to authorize against, and
            # the archive receipt cannot be re-verified here, so the
            # claim is handed back to 'active' with its request intact:
            # ``reclaim_requested`` re-runs the full obligation ->
            # retention -> archive -> claim -> remove chain next tick.
            self._leases.release_requested_cleanup(
                lease_id,
                owner=owner,
                restore_state="active",
                reason="requested_cleanup_resumed",
            )
            raise CleanupBlocked(
                f"worktree lease {lease_id} was claimed by the automatic "
                "cleanup without a checkpoint; released for the next "
                "requested attempt"
            )
        try:
            status = self._git.status_of(Path(lease.path))
            if not status.clean:
                raise CleanupBlocked(
                    f"worktree {lease.path} is dirty "
                    f"({len(status.modified)} modified, "
                    f"{len(status.untracked)} untracked); checkpoint it first"
                )
            # INFRA-432: a crashed cleanup resumes into the same gate;
            # the except below releases the claim, so a defer here
            # leaves the lease exactly as it found it.
            in_use = self._checkout_in_use(Path(lease.path))
            if in_use is not None:
                raise CleanupBlocked(in_use)
            # Never grandfather stale proof: the resume re-checks the age
            # limit and releases so the caller re-verifies from scratch.
            self._authorize_durable(lease)
            head = self._git.head_sha(Path(lease.path))
            if head != lease.checkpoint_sha:
                raise CleanupBlocked(
                    f"HEAD moved after the remote proof "
                    f"({head[:12]} != {lease.checkpoint_sha[:12]})"
                )
        except BaseException as error:
            self._leases.release_cleanup(
                lease_id, owner=owner, reason=type(error).__name__
            )
            raise
        return self._finish_cleanup(lease, owner)

    def _converge_removed(
        self, lease: WorktreeLease, owner: str
    ) -> CleanupResult:
        repo_path = Path(lease.repo_path)
        try:
            self._git.worktree_prune(repo_path)
            still = path_listed(lease.path, self._git.worktree_list(repo_path))
        except GitError as error:
            raise CleanupBlocked(
                f"cleanup of {lease.path} halted after removal: {error}"
            ) from error
        if still:
            raise CleanupBlocked(
                f"worktree {lease.path} is still registered after prune"
            )
        self._leases.record_reclaimed(lease.lease_id, owner=owner)
        return CleanupResult(
            lease_id=lease.lease_id,
            path=lease.path,
            removed=True,
            pruned=True,
            stopped_process_leases=(),
        )

    def _finish_cleanup(
        self, lease: WorktreeLease, owner: str
    ) -> CleanupResult:
        """Stop, remove, prune, and record under a held cleanup claim.

        Before ``git worktree remove`` succeeds any failure releases the
        claim; past that point of no return the claim is kept so only
        ``reconcile`` can converge the possibly half-removed worktree.
        """

        lease_id = lease.lease_id
        checkpoint_id = lease.checkpoint_id
        assert checkpoint_id is not None
        path = Path(lease.path)
        removed = False
        try:
            stopped: list[str] = []
            for process_lease in self._bound_processes(path):
                result = self._registry.request_stop(
                    process_lease.lease_id, checkpoint_id
                )
                if not result.exited:
                    raise CleanupBlocked(
                        f"process lease {process_lease.lease_id} did not exit "
                        f"({result.reason})"
                    )
                stopped.append(process_lease.lease_id)
            lingering = self._bound_processes(path)
            if lingering:
                names = ", ".join(item.lease_id for item in lingering)
                raise CleanupBlocked(
                    f"process leases bound to {lease.path} after the "
                    f"claimed stops: {names}"
                )
            repo_path = Path(lease.repo_path)
            try:
                self._git.worktree_remove(repo_path, path)
            except GitError as error:
                raise CleanupBlocked(
                    f"git worktree remove refused {lease.path}: {error}"
                ) from error
            removed = True
            try:
                self._git.worktree_prune(repo_path)
                still = path_listed(lease.path, self._git.worktree_list(repo_path))
            except GitError as error:
                raise CleanupBlocked(
                    f"cleanup of {lease.path} halted after removal: {error}"
                ) from error
            if still:
                raise CleanupBlocked(
                    f"worktree {lease.path} is still registered after prune"
                )
        except BaseException as error:
            if not removed:
                self._leases.release_cleanup(
                    lease_id, owner=owner, reason=type(error).__name__
                )
            raise
        self._leases.record_reclaimed(lease_id, owner=owner)
        return CleanupResult(
            lease_id=lease_id,
            path=lease.path,
            removed=True,
            pruned=True,
            stopped_process_leases=tuple(stopped),
        )

    def _bound_processes(self, path: Path) -> tuple[Any, ...]:
        """Active process leases whose recorded cwd lies inside ``path``."""

        return tuple(
            lease
            for lease in self._registry.active()
            if lease.cwd is not None and Path(lease.cwd).is_relative_to(path)
        )

    def _seat_holders(self) -> Mapping[int, SeatHolder] | None:
        """``pid -> SeatHolder`` for every process this harness itself
        bound, or ``None`` when that could not be read at all (INFRA-432
        correction 4f3c7412).

        Two surfaces, both read-only, neither new:

        * the process-lease registry the custodian already consults
          (:meth:`_bound_processes` reads the same ``active()`` rows,
          only by cwd instead of by pid) -- a leased worker is stopped
          through the CLAIMED stop path, never by an agent's ``kill``;
        * the injected seat bindings
          (:func:`channel_registration_seats` in production), which name
          the live lead and its sidecar and the command that rotates
          them.

        ``None`` is honest "cannot classify", and the refusal then
        withholds ``kill`` entirely rather than risk naming a seat: the
        direction of this whole gate is that a wrong removal costs a
        running agent's work, and a wrong ``kill`` costs the same.
        """

        holders: dict[int, SeatHolder] = {}
        try:
            for lease in self._registry.active():
                pid = getattr(lease, "pid", None)
                if pid is None:
                    continue
                lease_id = getattr(lease, "lease_id", "?")
                kind = getattr(lease, "kind", "process")
                holders[int(pid)] = SeatHolder(
                    seat=f"registered process lease {lease_id} ({kind})",
                    release=(
                        "it is stopped through the claimed stop path the "
                        "cleanup itself uses, and "
                        f"`{command_names.render('reconcile')}` expires the "
                        "lease once it has exited; "
                        "there is no command here that stops somebody "
                        "else's process"
                    ),
                )
        except Exception:
            return None
        if self._seat_bindings is not None:
            try:
                holders.update(self._seat_bindings())
            except Exception:
                return None
        return holders

    def _batch_process_scan(self) -> tuple[ProcessCandidate, ...] | None:
        """ONE process listing for a whole batch (INFRA-432).

        Every lease in a sweep is matched against the SAME listing:
        scanning per lease made a 50-lease sweep walk the process table
        50 times (measured 4.5 s, against 0.9 s for one shared scan).
        ``None`` when the listing itself failed -- each lease then falls
        back to its own scan, which defers with the same message rather
        than removing on doubt.
        """

        try:
            return tuple(self._processes())
        except Exception:
            return None

    def _checkout_in_use(
        self,
        path: Path,
        candidates: Sequence[ProcessCandidate] | None = None,
    ) -> str | None:
        """A DEFER message when a live process is using ``path``, else
        ``None`` (INFRA-432).

        ``candidates`` is a listing already taken for this batch
        (:meth:`_batch_process_scan`); omitted, one is taken here.

        ``_bound_processes`` above only sees processes this orchestrator
        REGISTERED as leases. The incident was six test runners nobody
        had registered, executing ``<worktree>/.venv/bin/python``: the
        lease was clean, pushed and its issue merged, so every existing
        gate said "reclaim", and removing the checkout took the
        interpreter out from under them. This is the missing gate: any
        running process whose executable or cwd is inside the checkout
        defers the removal.

        Never raises, and never removes on doubt: a process listing that
        fails at all defers too, because "nothing is using it" was not
        proven. Zero writes either way -- every caller consults this
        before it claims or mutates anything.
        """

        try:
            scanned = (
                tuple(self._processes()) if candidates is None else candidates
            )
            users = processes_using_checkout(path, scanned)
        except Exception as error:  # never raise into a cleanup
            return (
                f"cannot list running processes ({type(error).__name__}), "
                f"so whether anything is still using {path} is unknown; "
                f"{LIVE_PROCESS_CLEARING_ACTION}"
            )
        if not users:
            return None
        shown = users[:_LIVE_PROCESS_REPORT_LIMIT]
        named = "; ".join(f"pid {pid}: {command}" for pid, command in shown)
        more = len(users) - len(shown)
        if more > 0:
            named = f"{named}; and {more} more"
        message = (
            f"worktree {path} is in use by {len(users)} live "
            f"process(es) [{named}]; {LIVE_PROCESS_CLEARING_ACTION}"
        )
        # The pids are known here, so the refusal spells out the exact
        # command that clears it instead of only describing one: an
        # abandoned shell merely sitting in the checkout would otherwise
        # defer this lease indefinitely with nothing an agent could run
        # (retroactive-first-run audit, 2026-09-21, MINOR).
        #
        # But `kill` is only ever offered for a holder NOBODY registered
        # (correction 4f3c7412). A pid the harness itself bound is named
        # as the seat it is, with its own supported release path: the
        # live refusal printed `kill 819 872 1143 1380 44023`, and 1143
        # was the lead, 1380 its sidecar.
        holders = self._seat_holders()
        if holders is not None:
            holders = _with_seat_ancestors(holders, scanned)
        bound = (
            [(pid, holders[pid]) for pid, _ in shown if pid in holders]
            if holders is not None
            else []
        )
        for pid, holder in bound:
            message = f"{message} -- pid {pid} is {holder.seat}: {holder.release}"
        if holders is None:
            return (
                f"{message} -- the seat bindings could not be read, so no "
                "`kill` is offered for these pids: one of them may be a "
                "registered seat"
            )
        free = [pid for pid, _ in shown if pid not in holders]
        if not free:
            return (
                f"{message} -- every holder named here is a registered seat, "
                "so there is no pid to `kill`"
            )
        from hermes_orchestrator.process_identity import guarded_kill

        # INFRA-465: each pid is named with its start time and command
        # behind a `ps` re-check, so a pid recycled since this listing is
        # never the one killed; a pid whose start time is unreadable
        # cannot be re-checked and is not offered at all.
        by_pid = {int(candidate.pid): candidate for candidate in scanned}
        commands = dict(shown)
        targets = []
        unguarded = []
        for pid in free:
            started = getattr(by_pid.get(pid), "create_time", None)
            if started is None:
                unguarded.append(str(pid))
            else:
                targets.append((pid, float(started), commands[pid]))
        if unguarded:
            message = (
                f"{message} -- no `kill` is offered for pid(s) "
                f"{' '.join(unguarded)}: the start time that would prove "
                "the pid still names this process could not be read"
            )
        if not targets:
            return message
        return (
            f"{message} -- for the unregistered pids that is "
            f"{guarded_kill(targets)}"
        )

    def _live_process_obligation(
        self,
        path: Path,
        candidates: Sequence[ProcessCandidate] | None = None,
    ) -> Obligation | None:
        """INFRA-432's live-process gate, expressed as ONE MORE
        INFRA-386 :class:`Obligation` (the fold both lanes' notes asked
        the second-merging lane to perform).

        432 wired :meth:`_checkout_in_use` into the four paths that
        remove a checkout THEMSELVES (:meth:`reclaim`,
        :meth:`_validate_target`, :meth:`_resume_cleanup`,
        :meth:`reclaim_completed`); those are unchanged here -- same
        detection, same message, same zero writes. The automatic attempt
        :meth:`reclaim_requested` does not go through any of them, and
        432's own notes record the consequence: the deferral "is
        externally caused and will not clear by itself, and today
        nothing durable names it". Returning the gate as an obligation
        is what names it: :meth:`_reclaim_requested_one` writes
        ``cleanup_last_reason = live_process:<identity>`` plus a
        ``worktree.cleanup_deferred`` event and a backoff, and
        :meth:`report_remaining` lists it beside every other holder.

        ``detail`` is 432's message VERBATIM -- the pids with their
        truncated commands, the seat rendering
        (:meth:`_seat_holders`), the ``kill`` line for the unregistered
        holders only, and :data:`LIVE_PROCESS_LISTING_COMMAND`. Nothing
        is re-worded or summarised out.

        ``identity`` is the pid when exactly one process holds the
        checkout (``live_process:1143``, the forecast's shape). With
        several it is a COUNT (``live_process:3 pids``): ``identity`` is
        one durable row in this vocabulary and there is no single pid to
        name, so the count is the honest summary and the pids themselves
        stay in ``detail``. ``live_process:unknown`` when the process
        listing failed outright -- "nothing is using it" was not proven,
        which 432 defers on and so does this.

        ``candidates`` is a batch listing (:meth:`_batch_process_scan`)
        so a sweep walks the process table once, exactly as 432's sweep
        does; ``None`` takes its own.
        """

        try:
            scanned: Sequence[ProcessCandidate] | None = (
                tuple(self._processes()) if candidates is None else candidates
            )
        except Exception:
            # Let ``_checkout_in_use`` re-raise and render the same
            # "cannot list running processes" refusal it always has --
            # never a second vocabulary for the one condition.
            scanned = None
        message = self._checkout_in_use(path, scanned)
        if message is None:
            return None
        users: tuple[tuple[int, str], ...] = ()
        if scanned is not None:
            try:
                users = processes_using_checkout(path, scanned)
            except Exception:
                users = ()
        if len(users) == 1:
            identity = str(users[0][0])
        elif users:
            identity = f"{len(users)} pids"
        else:
            identity = "unknown"
        return Obligation(LIVE_PROCESS_REASON, identity, message)

    # -- INFRA-386: obligations, retention, the automatic attempt ---------

    def resolve_obligations(
        self,
        lease: WorktreeLease,
        *,
        connection: Any | None = None,
        candidates: Sequence[ProcessCandidate] | None = None,
    ) -> tuple[Obligation, ...]:
        """Every concrete obligation that currently needs ``lease``'s
        checkout (INFRA-386), evaluated on ONE committed read cut --
        ``connection`` when the caller composes this inside its own
        transaction, else one :meth:`Database.read_snapshot`. Strictly
        read-only. Empty means nothing active holds the checkout; no
        ``admitted_issues.state`` flag is ever an obligation by itself.

        Kinds, in the order reported (the first is what a deferral
        records); the exact SQL behind every database-derived kind is
        :data:`OBLIGATION_QUERIES`:

        * ``process_active:<process lease id>`` -- a registry-active
          process whose cwd lies inside the path
          (:meth:`_bound_processes`); ``ports_unavailable:<error>`` when
          the registry cannot answer (fail closed).
        * ``live_process:<pid>`` -- INFRA-432's gate, folded in here: a
          RUNNING process whose executable, ``argv[0]``, venv launcher
          or cwd is inside the path, which no lease registered (the
          incident class). ``<pid>`` when one process holds it,
          ``<n> pids`` when several, ``unknown`` when the process
          listing failed at all (not proven free, so still an
          obligation). The detail is
          :meth:`_checkout_in_use`'s own message verbatim -- pids,
          commands, the seat rendering and its rotate command for a pid
          this harness bound, ``kill`` for the unregistered ones only,
          and the re-listing command. See
          :meth:`_live_process_obligation`.
        * ``lease_missing:<lease id>`` -- the row vanished.
        * ``cleanup_claimed:<owner>`` -- another owner's live cleanup,
          checkpoint or RELOCATION claim (a ``checkpoint:`` claim past
          :data:`CHECKPOINT_CLAIM_TTL_SECONDS` is not live), or the lease
          is already 'reclaiming'. INFRA-385's relocation reserves the
          lane on this SAME ``cleanup_owner`` column with a
          ``relocate:<relocation id>`` owner, so a relocation between its
          intent and its committed move is this one obligation -- the
          reclaim needs no relocation-specific check of its own -- and
          the detail carries :func:`claim_refusal_hint`'s clearing run.
        * ``sol_writer:<writer_role>`` -- ``writer_role != 'fable'``
          (Sol holds or relinquished the directory).
        * ``review_pending:<sha>`` -- ``submitted_candidate_sha`` is set
          and either a non-terminal ``reviews`` row names it
          (``OBLIGATION_QUERIES['review_pending']``) or outstanding
          review custody names it.
        * ``review_custody:<wake event id>`` -- every
          ``review_custody.outstanding_review_custody_in`` fact.
        * ``wake_pending:<event id>``, ``review_open:<review id>``,
          ``acceptance_pending:<issue id>``,
          ``correction_pending:<correction id>``,
          ``assignment_live:<assignment id>``,
          ``claim_active:<claim id>``, ``packet_pending:<packet id>``,
          ``child_started:<session id>/<child id>``,
          ``work_node_active:<node id>``, ``ci_repair_wake:<merge sha>``
          and ``ci_repair_custody:<custody id>`` -- one per matching row
          of the like-named :data:`OBLIGATION_QUERIES` entry.
        """

        if connection is not None:
            return self._resolve_obligations_in(connection, lease, candidates)
        with self._leases.database.read_snapshot() as snapshot:
            return self._resolve_obligations_in(snapshot, lease, candidates)

    def _resolve_obligations_in(
        self,
        connection: Any,
        lease: WorktreeLease,
        candidates: Sequence[ProcessCandidate] | None = None,
    ) -> tuple[Obligation, ...]:
        found: list[Obligation] = []
        path = Path(lease.path)
        try:
            bound = self._bound_processes(path)
        except Exception as error:
            found.append(
                Obligation(
                    "ports_unavailable",
                    type(error).__name__,
                    f"the process registry could not be read: {error}",
                )
            )
        else:
            for process in bound:
                found.append(
                    Obligation(
                        "process_active",
                        str(process.lease_id),
                        f"process lease {process.lease_id} is bound inside "
                        f"{lease.path}",
                    )
                )
        # INFRA-432, folded in: the same condition for a process NO
        # lease registered. It sits next to ``process_active`` because
        # it is the unregistered half of the same fact, and AFTER it so
        # a lane held by both records the more specific, self-clearing
        # one first.
        live = self._live_process_obligation(path, candidates)
        if live is not None:
            found.append(live)
        row = connection.execute(
            "SELECT state, cleanup_owner, cleanup_claimed_at, writer_role, "
            "writer_ref, submitted_candidate_sha, checkout_key "
            "FROM worktree_leases WHERE lease_id = ?",
            (lease.lease_id,),
        ).fetchone()
        if row is None:
            found.append(
                Obligation(
                    "lease_missing", lease.lease_id, "the lease row no longer exists"
                )
            )
            return tuple(found)
        owner = row["cleanup_owner"]
        if owner is not None:
            stale_before = (
                self._now() - timedelta(seconds=CHECKPOINT_CLAIM_TTL_SECONDS)
            ).isoformat()
            live = not (
                str(owner).startswith("checkpoint:")
                and str(row["cleanup_claimed_at"]) < stale_before
            )
            if live or str(row["state"]) == "reclaiming":
                # INFRA-385 integration: a ``relocate:<id>`` owner is one
                # of the values this column carries, so a relocation
                # between its intent and its committed move IS this
                # obligation -- no second check. The hint names the run
                # that finishes or releases it, since a relocation claim
                # is the one owner no other caller clears.
                found.append(
                    Obligation(
                        "cleanup_claimed",
                        str(owner),
                        f"lease {lease.lease_id} is claimed by {owner}"
                        + claim_owner_refusal_hint(
                            owner,
                            project_key=lease.project_key,
                            issue_id=lease.issue_id,
                        ),
                    )
                )
        writer_role = str(row["writer_role"])
        if canonical_writer_role(writer_role) != BUILDER_WRITER:
            found.append(
                Obligation(
                    "sol_writer",
                    writer_role,
                    f"the directory writer is {writer_role} "
                    f"({row['writer_ref']!r}), not fable",
                )
            )
        project_key, issue_id = lease.project_key, lease.issue_id
        custody = outstanding_review_custody_in(
            connection, project_key=project_key, issue_id=issue_id
        )
        submitted = row["submitted_candidate_sha"]
        if submitted is not None:
            pending = connection.execute(
                OBLIGATION_QUERIES["review_pending"],
                (project_key, issue_id, str(submitted)),
            ).fetchone()
            if pending is not None or any(
                item.candidate_sha == str(submitted) for item in custody
            ):
                found.append(
                    Obligation(
                        "review_pending",
                        str(submitted),
                        f"submitted candidate {str(submitted)[:12]} has no "
                        "settled review",
                    )
                )
        for item in custody:
            found.append(
                Obligation(
                    "review_custody",
                    item.event_id,
                    item.detail("lease reclamation"),
                )
            )

        def each(kind: str, parameters: tuple[Any, ...], column: str) -> None:
            for match in connection.execute(
                OBLIGATION_QUERIES[kind], parameters
            ).fetchall():
                identity = str(match[column])
                found.append(Obligation(kind, identity, f"{kind} {identity}"))

        each("wake_pending", (project_key, issue_id), "event_id")
        each("review_open", (project_key, issue_id), "review_id")
        each("acceptance_pending", (issue_id,), "issue_id")
        each("correction_pending", (project_key, issue_id), "correction_id")
        each(
            "assignment_live",
            (lease.lease_id, project_key, issue_id),
            "assignment_id",
        )
        each("claim_active", (project_key, issue_id), "claim_id")
        packet_query, packet_parameters = _packet_pending_query(
            lease.path, row["checkout_key"]
        )
        for match in connection.execute(packet_query, packet_parameters).fetchall():
            identity = str(match["packet_id"])
            found.append(
                Obligation("packet_pending", identity, f"packet_pending {identity}")
            )
        for match in connection.execute(
            OBLIGATION_QUERIES["child_started"], (project_key, issue_id)
        ).fetchall():
            identity = f"{match['session_id']}/{match['child_id']}"
            found.append(
                Obligation("child_started", identity, f"child_started {identity}")
            )
        each(
            "work_node_active",
            (project_key, issue_id, f"issue:{issue_id}"),
            "node_id",
        )
        each("ci_repair_wake", (project_key, lease.branch), "merge_sha")
        each("ci_repair_custody", (project_key, lease.branch), "custody_id")
        return tuple(found)

    def resolve_retention(
        self, lease: WorktreeLease, *, integration_branch: str
    ) -> Retention | None:
        """Truthful evidence that ``lease``'s current HEAD is retained
        outside the checkout (INFRA-386), persisted on the lease row when
        found (:meth:`WorktreeLeases.record_retention`, a compare-and-set
        on the lease id and current path).

        Evaluated cheapest-exact-first, never touching the feature branch
        (no fetch, no push -- a deleted or diverged feature branch is
        accepted as is, never recreated or rewritten):

        1. ``review_merged`` -- a ``reviews`` row for this project/issue
           in state ``merged`` whose ``reviewed_sha`` is exactly HEAD and
           whose ``merge_sha`` is set, with its settlement authorized
           (``review_custody._settlement_authorized_in``: the row is the
           deterministic ``review:<project>:<event_id>`` for its own
           wake) and no ``merge_settlements`` row for that wake in state
           ``failed``. ``ref`` = the merge sha.
        2. ``remote_verified`` -- the lease's own durable remote
           verification names exactly HEAD on the leased remote/branch
           (no age gate). ``ref`` = ``<remote>/<branch>@<sha>``.
        3. ``integration_contains`` -- after ``git fetch <remote>
           <integration_branch>`` (the INTEGRATION branch only), HEAD is
           reachable from ``<remote>/<integration_branch>``
           (``GitPort.remote_contains``). A merge sha of a merged review
           that reached the integration branch is covered by this step;
           the port has no free-form ancestry probe, so a merge sha not
           yet on the integration branch is not accepted here. A failed
           fetch is not evidence. ``ref`` = ``<remote>/<integration>``.
        """

        head = self._git.head_sha(Path(lease.path))
        retention = self._resolve_retention(
            lease, head=head, integration_branch=integration_branch
        )
        if retention is not None:
            self._leases.record_retention(
                lease.lease_id, path=lease.path, retention=retention
            )
        return retention

    def _resolve_retention(
        self,
        lease: WorktreeLease,
        *,
        head: str,
        integration_branch: str,
        git_path: Path | None = None,
    ) -> Retention | None:
        with self._leases.database.read_snapshot() as snapshot:
            merged = snapshot.execute(
                "SELECT event_id, merge_sha FROM reviews WHERE project_key = ? "
                "AND issue_id = ? AND reviewed_sha = ? AND state = 'merged' "
                "AND merge_sha IS NOT NULL AND merge_sha <> '' "
                "ORDER BY updated_at DESC, rowid DESC",
                (lease.project_key, lease.issue_id, head),
            ).fetchall()
            for row in merged:
                event_id = str(row["event_id"])
                if not _settlement_authorized_in(
                    snapshot,
                    project_key=lease.project_key,
                    issue_id=lease.issue_id,
                    event_id=event_id,
                    candidate_sha=head,
                ):
                    continue
                failed = snapshot.execute(
                    "SELECT 1 FROM merge_settlements WHERE project_key = ? "
                    "AND event_id = ? AND state = 'failed'",
                    (lease.project_key, event_id),
                ).fetchone()
                if failed is not None:
                    continue
                return Retention("review_merged", str(row["merge_sha"]))
        if (
            lease.remote_verified_at is not None
            and lease.verified_sha == head
            and lease.verified_remote == lease.remote
            and lease.verified_branch == lease.branch
        ):
            return Retention(
                "remote_verified", f"{lease.remote}/{lease.branch}@{head}"
            )
        # INFRA-610: a checkout with no ``.git`` link reads its evidence
        # from the main repository (``git_path``), whose refs it shares.
        path = git_path if git_path is not None else Path(lease.path)
        try:
            self._git.fetch(path, lease.remote, integration_branch)
        except GitError:
            return None
        if self._git.remote_contains(path, head, lease.remote, integration_branch):
            return Retention(
                "integration_contains", f"{lease.remote}/{integration_branch}"
            )
        return None

    def reclaim_requested(
        self,
        project_key: str,
        *,
        limit: int = 8,
        now: datetime | None = None,
        integration_branch: str,
        ignore_backoff: bool = False,
    ) -> dict[str, list[dict[str, Any]]]:
        """The bounded automatic attempt (INFRA-386): drain up to
        ``limit`` requested leases of ``project_key`` in request order.

        Entry point: the daemon maintenance tick and the startup retry
        (sibling S3) call this, as does the ``worktree-cleanup`` CLI
        without ``--report``; nothing here stops a process, pushes,
        fetches the feature branch, mutates a review or deletes a
        branch.

        First (INFRA-471, INFRA-531): :meth:`WorktreeLeases.
        settle_done_issues` -- every ``done`` issue of ``project_key``
        that still holds an open record (a live lease never requested,
        an active claim, a planned rework packet) is settled here through
        the same ``queue.settle_terminal_issue_in`` its Done write uses,
        under its own transaction, before selection below runs. This
        makes every entry point self-healing for that class instead of
        deferring on a finished issue's leftovers until an operator
        clears them by hand.

        Selection: ``cleanup_requested_at IS NOT NULL AND state IN
        ('active', 'checkpointed') AND (cleanup_next_after IS NULL OR
        cleanup_next_after <= now) ORDER BY cleanup_requested_at LIMIT
        limit``. Per lease, in order:

        1. :meth:`resolve_obligations` on one read snapshot, against
           ONE process listing taken for the whole sweep (INFRA-432's
           :meth:`_batch_process_scan`, so N leases walk the process
           table once, not N times). Any
           obligation DEFERS: ``WorktreeLeases.defer_cleanup``
           (attempts+1, ``cleanup_last_reason = <kind>:<identity>``,
           ``cleanup_next_after = now + 1,2,4..60 min``) plus one
           ``worktree.cleanup_deferred`` event -- no other write.
        2. Git evidence (status, HEAD). A failure defers
           ``git_unavailable:<error>`` -- EXCEPT (correction c44c5c49
           P2) when the checkout is gone from BOTH ``git worktree
           list`` and the filesystem (:meth:`_checkout_absent`): there
           is then no directory to inspect, archive or remove, so the
           lease is claimed (``absent``) and converged through the SAME
           :meth:`_converge_removed` receipt a crashed removal uses,
           settling on the FIRST attempt instead of deferring
           ``git_unavailable:GitError`` on every attempt forever.
        3. :meth:`resolve_retention` (persisted; F4: resolving to none
           CLEARS a previous attempt's stale ``retained_kind``/``ref`` so
           the claim below binds to what THIS attempt found). A dirty
           tree or an unretained HEAD needs the injected
           :class:`RecoveryArchivePort`: absent -> defer
           ``archive_unavailable`` (dirty) or ``no_retention_evidence``
           (clean, unretained); present -> the receipt is journaled
           (``worktree.recovery_archived``) BEFORE any claim -- once per
           distinct digest per lease (F3: a re-attempt handed the same
           idempotent receipt journals nothing); an archive failure
           defers ``archive_failed:<type>``.
        4. ``WorktreeLeases.claim_requested_cleanup`` (binds the persisted
           retention, keeps the INFRA-361 review-custody refusal, and F5:
           re-runs :meth:`_resolve_obligations_in` on the claim's own
           connection so an obligation committed after step 1 refuses
           typed) -> a re-check under the claim (HEAD unchanged, the
           working tree exactly as archived or clean, no late-bound
           process; a miss releases the claim to the state it came from
           and defers ``head_moved``/``dirty``/``process_active``) ->
           removal: a clean tree by ``git worktree remove`` (never
           ``--force``); an archived DIRTY tree only after the port
           re-verifies the receipt on disk (a miss releases and defers
           ``archive_unverified``) and then by
           ``GitPort.worktree_remove_force`` -- plain removal refuses a
           modified or untracked tree, so the receipt-gated path is the
           forced one's only caller -- then ``git worktree prune``,
           registration re-checked -> ``record_reclaimed``. A failure
           before the removal releases the claim and defers
           ``remove_refused``; after it the claim is KEPT for
           ``reconcile`` and the lease is reported deferred
           ``removal_incomplete`` with ``next_after`` ``None``.

        Retry and recovery: a transient SQLite lock (:func:`_is_transient_
        lock_error`) on any per-lease compare-and-set is retried three
        times (0.1/0.3/0.9 s); past that budget the lease is reported
        deferred ``database_locked`` with no durable write and stays
        queued. Every other exception propagates. Re-running this with
        the same input is harmless: a reclaimed lease is no longer
        selected, a deferred one waits out its backoff.

        Returns ``{"reclaimed": [...], "deferred": [{lease_id, path,
        reason, next_after}], "archived": [{lease_id, path, archive_path,
        archive_digest}]}`` -- ``archived`` lists only receipts newly
        journaled by this call.
        """

        if limit <= 0:
            raise ValueError("limit must be positive")
        if not integration_branch.strip():
            raise ValueError("an integration branch is required")
        moment = now or self._now()
        # INFRA-471/531: a done issue's leftovers (an unrequested lease,
        # an active claim, a planned rework packet) are settled here, so
        # every entry point converges them.
        # Best-effort: the SAME transient-lock retry every per-lease
        # compare-and-set below gets, but its own persistent lock is
        # swallowed rather than raised -- this is a self-heal step, not
        # a precondition, and it has no single lease of its own to
        # report deferred against. A sustained lock here simply means
        # this round makes no new progress on THIS class; the next
        # attempt (this method is idempotent -- replay requests nothing
        # already requested) tries again.
        with suppress(_LockBudgetExhausted):
            self._retry_locked(
                lambda: self._leases.settle_done_issues(project_key)
            )
        result: dict[str, list[dict[str, Any]]] = {
            "reclaimed": [],
            "deferred": [],
            "archived": [],
        }
        # INFRA-610 crash recovery, before selection: (1) a tombstone a
        # removal renamed its checkout to but did not finish deleting is
        # deleted now; (2) an AUTOMATIC claim whose owner died past the
        # claim TTL is resumed through the same ``_resume_cleanup`` the
        # manual ``reconcile`` uses -- converged when the checkout is
        # already gone, else released so the selection below retries it.
        self._sweep_lease_tombstones(project_key)
        self._prune_live_test_artifacts(project_key, now=moment)
        self._resume_stale_requested_claims(project_key, limit=limit, result=result)
        placeholders = _sql_in(CLEANUP_REQUESTABLE_STATES)
        rows = self._leases.database.execute(
            "SELECT lease_id FROM worktree_leases WHERE project_key = ? "
            f"AND cleanup_requested_at IS NOT NULL AND state IN ({placeholders}) "
            "AND (cleanup_next_after IS NULL OR cleanup_next_after <= ?) "
            "ORDER BY cleanup_requested_at ASC, rowid ASC LIMIT ?",
            (
                project_key,
                (
                    datetime.max.replace(tzinfo=UTC) if ignore_backoff else moment
                ).isoformat(),
                limit,
            ),
        ).fetchall()
        # INFRA-432, folded in: one process listing for the whole sweep,
        # threaded into every lease's obligation resolution. The
        # re-check under the claim below deliberately takes a FRESH one
        # -- that pass exists to catch what changed since this listing.
        scan = self._batch_process_scan()
        for row in rows:
            lease = self._leases.get(str(row["lease_id"]))
            if (
                lease.state not in CLEANUP_REQUESTABLE_STATES
                or lease.cleanup_requested_at is None
            ):
                continue
            outcome = self._reclaim_requested_one(
                lease,
                now=moment,
                integration_branch=integration_branch,
                candidates=scan,
            )
            for key, items in outcome.items():
                result[key].extend(items)
        return result

    def _sweep_lease_tombstones(self, project_key: str) -> TombstoneSweep:
        """INFRA-610: finish a reclaim tombstone beside any of
        ``project_key``'s lease paths (a removal renames the checkout to a
        sibling ``.hermes-reclaim.*`` name before deleting it, so a crash
        mid-delete leaves only that). Only a tombstone older than the
        claim TTL -- a younger one may belong to a removal still running,
        which may yet rename it back -- and at most ONE per pass, within
        the per-tombstone delete budget, so a pass never stalls on a huge
        tree; the rest wait for the next pass. One that cannot be deleted
        is journaled (:func:`journal_tombstone_failures`) and skipped, so
        it never starves the ones after it. Best-effort; never raises."""

        try:
            rows = self._leases.database.execute(
                "SELECT DISTINCT path FROM worktree_leases WHERE project_key = ?",
                (project_key,),
            ).fetchall()
            sweep = sweep_reclaim_tombstones(
                (Path(str(row["path"])).parent for row in rows),
                min_age_seconds=self._cleanup_claim_ttl,
                limit=1,
            )
        except Exception:
            return TombstoneSweep()
        journal_tombstone_failures(
            self._leases.database, sweep, project_key=project_key
        )
        return sweep

    def _prune_live_test_artifacts(self, project_key: str, *, now: datetime) -> int:
        """INFRA-610 (correction 8364c2c5 F): delete aged, git-ignored
        test-output folders (``git.TEST_ARTIFACT_DIR_NAMES``) from each
        live (``active``/``checkpointed``) checkout of ``project_key``;
        a folder with anything modified within
        :data:`TEST_ARTIFACT_MAX_AGE` of ``now`` is kept. Each lease with
        a deletion gets one ``worktree.test_artifacts_pruned`` event
        naming the folders -- including the ones deleted before a later
        folder in the same checkout failed. A port without the capability
        prunes nothing. Best-effort per lease; never raises. Returns how many
        folders were deleted."""

        prune = getattr(self._git, "prune_aged_ignored_artifacts", None)
        if prune is None:
            return 0
        cutoff = (now - TEST_ARTIFACT_MAX_AGE).timestamp()
        states = _sql_in(CLEANUP_REQUESTABLE_STATES)
        try:
            rows = self._leases.database.execute(
                "SELECT lease_id, path FROM worktree_leases WHERE project_key = ? "
                f"AND state IN ({states}) ORDER BY rowid",
                (project_key,),
            ).fetchall()
        except sqlite3.Error:
            return 0
        total = 0
        for row in rows:
            path = Path(str(row["path"]))
            try:
                if not (path / ".git").exists():
                    continue
                pruned = prune(path, older_than=cutoff)
            except ArtifactPruneError as error:
                # A later folder failed: the ones already deleted are
                # still journaled, then the pass moves to the next lease.
                pruned = error.pruned
            except Exception:
                continue
            if not pruned:
                continue
            total += len(pruned)
            with (
                suppress(Exception),
                self._leases.database.transaction() as connection,
            ):
                EventStore(self._leases.database).append(
                    connection,
                    EventInput(
                        event_type=WORKTREE_TEST_ARTIFACTS_PRUNED_EVENT,
                        aggregate_type="worktree_lease",
                        aggregate_id=str(row["lease_id"]),
                        payload={
                            "project_key": project_key,
                            "path": str(path),
                            "pruned": [os.path.relpath(item, path) for item in pruned],
                        },
                    ),
                )
        return total

    def _registered(self, lease: WorktreeLease) -> bool:
        """Whether ``git worktree list`` of the lease's repository still
        names ``lease.path`` (realpaths compared, so ``/tmp`` versus
        ``/private/tmp`` never splits one checkout in two). Raises what
        the port raises."""

        return path_listed(lease.path, self._git.worktree_list(Path(lease.repo_path)))

    def _resume_stale_requested_claims(
        self,
        project_key: str,
        *,
        limit: int,
        result: dict[str, list[dict[str, Any]]],
    ) -> None:
        """INFRA-610: an automatic (requested) cleanup claim whose owner
        died -- mid-removal included -- stays ``reclaiming`` and was
        selected by nothing but a manual ``reconcile``. Resume each one
        past the claim TTL here (at most ``limit``).

        Resumed (``_resume_cleanup``) ONLY when nothing exists at the
        path: the resume finishes a prune the dead removal never ran
        (crash between move-aside and prune) and converges to
        ``reclaimed`` once git no longer registers the path either
        (critique 5 -- a directory git forgot is a repair, never a
        settlement). A never-checkpointed claim whose directory is still
        on disk -- registered or not -- is taken over and released to
        ``active`` with its request intact, so the selection that
        follows re-runs the full chain on it. A checkpointed one whose
        directory is still on disk is left alone: the operator's
        ``reconcile`` re-runs the durable-proof path on it while git
        still registers it, but converges an UNREGISTERED one as removed
        without looking at the directory, so that case needs the
        operator to inspect the directory first."""

        stale_before = (
            self._now() - timedelta(seconds=self._cleanup_claim_ttl)
        ).isoformat()
        rows = self._leases.database.execute(
            "SELECT lease_id FROM worktree_leases WHERE project_key = ? "
            "AND state = 'reclaiming' AND cleanup_requested_at IS NOT NULL "
            "AND cleanup_claimed_at <= ? "
            "ORDER BY cleanup_claimed_at ASC, rowid ASC LIMIT ?",
            (project_key, stale_before, limit),
        ).fetchall()
        for row in rows:
            lease = self._leases.get(str(row["lease_id"]))
            on_disk = os.path.lexists(lease.path)
            if lease.checkpoint_id is not None and on_disk:
                continue
            if on_disk:
                owner = self._ids()
                with suppress(CleanupBlocked, sqlite3.OperationalError):
                    if self._leases.recover_cleanup(
                        lease.lease_id, owner=owner, stale_before=stale_before
                    ):
                        self._leases.release_requested_cleanup(
                            lease.lease_id,
                            owner=owner,
                            restore_state="active",
                            reason="requested_cleanup_resumed",
                        )
                continue
            try:
                resumed = self._resume_cleanup(lease)
            except (CleanupBlocked, GitError, sqlite3.OperationalError):
                continue
            result["reclaimed"].append(
                {
                    "lease_id": lease.lease_id,
                    "issue_id": lease.issue_id,
                    "path": resumed.path,
                    "resumed": True,
                }
            )

    def _issue_done(self, lease: WorktreeLease) -> bool:
        """Whether ``lease``'s issue is ``done`` (merged and settled)."""

        return (
            self._leases.database.execute(
                "SELECT 1 FROM admitted_issues WHERE issue_id = ? AND state = 'done'",
                (lease.issue_id,),
            ).fetchone()
            is not None
        )

    def _archive_committed(
        self, lease: WorktreeLease, head: str
    ) -> ArchiveReceipt:
        """INFRA-610: bundle the lease branch's committed work from the
        MAIN repository (the checkout itself may have no ``.git``).
        Raises :class:`_RequestedCleanupHalted` (``removed=False``) with
        the typed reason when no archive can be written."""

        if self._recovery_archive is None:
            raise _RequestedCleanupHalted("no_retention_evidence", removed=False)
        try:
            receipt = self._recovery_archive.archive_committed(
                lease, Path(lease.repo_path), head
            )
        except Exception as error:
            raise _RequestedCleanupHalted(
                f"archive_failed:{type(error).__name__}", removed=False
            ) from error
        assert receipt is not None
        return receipt

    def _journal_receipt(
        self,
        lease: WorktreeLease,
        *,
        item: Mapping[str, Any],
        outcome: dict[str, list[dict[str, Any]]],
        head: str,
        dirty: bool,
        retention: Retention | None,
        receipt: ArchiveReceipt,
    ) -> None:
        """Journal one recovery-archive receipt BEFORE any claim
        (``worktree.recovery_archived``, once per distinct digest per
        lease, F3) and list it in ``outcome["archived"]`` when new."""

        journaled = self._retry_locked(
            lambda: self._leases.record_recovery_archived(
                lease.lease_id,
                path=lease.path,
                head_sha=head,
                dirty=dirty,
                retention=retention,
                receipt=receipt,
            )
        )
        if journaled:
            outcome["archived"].append(
                {
                    **item,
                    "head_sha": head,
                    "archive_path": receipt.path,
                    "archive_digest": receipt.digest,
                }
            )

    def _claim_requested(
        self,
        lease: WorktreeLease,
        *,
        retention: Retention | None,
        archived: bool,
        defer: Callable[[str], None],
        absent: bool = False,
    ) -> tuple[str, str] | None:
        """``WorktreeLeases.claim_requested_cleanup`` for one requested
        lease -> ``(owner, restore_state)``, or ``None`` after deferring
        the typed refusal. F5: the claim re-runs the same obligation
        resolution on its own connection inside its BEGIN IMMEDIATE; the
        INFRA-361 review-custody fence there defers
        ``review_custody_active``. A lock past the retry budget raises
        :class:`_LockBudgetExhausted` to the caller."""

        owner = self._ids()
        try:
            restore_state = self._retry_locked(
                lambda: self._leases.claim_requested_cleanup(
                    lease.lease_id,
                    owner=owner,
                    path=lease.path,
                    retention=retention,
                    archived=archived,
                    absent=absent,
                    obligations=lambda connection: self._resolve_obligations_in(
                        connection, lease
                    ),
                )
            )
        except CleanupClaimRefused as refused:
            defer(refused.reason)
            return None
        except CleanupBlocked:
            defer("review_custody_active")
            return None
        return owner, restore_state

    def _reclaim_unlinked_checkout(
        self,
        lease: WorktreeLease,
        *,
        item: Mapping[str, Any],
        defer: Callable[[str], None],
        outcome: dict[str, list[dict[str, Any]]],
        integration_branch: str,
    ) -> dict[str, list[dict[str, Any]]] | None:
        """INFRA-610 shape (a): the leased directory exists but its
        ``.git`` link is gone -- an earlier removal died after deleting
        it -- so every git command inside it fails and the ordinary path
        deferred ``git_unavailable`` forever. Only for a ``done`` issue
        (otherwise deferred ``git_link_missing``, untouched).

        Contract. Entry point: :meth:`_reclaim_requested_one`, before any
        git command runs inside the directory. Identity: the lease row
        (path, repo, branch) and git's own records only.

        * Still registered (``<repo>/.git/worktrees/<id>`` exists): the
          link is recreated and proven (``GitPort.repair_worktree_link``)
          and ``None`` is returned -- the caller then runs the ORDINARY
          status -> classify -> archive -> claim -> remove chain, so an
          edit or untracked file is archived (or the lease deferred)
          exactly as in any dirty checkout. An unprovable repair defers
          ``git_link_repair_failed`` with the directory as found.
        * Registration gone too: the tree is compared with the local
          branch head through a temporary index
          (``GitPort.classify_unlinked_dirt``); anything HEAD does not
          recreate defers ``unlinked_dirty`` and nothing is removed (no
          archive can be taken from a tree git cannot enter; the stuck
          fence surfaces it). Otherwise retention is resolved against
          the main repository, an unretained head is bundled from it
          (:meth:`_archive_committed`) and journaled BEFORE the claim --
          never removed with commits neither pushed nor bundled. Under
          the claim the directory must still have no ``.git``, the branch
          head and the temporary-index dirt must read back identical and
          no process may be bound; then ``GitPort.remove_unlinked_checkout``
          (move aside, prune, delete) and ``record_reclaimed``.

        Retry/crash: every refusal releases the claim to the state it
        came from and defers (backoff); a crash after the move-aside
        leaves only a tombstone and a stale claim, both finished by the
        next pass. Competing mutation: the claim's compare-and-set lets
        one sweep through; a concurrent one sees ``reclaiming`` and is
        not selected.
        """

        if not self._issue_done(lease):
            defer("git_link_missing")
            return outcome
        path = Path(lease.path)
        repo_path = Path(lease.repo_path)
        try:
            registered = self._registered(lease)
        except Exception as error:
            defer(f"git_unavailable:{type(error).__name__}")
            return outcome
        if registered:
            try:
                repaired = self._git.repair_worktree_link(repo_path, path)
            except Exception:
                repaired = False
            if repaired:
                return None
            defer("git_link_repair_failed")
            return outcome
        if not lease.branch:
            defer("no_head_evidence")
            return outcome
        try:
            head = self._git.local_branch_head(repo_path, lease.branch)
            dirt = (
                None
                if head is None
                else self._git.classify_unlinked_dirt(repo_path, path, head)
            )
        except Exception as error:
            defer(f"git_unavailable:{type(error).__name__}")
            return outcome
        if head is None or dirt is None:
            defer("no_head_evidence")
            return outcome
        if not dirt.regenerable:
            defer("unlinked_dirty")
            return outcome
        retention = self._resolve_retention(
            lease, head=head, integration_branch=integration_branch, git_path=repo_path
        )
        try:
            self._retry_locked(
                lambda: self._leases.record_retention(
                    lease.lease_id, path=lease.path, retention=retention
                )
            )
            archived = False
            if retention is None:
                try:
                    receipt = self._archive_committed(lease, head)
                except _RequestedCleanupHalted as halted:
                    defer(halted.reason)
                    return outcome
                self._journal_receipt(
                    lease,
                    item=item,
                    outcome=outcome,
                    head=head,
                    dirty=False,
                    retention=None,
                    receipt=receipt,
                )
                archived = True
            claimed = self._claim_requested(
                lease, retention=retention, archived=archived, defer=defer
            )
        except _LockBudgetExhausted:
            outcome["deferred"].append(
                {**item, "reason": "database_locked", "next_after": None}
            )
            return outcome
        if claimed is None:
            return outcome
        owner, restore_state = claimed

        def release(reason: str) -> None:
            self._retry_locked(
                lambda: self._leases.release_requested_cleanup(
                    lease.lease_id,
                    owner=owner,
                    restore_state=restore_state,
                    reason=reason,
                )
            )
            defer(reason)

        # Correction 8364c2c5 C: every release() below, like the
        # ordinary chain's, runs under the lock budget; a lock past it is
        # this lease's ``database_locked`` deferral, never an exception
        # that ends the whole sweep. The claim a failed release strands
        # is the stale-claim recovery's (``_resume_stale_requested_claims``).
        try:
            if os.path.lexists(path / ".git"):
                release("state_changed:git_link_present")
                return outcome
            try:
                head_now = self._git.local_branch_head(repo_path, lease.branch)
                dirt_now = (
                    None
                    if head_now is None
                    else self._git.classify_unlinked_dirt(repo_path, path, head_now)
                )
            except Exception as error:
                release(f"git_unavailable:{type(error).__name__}")
                return outcome
            if head_now != head:
                release("head_moved")
                return outcome
            if dirt_now != dirt:
                release("dirty")
                return outcome
            lingering = self._bound_processes(path)
            if lingering:
                release(f"process_active:{lingering[0].lease_id}")
                return outcome
            try:
                self._git.remove_unlinked_checkout(repo_path, path)
            except GitError as error:
                release(f"remove_refused:{type(error).__name__}")
                return outcome
            self._retry_locked(
                lambda: self._leases.record_reclaimed(lease.lease_id, owner=owner)
            )
        except _LockBudgetExhausted:
            outcome["deferred"].append(
                {**item, "reason": "database_locked", "next_after": None}
            )
            return outcome
        outcome["reclaimed"].append(
            {
                **item,
                "head_sha": head,
                "retained_kind": None if retention is None else retention.kind,
                "retained_ref": None if retention is None else retention.ref,
                "archived": archived,
                "recovered": "git_link_missing",
            }
        )
        return outcome

    def _reclaim_requested_one(
        self,
        lease: WorktreeLease,
        *,
        now: datetime,
        integration_branch: str,
        candidates: Sequence[ProcessCandidate] | None = None,
    ) -> dict[str, list[dict[str, Any]]]:
        outcome: dict[str, list[dict[str, Any]]] = {
            "reclaimed": [],
            "deferred": [],
            "archived": [],
        }
        item = {
            "lease_id": lease.lease_id,
            "issue_id": lease.issue_id,
            "path": lease.path,
        }

        def defer(reason: str) -> None:
            try:
                deferred = self._retry_locked(
                    lambda: self._leases.defer_cleanup(
                        lease.lease_id, path=lease.path, reason=reason, now=now
                    )
                )
            except _LockBudgetExhausted:
                outcome["deferred"].append(
                    {**item, "reason": "database_locked", "next_after": None}
                )
                return
            outcome["deferred"].append(
                {
                    **item,
                    "reason": reason,
                    "next_after": None if deferred is None else deferred[1],
                }
            )

        obligations = self.resolve_obligations(lease, candidates=candidates)
        if obligations:
            defer(obligations[0].reason)
            return outcome
        path = Path(lease.path)
        recovered: str | None = None
        # INFRA-610 shape (a): a real directory with no ``.git`` entry is
        # a checkout whose removal died half-way. Asked BEFORE any git
        # command runs inside it: git would otherwise walk UP to whatever
        # repository encloses the path and answer for the wrong tree.
        if (
            path.is_dir()
            and not path.is_symlink()
            and not os.path.lexists(path / ".git")
        ):
            unlinked = self._reclaim_unlinked_checkout(
                lease,
                item=item,
                defer=defer,
                outcome=outcome,
                integration_branch=integration_branch,
            )
            if unlinked is not None:
                return unlinked
            # The link was repaired and proven: the ordinary chain below
            # now inspects, archives and removes it like any checkout.
            recovered = "git_link_repaired"
        try:
            status = self._git.status_of(path)
            head = self._git.head_sha(path)
        except Exception as error:
            # Correction c44c5c49 P2: the ONE way this raises for a
            # lease with no obligations is a checkout that is not there
            # to be inspected. If it is gone BOTH ways
            # (:meth:`_checkout_absent`) there is nothing to archive and
            # nothing to force-remove, and deferring
            # ``git_unavailable:GitError`` here would repeat on every
            # attempt forever; converge it instead, through the SAME
            # ``_converge_removed`` receipt a crashed removal uses. The
            # test is asked HERE rather than ahead of ``status_of`` so
            # the healthy lease -- the overwhelming majority -- runs no
            # extra ``git worktree list`` per attempt per tick.
            if self._checkout_absent(lease, path):
                return self._settle_absent_checkout(
                    lease, item=item, defer=defer, outcome=outcome
                )
            defer(f"git_unavailable:{type(error).__name__}")
            return outcome
        dirty = not status.clean
        retention = self._resolve_retention(
            lease, head=head, integration_branch=integration_branch
        )
        # INFRA-610 shape (b): a removal that died mid-delete leaves the
        # git metadata intact but thousands of tracked files missing, so
        # the tree reads dirty and the diff archive of every deletion is
        # what failed (``archive_failed``) or timed out. When the issue is
        # done and EVERY pending change is one git recreates from HEAD
        # (``classify_dirt().regenerable``: deletions and HEAD-identical
        # untracked files only), the dirt holds no work; only the
        # committed HEAD needs evidence (retention, else a bundle from
        # the main repository), and removal is forced under the claim
        # only if ``classify_dirt`` reads back IDENTICAL.
        regenerable_dirt: WorktreeDirt | None = None
        if dirty and self._issue_done(lease):
            try:
                dirt = self._git.classify_dirt(path)
            except Exception:
                dirt = None
            if dirt is not None and dirt.regenerable:
                regenerable_dirt = dirt
                recovered = recovered or "regenerable_dirt"
        try:
            # F4: persisted whether found or not -- ``None`` clears a
            # previous attempt's evidence so the claim binds to THIS
            # attempt's answer, never to columns HEAD has moved past.
            self._retry_locked(
                lambda: self._leases.record_retention(
                    lease.lease_id, path=lease.path, retention=retention
                )
            )
            archived = False
            receipt: ArchiveReceipt | None = None
            if regenerable_dirt is not None and retention is None:
                try:
                    receipt = self._archive_committed(lease, head)
                except _RequestedCleanupHalted as halted:
                    defer(halted.reason)
                    return outcome
                self._journal_receipt(
                    lease,
                    item=item,
                    outcome=outcome,
                    head=head,
                    dirty=False,
                    retention=None,
                    receipt=receipt,
                )
                archived = True
            elif regenerable_dirt is None and (dirty or retention is None):
                if self._recovery_archive is None:
                    defer("archive_unavailable" if dirty else "no_retention_evidence")
                    return outcome
                try:
                    receipt = self._recovery_archive.archive(lease, path, head)
                except Exception as error:
                    defer(f"archive_failed:{type(error).__name__}")
                    return outcome
                assert receipt is not None
                self._journal_receipt(
                    lease,
                    item=item,
                    outcome=outcome,
                    head=head,
                    dirty=dirty,
                    retention=retention,
                    receipt=receipt,
                )
                archived = True
            claimed = self._claim_requested(
                lease, retention=retention, archived=archived, defer=defer
            )
        except _LockBudgetExhausted:
            outcome["deferred"].append(
                {**item, "reason": "database_locked", "next_after": None}
            )
            return outcome
        if claimed is None:
            return outcome
        owner, restore_state = claimed
        try:
            self._remove_under_requested_claim(
                lease,
                owner,
                restore_state=restore_state,
                expected_head=head,
                expected_status=status,
                receipt=receipt,
                expected_dirt=regenerable_dirt,
            )
        except _RequestedCleanupHalted as halted:
            if halted.removed:
                outcome["deferred"].append(
                    {**item, "reason": halted.reason, "next_after": None}
                )
            else:
                defer(halted.reason)
            return outcome
        except _LockBudgetExhausted:
            outcome["deferred"].append(
                {**item, "reason": "database_locked", "next_after": None}
            )
            return outcome
        outcome["reclaimed"].append(
            {
                **item,
                "head_sha": head,
                "retained_kind": None if retention is None else retention.kind,
                "retained_ref": None if retention is None else retention.ref,
                "archived": archived,
                **({"recovered": recovered} if recovered else {}),
            }
        )
        return outcome

    def _checkout_absent(self, lease: WorktreeLease, path: Path) -> bool:
        """``True`` iff the leased checkout is gone BOTH ways (correction
        c44c5c49 P2): ``lease.path`` is absent from ``git worktree
        list`` for the lease's own repository AND nothing at all exists
        at that path (not a directory, not a file, not even a dangling
        symlink).

        Both halves are required and neither is inferred: a path git
        still registers is the ordinary removal path's, and a directory
        that exists while git has forgotten it is a repair, not a
        settlement. A ``worktree_list`` that fails proves nothing, so it
        answers ``False`` and the caller's normal path defers
        ``git_unavailable`` exactly as before. The filesystem half is
        asked FIRST because it is the cheap one and, for the ordinary
        lease whose checkout is right where it belongs, it answers
        without running ``git worktree list`` at all.
        """

        if path.exists() or path.is_symlink():
            return False
        repo_path = Path(lease.repo_path)
        try:
            registered = tuple(self._git.worktree_list(repo_path))
            if path_listed(lease.path, registered) and self._issue_done(lease):
                # INFRA-610, a deliberate narrowing of correction c44c5c49
                # P2's "a path git still registers is the ordinary removal
                # path's": that rule assumed the ordinary path could still
                # remove it, but with the directory already gone every
                # ordinary attempt fails ``git_unavailable`` forever (a
                # removal that died after deleting the tree, before prune).
                # ``git worktree prune`` drops exactly such a registration
                # -- its checkout is gone; a locked one it never drops --
                # so prune once and re-read. ONLY for a done issue: an
                # open issue's vanished checkout may be mid-relocation or
                # an operator's to restore, and keeps P2's defer.
                self._git.worktree_prune(repo_path)
                registered = tuple(self._git.worktree_list(repo_path))
        except Exception:
            return False
        return not path_listed(lease.path, registered)

    def _settle_absent_checkout(
        self,
        lease: WorktreeLease,
        *,
        item: Mapping[str, Any],
        defer: Callable[[str], None],
        outcome: dict[str, list[dict[str, Any]]],
    ) -> dict[str, list[dict[str, Any]]]:
        """Converge a requested lease whose checkout is already gone
        (correction c44c5c49 P2), under the same claim boundary and
        through the same ``_converge_removed`` receipt
        (``record_reclaimed`` -> ``worktree.reclaimed``) that a crashed
        removal converges through.

        No obligation reaches here: the caller resolved them first, so a
        SOL-held lease whose directory vanished still defers typed
        ``sol_writer:<role>`` and is never settled by this (Builder-side)
        custodian -- the Sol->fable writer return
        (``ReviewService.reconcile_merged_leases``) is what clears it,
        and only then does the lease become settleable here. Retention
        is recorded as ``None`` first (F4) so the claim binds to THIS
        attempt's answer rather than a previous attempt's stale columns;
        the claim is authorized by ``absent`` because there is nothing
        to retain evidence about and nothing to remove.
        """

        try:
            self._retry_locked(
                lambda: self._leases.record_retention(
                    lease.lease_id, path=lease.path, retention=None
                )
            )
            claimed = self._claim_requested(
                lease, retention=None, archived=False, defer=defer, absent=True
            )
        except _LockBudgetExhausted:
            outcome["deferred"].append(
                {**item, "reason": "database_locked", "next_after": None}
            )
            return outcome
        if claimed is None:
            return outcome
        owner, restore_state = claimed
        try:
            self._converge_removed(lease, owner)
        except CleanupBlocked as error:
            # ``_converge_removed`` prunes and re-reads the registration;
            # a failed prune (the GitError is the cause) or a path that
            # came back is not a settlement. Release the claim to the
            # state it came from and defer typed. Anything else
            # propagates, as everywhere else in this sweep, and a claim
            # it strands is the existing stale-claim recovery's.
            reason = (
                "path_reappeared"
                if error.__cause__ is None
                else f"git_unavailable:{type(error.__cause__).__name__}"
            )
            with suppress(Exception):
                self._retry_locked(
                    lambda: self._leases.release_requested_cleanup(
                        lease.lease_id,
                        owner=owner,
                        restore_state=restore_state,
                        reason=reason,
                    )
                )
            defer(reason)
            return outcome
        outcome["reclaimed"].append(
            {
                **item,
                "head_sha": None,
                "retained_kind": None,
                "retained_ref": None,
                "archived": False,
                "absent": True,
            }
        )
        return outcome

    def _remove_under_requested_claim(
        self,
        lease: WorktreeLease,
        owner: str,
        *,
        restore_state: str,
        expected_head: str,
        expected_status: WorktreeStatus,
        receipt: ArchiveReceipt | None,
        expected_dirt: WorktreeDirt | None = None,
    ) -> None:
        """Re-check, remove, prune and record under a held automatic claim
        (INFRA-386): :meth:`_finish_cleanup` WITHOUT ``request_stop`` (a
        bound process was already an obligation) and with the release
        restoring the exact pre-claim state. Raises
        :class:`_RequestedCleanupHalted`; ``removed`` tells the caller
        whether the claim was kept for ``reconcile``.

        ``receipt`` (F3) is the journaled recovery archive, or ``None``
        when the tree needed none. The working tree must read back
        EXACTLY as ``expected_status`` (the status the archive, if any,
        was taken from): any change since -- new, edited or removed
        uncommitted work -- halts ``dirty`` and releases, because the
        receipt does not cover it. A receipt-gated DIRTY tree is then
        re-verified through the port (``verify``) immediately before
        the ONLY forced removal in this module; an unverifiable archive
        halts ``archive_unverified`` with zero removal. A clean tree is
        removed by plain ``git worktree remove`` whether or not a
        receipt exists.

        ``expected_dirt`` (INFRA-610 shape (b)) is the caller's
        :meth:`GitPort.classify_dirt` proof that every pending change is
        one git recreates from HEAD: under the claim both the status AND
        a fresh ``classify_dirt`` (``--untracked-files=all``, so an edit
        inside an untracked directory or a changed untracked file's bytes
        is seen) must read back IDENTICAL, and the removal is then forced
        without a dirt receipt (the committed HEAD is covered by
        retention or the committed-bundle ``receipt``).
        """

        path = Path(lease.path)
        repo_path = Path(lease.repo_path)
        removed = False
        try:
            try:
                head = self._git.head_sha(path)
                status = self._git.status_of(path)
                lingering = self._bound_processes(path)
            except Exception as error:
                raise _RequestedCleanupHalted(
                    f"git_unavailable:{type(error).__name__}", removed=False
                ) from error
            if head != expected_head:
                raise _RequestedCleanupHalted("head_moved", removed=False)
            if expected_dirt is not None:
                try:
                    dirt = self._git.classify_dirt(path)
                except Exception as error:
                    raise _RequestedCleanupHalted(
                        f"git_unavailable:{type(error).__name__}", removed=False
                    ) from error
                if status != expected_status or dirt != expected_dirt:
                    raise _RequestedCleanupHalted("dirty", removed=False)
            elif not status.clean and (
                receipt is None or status != expected_status
            ):
                raise _RequestedCleanupHalted("dirty", removed=False)
            if lingering:
                raise _RequestedCleanupHalted(
                    f"process_active:{lingering[0].lease_id}", removed=False
                )
            if expected_dirt is not None:
                try:
                    self._git.worktree_remove_force(repo_path, path)
                except GitError as error:
                    raise _RequestedCleanupHalted(
                        f"remove_refused:{type(error).__name__}", removed=False
                    ) from error
            elif not status.clean:
                assert receipt is not None
                try:
                    verified = (
                        self._recovery_archive is not None
                        and self._recovery_archive.verify(receipt)
                    )
                except Exception:
                    verified = False
                if not verified:
                    raise _RequestedCleanupHalted("archive_unverified", removed=False)
                try:
                    self._git.worktree_remove_force(repo_path, path)
                except GitError as error:
                    raise _RequestedCleanupHalted(
                        f"remove_refused:{type(error).__name__}", removed=False
                    ) from error
            else:
                try:
                    self._git.worktree_remove(repo_path, path)
                except GitError as error:
                    raise _RequestedCleanupHalted(
                        f"remove_refused:{type(error).__name__}", removed=False
                    ) from error
            removed = True
            try:
                self._git.worktree_prune(repo_path)
                still = path_listed(lease.path, self._git.worktree_list(repo_path))
            except GitError as error:
                raise _RequestedCleanupHalted(
                    "removal_incomplete", removed=True
                ) from error
            if still:
                raise _RequestedCleanupHalted("removal_incomplete", removed=True)
        except _RequestedCleanupHalted as halted:
            reason = halted.reason
            if not removed:
                self._retry_locked(
                    lambda: self._leases.release_requested_cleanup(
                        lease.lease_id,
                        owner=owner,
                        restore_state=restore_state,
                        reason=reason,
                    )
                )
            raise
        self._retry_locked(
            lambda: self._leases.record_reclaimed(lease.lease_id, owner=owner)
        )

    def _retry_locked(self, operation: Callable[[], Any]) -> Any:
        """Run one per-lease compare-and-set, retrying a transient SQLite
        lock :data:`_LOCK_RETRY_DELAYS` times; raise
        :class:`_LockBudgetExhausted` past the budget. Anything that is
        not a transient lock propagates unchanged."""

        attempt = 0
        while True:
            try:
                return operation()
            except sqlite3.OperationalError as error:
                if not is_lock_wait_timeout(error):
                    raise
                if attempt >= len(_LOCK_RETRY_DELAYS):
                    raise _LockBudgetExhausted(str(error)) from error
                self._sleep(_LOCK_RETRY_DELAYS[attempt])
                attempt += 1

    def report_remaining(
        self,
        project_key: str,
        *,
        git_worktrees: Sequence[str],
        protected: ProtectedPaths | None = None,
    ) -> list[dict[str, Any]]:
        """Every live lease of ``project_key`` and every registered git
        worktree no lease names, each with its owning obligation(s) or
        its eligibility (INFRA-386). Strictly read-only; reuses
        :meth:`WorktreeLeases.inventory` for the shapes and path
        ownership, and :meth:`resolve_obligations` (queries in
        :data:`OBLIGATION_QUERIES`) per lease.

        ``protected`` (correction c44c5c49 P1) is the untracked sweep's
        OWN hard-exclusion set (:func:`protected_worktree_paths`),
        resolved by the composing caller from the project's
        ``repo_path``, its ``lead_cwd``, the main working tree and the
        state dir. Any path :func:`_untracked_sweep_excluded` -- the one
        predicate the sweep itself asks -- names is reported
        ``status='protected'`` with ``protected_reason`` set to the
        excluding rule, and SHORT-CIRCUITS before any obligation is
        resolved: no registry read, no process listing, no packet query,
        so a protected row can never carry a ``live_process`` detail
        telling an agent to ``kill`` the operator's own shell. Omitted,
        nothing is protected and every row is classified as before --
        which is only correct for a caller that already excluded them.

        Each entry: ``path``, ``lease_id`` (``None`` for an untracked
        worktree), ``issue_id``, ``branch``, ``state`` (the lease state,
        ``'untracked'``, or ``'protected'`` for a protected path no
        lease names), ``exists``, ``pending_packets``,
        ``cleanup_requested_at``, ``cleanup_reason``,
        ``cleanup_attempts``, ``cleanup_last_reason``,
        ``cleanup_next_after``, ``retained_kind``, ``retained_ref``,
        ``protected_reason`` (``None`` unless protected),
        ``obligations`` (``[{kind, identity, detail}]``) and ``status``:
        ``'protected'`` (a hard exclusion -- the sweep would never act
        on it), ``'held'`` (at least one obligation), ``'reclaiming'``
        (claimed for removal), ``'requested'`` (no obligation, queued
        for the automatic attempt) or ``'eligible'`` (no obligation, not
        yet requested -- nothing active needs it; every such row is one
        the sweep would actually reclaim). An untracked worktree's
        obligations are ``process_active`` (registry cwd),
        ``live_process`` (INFRA-432's gate, folded in) and
        ``packet_pending`` (nonterminal packets naming the path).

        Note on ``sol_writer``: a lease whose ``writer_role`` is not
        ``fable`` reports that obligation for as long as the row keeps
        the role -- including after Sol RELINQUISHED the directory,
        because relinquishing records the handback without resetting
        ``writer_role``; only ``reviews.reconcile_merged_leases`` (the
        Sol->Fable writer return) clears it. Cleanup never transfers
        writers, so such a lease stays ``held`` here until that return
        runs; the report names the fact, it does not resolve it.
        """

        observations = self._leases.inventory(
            git_worktrees=git_worktrees, project_key=project_key
        )
        leases_by_id = {
            lease.lease_id: lease for lease in self._leases.active(project_key)
        }
        report: list[dict[str, Any]] = []
        # INFRA-432, folded in: one listing for the whole report, so a
        # 50-lease inventory walks the process table once. Correction
        # c44c5c49 P1 made it LAZY: a report whose every row is
        # protected resolves no obligation at all, so it never walks
        # the process table either.
        cached_scan: list[tuple[ProcessCandidate, ...] | None] = []

        def scan_once() -> tuple[ProcessCandidate, ...] | None:
            if not cached_scan:
                cached_scan.append(self._batch_process_scan())
            return cached_scan[0]

        with self._leases.database.read_snapshot() as snapshot:
            for observation in observations:
                if observation.state == "reclaimed":
                    continue
                protected_reason = (
                    None
                    if protected is None
                    else _untracked_sweep_excluded(
                        observation.path, protected=protected
                    )
                )
                if observation.lease_id is None:
                    if protected_reason is not None:
                        # The sweep's own exclusion, before any
                        # obligation: nothing here is read from the
                        # registry, the process table or the packet
                        # rows, so the row carries no kill instruction.
                        report.append(
                            {
                                "path": observation.path,
                                "lease_id": None,
                                "issue_id": None,
                                "branch": None,
                                "state": "protected",
                                "exists": observation.exists,
                                "pending_packets": observation.pending_packets,
                                "cleanup_requested_at": None,
                                "cleanup_reason": None,
                                "cleanup_attempts": 0,
                                "cleanup_last_reason": None,
                                "cleanup_next_after": None,
                                "retained_kind": None,
                                "retained_ref": None,
                                "protected_reason": protected_reason,
                                "obligations": [],
                                "status": "protected",
                            }
                        )
                        continue
                    obligations: list[Obligation] = []
                    try:
                        bound = self._bound_processes(Path(observation.path))
                    except Exception as error:
                        obligations.append(
                            Obligation(
                                "ports_unavailable",
                                type(error).__name__,
                                "the process registry could not be read",
                            )
                        )
                    else:
                        obligations.extend(
                            Obligation(
                                "process_active",
                                str(process.lease_id),
                                f"process lease {process.lease_id} is bound "
                                f"inside {observation.path}",
                            )
                            for process in bound
                        )
                    live = self._live_process_obligation(
                        Path(observation.path), scan_once()
                    )
                    if live is not None:
                        obligations.append(live)
                    for match in snapshot.execute(
                        OBLIGATION_QUERIES["packet_pending"],
                        (observation.path, _like_prefix(observation.path)),
                    ).fetchall():
                        identity = str(match["packet_id"])
                        obligations.append(
                            Obligation(
                                "packet_pending", identity, f"packet_pending {identity}"
                            )
                        )
                    report.append(
                        {
                            "path": observation.path,
                            "lease_id": None,
                            "issue_id": None,
                            "branch": None,
                            "state": "untracked",
                            "exists": observation.exists,
                            "pending_packets": observation.pending_packets,
                            "cleanup_requested_at": None,
                            "cleanup_reason": None,
                            "cleanup_attempts": 0,
                            "cleanup_last_reason": None,
                            "cleanup_next_after": None,
                            "retained_kind": None,
                            "retained_ref": None,
                            "protected_reason": None,
                            "obligations": _obligation_dicts(obligations),
                            "status": "held" if obligations else "eligible",
                        }
                    )
                    continue
                lease = leases_by_id.get(observation.lease_id)
                if lease is None:
                    continue
                if protected_reason is not None:
                    # A LEASED row at a protected path keeps its lease
                    # state (the lease is real), but is never reported
                    # eligible and resolves no obligation either.
                    obligations = []
                    status = "protected"
                else:
                    obligations = list(
                        self._resolve_obligations_in(snapshot, lease, scan_once())
                    )
                    if lease.state == "reclaiming":
                        status = "reclaiming"
                    elif obligations:
                        status = "held"
                    elif lease.cleanup_requested_at is not None:
                        status = "requested"
                    else:
                        status = "eligible"
                report.append(
                    {
                        "path": lease.path,
                        "lease_id": lease.lease_id,
                        "issue_id": lease.issue_id,
                        "branch": lease.branch,
                        "state": lease.state,
                        "exists": observation.exists,
                        "pending_packets": observation.pending_packets,
                        "cleanup_requested_at": lease.cleanup_requested_at,
                        "cleanup_reason": lease.cleanup_reason,
                        "cleanup_attempts": lease.cleanup_attempts,
                        "cleanup_last_reason": lease.cleanup_last_reason,
                        "cleanup_next_after": lease.cleanup_next_after,
                        "retained_kind": lease.retained_kind,
                        "retained_ref": lease.retained_ref,
                        "protected_reason": protected_reason,
                        "obligations": _obligation_dicts(obligations),
                        "status": status,
                    }
                )
        return report


def _obligation_dicts(obligations: Sequence[Obligation]) -> list[dict[str, str]]:
    return [
        {"kind": item.kind, "identity": item.identity, "detail": item.detail}
        for item in obligations
    ]


def _requested_claim_refusal(
    row: Any,
    *,
    path: str,
    retained_kind: str | None,
    retained_ref: str | None,
    stale_before: str,
) -> str:
    """Name the single durable fact that defeated a requested-cleanup
    claim's compare-and-set (INFRA-386), from the row re-read inside the
    same transaction."""

    if row is None:
        return "lease_missing"
    state = str(row["state"])
    if state not in CLEANUP_REQUESTABLE_STATES:
        return f"state_{state}"
    if str(row["path"]) != path:
        return "path_moved"
    if row["cleanup_requested_at"] is None:
        return "not_requested"
    if row["retained_kind"] != retained_kind or row["retained_ref"] != retained_ref:
        return "retention_changed"
    owner = row["cleanup_owner"]
    if owner is not None:
        live = not (
            str(owner).startswith("checkpoint:")
            and str(row["cleanup_claimed_at"]) < stale_before
        )
        if live:
            return f"cleanup_claimed:{owner}"
    return "cas_missed"


def claim_owner_refusal_hint(
    owner: str | None, *, project_key: str, issue_id: str
) -> str:
    """The command that clears cleanup claim ``owner``, as a sentence to
    append to a refusal (empty when the claim clears by itself, e.g. an
    ordinary cleanup or checkpoint claim whose owner is still running).

    INFRA-385 correction packet 3: a ``relocate:`` claim is the one
    ``cleanup_owner`` value no existing owner releases on its own -- the
    relocation's own next run finishes or releases it -- so every
    refusal that reports it names that run. INFRA-386's automatic reclaim
    reports the same owner through its ``cleanup_claimed`` obligation and
    reuses this exact sentence.
    """

    if str(owner or "").startswith(RELOCATION_OWNER_PREFIX):
        return (
            "; run `hermes-orchestrator worktree-relocate --project "
            f"{project_key} --issue {issue_id}` to finish or "
            "release the relocation"
        )
    return ""


def claim_refusal_hint(lease: WorktreeLease) -> str:
    """:func:`claim_owner_refusal_hint` for the claim currently on
    ``lease``."""

    return claim_owner_refusal_hint(
        lease.cleanup_owner,
        project_key=lease.project_key,
        issue_id=lease.issue_id,
    )


def _checkpoint_claim_refusal(
    lease_id: str,
    row: Any,
    expected_writer_role: str,
    expected_writer_generation: int,
) -> str:
    """Name which single fact defeated a checkpoint claim's CAS.

    Re-reads the row the CAS just missed to say exactly one of: the
    lease no longer exists, it is not live, its writer identity changed
    since the caller last proved it, or it is already claimed (and by
    which kind of claim) -- never a phone or a path.
    """

    if row is None:
        return f"worktree lease {lease_id} does not exist"
    state = str(row["state"])
    if state not in ("active", "checkpointed"):
        return (
            f"worktree lease {lease_id} is {state}; a checkpoint claim "
            "requires a live (active or checkpointed) lease"
        )
    if (
        canonical_writer_role(str(row["writer_role"]))
        != canonical_writer_role(expected_writer_role)
        or int(row["writer_generation"]) != expected_writer_generation
    ):
        return (
            f"worktree lease {lease_id} writer changed; a checkpoint "
            "claim requires the expected writer identity to still hold"
        )
    owner = row["cleanup_owner"]
    if owner is not None:
        kind = "checkpoint" if str(owner).startswith("checkpoint:") else "cleanup"
        return (
            f"worktree lease {lease_id} is claimed by a {kind} owner; "
            "a checkpoint claim requires an unclaimed lease"
        )
    return f"worktree lease {lease_id} cannot be claimed for checkpoint"


def _row_to_lease(row: Any) -> WorktreeLease:
    # INFRA-371 correction db630835: tolerate a caller-shaped row that
    # omits the 0116 column (every store read here is ``SELECT *``).
    columns = tuple(row.keys()) if hasattr(row, "keys") else ()
    return WorktreeLease(
        lease_id=str(row["lease_id"]),
        project_key=str(row["project_key"]),
        issue_id=str(row["issue_id"]),
        repo_path=str(row["repo_path"]),
        path=str(row["path"]),
        branch=str(row["branch"]),
        remote=str(row["remote"]),
        state=str(row["state"]),
        checkpoint_id=row["checkpoint_id"],
        checkpoint_sha=row["checkpoint_sha"],
        checkpoint_message=row["checkpoint_message"],
        checkpointed_at=row["checkpointed_at"],
        remote_verified_at=row["remote_verified_at"],
        verified_remote=row["verified_remote"],
        verified_branch=row["verified_branch"],
        verified_sha=row["verified_sha"],
        verified_checkpoint_id=row["verified_checkpoint_id"],
        cleanup_owner=row["cleanup_owner"],
        cleanup_claimed_at=row["cleanup_claimed_at"],
        reclaimed_at=row["reclaimed_at"],
        acquired_at=str(row["acquired_at"]),
        writer_role=str(row["writer_role"]),
        writer_ref=row["writer_ref"],
        writer_generation=int(row["writer_generation"]),
        submitted_candidate_sha=row["submitted_candidate_sha"],
        transferred_at=row["transferred_at"],
        worktree_identity=(
            row["worktree_identity"] if "worktree_identity" in columns else None
        ),
        cleanup_requested_at=row["cleanup_requested_at"],
        cleanup_reason=row["cleanup_reason"],
        cleanup_attempts=int(row["cleanup_attempts"]),
        cleanup_last_reason=row["cleanup_last_reason"],
        cleanup_next_after=row["cleanup_next_after"],
        retained_kind=row["retained_kind"],
        retained_ref=row["retained_ref"],
    )
