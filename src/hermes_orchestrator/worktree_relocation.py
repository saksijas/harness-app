"""Journaled relocation of ONE owned issue worktree (INFRA-385 slice B).

An issue lane's checkout lives at a derived path (``dedicated_issue_path``);
INFRA-385 moves the root those paths hang from. A retained managed
worktree already sitting at the OLD derived path must therefore be
relocated -- with ``git worktree move`` (the only primitive that keeps
the checkout's git identity: HEAD, branch, index, dirty edits and
untracked files all travel with the directory) -- and every durable
record that names the old path must follow it coherently:

- ``worktree_leases.path`` (the owning lease; exactly one per call);
- ``subagent_packets.worktree`` for the project's NON-terminal packets
  (terminal packets are history and keep the path they ran in);
- the exact ``worktree:<path>`` claim strings in ``work_nodes.claims_json``
  and ``work_node_bindings.claims_json`` (``worktree:<issue_id>`` claims,
  which name a lease by issue and not by path, are never touched).

``lead_assignments.worktree_lease_id`` references the lease by id, so it
needs nothing rewritten -- but it is one of the "live writer" signals: a
NON-TERMINAL assignment row (``published`` or ``acknowledged``; only
``superseded`` is terminal) bound to this lease is a Builder that has
been told to work in this lane, and the directory is never moved
underneath one. A NON-TERMINAL ``subagent_packets`` row naming the
checkout is the second: it is a subagent that may still run there (and
a ``reserved`` packet has no assignment row of its own), so the set of
packet rows phase 3 would have to rewrite is exactly the set that
defers the move. ``process_leases`` rows are never rewritten either; a
live process whose ``cwd`` is at or under the checkout defers too, as a
third, exact signal that costs one query the registry already answers.

The claim: the existing ownership boundary, not a second one
------------------------------------------------------------
A relocation reserves the lease through the SAME
``worktree_leases.cleanup_owner``/``cleanup_claimed_at`` columns every
other claim uses, with a ``relocate:<relocation_id>`` owner
(``worktrees.RELOCATION_OWNER_PREFIX``) and the same
``worktrees.CHECKPOINT_CLAIM_TTL_SECONDS`` TTL. That is the whole
fence: ``claim_cleanup``, ``claim_checkpoint``, ``transfer_writer_in``
and ``advance_submitted_candidate_in`` already refuse a claimed lease,
so a writer transfer, a cleanup claim and a checkpoint claim are all
fenced out of the relocation window with no new mechanism. The one
asymmetry with a ``checkpoint:`` claim is stated in
``transfer_writer_in``: an EXPIRED relocation claim may be superseded
by a writer transfer BEFORE the move (the lease's path is still a real
directory, so the lane is exactly where the lease says and the
relocation simply starts over) and NEVER after it (the source is gone;
transferring would hand the next writer a checkout that is not there).
``ProcessRegistry.register`` extends its existing one-query gate to the
same prefix, so no NEW process may bind a ``cwd`` under a relocating
checkout -- exactly as it already refuses one under a ``'reclaiming'``
lease.

Three phases, two transactions, one external action
----------------------------------------------------
1. ``BEGIN IMMEDIATE``: load the lease, prove every refusal predicate
   against durable state and the real checkout, then -- in the SAME
   transaction as the intent event -- compare-and-set ``cleanup_owner``
   from NULL to ``relocate:<id>``. The intent event carries everything
   a resume needs (``from``, ``to``, ``head_sha``, ``branch``), so the
   claim itself needs no columns of its own. A losing CAS is a
   zero-write ``relocation_in_progress`` refusal.
2. ``git worktree move <from> <to>`` (external; the old path stays valid
   until this instant and the new one is the checkout from then on).
   The claim survives this step untouched. A FAILED move moved nothing,
   so the claim is released immediately (journalled
   ``worktree.relocation_abandoned``) and ``move_failed`` names the
   rerun that starts over.
3. ``BEGIN IMMEDIATE``: prove the checkout really is a registered
   worktree of the repository on the lease's branch AT THE TARGET, then
   compare-and-set the lease path (requiring ``cleanup_owner`` to still
   be this run's own owner, and clearing the claim in the same
   statement), rewrite the packet and claim rows, and append
   ``worktree.relocated``. HEAD moving between phase 1 and here is
   NORMAL (a Builder commits in the lane): the lease follows the
   checkout and the event records ``head_sha`` (observed),
   ``intent_head_sha`` and ``head_drift``.

Recovery uses the existing journal, not a new framework. A
``relocate:`` ``cleanup_owner`` on the lease is the durable "a
relocation owns this lease" fact, and the newest
``worktree.relocation_intended`` carrying that SAME id is its intent.
Where the checkout actually IS decides what happens:

- the intent's target registered and the source gone -> the move
  completed, so phase 3 finishes THAT relocation (even if the caller
  asked for a different root this time -- the checkout is physically at
  the recorded target, and a later run relocates it onward);
- anything else -> the move did not complete, so the claim reserves
  nothing: it is RELEASED in the same transaction and a FRESH phase 1
  runs, re-reading HEAD and re-proving every refusal predicate. A claim
  younger than the TTL defers instead (``relocation_in_progress``,
  zero writes): another caller may still be mid-flight.

``already_relocated`` (the lease already sits at the derived target) is
checked first, before any of the above.

Reason codes (``RelocationRefused.reason_code``)
-------------------------------------------------
Deferrals (``DEFERRED_REASON_CODES``; zero writes, exit 0, "come back
later"): ``live_writer``, ``cleanup_claimed``, ``writer_transferred``,
``relocation_in_progress``.
Errors: ``lease_missing``, ``lease_ambiguous``, ``lease_not_relocatable``,
``target_occupied``, ``source_unproven``, ``target_unproven``,
``move_failed``, ``lease_changed``. Every refusal is zero writes except
``move_failed``, which releases its own claim. Every one of them names
what clears it -- a command where one exists and can run in that state,
and the honest lifecycle event where none does (``live_writer``: an
assignment is superseded by the Builder finishing the issue, and
``assignment-supersede`` republishes a successor bound to the SAME
lease, so it would not clear the deferral).
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.worktrees import (
    ATTACHABLE_LEASE_STATES,
    CHECKPOINT_CLAIM_TTL_SECONDS,
    RELOCATION_OWNER_PREFIX,
    IssueWorktreeRefused,
    RegistryPort,
    WorktreeLease,
    _prove_registered_checkout,
    _row_to_lease,
    dedicated_issue_path,
)
from hermes_orchestrator.writer_roles import (
    BUILDER_WRITER,
    canonical_writer_role,
    writer_role_sql_in,
)

INTENDED_EVENT = "worktree.relocation_intended"
RELOCATED_EVENT = "worktree.relocated"
ABANDONED_EVENT = "worktree.relocation_abandoned"
AGGREGATE_TYPE = "worktree_lease"

#: The ``subagent_packets.state`` values that are still in flight and
#: therefore name a checkout a subagent may still run in. Matches
#: ``builder_seats._OPEN_PACKET_STATES``; the remaining CHECK values
#: (``failed``, ``rejected``, ``accepted``) are terminal history.
NON_TERMINAL_PACKET_STATES: tuple[str, ...] = ("planned", "reserved", "returned")

#: The ``lead_assignments.state`` values that still name a Builder who
#: was told to work in the lane (INFRA-385 correction packet 4). The
#: table's CHECK constraint allows exactly ``published``,
#: ``acknowledged`` and ``superseded``; only ``superseded`` is terminal,
#: and live state carries all three (33 published / 11 acknowledged /
#: 152 superseded when this was chosen), so this is a signal production
#: really produces -- unlike a ``process_leases`` row whose ``cwd`` is
#: under an issue lane, of which live state has never held one.
NON_TERMINAL_ASSIGNMENT_STATES: tuple[str, ...] = ("published", "acknowledged")

#: Refusals that mean "not now, come back later" rather than "this is
#: wrong": zero writes, nothing to repair, and the CLI reports them as
#: ``deferred`` with exit 0 so one lane's deferral never fails a batch.
DEFERRED_REASON_CODES: frozenset[str] = frozenset(
    {
        "live_writer",
        "cleanup_claimed",
        "writer_transferred",
        "relocation_in_progress",
    }
)

_CLAIM_PREFIX = "worktree:"


class RelocationRefused(RuntimeError):
    """A typed refusal; ``reason_code`` is stable, the message is detail."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


class RelocationGitPort(Protocol):
    """The git evidence and the one mutation this service needs."""

    def worktree_list(self, repo_path: Path) -> tuple[str, ...]: ...

    def branch(self, path: Path) -> str | None: ...

    def status_of(self, path: Path) -> Any: ...

    def verified_head_sha(self, path: Path) -> str: ...

    def git_dir(self, path: Path) -> Path: ...

    def worktree_move(self, repo_path: Path, old: Path, new: Path) -> None: ...


@dataclass(frozen=True, slots=True)
class RelocationResult:
    lease_id: str
    from_path: str
    to_path: str
    head_sha: str | None
    packets: int
    claim_rows: int
    state: str
    relocation_id: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "lease_id": self.lease_id,
            "from": self.from_path,
            "to": self.to_path,
            "head_sha": self.head_sha,
            "packets": self.packets,
            "claim_rows": self.claim_rows,
            "state": self.state,
            "relocation_id": self.relocation_id,
        }


@dataclass(frozen=True, slots=True)
class _PendingIntent:
    relocation_id: str
    from_path: str
    to_path: str
    head_sha: str
    branch: str


@dataclass(frozen=True, slots=True)
class _StaleClaim:
    """A ``relocate:`` claim that reserved a move which never completed.

    INFRA-385 critique #2 (B1): releasing it INSIDE phase 1's
    transaction made the release conditional on phase 1 succeeding --
    any later refusal rolled it back, and nothing else in the codebase
    supersedes a ``relocate:`` claim whose lease path no longer exists,
    so the only exit was a raw database edit. Phase 1 therefore stops
    and reports the stale claim; :meth:`WorktreeRelocation.relocate`
    releases it in its OWN committed transaction and then runs a fresh
    phase 1 over the now-unclaimed lease.
    """

    lease: WorktreeLease
    relocation_id: str


class WorktreeRelocation:
    """Relocate one owned issue worktree at a safe owner boundary."""

    def __init__(
        self,
        database: Database,
        events: EventStore,
        *,
        git: RelocationGitPort,
        registry: RegistryPort,
        now: Callable[[], datetime] | None = None,
        ids: Callable[[], str] | None = None,
        phase_hook: Callable[[str], None] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._git = git
        self._registry = registry
        self._now = now or (lambda: datetime.now(UTC))
        self._ids = ids or (lambda: uuid.uuid4().hex)
        #: Fault-injection seam (tests only; a no-op in production):
        #: called with ``"intended"`` after phase 1 commits and with
        #: ``"moved"`` after phase 2, before phase 3 begins. A crash
        #: raised from it is exactly the interruption the journal
        #: recovers from on the next call.
        self._phase_hook = phase_hook or (lambda _phase: None)

    # -- entry point -------------------------------------------------------

    def relocate(
        self, project_key: str, issue_id: str, *, worktree_root: Path
    ) -> RelocationResult:
        """Move the issue's owned checkout under ``worktree_root``."""

        plan = self._phase_one(project_key, issue_id, worktree_root=worktree_root)
        if isinstance(plan, _StaleClaim):
            # Committed on its own, so it survives whatever the fresh
            # phase 1 below decides -- including a refusal.
            self._release_claim(
                plan.lease, relocation_id=plan.relocation_id, reason="nothing_moved"
            )
            plan = self._phase_one(
                project_key, issue_id, worktree_root=worktree_root
            )
            if isinstance(plan, _StaleClaim):
                # A concurrent caller claimed the lease again between the
                # release and the re-read. Nothing was written here; the
                # next run resumes from whatever that claim becomes.
                raise RelocationRefused(
                    "relocation_in_progress",
                    f"lease {plan.lease.lease_id} was claimed for relocation "
                    f"{plan.relocation_id} by another caller while the stale "
                    "claim was being released; nothing was written. Rerun "
                    f"{self._rerun(plan.lease)}",
                )
        if isinstance(plan, RelocationResult):
            return plan
        lease, intent, needs_move = plan
        repo_path = Path(lease.repo_path)
        source = Path(intent.from_path)
        target = Path(intent.to_path)
        self._phase_hook("intended")
        if needs_move:
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                self._git.worktree_move(repo_path, source, target)
            except Exception as error:
                # INFRA-385 correction packet 2: the move did not
                # happen, so the claim reserves nothing -- the same rule
                # a resumed "nothing moved" claim follows. Release it
                # here instead of leaving the lane claimed until the TTL
                # expires, so the very next call starts a fresh phase 1.
                self._release_claim(
                    lease,
                    relocation_id=intent.relocation_id,
                    reason="move_failed",
                )
                raise RelocationRefused(
                    "move_failed",
                    f"git worktree move {source} -> {target} failed: {error}; "
                    "the checkout is unchanged and the relocation claim was "
                    "released, so " + self._rerun(lease) + " retries from "
                    "scratch once the cause is fixed",
                ) from error
        self._phase_hook("moved")
        return self._phase_three(lease, intent)

    # -- phase 1 -----------------------------------------------------------

    def _phase_one(
        self, project_key: str, issue_id: str, *, worktree_root: Path
    ) -> (
        RelocationResult | _StaleClaim | tuple[WorktreeLease, _PendingIntent, bool]
    ):
        with self._database.transaction() as connection:
            lease = self._load_lease(connection, project_key, issue_id)
            repo_path = Path(lease.repo_path)
            target = dedicated_issue_path(
                repo_path, issue_id, worktree_root=worktree_root
            )
            if lease.state not in ATTACHABLE_LEASE_STATES:
                raise RelocationRefused(
                    "lease_not_relocatable",
                    f"lease {lease.lease_id} is {lease.state}; only an active or "
                    "checkpointed lease may be relocated. A reclaiming or "
                    "reclaimed lane is cleaned up, not moved: let cleanup "
                    "finish, then bind the issue's next lane "
                    "(`hermes-orchestrator reconcile --bind-issue-lane "
                    f"{lease.project_key}:{lease.issue_id}`) and relocate "
                    "that one",
                )
            if lease.path == str(target):
                return self._already_relocated(connection, lease)
            owner = lease.cleanup_owner
            if owner is not None and owner.startswith(RELOCATION_OWNER_PREFIX):
                # Zero writes on either branch: this transaction either
                # returns a phase-3 plan or reports the stale claim for
                # the caller to release in a transaction of its own.
                return self._resume(connection, lease, owner=owner)
            self._refuse_unless_relocatable(
                connection, lease, source=Path(lease.path), target=target
            )
            head_sha = self._verified_head(Path(lease.path))
            status = self._git.status_of(Path(lease.path))
            new_relocation_id = self._ids()
            claimed_at = self._now().isoformat()
            placeholders = ",".join("?" for _ in ATTACHABLE_LEASE_STATES)
            cursor = connection.execute(
                "UPDATE worktree_leases SET cleanup_owner = ?, "
                "cleanup_claimed_at = ?, updated_at = ? "
                "WHERE lease_id = ? AND path = ? "
                f"AND state IN ({placeholders}) AND cleanup_owner IS NULL "
                f"AND writer_role IN {writer_role_sql_in(BUILDER_WRITER)}",
                (
                    RELOCATION_OWNER_PREFIX + new_relocation_id,
                    claimed_at,
                    claimed_at,
                    lease.lease_id,
                    lease.path,
                    *ATTACHABLE_LEASE_STATES,
                ),
            )
            if cursor.rowcount != 1:
                # Lost a race to claim the same lease: a concurrent
                # caller's CAS committed between our refusal checks and
                # this statement. Zero writes here (the whole IMMEDIATE
                # transaction rolls back), and the current claim is
                # reported for the caller.
                current = connection.execute(
                    "SELECT cleanup_owner, cleanup_claimed_at "
                    "FROM worktree_leases WHERE lease_id = ?",
                    (lease.lease_id,),
                ).fetchone()
                raise RelocationRefused(
                    "relocation_in_progress",
                    f"lease {lease.lease_id} is already claimed by "
                    f"{current['cleanup_owner']!r} at "
                    f"{current['cleanup_claimed_at']!r}; nothing was "
                    f"written. Rerun {self._rerun(lease)} once that claim "
                    "is released (every claim ages out after "
                    f"{CHECKPOINT_CLAIM_TTL_SECONDS:.0f}s)",
                )
            intent = _PendingIntent(
                relocation_id=new_relocation_id,
                from_path=lease.path,
                to_path=str(target),
                head_sha=head_sha,
                branch=lease.branch,
            )
            self._events.append(
                connection,
                EventInput(
                    event_type=INTENDED_EVENT,
                    aggregate_type=AGGREGATE_TYPE,
                    aggregate_id=lease.lease_id,
                    payload={
                        "project_key": lease.project_key,
                        "issue_id": lease.issue_id,
                        "from": intent.from_path,
                        "to": intent.to_path,
                        "head_sha": head_sha,
                        "branch": lease.branch,
                        "dirty": {
                            "modified": len(status.modified),
                            "untracked": len(status.untracked),
                        },
                        "relocation_id": new_relocation_id,
                        "claimed_at": claimed_at,
                    },
                ),
            )
            return lease, intent, True

    def _resume(
        self,
        connection: sqlite3.Connection,
        lease: WorktreeLease,
        *,
        owner: str,
    ) -> _StaleClaim | tuple[WorktreeLease, _PendingIntent, bool]:
        """Decide what an existing ``relocate:`` claim still means.

        Returns a phase-3 plan when the move COMPLETED, and a
        :class:`_StaleClaim` when it did not -- writing nothing either
        way. A claim younger than the claim TTL defers instead, with
        zero writes.

        INFRA-385 correction packet 1: the old code re-ran the move
        under the same stale intent without re-reading HEAD, so an
        ordinary Builder commit at the still-valid old path wedged the
        lease forever. A claim that reserved a move which never happened
        reserves nothing.

        INFRA-385 critique #2 (B2): "the move completed" is proven at
        the TARGET and nowhere else -- the recorded target is a
        registered worktree of this repository on the lease's branch,
        the SAME proof phase 3 itself runs. It used to also require the
        source NOT to be registered, so anything re-registering a
        checkout at the freed old path (a ``git worktree add``, a
        reclaim, a repair) made a finished move look like one that never
        started, and the fresh phase 1 then told the agent to
        ``git worktree remove`` the lane's real relocated checkout --
        destroying the Builder's dirty and untracked work. What occupies
        the old path is irrelevant to where this lane physically is.
        """

        relocation_id = owner[len(RELOCATION_OWNER_PREFIX) :]
        pending = self._pending_intent(connection, lease.lease_id, relocation_id)
        if pending is not None and self._is_this_lane(
            Path(lease.repo_path), Path(pending.to_path), branch=pending.branch
        ):
            # Phase 2 completed: finish THIS relocation where the
            # checkout physically is, even if this call asked for a
            # different root (a later run relocates it onward from
            # there). No new write here.
            return lease, pending, False
        claimed_at = lease.cleanup_claimed_at
        if claimed_at is not None:
            age_seconds = (
                self._now() - datetime.fromisoformat(str(claimed_at))
            ).total_seconds()
            if age_seconds < CHECKPOINT_CLAIM_TTL_SECONDS:
                raise RelocationRefused(
                    "relocation_in_progress",
                    f"lease {lease.lease_id} was claimed for relocation "
                    f"{relocation_id} {age_seconds:.0f}s ago, younger than "
                    f"the {CHECKPOINT_CLAIM_TTL_SECONDS:.0f}s claim TTL; "
                    "another caller may still be mid-flight, nothing was "
                    f"written. Rerun {self._rerun(lease)} after the claim "
                    "goes stale",
                )
        return _StaleClaim(lease=lease, relocation_id=relocation_id)

    def _rerun(self, lease: WorktreeLease) -> str:
        """The exact command an agent runs to drive this lane forward."""

        return (
            "`hermes-orchestrator worktree-relocate --project "
            f"{lease.project_key} --issue {lease.issue_id}`"
        )

    def _release_claim(
        self, lease: WorktreeLease, *, relocation_id: str, reason: str
    ) -> None:
        """Drop a relocation claim in a transaction of its OWN, so the
        release is durable no matter what the caller does next."""

        with self._database.transaction() as connection:
            self._release_claim_in(
                connection,
                lease,
                relocation_id=relocation_id,
                reason=reason,
            )

    def _release_claim_in(
        self,
        connection: sqlite3.Connection,
        lease: WorktreeLease,
        *,
        relocation_id: str,
        reason: str,
    ) -> None:
        """Drop a relocation claim that reserves nothing, and say so in
        the journal. A CAS on the exact owner, so a claim that changed
        underneath is left alone."""

        owner = RELOCATION_OWNER_PREFIX + relocation_id
        stamp = self._now().isoformat()
        cursor = connection.execute(
            "UPDATE worktree_leases SET cleanup_owner = NULL, "
            "cleanup_claimed_at = NULL, updated_at = ? "
            "WHERE lease_id = ? AND cleanup_owner = ?",
            (stamp, lease.lease_id, owner),
        )
        if cursor.rowcount != 1:
            return
        self._events.append(
            connection,
            EventInput(
                event_type=ABANDONED_EVENT,
                aggregate_type=AGGREGATE_TYPE,
                aggregate_id=lease.lease_id,
                payload={
                    "project_key": lease.project_key,
                    "issue_id": lease.issue_id,
                    "relocation_id": relocation_id,
                    "reason": reason,
                },
            ),
        )

    def _load_lease(
        self, connection: sqlite3.Connection, project_key: str, issue_id: str
    ) -> WorktreeLease:
        rows = connection.execute(
            "SELECT * FROM worktree_leases WHERE state != 'reclaimed' "
            "AND project_key = ? AND issue_id = ? "
            "ORDER BY acquired_at ASC, rowid ASC",
            (project_key, issue_id),
        ).fetchall()
        if not rows:
            raise RelocationRefused(
                "lease_missing",
                f"no live worktree lease for {project_key}/{issue_id}",
            )
        if len(rows) > 1:
            raise RelocationRefused(
                "lease_ambiguous",
                f"{len(rows)} live worktree leases for {project_key}/{issue_id}; "
                "relocation is bounded to exactly one",
            )
        return _row_to_lease(rows[0])

    def _refuse_unless_relocatable(
        self,
        connection: sqlite3.Connection,
        lease: WorktreeLease,
        *,
        source: Path,
        target: Path,
    ) -> None:
        if lease.cleanup_owner is not None:
            raise RelocationRefused(
                "cleanup_claimed",
                f"lease {lease.lease_id} is claimed by "
                f"{lease.cleanup_owner!r}; relocation is deferred until that "
                "claim is released -- a cleanup or checkpoint claim clears "
                "when its owner finishes or after the "
                f"{CHECKPOINT_CLAIM_TTL_SECONDS:.0f}s claim TTL. Rerun "
                f"{self._rerun(lease)} then",
            )
        if canonical_writer_role(lease.writer_role) != BUILDER_WRITER:
            raise RelocationRefused(
                "writer_transferred",
                f"lease {lease.lease_id} writer is {lease.writer_role!r} "
                f"({lease.writer_ref!r}); only a fable-owned lane is "
                "relocated. The writer returns to fable when the candidate "
                "review completes or is withdrawn (`hermes-orchestrator "
                f"candidate-withdraw --project {lease.project_key} --issue "
                f"{lease.issue_id} ...`); rerun {self._rerun(lease)} then",
            )
        # INFRA-385 correction packet 4: the live-writer signal that
        # production actually produces. A non-terminal assignment row
        # bound to THIS lease is a Builder that was told to work here,
        # whether or not it happens to hold a process lease right now.
        assignment = self._live_assignment(connection, lease.lease_id)
        if assignment is not None:
            raise RelocationRefused(
                "live_writer",
                f"lease {lease.lease_id} is bound to assignment "
                f"{assignment['assignment_id']} ({assignment['state']}), so a "
                f"Builder may be working in {source}; relocation is deferred "
                "until that assignment reaches 'superseded' through its own "
                "lifecycle -- the Builder finishes the issue. There is "
                "deliberately no command here that clears this from outside "
                "and no --force; a relocation waits for the writer. Rerun "
                f"{self._rerun(lease)} then",
            )
        # INFRA-385 critique #2 (M2): a NON-TERMINAL packet naming this
        # checkout is a subagent that may be running in it -- phase 3
        # rewrites exactly these rows, so anything the move would have
        # to follow is by definition a writer the move must not move
        # underneath. A `reserved` packet has no `lead_assignments` row
        # of its own, so the assignment signal above cannot see it.
        packet = self._live_packet(connection, lease.project_key, source)
        if packet is not None:
            raise RelocationRefused(
                "live_writer",
                f"subagent packet {packet['packet_id']} ({packet['state']}) "
                f"names {packet['worktree']}, so a subagent may be running "
                f"in {source}; relocation is deferred until that packet is "
                "settled by its lead (it reaches 'accepted', 'rejected' or "
                "'failed'). There is deliberately no command here that "
                f"settles someone else's packet. Rerun {self._rerun(lease)} "
                "then",
            )
        bound = self._bound_processes(lease.project_key, source)
        if bound:
            names = ", ".join(str(getattr(item, "lease_id", "?")) for item in bound)
            raise RelocationRefused(
                "live_writer",
                f"process lease(s) {names} are bound to {source}; relocation "
                "is deferred until that process exits. Once it has, "
                "`hermes-orchestrator reconcile` expires the dead lease "
                "(its process-lease stage); there is no command that stops "
                f"somebody else's process. Rerun {self._rerun(lease)} then",
            )
        try:
            self._git.git_dir(source)
        except Exception as error:
            raise RelocationRefused(
                "source_unproven",
                f"{source} is not a readable git worktree: {error}; the lane "
                f"has no checkout to move. Repair it with `git worktree "
                f"repair` in {lease.repo_path}, then rerun "
                f"{self._rerun(lease)}. If the checkout is gone for good the "
                "lease itself has to be reclaimed through the cleanup "
                "custodian first: `reconcile --bind-issue-lane` returns an "
                "existing live lease unchanged and will NOT recreate the "
                "checkout under it",
            ) from error
        # INFRA-385 critique #2 (B2): prove the lane we are about to
        # MOVE before saying anything about where it is going. A foreign
        # checkout sitting at this lease's own path is a `source_unproven`
        # naming the SOURCE; reaching `target_occupied` first would print
        # a `git worktree remove` against the target instead, which in a
        # resumed relocation can be this lane's real checkout.
        repo_path = Path(lease.repo_path)
        try:
            _prove_registered_checkout(
                self._git, repo_path=repo_path, path=source, branch=lease.branch
            )
        except IssueWorktreeRefused as error:
            raise RelocationRefused(
                "source_unproven",
                f"{error}; relocation moves only a proven lane at {source}. "
                f"Repair it with `git worktree repair` in {repo_path}, or "
                "let the cleanup custodian reclaim the lease so the issue's "
                "next lane is created afresh; rerun {} once {} is a "
                "registered worktree of {} on {}".format(
                    self._rerun(lease), source, repo_path, lease.branch
                ),
            ) from error
        if target.exists() or target.is_symlink():
            raise RelocationRefused(
                "target_occupied",
                f"{target} already exists and this lane's proven checkout is "
                f"at {source}, so {target} is not this lane and nothing here "
                "names this lane for deletion: the lane cannot be moved onto "
                "it. Move whatever occupies it aside -- `git worktree remove "
                f"{target}` when it is a registered worktree of {repo_path}, "
                "and a plain rename when it is not (`git worktree remove` "
                f"refuses a directory that is not a working tree). Then rerun "
                f"{self._rerun(lease)}",
            )

    def _live_assignment(
        self, connection: sqlite3.Connection, lease_id: str
    ) -> Any | None:
        """The newest non-terminal ``lead_assignments`` row bound to this
        lease, or ``None``. See :data:`NON_TERMINAL_ASSIGNMENT_STATES`."""

        placeholders = ",".join("?" for _ in NON_TERMINAL_ASSIGNMENT_STATES)
        return connection.execute(
            "SELECT assignment_id, state, session_id FROM lead_assignments "
            f"WHERE worktree_lease_id = ? AND state IN ({placeholders}) "
            "ORDER BY rowid DESC LIMIT 1",
            (lease_id, *NON_TERMINAL_ASSIGNMENT_STATES),
        ).fetchone()

    def _live_packet(
        self, connection: sqlite3.Connection, project_key: str, source: Path
    ) -> Any | None:
        """The newest non-terminal ``subagent_packets`` row whose
        ``worktree`` is at or under ``source``, or ``None``.

        The same query and the same at-or-under test
        (:data:`NON_TERMINAL_PACKET_STATES`, :func:`_at_or_under`) phase
        3 uses to rewrite those rows, so the set of packets a relocation
        would have to follow and the set that defers it are one set.
        """

        placeholders = ",".join("?" for _ in NON_TERMINAL_PACKET_STATES)
        rows = connection.execute(
            "SELECT packet_id, state, worktree FROM subagent_packets "
            f"WHERE project_key = ? AND state IN ({placeholders}) "
            "ORDER BY rowid DESC",
            (project_key, *NON_TERMINAL_PACKET_STATES),
        ).fetchall()
        for row in rows:
            if _at_or_under(str(row["worktree"]), str(source)):
                return row
        return None

    def _bound_processes(self, project_key: str, source: Path) -> tuple[Any, ...]:
        """Active process leases whose ``cwd`` is at or under ``source``
        (raw or resolved, so a symlinked recording still binds)."""

        resolved = source.resolve()
        bound = []
        for item in self._registry.active(project_key):
            cwd = getattr(item, "cwd", None)
            if cwd is None:
                continue
            raw = Path(cwd)
            if raw.is_relative_to(source) or raw.resolve().is_relative_to(resolved):
                bound.append(item)
        return tuple(bound)

    def _is_this_lane(self, repo_path: Path, path: Path, *, branch: str) -> bool:
        """Whether ``path`` is provably THIS lane's checkout: a
        registered worktree of ``repo_path`` on ``branch``. The exact
        proof phase 3 runs before it moves the lease (INFRA-385 critique
        #2, B2), so "the move completed" and "phase 3 may finish it" are
        one fact, not two that can disagree."""

        try:
            _prove_registered_checkout(
                self._git, repo_path=repo_path, path=path, branch=branch
            )
        except IssueWorktreeRefused:
            return False
        return True

    def _verified_head(self, path: Path) -> str:
        try:
            return self._git.verified_head_sha(path)
        except Exception as error:
            raise RelocationRefused(
                "source_unproven", f"could not read HEAD of {path}: {error}"
            ) from error

    def _pending_intent(
        self, connection: sqlite3.Connection, lease_id: str, relocation_id: str
    ) -> _PendingIntent | None:
        """The journalled intent the claim ``relocation_id`` was taken
        for: the newest ``worktree.relocation_intended`` for this lease
        carrying that id. The claim holds only ``cleanup_owner``, so
        this event -- the existing journal -- is where the durable
        source, target, head and branch a resume needs live."""

        for row in connection.execute(
            "SELECT payload_json FROM events WHERE event_type = ? "
            "AND aggregate_type = ? AND aggregate_id = ? "
            "ORDER BY sequence DESC",
            (INTENDED_EVENT, AGGREGATE_TYPE, lease_id),
        ).fetchall():
            payload = json.loads(str(row["payload_json"]))
            if str(payload.get("relocation_id")) != relocation_id:
                continue
            return _PendingIntent(
                relocation_id=relocation_id,
                from_path=str(payload["from"]),
                to_path=str(payload["to"]),
                head_sha=str(payload["head_sha"]),
                branch=str(payload["branch"]),
            )
        return None

    def _already_relocated(
        self, connection: sqlite3.Connection, lease: WorktreeLease
    ) -> RelocationResult:
        for row in connection.execute(
            "SELECT payload_json FROM events WHERE event_type = ? "
            "AND aggregate_type = ? AND aggregate_id = ? ORDER BY sequence DESC",
            (RELOCATED_EVENT, AGGREGATE_TYPE, lease.lease_id),
        ).fetchall():
            payload = json.loads(str(row["payload_json"]))
            if payload.get("to") == lease.path:
                return RelocationResult(
                    lease_id=lease.lease_id,
                    from_path=str(payload.get("from")),
                    to_path=lease.path,
                    head_sha=payload.get("head_sha"),
                    packets=int(payload.get("packets", 0)),
                    claim_rows=int(payload.get("claim_rows", 0)),
                    state="already_relocated",
                    relocation_id=payload.get("relocation_id"),
                )
        return RelocationResult(
            lease_id=lease.lease_id,
            from_path=lease.path,
            to_path=lease.path,
            head_sha=None,
            packets=0,
            claim_rows=0,
            state="already_relocated",
            relocation_id=None,
        )

    # -- phase 3 -----------------------------------------------------------

    def _phase_three(
        self, lease: WorktreeLease, intent: _PendingIntent
    ) -> RelocationResult:
        source, target = intent.from_path, intent.to_path
        owner = RELOCATION_OWNER_PREFIX + intent.relocation_id
        repo_path = Path(lease.repo_path)
        # INFRA-385 correction packet 1: the lease FOLLOWS the checkout
        # once the checkout at the target is proven to be this lane's --
        # a registered worktree of the repository, on the lease's
        # branch. HEAD moving since the intent was journalled is NORMAL
        # (an ordinary Builder commit at the old path, which travels
        # with the directory); it is recorded in the event, never a
        # refusal. Only a target that is NOT this lane refuses, and it
        # names the command that resolves it.
        try:
            _prove_registered_checkout(
                self._git,
                repo_path=repo_path,
                path=Path(target),
                branch=intent.branch,
            )
        except IssueWorktreeRefused as error:
            raise RelocationRefused(
                "target_unproven",
                f"{error}; the checkout moved to {target} but is not provably "
                f"this lane, so lease {lease.lease_id} still names {source} "
                f"and stays claimed. Rerun {self._rerun(lease)} once "
                f"{target} is a registered worktree of {repo_path} on "
                f"{intent.branch}",
            ) from error
        try:
            head_now = self._git.verified_head_sha(Path(target))
        except Exception as error:
            raise RelocationRefused(
                "target_unproven",
                f"could not read HEAD at {target}: {error}; lease "
                f"{lease.lease_id} still names {source} and stays claimed. "
                f"Rerun {self._rerun(lease)} once the checkout at {target} "
                "is readable",
            ) from error
        stamp = self._now().isoformat()
        # INFRA-385 + INFRA-371 (0123) integration: ``worktree_identity``
        # is marker-backed (it lives INSIDE the checkout itself, in the
        # git admin dir or ``.hermes-worktree-identity``) so it moves
        # verbatim with the directory and is never touched here. But
        # ``checkout_key`` -- the row's own canonical realpath, exactly
        # :func:`hermes_orchestrator.graph_lifecycle.
        # resolve_and_compute_worktree_identity_in`'s
        # ``ResolvedCheckout.checkout_key`` computation -- is a durable
        # cache of the OLD path's realpath and would otherwise go stale
        # the instant ``git worktree move`` (phase 2) retargets the
        # directory, silently breaking the O(1) ``checkout_key = ?``
        # lookup :func:`~hermes_orchestrator.graph_lifecycle.
        # durable_live_worktree_identity_matches_in` relies on. Phase 3
        # already re-proves the checkout exists at ``target`` (the HEAD
        # check below), so recomputing it here, in the SAME UPDATE that
        # rewrites ``path``, keeps it truthful with no separate write.
        new_checkout_key = os.path.realpath(target)
        with self._database.transaction() as connection:
            placeholders = ",".join("?" for _ in ATTACHABLE_LEASE_STATES)
            cursor = connection.execute(
                "UPDATE worktree_leases SET path = ?, checkout_key = ?, "
                "updated_at = ?, cleanup_owner = NULL, "
                "cleanup_claimed_at = NULL "
                "WHERE lease_id = ? AND path = ? "
                f"AND state IN ({placeholders}) AND cleanup_owner = ? "
                f"AND writer_role IN {writer_role_sql_in(BUILDER_WRITER)}",
                (
                    target,
                    new_checkout_key,
                    stamp,
                    lease.lease_id,
                    source,
                    *ATTACHABLE_LEASE_STATES,
                    owner,
                ),
            )
            if cursor.rowcount != 1:
                raise RelocationRefused(
                    "lease_changed",
                    f"lease {lease.lease_id} no longer matches path {source}, "
                    f"live, fable-owned and claimed by {owner}; nothing was "
                    f"written. The checkout sits at {target}: rerun "
                    f"{self._rerun(lease)}, which re-reads the lease and "
                    "either finishes this move or starts a fresh one",
                )
            packets = self._rewrite_packets(
                connection, lease.project_key, source, target, stamp
            )
            claim_rows = self._rewrite_claims(
                connection, lease.project_key, source, target, stamp
            )
            self._events.append(
                connection,
                EventInput(
                    event_type=RELOCATED_EVENT,
                    aggregate_type=AGGREGATE_TYPE,
                    aggregate_id=lease.lease_id,
                    payload={
                        "project_key": lease.project_key,
                        "issue_id": lease.issue_id,
                        "from": source,
                        "to": target,
                        # The head the relocated checkout actually
                        # carries, plus the one the intent recorded and
                        # whether they differ: a Builder commit between
                        # the two phases travels with the directory, so
                        # the drift is journalled, never a refusal.
                        "head_sha": head_now,
                        "intent_head_sha": intent.head_sha,
                        "head_drift": head_now != intent.head_sha,
                        "relocation_id": intent.relocation_id,
                        "leases": 1,
                        "packets": packets,
                        "claim_rows": claim_rows,
                    },
                ),
            )
        return RelocationResult(
            lease_id=lease.lease_id,
            from_path=source,
            to_path=target,
            head_sha=head_now,
            packets=packets,
            claim_rows=claim_rows,
            state="relocated",
            relocation_id=intent.relocation_id,
        )

    def _rewrite_packets(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        source: str,
        target: str,
        stamp: str,
    ) -> int:
        placeholders = ",".join("?" for _ in NON_TERMINAL_PACKET_STATES)
        rows = connection.execute(
            "SELECT packet_id, worktree FROM subagent_packets "
            f"WHERE project_key = ? AND state IN ({placeholders}) "
            "ORDER BY rowid",
            (project_key, *NON_TERMINAL_PACKET_STATES),
        ).fetchall()
        count = 0
        for row in rows:
            rewritten = _rewrite_path(str(row["worktree"]), source, target)
            if rewritten is None:
                continue
            # Same checkout_key recompute as the lease's own UPDATE above
            # (worktree_identity is left untouched -- it is marker-backed
            # and travels with the directory), so a packet's durable
            # ``checkout_key = ?`` lookup stays truthful after the move
            # too.
            connection.execute(
                "UPDATE subagent_packets SET worktree = ?, "
                "checkout_key = ?, updated_at = ? "
                "WHERE packet_id = ? AND worktree = ?",
                (
                    rewritten,
                    os.path.realpath(rewritten),
                    stamp,
                    row["packet_id"],
                    row["worktree"],
                ),
            )
            count += 1
        return count

    def _rewrite_claims(
        self,
        connection: sqlite3.Connection,
        project_key: str,
        source: str,
        target: str,
        stamp: str,
    ) -> int:
        count = 0
        for row in connection.execute(
            "SELECT node_id, claims_json FROM work_nodes WHERE project_key = ? "
            "ORDER BY rowid",
            (project_key,),
        ).fetchall():
            rewritten = _rewrite_claims_json(str(row["claims_json"]), source, target)
            if rewritten is None:
                continue
            connection.execute(
                "UPDATE work_nodes SET claims_json = ?, updated_at = ? "
                "WHERE node_id = ? AND claims_json = ?",
                (rewritten, stamp, row["node_id"], row["claims_json"]),
            )
            count += 1
        for row in connection.execute(
            "SELECT b.node_id AS node_id, b.claims_json AS claims_json "
            "FROM work_node_bindings AS b JOIN work_nodes AS n "
            "ON n.node_id = b.node_id WHERE n.project_key = ? ORDER BY b.rowid",
            (project_key,),
        ).fetchall():
            rewritten = _rewrite_claims_json(str(row["claims_json"]), source, target)
            if rewritten is None:
                continue
            connection.execute(
                "UPDATE work_node_bindings SET claims_json = ?, updated_at = ? "
                "WHERE node_id = ? AND claims_json = ?",
                (rewritten, stamp, row["node_id"], row["claims_json"]),
            )
            count += 1
        return count


def _at_or_under(value: str, root: str) -> bool:
    """``value`` is ``root`` itself or a path under it -- the one test
    that decides whether a durable row names the checkout being moved."""

    return value == root or value.startswith(root.rstrip(os.sep) + os.sep)


def _rewrite_path(value: str, source: str, target: str) -> str | None:
    """``value`` with the exact ``source`` (or a ``source/...`` prefix)
    replaced by ``target``; ``None`` when it does not name the source."""

    if not _at_or_under(value, source):
        return None
    if value == source:
        return target
    prefix = source.rstrip(os.sep) + os.sep
    return target.rstrip(os.sep) + os.sep + value[len(prefix) :]


def _rewrite_claims_json(claims_json: str, source: str, target: str) -> str | None:
    """The claims list with every ``worktree:<source>`` (exact or
    ``worktree:<source>/...``) rewritten to the target; ``None`` when no
    claim changed or the JSON is not a list of strings. A
    ``worktree:<issue_id>`` claim is not a path and never matches."""

    try:
        claims = json.loads(claims_json)
    except json.JSONDecodeError:
        return None
    if not isinstance(claims, list):
        return None
    changed = False
    rewritten: list[Any] = []
    for claim in claims:
        if isinstance(claim, str) and claim.startswith(_CLAIM_PREFIX):
            replaced = _rewrite_path(claim[len(_CLAIM_PREFIX) :], source, target)
            if replaced is not None:
                rewritten.append(_CLAIM_PREFIX + replaced)
                changed = True
                continue
        rewritten.append(claim)
    if not changed:
        return None
    return json.dumps(rewritten, sort_keys=True, separators=(",", ":"))
