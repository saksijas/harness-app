"""Withdraw a stale, never-delivered candidate submission (INFRA-187).

A candidate can be submitted by mistake: a wake row lands in
``wake_deliveries`` at ``state = 'pending'`` and the issue's worktree lease
records the writer as ``sol`` with that candidate's SHA as
``submitted_candidate_sha`` -- but the wake has never been dispatched
(``attempts = 0``, no ``thread_id``/``generation``/``claim_token``), no
review or verdict has ever been recorded against it, and the branch has
since been reset back past the mistaken commit to a known-good, reviewed
head. ``CandidateWithdrawal`` undoes exactly that submission, atomically,
with zero effect on anything that already left the "never touched" state.

Git/SQLite boundary -- no cross-system atomicity is claimed
-------------------------------------------------------------
This service proves two different kinds of fact from two different
systems: git (a distributed, uncoordinated store this process does not
own) and this orchestrator's SQLite database (a single local file with
real transactions). Those cannot be combined into one atomic operation.
What IS guaranteed:

- The git lane -- worktree-root identity, repository identity (the exact
  registered ``repo_path`` this lease's worktree belongs to, via
  ``git rev-parse --git-common-dir``), the selected remote's canonical
  URL (bound to the registered repository's own URL for that remote
  BEFORE any network command), tree cleanliness, current branch, local
  HEAD, and the remote's advertised tip -- is measured by
  ``LaneHeadProbe.measure`` exactly once, immediately before
  ``database.transaction()`` is opened. Every one of those facts must
  equal what a genuine, already-proven restoration looks like (see
  ``expected_restored_head`` below) or the call refuses before touching
  the database at all. This closes the exact bypass an earlier version
  left open: replacing the leased directory with a DIFFERENT, otherwise
  valid repository at the same path -- one with a matching remote name,
  URL, branch, and even HEAD -- still refuses, because that repository's
  own git-common-dir differs from the registered ``repo_path``'s.
- Once inside the transaction, the lease row is re-read and its
  ``path``/``branch``/``remote``/``repo_path`` are compared against the
  exact values the probe was given. Any difference refuses
  ``lease_mismatch`` with zero writes -- this cannot detect a NEW
  git-level change after the measurement, only that the lease identity
  used for the measurement is still the one this transaction is about to
  act on.
- What this does NOT guarantee: that the worktree is still in the
  measured state at the instant the transaction later commits. A second
  process pushing to the same branch between the probe's ``ls-remote``
  and this transaction's ``COMMIT`` is a real, unclosed race -- git gives
  no lock a SQLite transaction can join. The optional ``prior_measurement``
  parameter narrows one specific instance of that risk: a caller that
  measured the lane earlier (e.g. to show an operator a confirmation
  prompt) can pass that measurement back in, and a fresh, disagreeing
  measurement taken here refuses as ``head_drift`` rather than silently
  proceeding on stale evidence. It does not, and cannot, close a race that
  happens after this service's OWN final measurement.

Both DB halves of the undo -- rejecting the wake and returning the
worktree lease's writer role to ``fable`` -- happen inside one
``database.transaction()`` (``BEGIN IMMEDIATE``). Every DB predicate is
checked before any write; a failed predicate raises ``WithdrawalRefused``
and the transaction is rolled back untouched. The two mutations are each
guarded by their own compare-and-swap, bound to an explicit
``expected_writer_generation`` supplied by the caller (never a value this
service merely happened to read), so a state change landing between the
predicate reads and the writes is caught as ``cas_drift`` instead of
silently completing half of the undo. Tests prove this at BOTH CAS points
-- monkeypatching ``_terminalize_wake`` to race the first, and
``_transfer_lease_to_fable`` to race the second -- confirming that a
failure discovered after the first write still rolls the whole
transaction back, including the already-appended event.

Lease-return path
------------------
The task sketch offered two ways to return the lease's writer role from
``sol`` to ``fable``: call ``WorktreeLeases.transfer_writer_in`` directly,
or hand-roll the equivalent guarded ``UPDATE`` inside this transaction.
This module takes the second path, deliberately. Reading
``transfer_writer_in`` (``worktrees.py``) shows the return-to-fable branch
refuses unless the caller-supplied ``observed_head`` equals
``lease.submitted_candidate_sha`` -- it never touches git itself; the
caller is trusted to have already confirmed the on-disk HEAD matches the
recorded candidate. That rule is exactly right for an ordinary rework
return, where the worktree is untouched and its real HEAD still equals
what Sol submitted. It is wrong for a withdrawal: the entire reason this
candidate must be withdrawn is that the branch has been reset to a prior,
already-reviewed commit, so the real HEAD no longer equals the recorded
``submitted_candidate_sha`` at all. This module does not trust a
caller-supplied HEAD claim the way ``transfer_writer_in`` does -- it
proves the restored HEAD itself via ``LaneHeadProbe`` against
``expected_restored_head``, a DIFFERENT proof than "HEAD ==
submitted_candidate_sha". So the guarded return here reproduces every
OTHER guard ``transfer_writer_in`` would have applied -- a live (``active``
only; ``checkpointed`` is refused as ``lease_not_active`` for this
recovery), the expected starting writer role/ref/generation (the
generation bound to the caller's own ``expected_writer_generation``, not
a value merely read from the row), the recorded submitted SHA, and an
unclaimed lease -- and emits an equivalent ``worktree.writer_transferred``
event, with ``reason: "candidate_withdrawn"`` marking why this took the
hand-rolled path.

Idempotent replay
------------------
A second call with the same arguments must be safe. But "the wake is
rejected and the lease is fable-owned with a null submitted SHA" is, on
its own, far too weak a proof of *this* withdrawal -- an independent
review of an earlier version of this module proved as much by
reproducing a false ``already_reconciled`` result using forged, mutually
consistent receipts alongside a current wake row that was actually
attempted/bound. Replay is now decided in three stages:

1. Identity on the WAKE and LEASE ROWS THEMSELVES -- not just the lookup
   keys used to find them -- is checked before anything about "is this a
   replay" is even asked. The wake row's ``issue_id``/``candidate_sha``
   and the lease row's ``project_key``/``issue_id`` must match the
   caller's arguments regardless of state.
2. "Terminal" is now a strict SHAPE, not just two column values: the wake
   must be ``state = 'rejected'`` AND ``attempts = 0`` AND fully unbound
   (``thread_id``/``generation``/``claim_token``/``claim_expires_at`` all
   NULL) -- an attempted or bound wake, or one with a dangling claim
   expiry left over from history, never counts as a clean withdrawal
   outcome, even if its ``state`` column happens to read ``'rejected'``.
   The lease must be ``state = 'active'`` AND ``writer_role = 'fable'``
   AND ``writer_ref IS NULL`` AND ``submitted_candidate_sha IS NULL`` AND
   ``cleanup_owner IS NULL``. If exactly one side is in this strict
   terminal shape, that is ``partial_prior_state`` -- never success.
3. Only when BOTH sides are in that strict terminal shape does this
   service demand an exact, correlated pair of durable receipts: one
   ``wake_delivery.withdrawn`` event and one ``worktree.writer_transferred``
   event, both written by ``actor = "candidate_withdrawal"``, both
   SCOPED to this exact withdrawal via ``correlation_id = event_id`` in
   the SQL that finds them (so an older, unrelated withdrawal receipt
   pair on the SAME lease from a prior candidate never makes this query
   ambiguous), and both carrying an IDENTICAL set of immutable identity
   fields -- ``event_id``, ``candidate_sha``, ``issue_id``, ``lease_id``,
   ``project_key``, ``prior_writer_ref``, ``expected_writer_generation``,
   ``prior_writer_generation``, ``writer_generation_after``,
   ``expected_restored_head``, ``measured_local_head``,
   ``measured_remote_head`` -- that match this call's own arguments and
   this call's OWN fresh git measurement (not merely each other: two
   receipts that agree with each other but disagree with reality are
   still refused). The transfer receipt's role/ref/generation transition
   fields (``from_writer_role``/``from_writer_ref``/``to_writer_role``/
   ``to_writer_ref``/``writer_generation``/``reason``) are checked too.
   Zero matching receipts, more than one (ambiguous), any disagreeing
   field, malformed or non-object receipt JSON, or a lease whose CURRENT
   generation has moved past what the receipt recorded all refuse with a
   specific code -- never a bare "looks reconciled" guess.

Reason codes
------------
``WithdrawalRefused.reason_code`` is always one of:

- ``invalid_expected_writer_generation`` -- ``expected_writer_generation``
  is not a genuine ``int`` (checked via ``type(value) is int``, so a
  ``bool`` or a ``float`` such as ``6.0`` is rejected). Checked FIRST,
  before the git probe or any database access.
- ``invalid_reason`` -- ``reason`` is not a ``str``, or is empty/
  whitespace-only. Checked immediately after
  ``invalid_expected_writer_generation``, before the git probe or any
  database access.
- ``wake_mismatch`` -- no wake row exists for ``(project_key, event_id)``,
  or its ``issue_id``/``candidate_sha`` do not match.
- ``wake_not_pending`` -- the wake row exists but ``state != 'pending'``.
- ``wake_attempted`` -- the wake row's ``attempts != 0``.
- ``wake_bound`` -- the wake row has a ``thread_id``, ``generation``, or
  ``claim_token`` set (the fresh path tolerates a dangling
  ``claim_expires_at`` with no ``claim_token`` and clears it; see
  ``partial_prior_state`` for why it still blocks a REPLAY match).
- ``review_present`` -- a ``reviews`` row already exists for this event or
  this reviewed SHA. Checked unconditionally, before the terminal-shape/
  replay branch -- a valid replay receipt pair never overrides this.
- ``verdict_present`` -- a ``submitted_verdicts`` row already exists for
  this event or this ``(project_key, candidate_sha)``. Same ordering
  guarantee as ``review_present``.
- ``lease_mismatch`` -- the lease does not exist, its
  ``path``/``branch``/``remote``/``repo_path`` drifted since the
  pre-transaction measurement, its ``project_key``/``issue_id`` do not
  match, it is not currently held by ``sol``, its ``writer_ref``/
  ``writer_generation``/``submitted_candidate_sha`` does not match the
  caller's expectations. For ``withdraw_unregistered_reservation``'s
  fable-owned branch specifically, this is also raised when a
  ``fable``-owned, unclaimed, ``state = 'active'`` lease matches none of
  the three supported shapes: ``submitted_candidate_sha`` is
  non-``NULL`` but names this reservation's OWN candidate (never a
  legitimate replacement of itself), or ``writer_ref`` is non-``NULL``
  (every real fable -> sol -> fable return writes ``writer_ref = NULL``;
  a non-``NULL`` value proves Sol custody may still be in flight under a
  shape this read cannot otherwise distinguish, so it refuses rather
  than guess).
- ``lease_not_active`` -- the lease's ``state`` is not exactly ``'active'``
  (a ``'checkpointed'`` lease is refused, not silently accepted).
- ``lease_claimed`` -- the lease has a non-null ``cleanup_owner`` (fresh
  path; see ``partial_prior_state`` for the equivalent REPLAY guard).
- ``conflicting_lease`` -- another live lease exists for the same issue.
- ``conflicting_claimant`` -- another wake for this project is already
  ``delivered``/``admitted``/``claimed`` against this candidate SHA.
- ``cas_drift`` -- a predicate held at read time but a compare-and-swap
  update affected zero rows; nothing is written.
- ``partial_prior_state`` -- exactly one of the wake/lease halves is
  already in its strict post-withdrawal terminal shape and the other is
  not; never silently complete half of a transition. This is also what a
  dangling ``claim_expires_at`` on an otherwise-rejected wake, or a
  non-null ``cleanup_owner`` on an otherwise fable-owned lease, produces
  at REPLAY time -- neither counts as the clean terminal shape a genuine
  withdrawal leaves.
- ``tree_dirty`` -- the measured worktree is not clean.
- ``wrong_branch`` -- the measured local branch is not the lease's branch.
- ``head_mismatch`` -- the measured local HEAD is not
  ``expected_restored_head``.
- ``remote_mismatch`` -- the measured remote tip is not
  ``expected_restored_head``.
- ``head_drift`` -- a ``prior_measurement`` was supplied and disagrees
  with the fresh measurement taken for this call.
- ``invalid_branch`` -- the lease's branch name is empty or option-like
  (starts with ``-``); refused before it ever reaches a git argv vector.
- ``invalid_remote`` -- the lease's remote name is empty, option-like, or
  not one of this worktree's configured remotes (``git remote``); refused
  before it ever reaches a git argv vector.
- ``wrong_worktree`` -- ``git rev-parse --show-toplevel`` from the lease
  path does not resolve to that exact path -- the path is a subdirectory,
  a stale/moved location, or otherwise not a worktree root at all.
- ``wrong_repository`` -- the lease path's ``git rev-parse
  --git-common-dir`` does not resolve to the same place as the
  registered ``repo_path``'s -- the path is genuinely a worktree root,
  but of a DIFFERENT repository than the one this lease is registered
  against (the specific bypass this proof exists to close: a swapped-in
  repository with a matching remote name/URL/branch/head still fails
  this check).
- ``remote_url_mismatch`` -- the selected remote's canonical URL at the
  lease path (``git remote get-url``) does not equal that same remote's
  URL at the registered ``repo_path`` -- checked before any network
  command.
- ``git_probe_failed`` -- a git invocation the probe needed failed or
  could not run.
- ``replay_wrong_candidate`` -- a replay receipt's ``candidate_sha`` does
  not match this call's.
- ``replay_wrong_issue`` -- a replay receipt's ``issue_id`` does not match
  this call's.
- ``replay_unrelated_lease`` -- a replay receipt's ``lease_id`` does not
  match this call's.
- ``replay_generation_changed`` -- a replay receipt's recorded
  ``expected_writer_generation``, prior, or post-transfer generation does
  not match this call's ``expected_writer_generation``, or the lease's
  CURRENT ``writer_generation`` no longer equals the transfer receipt's
  recorded post-transfer value.
- ``replay_receipt_missing`` -- one of the two required receipts does not
  exist for this identity (scoped by ``correlation_id = event_id``, so an
  older withdrawal's receipts on the same lease never satisfy this).
- ``replay_receipt_mismatch`` -- a receipt exists but is internally
  inconsistent: ambiguous duplicate; a corrupted identity/correlation
  field; disagreement with this call's fresh measurement; a transfer
  receipt whose role/ref transition fields are wrong or whose ``reason``
  is not ``"candidate_withdrawn"``; a withdrawn receipt whose ``reason``
  is missing, empty, not a string, or does not equal this call's own
  ``reason`` argument; a receipt whose stored JSON is malformed or not a
  JSON object; or a receipt whose key set is not EXACTLY the expected
  one for its type -- a missing key (even one whose correct value is
  ``null``), an unexpected key, or a generation-bearing field that is not
  a genuine ``int`` (a JSON boolean or float never silently passes).

- ``correction_release_refused`` -- INFRA-358 correction 87a3de02 P1:
  releasing (or reinstating) a correction reservation this candidate
  held raised ``lead_outbox.CorrectionBindingRefused`` -- most often
  because the correction was retired by a DIFFERENT replacement
  candidate or reservation epoch, so this withdrawal's reservation is
  stale. Zero writes; the whole withdrawal transaction rolls back.
- ``reservation_not_held`` -- ``withdraw_unregistered_reservation``
  only: no reservation is currently active for this exact
  ``(correction_id, candidate_sha)``, either because it was never
  reserved, or because an earlier call already withdrew it AND no
  durable ``candidate_reservation.withdrawn`` receipt matching this
  exact ``(project_key, issue_id, correction_id, candidate_sha,
  lease_id)`` identity can be found (a receipt this call's own arguments
  do not match at all -- a genuinely different candidate/lease -- also
  lands here). A REPLAY of a completed pre-registration withdrawal that
  DOES match a receipt is no longer refused this way -- see ``replayed``
  on :class:`WithdrawalOutcome` and ``_cleanup_withdrawn_manifest``.
- ``wake_registered`` -- ``withdraw_unregistered_reservation`` only: a
  ``wake_deliveries`` row already exists for this reservation's
  replacement event -- the supported recovery for an already-registered
  candidate is the pending-wake path (``withdraw_stale_submission``),
  never this one.
- ``correction_mismatch`` -- ``withdraw_unregistered_reservation`` only:
  the named correction does not exist, or it records a different
  project or issue than the call names, or its branch is not the named
  lease's branch. The reservation is keyed on the correction id alone,
  so this is what stops an unrelated issue's lease from authorizing the
  release of another issue's reservation. Zero writes. For the
  retained-predecessor fable shape (INFRA-365, see
  ``predecessor_mismatch`` and the module docstring's third shape
  below) this is ALSO raised when the lease's retained
  ``submitted_candidate_sha`` does not equal this exact correction's
  own ``reviewed_sha``, or the correction is no longer in
  :data:`hermes_orchestrator.lead_outbox.UNRESOLVED_CORRECTION_STATES`
  (already retired/resolved by some OTHER replacement's registered
  wake) -- the retained sha is only trusted as THIS correction's own
  durable review-return identity.
- ``predecessor_mismatch`` -- ``withdraw_unregistered_reservation``
  only, retained-predecessor fable shape (INFRA-365): the lease's
  retained SHA matches this correction, but there is not exactly one
  non-superseded review for that SHA in ``corrections_required``.
  Superseded same-SHA rows are legitimate history and neither authorize
  nor block the withdrawal. Zero writes.
- ``custody_proof_required`` -- ``withdraw_unregistered_reservation``
  only: the named lease is ``sol``-owned, records exactly this
  candidate's SHA as ``submitted_candidate_sha``, and no wake was ever
  registered for it -- the custody-return path applies -- but the
  caller did not supply both ``expected_writer_ref`` and a genuine
  ``int`` ``expected_writer_generation``. Checked before any git probe
  or database write.
- ``lease_transferred`` -- ``withdraw_unregistered_reservation`` only:
  the named lease is ``sol``-owned but records a DIFFERENT candidate's
  SHA as ``submitted_candidate_sha`` (custody belongs to someone else's
  submission), or is claimed by a cleanup owner. The documented recovery
  is replaying that OTHER candidate's submit, which converges to a
  registered wake, then withdrawing through the pending-wake path. A
  sol-owned lease that records THIS candidate's own SHA with no
  registered wake is no longer refused this way -- it is the supported
  custody-return path (see ``custody_proof_required`` and the module
  docstring's design notes above).

No general admin mutation, SQL operator path, reviewer-channel access,
delivery/retry, or verdict fabrication lives here or is reachable through
this module.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.git import GitError, GitRunner, SubprocessGitRunner
from hermes_orchestrator.manifests import ManifestError, read_manifest_snapshot
from hermes_orchestrator.writer_roles import (
    BUILDER_WRITER,
    REVIEWER_WRITER,
    canonical_writer_role,
    minted_writer_role,
    writer_role_spellings,
)

_LIVE_LEASE_STATES = ("active", "checkpointed")


class WithdrawalRefused(RuntimeError):
    """One withdrawal predicate failed; nothing was written.

    ``reason_code`` is a short machine string (see the module docstring
    for the exhaustive list) -- never a prose sentence -- so callers can
    branch on it directly.
    """

    def __init__(self, reason_code: str) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code


@dataclass(frozen=True, slots=True)
class LaneHeadMeasurement:
    """One point-in-time reading of a worktree lane's git state."""

    local_branch: str | None
    local_head: str
    remote_head: str
    tree_clean: bool


class LaneHeadProbe(Protocol):
    """Reads a lane's live git state; never trusts a caller's claim.

    Implementations perform ONLY read-only git invocations: proving the
    exact worktree root, that the worktree belongs to the registered
    ``repo_path`` repository, that the selected remote's URL matches that
    same repository's, the current branch, the local HEAD, the remote's
    advertised tip for ``branch``, and a porcelain status. No fetch that
    writes local refs, no push, no worktree mutation.
    """

    def measure(
        self, path: str, branch: str, remote: str, repo_path: str
    ) -> LaneHeadMeasurement: ...


class GitLaneHeadProbe:
    """Subprocess-backed ``LaneHeadProbe`` (INFRA-187).

    Reuses :class:`hermes_orchestrator.git.SubprocessGitRunner` -- the
    same no-shell, bounded-timeout argv runner ``WorktreeGit`` and
    ``GitVerifier`` already use -- rather than hand-rolling a second
    subprocess wrapper. Every git invocation is a fixed argv vector; the
    two caller-supplied strings (``branch``, ``remote``) are validated
    BEFORE either ever reaches an argv slot that git could parse as an
    option:

    - ``branch``/``remote`` empty or starting with ``-`` refuse
      immediately (``invalid_branch``/``invalid_remote``) -- this is what
      stops a value like ``--upload-pack=...`` from being read as a git
      option instead of a remote name.
    - ``remote`` must additionally be one of THIS worktree's own
      configured remotes (``git remote``, no arguments -- itself
      injection-free) -- an exact string match, not a prefix or pattern.
    - The remote is always passed after an explicit ``--`` option
      terminator in the two commands that take it as an argument
      (``git remote get-url -- <remote>``, ``git ls-remote --exit-code
      -- <remote> refs/heads/<branch>``).

    Two identity proofs run before ANY network command, in this order:

    1. ``git rev-parse --show-toplevel`` from ``path`` is resolved and
       compared against ``path`` itself (also resolved) -- proving
       ``path`` really is a worktree's own root and not a subdirectory or
       a stale/moved location (``wrong_worktree``).
    2. ``git rev-parse --git-common-dir``, run once from ``path`` and once
       from the registered ``repo_path``, must resolve to the SAME place
       -- proving the worktree at ``path`` genuinely belongs to the
       registered repository, not merely that some valid git repository
       happens to sit there now (``wrong_repository``). This is the
       proof that closes the "swap the leased directory for a different,
       otherwise valid repository" bypass: a matching remote name, URL,
       branch, and even HEAD are not enough on their own.
    3. The selected remote's canonical URL (``git remote get-url``),
       likewise read from both ``path`` and ``repo_path``, must agree
       (``remote_url_mismatch``) -- binding which remote this probe will
       trust BEFORE the one network command below ever runs.

    ``ls-remote`` (not ``fetch`` + ``rev-parse <remote>/<branch>``) is
    used for the remote tip deliberately: it queries the remote directly
    without writing any local ref, so measuring a lane is never itself a
    mutation of that lane.
    """

    def __init__(self, *, runner: GitRunner | None = None) -> None:
        self._runner = runner if runner is not None else SubprocessGitRunner()

    def _run(self, args: tuple[str, ...], cwd: Path) -> str:
        try:
            result = self._runner.run(args, cwd)
        except GitError as error:
            raise WithdrawalRefused("git_probe_failed") from error
        if result.returncode != 0:
            raise WithdrawalRefused("git_probe_failed")
        return result.stdout

    def _common_dir(self, cwd: Path) -> Path:
        output = self._run(("git", "rev-parse", "--git-common-dir"), cwd).strip()
        # git prints a path relative to `cwd` for an ordinary repo (e.g.
        # ".git") but an absolute one for some worktree layouts; `Path`'s
        # `/` operator already discards the left side when the right is
        # absolute, so this one expression resolves either form correctly.
        return (cwd / output).resolve()

    def measure(
        self, path: str, branch: str, remote: str, repo_path: str
    ) -> LaneHeadMeasurement:
        if not branch or branch.startswith("-"):
            raise WithdrawalRefused("invalid_branch")
        if not remote or remote.startswith("-"):
            raise WithdrawalRefused("invalid_remote")

        cwd = Path(path)
        repo_cwd = Path(repo_path)

        remotes_out = self._run(("git", "remote"), cwd)
        configured_remotes = {
            line.strip() for line in remotes_out.splitlines() if line.strip()
        }
        if remote not in configured_remotes:
            raise WithdrawalRefused("invalid_remote")

        toplevel_out = self._run(("git", "rev-parse", "--show-toplevel"), cwd).strip()
        if Path(toplevel_out).resolve() != cwd.resolve():
            raise WithdrawalRefused("wrong_worktree")

        if self._common_dir(cwd) != self._common_dir(repo_cwd):
            raise WithdrawalRefused("wrong_repository")

        lease_remote_url = self._run(
            ("git", "remote", "get-url", "--", remote), cwd
        ).strip()
        repo_remote_url = self._run(
            ("git", "remote", "get-url", "--", remote), repo_cwd
        ).strip()
        if lease_remote_url != repo_remote_url:
            raise WithdrawalRefused("remote_url_mismatch")

        branch_out = self._run(("git", "rev-parse", "--abbrev-ref", "HEAD"), cwd)
        local_branch: str | None = branch_out.strip()
        if local_branch in ("", "HEAD"):
            local_branch = None  # detached HEAD
        local_head = self._run(("git", "rev-parse", "HEAD"), cwd).strip()
        remote_out = self._run(
            ("git", "ls-remote", "--exit-code", "--", remote, f"refs/heads/{branch}"),
            cwd,
        )
        remote_lines = remote_out.strip().splitlines()
        remote_head = remote_lines[0].split()[0] if remote_lines else ""
        status_out = self._run(("git", "status", "--porcelain"), cwd)
        return LaneHeadMeasurement(
            local_branch=local_branch,
            local_head=local_head,
            remote_head=remote_head,
            tree_clean=status_out.strip() == "",
        )


@dataclass(frozen=True, slots=True)
class WithdrawalOutcome:
    """The durable result of one withdrawal call.

    ``manifest_removed``, ``manifest_cleanup`` and ``replayed`` are set
    only by ``withdraw_unregistered_reservation`` (INFRA-358 correction
    87a3de02 P1), and only ever appear in ``as_dict()`` when they are not
    ``None`` -- ``withdraw_stale_submission``'s outcome keeps the exact
    original 5-key shape every existing caller already depends on.

    ``manifest_cleanup`` is one of ``"not_requested"``,
    ``"already_absent"``, ``"retained_foreign"``, ``"retained_live"``,
    ``"retry"`` or ``"removed"`` -- see ``_cleanup_withdrawn_manifest``.
    A ``"retry"`` outcome is still a successful withdrawal: the database
    transaction already committed, and the caller (the CLI, in
    particular) must treat this as success and tell the operator to
    replay the same call to finish the file cleanup, never as a crash.

    ``replayed`` is ``True`` only when this exact call was recognized,
    via a durable receipt, as a REPLAY of an already-committed
    pre-registration withdrawal -- zero database writes were made.
    """

    kind: str
    event_id: str
    candidate_sha: str
    lease_id: str
    writer_generation_after: int
    manifest_removed: bool | None = None
    manifest_cleanup: str | None = None
    replayed: bool | None = None
    #: INFRA-358 correction 07d8cd8b: how many of this identity's
    #: durable withdrawal receipts still have a PENDING manifest cleanup
    #: after this call (an unlink that raised, or no manifest root to
    #: clean under). Emitted only when set; ``0`` means every receipt
    #: converged.
    cleanup_pending: int | None = None

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "kind": self.kind,
            "event_id": self.event_id,
            "candidate_sha": self.candidate_sha,
            "lease_id": self.lease_id,
            "writer_generation_after": self.writer_generation_after,
        }
        if self.manifest_removed is not None:
            payload["manifest_removed"] = self.manifest_removed
        if self.cleanup_pending is not None:
            payload["cleanup_pending"] = self.cleanup_pending
        if self.manifest_cleanup is not None:
            payload["manifest_cleanup"] = self.manifest_cleanup
        if self.replayed is not None:
            payload["replayed"] = self.replayed
        return payload


_RECEIPT_IDENTITY_KEYS = frozenset(
    {
        "event_id",
        "candidate_sha",
        "issue_id",
        "lease_id",
        "project_key",
        "prior_writer_ref",
        "expected_writer_generation",
        "prior_writer_generation",
        "writer_generation_after",
        "expected_restored_head",
        "measured_local_head",
        "measured_remote_head",
    }
)
_RECEIPT_GENERATION_KEYS = frozenset(
    {"expected_writer_generation", "prior_writer_generation", "writer_generation_after"}
)
_WITHDRAWN_RECEIPT_KEYS = _RECEIPT_IDENTITY_KEYS | {"reason", "prior_state"}
_TRANSFER_RECEIPT_KEYS = _RECEIPT_IDENTITY_KEYS | {
    "from_writer_role",
    "from_writer_ref",
    "to_writer_role",
    "to_writer_ref",
    "submitted_candidate_sha",
    "writer_generation",
    "reason",
}
_TRANSFER_GENERATION_KEYS = _RECEIPT_GENERATION_KEYS | {"writer_generation"}


def _validate_receipt_shape(
    payload: dict[str, Any],
    expected_keys: frozenset[str],
    generation_keys: frozenset[str],
) -> str | None:
    """Enforce one receipt's EXACT schema before any value is trusted.

    Three things, in order: every expected key is present -- via an
    explicit ``in`` check, so a MISSING key (as opposed to one present
    with an explicit ``null``) is never silently treated the same as one
    whose correct value happens to be ``None``; no unexpected key is
    present (the exact key set is the contract, not a subset); and every
    generation-bearing field is a genuine ``int`` -- ``type(value) is int``
    rather than ``isinstance`` deliberately, because ``bool`` is a
    subclass of ``int`` in Python (``True == 1``) and a JSON boolean or a
    JSON float (``6.0``) must never silently satisfy an integer
    generation check via ``==``.
    """

    for key in expected_keys:
        if key not in payload:
            return "replay_receipt_mismatch"
    if set(payload.keys()) != expected_keys:
        return "replay_receipt_mismatch"
    for key in generation_keys:
        if type(payload[key]) is not int:
            return "replay_receipt_mismatch"
    return None


def _load_receipt_payload(payload_json: str) -> dict[str, Any]:
    """Parse one receipt's stored JSON, failing closed deterministically.

    A corrupted or hand-tampered row must never surface a raw
    ``json.JSONDecodeError``/``AttributeError`` to the caller -- malformed
    JSON, or JSON that parses to anything other than an object, is
    exactly as untrustworthy as a receipt with the wrong fields.
    """

    try:
        payload = json.loads(payload_json)
    except (ValueError, TypeError):
        raise WithdrawalRefused("replay_receipt_mismatch") from None
    if not isinstance(payload, dict):
        raise WithdrawalRefused("replay_receipt_mismatch")
    return payload


def _validate_receipt_identity(
    payload: dict[str, Any],
    correlation_id: str | None,
    *,
    event_id: str,
    candidate_sha: str,
    issue_id: str,
    lease_id: str,
    project_key: str,
    expected_writer_ref: str,
    expected_writer_generation: int,
    expected_restored_head: str,
    measured_local_head: str,
    measured_remote_head: str,
) -> str | None:
    """Return the reason code for the first identity field that disagrees.

    Called only AFTER ``_validate_receipt_shape`` has already proven every
    one of these keys is present with the right type -- so direct
    indexing (never ``.get()``) is safe and deliberate here: a missing
    key is a SHAPE failure caught earlier, never silently read as
    ``None`` and compared away.

    Checked against BOTH this call's own arguments/fresh measurement AND
    (via ``correlation_id``) the event's own database column -- a receipt
    is trusted only when every one of these agrees, not merely when it
    agrees with a SECOND receipt that could have been forged alongside it.
    """

    if payload["event_id"] != event_id or correlation_id != event_id:
        return "replay_receipt_mismatch"
    if payload["candidate_sha"] != candidate_sha:
        return "replay_wrong_candidate"
    if payload["issue_id"] != issue_id:
        return "replay_wrong_issue"
    if payload["lease_id"] != lease_id:
        return "replay_unrelated_lease"
    if payload["project_key"] != project_key:
        return "replay_receipt_mismatch"
    if payload["prior_writer_ref"] != expected_writer_ref:
        return "replay_receipt_mismatch"
    if (
        payload["expected_writer_generation"] != expected_writer_generation
        or payload["prior_writer_generation"] != expected_writer_generation
        or payload["writer_generation_after"] != expected_writer_generation + 1
    ):
        return "replay_generation_changed"
    if payload["expected_restored_head"] != expected_restored_head:
        return "replay_receipt_mismatch"
    if (
        payload["measured_local_head"] != measured_local_head
        or payload["measured_remote_head"] != measured_remote_head
    ):
        return "replay_receipt_mismatch"
    return None


#: INFRA-358 correction 07d8cd8b: the ``candidate_reservation.
#: manifest_cleaned`` states after which a withdrawal receipt's cleanup
#: is CONVERGED and never revisited. ``"retry"`` (an unlink that raised)
#: and ``"not_requested"`` (no manifest root known) are never journaled,
#: so the receipt stays pending for the next replay.
_CLEANUP_TERMINAL_STATES = frozenset(
    {"removed", "already_absent", "retained_foreign", "retained_live"}
)


class _CleanupRetry(Exception):
    """Unwinds one cleanup transaction with nothing journaled."""


@dataclass(frozen=True, slots=True)
class WithdrawalExpectations:
    """A caller's OWN bindings for :func:`prove_withdrawal_receipts`.

    Every field left ``None`` is taken from the withdrawal receipt
    itself, so a third party that did not perform the withdrawal (the
    review-ordering journal, for one) still gets the complete correlated
    two-receipt proof: the transfer receipt is looked up on the lease the
    withdrawal receipt names, correlated to the same event, and both
    receipts must then agree on every shared identity and generation
    field. A caller that DID perform the withdrawal passes its own
    arguments and fresh measurement here, so the receipts are matched
    against those rather than only against each other.
    """

    lease_id: str | None = None
    writer_ref: str | None = None
    writer_generation: int | None = None
    restored_head: str | None = None
    local_head: str | None = None
    remote_head: str | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class WithdrawalProof:
    """The proven durable receipt pair of one finished withdrawal."""

    withdrawn: dict[str, Any]
    transfer: dict[str, Any]
    lease_id: str
    writer_generation: int
    sequence: int


def prove_withdrawal_receipts(
    connection: sqlite3.Connection,
    *,
    project_key: str,
    issue_id: str,
    event_id: str,
    candidate_sha: str,
    expected: WithdrawalExpectations | None = None,
) -> WithdrawalProof:
    """The strict two-receipt proof that THIS wake was durably withdrawn.

    Extracted from ``CandidateWithdrawal._replay_outcome`` (which now
    calls it) so the one predicate has exactly one implementation: the
    terminal SHAPE of the wake and lease rows is never proof on its own,
    and neither is either receipt alone. Exactly one
    ``wake_delivery.withdrawn`` and exactly one
    ``worktree.writer_transferred`` receipt, both written by this module
    and both correlated to this event, must exist; each is first proven
    to carry the EXACT expected key set with genuine ``int`` generation
    fields before any of its values are read; and both must then carry
    identical identity fields, matched against ``expected`` (or, for a
    field left unbound, against the withdrawal receipt's own value), with
    the transfer receipt recording the sol -> fable return at exactly one
    generation past the withdrawal.

    Raises :class:`WithdrawalRefused` with the same reason codes the
    withdrawal replay path has always raised.
    """

    expected = expected if expected is not None else WithdrawalExpectations()
    withdrawn_rows = connection.execute(
        "SELECT payload_json, correlation_id, sequence FROM events WHERE "
        "event_type = 'wake_delivery.withdrawn' AND aggregate_type = "
        "'wake_delivery' AND aggregate_id = ? "
        "AND actor = 'candidate_withdrawal' AND correlation_id = ?",
        (f"wake:{project_key}:{event_id}", event_id),
    ).fetchall()
    if len(withdrawn_rows) == 0:
        raise WithdrawalRefused("replay_receipt_missing")
    if len(withdrawn_rows) > 1:
        raise WithdrawalRefused("replay_receipt_mismatch")
    withdrawn_payload = _load_receipt_payload(withdrawn_rows[0]["payload_json"])
    code = _validate_receipt_shape(
        withdrawn_payload, _WITHDRAWN_RECEIPT_KEYS, _RECEIPT_GENERATION_KEYS
    )
    if code is not None:
        raise WithdrawalRefused(code)

    def bound(value: Any, fallback: str) -> Any:
        return withdrawn_payload[fallback] if value is None else value

    lease_id = bound(expected.lease_id, "lease_id")
    writer_ref = bound(expected.writer_ref, "prior_writer_ref")
    writer_generation = bound(
        expected.writer_generation, "expected_writer_generation"
    )
    restored_head = bound(expected.restored_head, "expected_restored_head")
    local_head = bound(expected.local_head, "measured_local_head")
    remote_head = bound(expected.remote_head, "measured_remote_head")
    if not isinstance(lease_id, str) or not lease_id:
        raise WithdrawalRefused("replay_receipt_mismatch")
    if type(writer_generation) is not int:
        raise WithdrawalRefused("replay_generation_changed")
    code = _validate_receipt_identity(
        withdrawn_payload,
        withdrawn_rows[0]["correlation_id"],
        event_id=event_id,
        candidate_sha=candidate_sha,
        issue_id=issue_id,
        lease_id=lease_id,
        project_key=project_key,
        expected_writer_ref=writer_ref,
        expected_writer_generation=writer_generation,
        expected_restored_head=restored_head,
        measured_local_head=local_head,
        measured_remote_head=remote_head,
    )
    if code is not None:
        raise WithdrawalRefused(code)
    withdrawn_reason = withdrawn_payload["reason"]
    if (
        not isinstance(withdrawn_reason, str)
        or not withdrawn_reason
        or (expected.reason is not None and withdrawn_reason != expected.reason)
    ):
        raise WithdrawalRefused("replay_receipt_mismatch")
    if withdrawn_payload["prior_state"] != "pending":
        raise WithdrawalRefused("replay_receipt_mismatch")

    transfer_rows = connection.execute(
        "SELECT payload_json, correlation_id FROM events WHERE "
        "event_type = 'worktree.writer_transferred' AND "
        "aggregate_type = 'worktree_lease' AND aggregate_id = ? "
        "AND actor = 'candidate_withdrawal' AND correlation_id = ?",
        (lease_id, event_id),
    ).fetchall()
    if len(transfer_rows) == 0:
        raise WithdrawalRefused("replay_receipt_missing")
    if len(transfer_rows) > 1:
        raise WithdrawalRefused("replay_receipt_mismatch")
    transfer_payload = _load_receipt_payload(transfer_rows[0]["payload_json"])
    code = _validate_receipt_shape(
        transfer_payload, _TRANSFER_RECEIPT_KEYS, _TRANSFER_GENERATION_KEYS
    )
    if code is not None:
        raise WithdrawalRefused(code)
    code = _validate_receipt_identity(
        transfer_payload,
        transfer_rows[0]["correlation_id"],
        event_id=event_id,
        candidate_sha=candidate_sha,
        issue_id=issue_id,
        lease_id=lease_id,
        project_key=project_key,
        expected_writer_ref=writer_ref,
        expected_writer_generation=writer_generation,
        expected_restored_head=restored_head,
        measured_local_head=local_head,
        measured_remote_head=remote_head,
    )
    if code is not None:
        raise WithdrawalRefused(code)
    if (
        # INFRA-518: an immutable receipt written before the rename says
        # "sol" -> "fable"; either spelling of the same roles proves it.
        canonical_writer_role(transfer_payload["from_writer_role"])
        != REVIEWER_WRITER
        or transfer_payload["from_writer_ref"] != writer_ref
        or canonical_writer_role(transfer_payload["to_writer_role"])
        != BUILDER_WRITER
        or transfer_payload["to_writer_ref"] is not None
        or transfer_payload["submitted_candidate_sha"] is not None
        or transfer_payload["writer_generation"] != writer_generation + 1
        or transfer_payload["reason"] != "candidate_withdrawn"
    ):
        raise WithdrawalRefused("replay_receipt_mismatch")
    return WithdrawalProof(
        withdrawn=withdrawn_payload,
        transfer=transfer_payload,
        lease_id=lease_id,
        writer_generation=writer_generation,
        sequence=int(withdrawn_rows[0]["sequence"]),
    )


class CandidateWithdrawal:
    """Withdraw one stale, never-delivered candidate submission (INFRA-187)."""

    def __init__(
        self,
        database: Database,
        events: EventStore,
        probe: LaneHeadProbe,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._probe = probe
        self._now = now or (lambda: datetime.now(UTC))
        #: Test-only interleaving hook (INFRA-358 correction 07d8cd8b):
        #: called by ``_prove_orphan_and_unlink`` AFTER every liveness and
        #: identity proof and BEFORE the unlink, while the cleanup's own
        #: ``BEGIN IMMEDIATE`` transaction still holds the database write
        #: lock. A test places a barrier here to prove a competing
        #: reservation on a second connection is totally ordered against
        #: the delete. Never set in production.
        self._cleanup_barrier: Callable[[], None] | None = None

    def _release_correction_reservations(
        self,
        connection: Any,
        *,
        project_key: str,
        candidate_sha: str,
        replacement_event_id: str,
        reason: str,
    ) -> tuple[tuple[str, bool], ...]:
        """Free every correction this withdrawn candidate reserved.

        INFRA-358 correction 34ca2cd4 P1, reopened by correction
        87a3de02 P1. Runs on the withdrawal's own open transaction, so
        the lease return, the wake withdrawal and the reservation
        release/reinstatement commit together or not at all.

        ``replacement_event_id`` is this withdrawn candidate's own wake
        event id -- the exact identity :func:`lead_outbox.
        withdraw_correction_reservation_in` requires alongside
        ``candidate_sha`` to touch only a reservation this candidate
        itself holds. A correction that ``register_wake`` already
        retired (the reserved candidate's wake WAS registered before
        this withdrawal ran) is reinstated to its ``predecessor_state``
        by that same call, not merely released -- see the module
        docstring's ``correction_release_refused`` entry for how a
        refusal there unwinds this whole transaction.

        Returns one ``(correction_id, reinstated)`` pair per correction
        this candidate's reservation actually touched.
        """

        from hermes_orchestrator.lead_outbox import (
            CORRECTION_RESERVED_EVENT,
            CorrectionBindingRefused,
            withdraw_correction_reservation_in,
        )

        rows = connection.execute(
            "SELECT aggregate_id FROM events WHERE event_type = ? "
            "ORDER BY aggregate_id",
            (CORRECTION_RESERVED_EVENT,),
        ).fetchall()
        released: list[tuple[str, bool]] = []
        for row in rows:
            correction_id = str(row["aggregate_id"])
            try:
                outcome = withdraw_correction_reservation_in(
                    connection,
                    self._events,
                    project_key=project_key,
                    correction_id=correction_id,
                    candidate_sha=candidate_sha,
                    replacement_event_id=replacement_event_id,
                    reason=reason,
                    now=self._now(),
                )
            except CorrectionBindingRefused as error:
                raise WithdrawalRefused("correction_release_refused") from error
            if outcome is not None:
                released.append((correction_id, outcome.reinstated))
        return tuple(released)

    def withdraw_stale_submission(
        self,
        *,
        project_key: str,
        issue_id: str,
        event_id: str,
        candidate_sha: str,
        lease_id: str,
        expected_writer_ref: str,
        expected_writer_generation: int,
        expected_restored_head: str,
        reason: str,
        prior_measurement: LaneHeadMeasurement | None = None,
    ) -> WithdrawalOutcome:
        """Reject a never-delivered wake and return its lease to fable.

        Two caller-supplied scalars are validated FIRST, before the git
        probe or any database read: ``expected_writer_generation`` must
        be a genuine ``int`` (``type(value) is int`` -- a ``bool`` or a
        ``float`` such as ``6.0`` is rejected deterministically here
        rather than being silently accepted on this fresh path and only
        ever caught later, on a REPLAY of the same call, by the receipt
        schema's own generation-type check), and ``reason`` must be a
        non-empty, non-whitespace ``str`` (an empty or blank reason would
        otherwise be written into a durable receipt and only rejected
        later, at replay, by the receipt's own reason-shape check).

        The lane's live git state is measured by ``self._probe`` exactly
        once, immediately before any database transaction is opened; see
        the module docstring for exactly what that measurement does and
        does not guarantee. Authorization for the lease-return CAS is
        bound to ``expected_writer_generation`` -- the caller's own
        assertion of the lease's current generation -- never to a value
        read fresh from the row. Raises ``WithdrawalRefused`` with zero
        writes on any failed predicate -- input, git-side, or
        database-side.
        """

        if type(expected_writer_generation) is not int:
            raise WithdrawalRefused("invalid_expected_writer_generation")
        if not isinstance(reason, str) or not reason.strip():
            raise WithdrawalRefused("invalid_reason")

        lease_identity = self._database.execute(
            "SELECT path, branch, remote, repo_path FROM worktree_leases "
            "WHERE lease_id = ?",
            (lease_id,),
        ).fetchone()
        if lease_identity is None:
            raise WithdrawalRefused("lease_mismatch")
        path = str(lease_identity["path"])
        branch = str(lease_identity["branch"])
        remote = str(lease_identity["remote"])
        repo_path = str(lease_identity["repo_path"])

        measurement = self._probe.measure(path, branch, remote, repo_path)
        if prior_measurement is not None and measurement != prior_measurement:
            raise WithdrawalRefused("head_drift")
        if not measurement.tree_clean:
            raise WithdrawalRefused("tree_dirty")
        if measurement.local_branch != branch:
            raise WithdrawalRefused("wrong_branch")
        if measurement.local_head != expected_restored_head:
            raise WithdrawalRefused("head_mismatch")
        if measurement.remote_head != expected_restored_head:
            raise WithdrawalRefused("remote_mismatch")

        with self._database.transaction() as connection:
            wake = connection.execute(
                "SELECT * FROM wake_deliveries WHERE project_key = ? "
                "AND event_id = ?",
                (project_key, event_id),
            ).fetchone()
            if wake is None:
                raise WithdrawalRefused("wake_mismatch")

            lease = connection.execute(
                "SELECT * FROM worktree_leases WHERE lease_id = ?",
                (lease_id,),
            ).fetchone()
            if lease is None:
                raise WithdrawalRefused("lease_mismatch")
            if (
                str(lease["path"]) != path
                or str(lease["branch"]) != branch
                or str(lease["remote"]) != remote
                or str(lease["repo_path"]) != repo_path
            ):
                # The measurement above was taken against a lease identity
                # that no longer matches what this transaction sees.
                raise WithdrawalRefused("lease_mismatch")

            # Identity on the ROWS THEMSELVES, not just the lookup keys
            # used to find them -- required before any idempotent return
            # is even considered.
            if (
                str(wake["issue_id"]) != issue_id
                or str(wake["candidate_sha"]) != candidate_sha
            ):
                raise WithdrawalRefused("wake_mismatch")
            if (
                str(lease["project_key"]) != project_key
                or str(lease["issue_id"]) != issue_id
            ):
                raise WithdrawalRefused("lease_mismatch")

            # No proven or in-flight review/verdict may exist -- checked
            # HERE, unconditionally, before the terminal-shape/replay
            # branch below. An independent review found that running
            # this only on the fresh path let a valid replay receipt
            # pair return `already_reconciled` even when a current
            # review or verdict existed for this exact candidate; this
            # invariant must hold on EVERY path, replay included.
            review_row = connection.execute(
                "SELECT 1 FROM reviews WHERE project_key = ? AND issue_id = ? "
                "AND (event_id = ? OR reviewed_sha = ?) LIMIT 1",
                (project_key, issue_id, event_id, candidate_sha),
            ).fetchone()
            if review_row is not None:
                raise WithdrawalRefused("review_present")
            verdict_row = connection.execute(
                "SELECT 1 FROM submitted_verdicts WHERE event_id = ? "
                "OR (project_key = ? AND candidate_sha = ?) LIMIT 1",
                (event_id, project_key, candidate_sha),
            ).fetchone()
            if verdict_row is not None:
                raise WithdrawalRefused("verdict_present")

            # A strict SHAPE, not just a state column: an attempted or
            # bound wake never counts as terminal even if its `state`
            # column happens to read 'rejected'.
            wake_terminal = (
                str(wake["state"]) == "rejected"
                and int(wake["attempts"]) == 0
                and wake["thread_id"] is None
                and wake["generation"] is None
                and wake["claim_token"] is None
                and wake["claim_expires_at"] is None
            )
            lease_terminal = (
                str(lease["state"]) == "active"
                and canonical_writer_role(lease["writer_role"]) == BUILDER_WRITER
                and lease["writer_ref"] is None
                and lease["submitted_candidate_sha"] is None
                and lease["cleanup_owner"] is None
            )
            if wake_terminal and lease_terminal:
                return self._replay_outcome(
                    connection,
                    project_key=project_key,
                    issue_id=issue_id,
                    event_id=event_id,
                    candidate_sha=candidate_sha,
                    lease_id=lease_id,
                    expected_writer_ref=expected_writer_ref,
                    expected_writer_generation=expected_writer_generation,
                    expected_restored_head=expected_restored_head,
                    reason=reason,
                    measurement=measurement,
                    current_generation=int(lease["writer_generation"]),
                )
            if wake_terminal != lease_terminal:
                raise WithdrawalRefused("partial_prior_state")

            # 1. Wake predicates: untouched.
            if str(wake["state"]) != "pending":
                raise WithdrawalRefused("wake_not_pending")
            if int(wake["attempts"]) != 0:
                raise WithdrawalRefused("wake_attempted")
            if (
                wake["thread_id"] is not None
                or wake["generation"] is not None
                or wake["claim_token"] is not None
            ):
                raise WithdrawalRefused("wake_bound")

            # (review/verdict presence is already checked, unconditionally,
            # above -- before the terminal-shape/replay branch.)

            # 3. Lease predicates: exactly 'active' (not 'checkpointed'),
            #    held by sol, the expected ref and generation, still
            #    recording this candidate, unclaimed -- and no
            #    conflicting lease or claimant.
            if str(lease["state"]) != "active":
                raise WithdrawalRefused("lease_not_active")
            if (
                canonical_writer_role(lease["writer_role"]) != REVIEWER_WRITER
                or lease["writer_ref"] != expected_writer_ref
                or int(lease["writer_generation"]) != expected_writer_generation
                or lease["submitted_candidate_sha"] != candidate_sha
            ):
                raise WithdrawalRefused("lease_mismatch")
            if lease["cleanup_owner"] is not None:
                raise WithdrawalRefused("lease_claimed")

            other_live_lease = connection.execute(
                "SELECT 1 FROM worktree_leases WHERE project_key = ? "
                "AND issue_id = ? AND lease_id != ? "
                "AND state IN ('active', 'checkpointed') LIMIT 1",
                (project_key, issue_id, lease_id),
            ).fetchone()
            if other_live_lease is not None:
                raise WithdrawalRefused("conflicting_lease")

            conflicting_wake = connection.execute(
                "SELECT 1 FROM wake_deliveries WHERE project_key = ? "
                "AND event_id != ? AND candidate_sha = ? "
                "AND state IN ('delivered', 'admitted', 'claimed') LIMIT 1",
                (project_key, event_id, candidate_sha),
            ).fetchone()
            if conflicting_wake is not None:
                raise WithdrawalRefused("conflicting_claimant")

            stamp = self._now().isoformat()
            next_generation = expected_writer_generation + 1
            identity_payload: dict[str, Any] = {
                "event_id": event_id,
                "candidate_sha": candidate_sha,
                "issue_id": issue_id,
                "lease_id": lease_id,
                "project_key": project_key,
                "prior_writer_ref": expected_writer_ref,
                "expected_writer_generation": expected_writer_generation,
                "prior_writer_generation": expected_writer_generation,
                "writer_generation_after": next_generation,
                "expected_restored_head": expected_restored_head,
                "measured_local_head": measurement.local_head,
                "measured_remote_head": measurement.remote_head,
            }

            # 4a. Terminalize exactly the pending, unbound wake with a CAS.
            rowcount = self._terminalize_wake(
                connection,
                project_key=project_key,
                event_id=event_id,
                stamp=stamp,
            )
            if rowcount != 1:
                raise WithdrawalRefused("cas_drift")
            self._events.append(
                connection,
                EventInput(
                    event_type="wake_delivery.withdrawn",
                    aggregate_type="wake_delivery",
                    aggregate_id=f"wake:{project_key}:{event_id}",
                    correlation_id=event_id,
                    actor="candidate_withdrawal",
                    payload={
                        **identity_payload,
                        "reason": reason,
                        "prior_state": "pending",
                    },
                ),
            )

            # 4b. Return the lease to fable with a hand-rolled guarded CAS.
            #     See the module docstring for why this does not call
            #     WorktreeLeases.transfer_writer_in.
            lease_rowcount = self._transfer_lease_to_fable(
                connection,
                lease_id=lease_id,
                expected_writer_ref=expected_writer_ref,
                expected_writer_generation=expected_writer_generation,
                candidate_sha=candidate_sha,
                stamp=stamp,
            )
            if lease_rowcount != 1:
                raise WithdrawalRefused("cas_drift")
            self._events.append(
                connection,
                EventInput(
                    event_type="worktree.writer_transferred",
                    aggregate_type="worktree_lease",
                    aggregate_id=lease_id,
                    correlation_id=event_id,
                    actor="candidate_withdrawal",
                    payload={
                        **identity_payload,
                        "from_writer_role": minted_writer_role(REVIEWER_WRITER),
                        "from_writer_ref": expected_writer_ref,
                        "to_writer_role": minted_writer_role(BUILDER_WRITER),
                        "to_writer_ref": None,
                        "submitted_candidate_sha": None,
                        "writer_generation": next_generation,
                        "reason": "candidate_withdrawn",
                    },
                ),
            )

            # 4c. INFRA-358 correction 34ca2cd4 P1, reopened by
            #     correction 87a3de02 P1: release (or, if
            #     ``register_wake`` already retired it, REINSTATE and
            #     release) any correction this withdrawn candidate had
            #     RESERVED, in THIS same transaction. The reservation is
            #     what stops a second replacement from publishing
            #     against the same correction, so withdrawing the
            #     reserved candidate -- however far its registration
            #     got -- is the one supported way to free it. A refusal
            #     here (``correction_release_refused``) unwinds this
            #     whole withdrawal.
            self._release_correction_reservations(
                connection,
                project_key=project_key,
                candidate_sha=candidate_sha,
                replacement_event_id=event_id,
                reason=reason,
            )

        return WithdrawalOutcome(
            kind="withdrawn",
            event_id=event_id,
            candidate_sha=candidate_sha,
            lease_id=lease_id,
            writer_generation_after=next_generation,
        )

    def withdraw_unregistered_reservation(
        self,
        *,
        project_key: str,
        issue_id: str,
        correction_id: str,
        candidate_sha: str,
        lease_id: str,
        reason: str,
        manifest_root: Path | None = None,
        expected_writer_ref: str | None = None,
        expected_writer_generation: int | None = None,
        expected_restored_head: str | None = None,
    ) -> WithdrawalOutcome:
        """Withdraw a reservation BEFORE its candidate's wake is registered.

        INFRA-358 correction 87a3de02 P1, hardened by the follow-on
        correction of the same id/packet quoted in the module's review
        history: ``withdraw_stale_submission`` is the supported undo for
        a candidate whose wake IS registered (``wake_deliveries`` row
        present, ``lead_corrections`` already ``resolved``). This is the
        companion for the earlier point in the same lifecycle --
        reservation taken, perhaps a manifest written, but no wake ever
        registered.

        Three shapes are supported, all inside ONE
        ``database.transaction()``:

        * **fable-owned, untouched** -- the ordinary case, unchanged
          from the original design: the lease is untouched
          (``submitted_candidate_sha IS NULL``), only proven to still be
          in the untouched, fable-owned shape this withdrawal requires.
          No git measurement is taken.
        * **fable-owned, retaining the reviewed predecessor** (INFRA-365)
          -- the lease is ``fable``-owned, ``state = 'active'``,
          unclaimed (``cleanup_owner IS NULL``) and records a NULL
          ``writer_ref``, but ``submitted_candidate_sha`` is NOT NULL:
          it still names the LAST candidate this issue's lease actually
          submitted. This is the durable, expected shape of a
          ``corrections_required`` return-to-builder
          (``ReviewService._return_writer_to_fable_in``): that return
          moves the writer back to ``fable`` in the SAME transaction as
          the ``corrections_required`` review row and the
          ``lead_corrections`` packet, but deliberately never clears
          ``submitted_candidate_sha`` -- it is the immutable review
          artifact, not the directory (only a completed merge clears it,
          via ``clear_submitted_candidate=True``). A replacement
          reservation opened afterwards, never registered, therefore
          cannot satisfy the untouched shape's ``IS NULL`` predicate
          even though nothing is actually wrong. This shape admits
          exactly that withdrawal, and ONLY it, by additionally proving,
          all inside this same transaction: the retained sha equals
          THIS correction's own ``reviewed_sha`` and the correction is
          still unresolved (else ``correction_mismatch``); the
          reservation being withdrawn is a genuine replacement
          (``candidate_sha != submitted_candidate_sha``, else
          ``lease_mismatch``); and the predecessor has exactly one
          non-superseded ``reviews`` row in ``corrections_required``
          (else ``predecessor_mismatch``). No git measurement is taken (no
          candidate on this path was ever restored or reset -- only a
          reservation, possibly a manifest, is released). The lease row
          itself is NEVER written on this path: ``submitted_candidate_
          sha`` stays exactly what it was, preserving the review
          history, and lease-identity fields participate in the
          returned ``WithdrawalOutcome`` exactly as the untouched
          shape's do.
        * **sol-owned, no wake** -- the lease's writer role was already
          handed to Sol for exactly this candidate (``submitted_
          candidate_sha == candidate_sha``) but no wake was ever
          registered for it (a crash between the emitter's lease
          transfer and its delivery). This is a supported atomic
          custody-return: the caller must additionally supply
          ``expected_writer_ref`` and a genuine ``int``
          ``expected_writer_generation`` (else ``custody_proof_required``,
          checked before any git probe or database access), and the
          SAME live-lane git proof :meth:`withdraw_stale_submission`
          requires is measured by ``self._probe`` -- BEFORE the
          transaction opens -- against ``expected_restored_head`` (or,
          when omitted, ``candidate_sha`` itself: no review ever
          started, so the branch was never reset and the default
          restored head IS the candidate). Inside the transaction, after
          the reservation is released, the SAME ``_transfer_lease_to_
          fable`` CAS :meth:`withdraw_stale_submission` uses returns the
          lease to fable and journals an equivalent
          ``worktree.writer_transferred`` event with ``reason:
          "reservation_withdrawn"``. A sol-owned lease recording a
          DIFFERENT candidate's SHA is not this path at all -- it
          refuses the narrower ``lease_transferred`` (custody belongs to
          someone else's submission; the recovery is replaying THAT
          candidate's submit to a registered wake, then the pending-wake
          withdrawal).

        Predicates, in order:

        1. The reservation for ``(correction_id, candidate_sha)`` must be
           currently ACTIVE and held by exactly this ``candidate_sha`` --
           that is always a FRESH withdrawal of the current epoch, even
           when an earlier epoch of the same candidate was withdrawn
           before (a re-reserved candidate stays withdrawable). When no
           such reservation is active, this may be a REPLAY of an
           already-committed withdrawal whose post-commit manifest
           cleanup never finished (the epoch that withdrawal advanced
           leaves no active reservation naming this candidate any more)
           -- see ``_find_withdrawn_receipt``. Only when no matching
           receipt exists either does this refuse
           ``reservation_not_held``.
        2. No ``wake_deliveries`` row may exist for
           ``(project_key, reservation.replacement_event_id)`` (else
           ``wake_registered`` -- the supported recovery there is
           ``withdraw_stale_submission``, never this method).
        3. The named lease must exist, record this ``project_key`` and
           ``issue_id``, and the correction row itself must record this
           ``project_key``, this ``issue_id`` and the lease's own
           ``branch`` (else ``correction_mismatch`` -- never release
           another issue's reservation on the strength of an unrelated
           lease); the lease must be ``state = 'active'`` (else
           ``lease_mismatch``).
        4. No ``reviews`` or ``submitted_verdicts`` row may exist for
           this candidate (``review_present``/``verdict_present``,
           reusing the exact codes ``withdraw_stale_submission`` uses).
        5. :func:`lead_outbox.withdraw_correction_reservation_in`
           releases the reservation (the correction is never resolved
           at this point, so nothing is reinstated); any
           ``CorrectionBindingRefused`` it raises is wrapped as
           ``correction_release_refused`` with zero writes.
        6. Exactly one ``candidate_reservation.withdrawn`` event is
           journaled, aggregate ``wake:{project_key}:{event_id}`` (the
           reservation's own replacement event id -- the identity a
           wake for this candidate would have used, had one ever been
           registered), naming every identity this call touched --
           including, beyond the original shape, ``reservation_event_id``
           (the released reservation's own event id),
           ``manifest_root`` and ``lease_custody`` (``"fable"`` or
           ``"returned_from_sol"``) -- durable enough for a later replay
           to recognize this exact committed withdrawal and finish its
           manifest cleanup without guessing.

        After commit -- deliberately OUTSIDE the database transaction,
        since a manifest file is not a durable database row --
        ``_cleanup_withdrawn_manifest`` runs its identity-bound removal;
        see that method for the exact proof and the non-throwing,
        typed ``manifest_cleanup`` states it can return. A crash or a
        transient filesystem failure there never re-raises: the
        database half of this withdrawal already committed, so this
        call is, from here on, a successful withdrawal regardless of
        whether the file was actually removed.
        """

        if not isinstance(reason, str) or not reason.strip():
            raise WithdrawalRefused("invalid_reason")

        from hermes_orchestrator.lead_outbox import (
            UNRESOLVED_CORRECTION_STATES,
            CorrectionBindingRefused,
            active_correction_reservation_in,
            withdraw_correction_reservation_in,
        )

        # Pre-transaction peek: only a lease that is ALREADY sol-owned
        # for exactly this candidate, with an ACTIVE reservation naming
        # this candidate and no wake registered for it, needs a live
        # git measurement at all -- and that measurement must happen
        # before any transaction opens, exactly as
        # `withdraw_stale_submission` requires. A lease that is
        # fable-owned, sol-owned for a DIFFERENT candidate, or whose
        # wake IS already registered (the pending-wake path applies
        # instead), never pays for (or can be refused by) a probe it
        # does not need.
        measurement: LaneHeadMeasurement | None = None
        restored_head: str | None = None
        pre_lease = self._database.execute(
            "SELECT path, branch, remote, repo_path, writer_role, "
            "submitted_candidate_sha FROM worktree_leases WHERE lease_id = ?",
            (lease_id,),
        ).fetchone()
        pre_reservation = active_correction_reservation_in(
            self._database, project_key=project_key, correction_id=correction_id
        )
        pre_wake_registered = (
            pre_reservation is not None
            and pre_reservation.candidate_sha == candidate_sha
            and self._database.execute(
                "SELECT 1 FROM wake_deliveries WHERE project_key = ? "
                "AND event_id = ?",
                (project_key, pre_reservation.replacement_event_id),
            ).fetchone()
            is not None
        )
        if (
            pre_lease is not None
            and canonical_writer_role(pre_lease["writer_role"]) == REVIEWER_WRITER
            and pre_lease["submitted_candidate_sha"] == candidate_sha
            and pre_reservation is not None
            and pre_reservation.candidate_sha == candidate_sha
            and not pre_wake_registered
        ):
            if (
                expected_writer_ref is None
                or type(expected_writer_generation) is not int
            ):
                raise WithdrawalRefused("custody_proof_required")
            restored_head = expected_restored_head or candidate_sha
            measurement = self._probe.measure(
                str(pre_lease["path"]),
                str(pre_lease["branch"]),
                str(pre_lease["remote"]),
                str(pre_lease["repo_path"]),
            )
            if not measurement.tree_clean:
                raise WithdrawalRefused("tree_dirty")
            if measurement.local_branch != str(pre_lease["branch"]):
                raise WithdrawalRefused("wrong_branch")
            if measurement.local_head != restored_head:
                raise WithdrawalRefused("head_mismatch")
            if measurement.remote_head != restored_head:
                raise WithdrawalRefused("remote_mismatch")

        replay_receipt: dict[str, Any] | None = None
        replacement_event_id: str | None = None
        writer_generation_after: int = 0
        lease_custody = "fable"

        with self._database.transaction() as connection:
            # The CURRENT epoch decides first: a reservation that is
            # active right now and held by exactly this candidate is a
            # FRESH withdrawal, whatever earlier receipts exist for the
            # same identity -- a candidate that was withdrawn once and
            # later legitimately re-reserved (a new epoch) must still be
            # withdrawable, or its custody would be stranded behind a
            # stale receipt. Only when NO active reservation names this
            # candidate is a durable ``candidate_reservation.withdrawn``
            # receipt for this exact (project, issue, correction,
            # candidate, lease) identity consulted: that is a REPLAY of a
            # committed withdrawal whose post-commit manifest cleanup may
            # never have finished, and it converges with zero writes.
            # The cleanup itself re-proves the manifest's sealed identity
            # and re-reads the live reservation/wake state before ever
            # unlinking, so a later epoch's manifest is never lost.
            reservation = active_correction_reservation_in(
                connection, project_key=project_key, correction_id=correction_id
            )
            if reservation is not None and reservation.candidate_sha == candidate_sha:
                replay_receipt = None
            else:
                receipts = self._withdrawn_receipts(
                    connection,
                    project_key=project_key,
                    issue_id=issue_id,
                    correction_id=correction_id,
                    candidate_sha=candidate_sha,
                    lease_id=lease_id,
                )
                if not receipts:
                    raise WithdrawalRefused("reservation_not_held")
                replay_receipt = receipts[-1][1]
            if replay_receipt is not None:
                # Zero writes: fall through to the end of this
                # transaction (an empty commit) and finish the manifest
                # cleanup, using the receipt's own identity, once the
                # transaction has closed.
                pass
            else:
                assert reservation is not None
                replacement_event_id = reservation.replacement_event_id

                wake_row = connection.execute(
                    "SELECT 1 FROM wake_deliveries WHERE project_key = ? "
                    "AND event_id = ?",
                    (project_key, replacement_event_id),
                ).fetchone()
                if wake_row is not None:
                    raise WithdrawalRefused("wake_registered")

                lease = connection.execute(
                    "SELECT * FROM worktree_leases WHERE lease_id = ?",
                    (lease_id,),
                ).fetchone()
                if lease is None:
                    raise WithdrawalRefused("lease_mismatch")
                if (
                    str(lease["project_key"]) != project_key
                    or str(lease["issue_id"]) != issue_id
                ):
                    raise WithdrawalRefused("lease_mismatch")

                # The correction itself must be THIS project's, THIS
                # issue's and on THIS lease's branch. A reservation is
                # keyed on the correction id alone, so without this
                # proof an ordinary fable-owned lease on an unrelated
                # issue would authorize releasing (and unlinking the
                # manifest of) a reservation that belongs to a
                # different issue entirely.
                correction_row = connection.execute(
                    "SELECT project_key, issue_id, branch, reviewed_sha, "
                    "state FROM lead_corrections WHERE correction_id = ?",
                    (correction_id,),
                ).fetchone()
                if (
                    correction_row is None
                    or str(correction_row["project_key"]) != project_key
                    or str(correction_row["issue_id"]) != issue_id
                    or str(correction_row["branch"]) != str(lease["branch"])
                ):
                    raise WithdrawalRefused("correction_mismatch")
                if str(lease["state"]) != "active":
                    raise WithdrawalRefused("lease_mismatch")

                sol_owned = (
                    canonical_writer_role(lease["writer_role"]) == REVIEWER_WRITER
                )
                if sol_owned:
                    if (
                        lease["submitted_candidate_sha"] != candidate_sha
                        or lease["cleanup_owner"] is not None
                    ):
                        # Either custody belongs to a DIFFERENT
                        # candidate's submission, or this lease is
                        # claimed -- neither is the supported
                        # custody-return path.
                        raise WithdrawalRefused("lease_transferred")
                    if measurement is None:
                        # The pre-transaction peek saw this lease as
                        # NOT sol-owned-for-this-candidate (or the
                        # caller never supplied proof), yet the row now
                        # reads sol-owned for exactly this candidate --
                        # a state change underneath the peek. Never
                        # silently skip the live-lane proof.
                        raise WithdrawalRefused("custody_proof_required")
                    if (
                        lease["writer_ref"] != expected_writer_ref
                        or int(lease["writer_generation"])
                        != expected_writer_generation
                    ):
                        raise WithdrawalRefused("lease_mismatch")
                elif (
                    canonical_writer_role(lease["writer_role"]) != BUILDER_WRITER
                    or lease["cleanup_owner"] is not None
                ):
                    raise WithdrawalRefused("lease_mismatch")
                elif lease["submitted_candidate_sha"] is None:
                    # Shape 1 -- untouched fable-owned lease. Unchanged
                    # from the original design: nothing more to prove.
                    pass
                elif (
                    lease["submitted_candidate_sha"] == candidate_sha
                    or lease["writer_ref"] is not None
                ):
                    # Either this reservation's own candidate IS the
                    # lease's recorded submission (never a legitimate
                    # replacement of itself), or the lease records a
                    # writer_ref -- every real fable -> sol -> fable
                    # return (``ReviewService._return_writer_to_fable_in``,
                    # ``_return_merged_writer_to_fable_in``,
                    # ``graph_same_scope``) always writes
                    # ``to_writer_ref=None`` on that return, so a
                    # non-null ``writer_ref`` here means EITHER Sol
                    # custody is still in flight under a role this read
                    # cannot distinguish, or a caller-visible invariant
                    # this module does not otherwise recognize; refuse
                    # rather than guess.
                    raise WithdrawalRefused("lease_mismatch")
                else:
                    # Shape 3 (INFRA-365) -- fable-owned, RETAINING the
                    # exact reviewed predecessor's sha as
                    # ``submitted_candidate_sha``. A ``corrections_
                    # required`` return-to-builder
                    # (``ReviewService._return_writer_to_fable_in``)
                    # deliberately never clears
                    # ``submitted_candidate_sha`` -- it is the immutable
                    # review artifact, not the directory (see
                    # ``worktrees.transfer_writer_in``) -- so a
                    # never-registered REPLACEMENT reservation opened
                    # after that return can no longer satisfy shape 1's
                    # ``IS NULL`` predicate. This is the narrower,
                    # additionally-proven path that admits exactly that
                    # shape, never a lease that merely looks similar.
                    predecessor_sha = str(lease["submitted_candidate_sha"])
                    if (
                        str(correction_row["reviewed_sha"]) != predecessor_sha
                        or str(correction_row["state"])
                        not in UNRESOLVED_CORRECTION_STATES
                    ):
                        # The retained sha must be EXACTLY this
                        # correction's own reviewed predecessor (the
                        # durable review-return identity), and the
                        # correction itself must still be outstanding --
                        # a retired/resolved correction was already
                        # completed by some OTHER replacement's
                        # registered wake, so an unrelated fable-owned
                        # lease's stale sha is no authority here either.
                        raise WithdrawalRefused("correction_mismatch")
                    # INFRA-365 Merger correction fe082f4483f54: the
                    # identity ``(project_key, issue_id, reviewed_sha)``
                    # is not unique. Same-SHA resubmissions leave
                    # superseded history; only the current row decides.
                    predecessor_reviews = connection.execute(
                        "SELECT state FROM reviews WHERE project_key = ? "
                        "AND issue_id = ? AND reviewed_sha = ? AND state "
                        "!= 'superseded'",
                        (project_key, issue_id, predecessor_sha),
                    ).fetchall()
                    if (
                        len(predecessor_reviews) != 1
                        or str(predecessor_reviews[0]["state"])
                        != "corrections_required"
                    ):
                        # Zero or more than one CURRENT (non-superseded)
                        # review row for the predecessor sha is never
                        # trusted as a single durable fact; and a
                        # predecessor review that is
                        # APPROVED, MERGED or otherwise not a returned-
                        # to-builder ``corrections_required`` verdict
                        # means custody was never legitimately handed
                        # back for rework -- this retained sha is not
                        # the supported shape.
                        raise WithdrawalRefused("predecessor_mismatch")

                review_row = connection.execute(
                    "SELECT 1 FROM reviews WHERE project_key = ? AND "
                    "issue_id = ? AND reviewed_sha = ? LIMIT 1",
                    (project_key, issue_id, candidate_sha),
                ).fetchone()
                if review_row is not None:
                    raise WithdrawalRefused("review_present")
                verdict_row = connection.execute(
                    "SELECT 1 FROM submitted_verdicts WHERE project_key "
                    "= ? AND candidate_sha = ? LIMIT 1",
                    (project_key, candidate_sha),
                ).fetchone()
                if verdict_row is not None:
                    raise WithdrawalRefused("verdict_present")

                try:
                    reservation_outcome = withdraw_correction_reservation_in(
                        connection,
                        self._events,
                        project_key=project_key,
                        correction_id=correction_id,
                        candidate_sha=candidate_sha,
                        replacement_event_id=replacement_event_id,
                        reason=reason,
                        now=self._now(),
                    )
                except CorrectionBindingRefused as error:
                    raise WithdrawalRefused(
                        "correction_release_refused"
                    ) from error
                if reservation_outcome is None:
                    raise WithdrawalRefused("reservation_not_held")

                writer_generation_after = int(lease["writer_generation"])
                if sol_owned:
                    stamp = self._now().isoformat()
                    next_generation = int(expected_writer_generation) + 1
                    assert expected_writer_ref is not None  # for mypy-ish clarity
                    lease_rowcount = self._transfer_lease_to_fable(
                        connection,
                        lease_id=lease_id,
                        expected_writer_ref=expected_writer_ref,
                        expected_writer_generation=int(
                            expected_writer_generation
                        ),
                        candidate_sha=candidate_sha,
                        stamp=stamp,
                    )
                    if lease_rowcount != 1:
                        raise WithdrawalRefused("cas_drift")
                    self._events.append(
                        connection,
                        EventInput(
                            event_type="worktree.writer_transferred",
                            aggregate_type="worktree_lease",
                            aggregate_id=lease_id,
                            correlation_id=replacement_event_id,
                            # A DISTINCT actor from the pending-wake
                            # withdrawal's receipts: ``_replay_outcome``
                            # proves a ``withdraw_stale_submission``
                            # replay by exactly one transfer receipt with
                            # ``actor = 'candidate_withdrawal'`` under the
                            # same lease and correlation id, and a
                            # replacement event id can legitimately be
                            # reused by a later epoch under a fixed clock
                            # -- this receipt must never make that lookup
                            # ambiguous.
                            actor="candidate_withdrawal.reservation",
                            payload={
                                "from_writer_role": minted_writer_role(
                                    REVIEWER_WRITER
                                ),
                                "from_writer_ref": expected_writer_ref,
                                "to_writer_role": minted_writer_role(
                                    BUILDER_WRITER
                                ),
                                "to_writer_ref": None,
                                "submitted_candidate_sha": None,
                                "writer_generation": next_generation,
                                "reason": "reservation_withdrawn",
                            },
                        ),
                    )
                    writer_generation_after = next_generation
                    lease_custody = "returned_from_sol"

                # INFRA-358 correction 07d8cd8b: the receipt records the
                # COMPLETE identity the post-commit cleanup must re-prove
                # -- the reservation it released (event id + epoch), the
                # sealed binding's reviewed sha and payload digest (read
                # back from that reservation's own journaled payload,
                # never from the caller), the lease branch, and the
                # manifest's content digest as it stands right now (or
                # that no readable manifest exists yet). Cleanup can
                # then delete only the exact snapshot this withdrawal
                # orphaned, never a later epoch's or a foreign file.
                reserved = connection.execute(
                    "SELECT payload_json FROM events WHERE event_id = ?",
                    (reservation_outcome.released_event_id,),
                ).fetchone()
                reserved_payload: dict[str, Any] = {}
                if reserved is not None:
                    with suppress(ValueError, TypeError):
                        loaded = json.loads(str(reserved["payload_json"]))
                        if isinstance(loaded, dict):
                            reserved_payload = loaded
                manifest_digest, manifest_state = self._manifest_digest_at(
                    manifest_root, replacement_event_id
                )
                self._events.append(
                    connection,
                    EventInput(
                        event_type="candidate_reservation.withdrawn",
                        aggregate_type="wake_delivery",
                        aggregate_id=f"wake:{project_key}:{replacement_event_id}",
                        correlation_id=replacement_event_id,
                        actor="candidate_withdrawal",
                        payload={
                            "project_key": project_key,
                            "issue_id": issue_id,
                            "correction_id": correction_id,
                            "candidate_sha": candidate_sha,
                            "replacement_event_id": replacement_event_id,
                            "lease_id": lease_id,
                            "reason": reason,
                            "epoch": reservation_outcome.epoch,
                            "reservation_event_id": (
                                reservation_outcome.released_event_id
                            ),
                            "branch": str(lease["branch"]),
                            "reviewed_sha": reserved_payload.get("reviewed_sha"),
                            "payload_sha256": reserved_payload.get(
                                "payload_sha256"
                            ),
                            "manifest_digest": manifest_digest,
                            "manifest_state": manifest_state,
                            "manifest_root": (
                                str(manifest_root)
                                if manifest_root is not None
                                else None
                            ),
                            "lease_custody": lease_custody,
                            "writer_generation_after": writer_generation_after,
                        },
                    ),
                )

        if replay_receipt is not None:
            replayed_event_id = str(replay_receipt["replacement_event_id"])
            replayed_generation = replay_receipt.get("writer_generation_after")
            if replayed_generation is None:
                lease_row = self._database.execute(
                    "SELECT writer_generation FROM worktree_leases "
                    "WHERE lease_id = ?",
                    (lease_id,),
                ).fetchone()
                replayed_generation = (
                    int(lease_row["writer_generation"])
                    if lease_row is not None
                    else 0
                )
            removed, cleanup_state, pending = self._converge_cleanup_receipts(
                project_key=project_key,
                issue_id=issue_id,
                correction_id=correction_id,
                candidate_sha=candidate_sha,
                lease_id=lease_id,
                manifest_root=manifest_root,
            )
            return WithdrawalOutcome(
                kind="reservation_released",
                event_id=replayed_event_id,
                candidate_sha=candidate_sha,
                lease_id=lease_id,
                writer_generation_after=int(replayed_generation),
                manifest_removed=removed,
                manifest_cleanup=cleanup_state,
                replayed=True,
                cleanup_pending=pending,
            )
        assert replacement_event_id is not None
        removed, cleanup_state, pending = self._converge_cleanup_receipts(
            project_key=project_key,
            issue_id=issue_id,
            correction_id=correction_id,
            candidate_sha=candidate_sha,
            lease_id=lease_id,
            manifest_root=manifest_root,
        )
        return WithdrawalOutcome(
            kind="reservation_released",
            event_id=replacement_event_id,
            candidate_sha=candidate_sha,
            lease_id=lease_id,
            writer_generation_after=writer_generation_after,
            manifest_removed=removed,
            manifest_cleanup=cleanup_state,
            cleanup_pending=pending,
        )

    @staticmethod
    def _manifest_digest_at(
        manifest_root: Path | None, replacement_event_id: str
    ) -> tuple[str | None, str]:
        """The content digest of ``<root>/<event>.json`` right now, plus
        a state word: ``"present"`` (digest recorded), ``"absent"`` (no
        file yet -- the emitter may still write it after this withdrawal
        commits, an orphan the receipt must still be able to claim by
        full identity), ``"unreadable"`` (a file exists but cannot be
        read as a confined manifest; cleanup will retain it as foreign),
        or ``"not_requested"``."""

        if manifest_root is None:
            return None, "not_requested"
        path = manifest_root / f"{replacement_event_id}.json"
        if not path.exists():
            return None, "absent"
        try:
            snapshot = read_manifest_snapshot(path, root=manifest_root)
        except (ManifestError, OSError, ValueError):
            return None, "unreadable"
        return snapshot.digest, "present"

    def _withdrawn_receipts(
        self,
        connection: sqlite3.Connection,
        *,
        project_key: str,
        issue_id: str,
        correction_id: str,
        candidate_sha: str,
        lease_id: str,
    ) -> list[tuple[str, dict[str, Any]]]:
        """Every committed ``candidate_reservation.withdrawn`` receipt
        naming this EXACT identity, OLDEST first, as
        ``(receipt_event_id, payload)`` pairs.

        Matched on ``(project_key, issue_id, correction_id,
        candidate_sha, lease_id)`` inside the payload. INFRA-358
        correction 07d8cd8b: ALL matching receipts are returned, never
        just the newest -- each one names a distinct released
        reservation (``reservation_event_id`` + ``epoch``) and
        replacement event, and each must converge its own manifest
        cleanup exactly once (see :meth:`_converge_cleanup_receipts`),
        so a newer same-candidate receipt can never shadow an older
        orphan. A malformed or non-object payload is skipped, never
        trusted.
        """

        rows = connection.execute(
            "SELECT event_id, payload_json FROM events WHERE event_type = "
            "'candidate_reservation.withdrawn' AND actor = "
            "'candidate_withdrawal' ORDER BY sequence ASC"
        ).fetchall()
        matches: list[tuple[str, dict[str, Any]]] = []
        for row in rows:
            try:
                payload = json.loads(str(row["payload_json"]))
            except (ValueError, TypeError):
                continue
            if not isinstance(payload, dict):
                continue
            if (
                payload.get("project_key") == project_key
                and payload.get("issue_id") == issue_id
                and payload.get("correction_id") == correction_id
                and payload.get("candidate_sha") == candidate_sha
                and payload.get("lease_id") == lease_id
            ):
                matches.append((str(row["event_id"]), payload))
        return matches

    def converge_withdrawn_manifest(
        self,
        *,
        project_key: str,
        correction_id: str,
        candidate_sha: str,
        replacement_event_id: str,
        manifest_root: Path | None,
    ) -> tuple[bool, str, int]:
        """Converge the withdrawal receipt(s) naming this EXACT
        replacement event, through the receipt-specific transactional
        cleanup (INFRA-358 correction 07d8cd8b, emitter fence).

        The production emitter calls this -- never ``Path.unlink`` --
        when its post-manifest re-proof finds the candidate's
        reservation withdrawn: the receipt that withdrawal wrote is
        converged by :meth:`_converge_cleanup_receipt`, whose liveness
        proof and delete run under the same ``BEGIN IMMEDIATE`` lock a
        later epoch's reservation must wait for. So a later epoch for
        the same candidate and event that reserved between the
        emitter's read and this call is SEEN here, and its manifest is
        retained as live rather than deleted on a stale read. Returns
        ``(removed_any, overall_state, pending_count)`` exactly like
        :meth:`_converge_cleanup_receipts`; ``"converged"`` with nothing
        removed when no receipt names this event.
        """

        with self._database.transaction() as connection:
            rows = connection.execute(
                "SELECT event_id, payload_json FROM events WHERE event_type = "
                "'candidate_reservation.withdrawn' AND actor = "
                "'candidate_withdrawal' ORDER BY sequence ASC"
            ).fetchall()
        receipts: list[tuple[str, dict[str, Any]]] = []
        for row in rows:
            try:
                payload = json.loads(str(row["payload_json"]))
            except (ValueError, TypeError):
                continue
            if not isinstance(payload, dict):
                continue
            if (
                payload.get("project_key") == project_key
                and payload.get("correction_id") == correction_id
                and payload.get("candidate_sha") == candidate_sha
                and payload.get("replacement_event_id") == replacement_event_id
            ):
                receipts.append((str(row["event_id"]), payload))
        removed_any = False
        newest_state: str | None = None
        pending = 0
        for receipt_event_id, payload in receipts:
            removed, state = self._converge_cleanup_receipt(
                receipt_event_id, payload, manifest_root=manifest_root
            )
            if state is None:
                continue
            removed_any = removed_any or removed
            newest_state = state
            if state not in _CLEANUP_TERMINAL_STATES:
                pending += 1
        if pending:
            return removed_any, "retry", pending
        return removed_any, newest_state or "converged", 0

    @staticmethod
    def _cleanup_terminal_state(
        connection: sqlite3.Connection, receipt_event_id: str
    ) -> str | None:
        """The terminal ``candidate_reservation.manifest_cleaned`` state
        already journaled for this exact withdrawal receipt, or ``None``
        while its cleanup is still pending."""

        row = connection.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'candidate_reservation.manifest_cleaned' AND correlation_id = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (receipt_event_id,),
        ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(str(row["payload_json"]))
        except (ValueError, TypeError):
            return None
        state = payload.get("state") if isinstance(payload, dict) else None
        return str(state) if state in _CLEANUP_TERMINAL_STATES else None

    def _converge_cleanup_receipts(
        self,
        *,
        project_key: str,
        issue_id: str,
        correction_id: str,
        candidate_sha: str,
        lease_id: str,
        manifest_root: Path | None,
    ) -> tuple[bool, str, int]:
        """Converge EVERY pending manifest cleanup for this identity.

        INFRA-358 correction 07d8cd8b. Runs AFTER the withdrawal
        transaction (or a replay's empty one) has closed. Each committed
        withdrawal receipt that has no terminal
        ``candidate_reservation.manifest_cleaned`` receipt yet is
        converged by :meth:`_converge_cleanup_receipt`, oldest first, so
        an older orphan whose unlink once failed is addressed again on
        every later call for the same identity -- never shadowed by a
        newer receipt.

        Returns ``(removed_any, overall_state, pending_count)``:
        ``overall_state`` is ``"retry"`` while any receipt is still
        pending, otherwise the state of the newest receipt converged by
        THIS call, or ``"converged"`` when nothing was left to do.
        """

        with self._database.transaction() as connection:
            receipts = self._withdrawn_receipts(
                connection,
                project_key=project_key,
                issue_id=issue_id,
                correction_id=correction_id,
                candidate_sha=candidate_sha,
                lease_id=lease_id,
            )
        removed_any = False
        newest_state: str | None = None
        pending = 0
        for receipt_event_id, payload in receipts:
            removed, state = self._converge_cleanup_receipt(
                receipt_event_id, payload, manifest_root=manifest_root
            )
            if state is None:
                continue  # already terminal before this call
            removed_any = removed_any or removed
            newest_state = state
            if state not in _CLEANUP_TERMINAL_STATES:
                pending += 1
        if pending:
            return removed_any, "retry", pending
        return removed_any, newest_state or "converged", 0

    def _converge_cleanup_receipt(
        self,
        receipt_event_id: str,
        payload: dict[str, Any],
        *,
        manifest_root: Path | None,
    ) -> tuple[bool, str | None]:
        """Converge ONE withdrawal receipt's manifest cleanup, exactly.

        INFRA-358 correction 07d8cd8b: the whole decision -- the
        liveness proof against the CURRENT reservation and wake rows,
        the complete identity proof of the file, the unlink itself, and
        the terminal ``candidate_reservation.manifest_cleaned`` receipt
        -- runs inside ONE ``BEGIN IMMEDIATE`` transaction of its own.
        Every reservation (``reserve_correction_binding_in``), retirement
        and wake registration also runs under ``BEGIN IMMEDIATE`` on the
        same database, so a later epoch is TOTALLY ORDERED against this
        delete: it either committed before this transaction began (and
        the liveness proof below retains the file as that epoch's live
        publication) or it commits after this transaction ends (and the
        file it then writes is its own fresh manifest). There is no
        window in which a later reservation is active while its manifest
        path has just been unlinked. A file is not a database row, so an
        unlink that succeeds before a crash simply leaves the receipt
        pending and the next replay journals ``already_absent``.

        Identity, from the receipt alone (never the caller): the file is
        read as a confined snapshot whose content digest must equal the
        digest recorded at withdrawal when one was recorded; then its
        ``event_id``, ``candidate_sha``, ``branch`` and
        ``linear_issues``, and every sealed binding field
        (``correctionId``, ``projectKey``, ``issueId``, ``branch``,
        ``reviewedSha``, ``payloadSha256``, ``replacementCandidateSha``)
        must equal the receipt's. Any disagreement retains the file as
        ``"retained_foreign"``. Liveness: an active reservation that
        still carries the receipt's own reservation event id, or that
        names the same replacement event id (a later epoch under a fixed
        clock), or a ``wake_deliveries`` row for that event, retains the
        file as ``"retained_live"`` -- the later publication is never
        lost.

        Returns ``(removed, state)``; ``state`` is ``None`` when the
        receipt had already reached a terminal state before this call
        (nothing was read, nothing written), ``"retry"`` when the unlink
        raised (no receipt journaled; the next replay retries), or
        ``"not_requested"`` when no manifest root is known at all.
        ``self._cleanup_barrier`` (test-only) runs after every proof and
        before the unlink, still under the write lock.
        """

        root_text = payload.get("manifest_root")
        root = (
            manifest_root
            if manifest_root is not None
            else (Path(str(root_text)) if root_text else None)
        )
        replacement_event_id = str(payload.get("replacement_event_id") or "")
        project_key = str(payload.get("project_key") or "")
        if not replacement_event_id or not project_key:
            return False, None
        from hermes_orchestrator.lead_outbox import active_correction_reservation_in

        state = "retry"
        try:
            with self._database.transaction() as connection:
                terminal = self._cleanup_terminal_state(connection, receipt_event_id)
                if terminal is not None and not (
                    terminal == "already_absent"
                    and payload.get("manifest_state") == "absent"
                    and root is not None
                    and (root / f"{replacement_event_id}.json").exists()
                ):
                    return False, None
                # A receipt that recorded NO manifest at withdrawal time
                # (``manifest_state == "absent"``) converged as
                # ``already_absent``, but an emitter still in flight at
                # that moment may have written the file afterwards (the
                # emitter's own reservation re-proof removes such a file
                # in the normal case; a crash between its write and that
                # fence cannot). So when a file HAS appeared at that path,
                # the terminal receipt is revisited once more here: the
                # full identity and liveness proofs below decide, and a
                # removal journals its own terminal receipt.
                if root is None:
                    return False, "not_requested"
                path = root / f"{replacement_event_id}.json"
                state, removed_digest = self._prove_orphan_and_unlink(
                    connection,
                    payload=payload,
                    path=path,
                    root=root,
                    replacement_event_id=replacement_event_id,
                    active_reservation=active_correction_reservation_in(
                        connection,
                        project_key=project_key,
                        correction_id=str(payload.get("correction_id") or ""),
                    ),
                )
                if state == "retry":
                    raise _CleanupRetry()
                self._events.append(
                    connection,
                    EventInput(
                        event_type="candidate_reservation.manifest_cleaned",
                        aggregate_type="wake_delivery",
                        aggregate_id=f"wake:{project_key}:{replacement_event_id}",
                        correlation_id=receipt_event_id,
                        actor="candidate_withdrawal",
                        payload={
                            "state": state,
                            "project_key": project_key,
                            "issue_id": payload.get("issue_id"),
                            "correction_id": payload.get("correction_id"),
                            "candidate_sha": payload.get("candidate_sha"),
                            "replacement_event_id": replacement_event_id,
                            "reservation_event_id": payload.get(
                                "reservation_event_id"
                            ),
                            "epoch": payload.get("epoch"),
                            "manifest_digest": removed_digest,
                            "cleaned_at": self._now().isoformat(),
                        },
                    ),
                )
        except _CleanupRetry:
            return False, "retry"
        return state == "removed", state

    def _prove_orphan_and_unlink(
        self,
        connection: sqlite3.Connection,
        *,
        payload: dict[str, Any],
        path: Path,
        root: Path,
        replacement_event_id: str,
        active_reservation: Any,
    ) -> tuple[str, str | None]:
        """The proof-then-delete body of :meth:`_converge_cleanup_receipt`,
        on the caller's open ``BEGIN IMMEDIATE`` connection. Returns
        ``(state, digest_of_the_removed_file)``."""

        if not path.exists():
            return "already_absent", None
        recorded_digest = payload.get("manifest_digest")
        try:
            snapshot = read_manifest_snapshot(
                path,
                root=root,
                expected_digest=(
                    str(recorded_digest) if recorded_digest else None
                ),
            )
        except FileNotFoundError:
            return "already_absent", None
        except OSError:
            return "retry", None
        except (ManifestError, ValueError):
            # Unparseable, unconfined, not a regular file, a changed
            # identity during the read, or a content digest that is NOT
            # the one this withdrawal recorded: permanent -- no replay
            # can ever prove this file is this withdrawal's own orphan.
            return "retained_foreign", None
        manifest = snapshot.manifest
        binding = manifest.correction_binding
        issue_id = str(payload.get("issue_id") or "")
        # The receipt's own reservation identity is re-proven against
        # that reservation's journaled ``lead_correction.reserved`` row:
        # it must exist for this correction and name exactly the
        # receipt's epoch, replacement event, candidate and project, and
        # carry the reviewed sha / payload digest the receipt recorded.
        # A receipt that does not agree with the reservation it claims
        # to have released can never authorize a delete.
        reserved_row = connection.execute(
            "SELECT event_type, aggregate_id, payload_json FROM events "
            "WHERE event_id = ?",
            (str(payload.get("reservation_event_id") or ""),),
        ).fetchone()
        if reserved_row is None or str(reserved_row["event_type"]) != (
            "lead_correction.reserved"
        ):
            return "retained_foreign", None
        try:
            reserved = json.loads(str(reserved_row["payload_json"]))
        except (ValueError, TypeError):
            return "retained_foreign", None
        if (
            not isinstance(reserved, dict)
            or str(reserved_row["aggregate_id"]) != str(payload.get("correction_id"))
            or reserved.get("epoch") != payload.get("epoch")
            or reserved.get("replacement_event_id") != replacement_event_id
            or reserved.get("replacement_candidate_sha") != payload.get("candidate_sha")
            or reserved.get("project_key") != payload.get("project_key")
            or reserved.get("issue_id") != issue_id
            or reserved.get("branch") != payload.get("branch")
            or reserved.get("reviewed_sha") != payload.get("reviewed_sha")
            or reserved.get("payload_sha256") != payload.get("payload_sha256")
        ):
            return "retained_foreign", None
        expected = {
            "correctionId": str(payload.get("correction_id") or ""),
            "projectKey": str(payload.get("project_key") or ""),
            "issueId": issue_id,
            "branch": str(payload.get("branch") or ""),
            "reviewedSha": str(payload.get("reviewed_sha") or ""),
            "payloadSha256": str(payload.get("payload_sha256") or ""),
            "replacementCandidateSha": str(payload.get("candidate_sha") or ""),
        }
        if (
            manifest.event_id != replacement_event_id
            or manifest.candidate_sha != expected["replacementCandidateSha"]
            or manifest.branch != expected["branch"]
            or tuple(manifest.linear_issues) != (issue_id,)
            or binding is None
            or any(
                str(binding.get(field)) != value
                for field, value in expected.items()
            )
        ):
            return "retained_foreign", None
        wake_row = connection.execute(
            "SELECT 1 FROM wake_deliveries WHERE project_key = ? "
            "AND event_id = ?",
            (expected["projectKey"], replacement_event_id),
        ).fetchone()
        if wake_row is not None:
            return "retained_live", None
        if active_reservation is not None and (
            active_reservation.event_id == payload.get("reservation_event_id")
            or active_reservation.replacement_event_id == replacement_event_id
        ):
            return "retained_live", None
        if self._cleanup_barrier is not None:
            self._cleanup_barrier()
        try:
            path.unlink()
        except FileNotFoundError:
            return "already_absent", None
        except OSError:
            return "retry", None
        return "removed", snapshot.digest

    def _replay_outcome(
        self,
        connection: sqlite3.Connection,
        *,
        project_key: str,
        issue_id: str,
        event_id: str,
        candidate_sha: str,
        lease_id: str,
        expected_writer_ref: str,
        expected_writer_generation: int,
        expected_restored_head: str,
        reason: str,
        measurement: LaneHeadMeasurement,
        current_generation: int,
    ) -> WithdrawalOutcome:
        """Prove a completed prior withdrawal via two correlated receipts.

        Both the wake and the lease already have the strict terminal
        SHAPE by the time this is called (and the no-review/no-verdict
        invariant has already been checked by the caller, unconditionally,
        before this method is ever reached); that alone is not proof the
        rows reached that state via THIS exact withdrawal (a prior version
        of this check was defeated by a pair of mutually consistent,
        forged receipts). Demand one ``wake_delivery.withdrawn`` and one
        ``worktree.writer_transferred`` receipt, both written by this
        module, each first proven to have the EXACT expected key set (via
        ``_validate_receipt_shape`` -- no missing key, no extra key, every
        generation field a genuine ``int``) before any of its values are
        read, then carrying identical identity fields matched against
        THIS CALL's own arguments and THIS CALL's fresh git measurement
        (not merely against each other), and the transfer receipt's
        recorded post-transfer generation matching the lease's CURRENT
        generation. Any gap raises a specific code instead of ever
        guessing "already_reconciled".

        The withdrawn receipt's ``reason`` field records the caller's own
        justification text from the original call; at replay it must be a
        non-empty string equal, byte-for-byte, to THIS call's own
        ``reason`` argument -- the same rule every other caller-supplied
        identity field follows.

        INFRA-360 (Sol correction fcc2a4e3 packet 1): the predicate above
        is :func:`prove_withdrawal_receipts`, so the review-ordering
        journal proves a withdrawal with exactly the same code path this
        one does rather than a second, weaker copy of it. Everything this
        call knows that a third party does not -- the lease it addressed,
        the writer ref and generation it asserted, the head it expected,
        its own fresh measurement and its own reason text -- is passed as
        :class:`WithdrawalExpectations`, so the receipts are matched
        against THIS CALL's arguments and not merely against each other.
        """

        prove_withdrawal_receipts(
            connection,
            project_key=project_key,
            issue_id=issue_id,
            event_id=event_id,
            candidate_sha=candidate_sha,
            expected=WithdrawalExpectations(
                lease_id=lease_id,
                writer_ref=expected_writer_ref,
                writer_generation=expected_writer_generation,
                restored_head=expected_restored_head,
                local_head=measurement.local_head,
                remote_head=measurement.remote_head,
                reason=reason,
            ),
        )
        if current_generation != expected_writer_generation + 1:
            raise WithdrawalRefused("replay_generation_changed")

        return WithdrawalOutcome(
            kind="already_reconciled",
            event_id=event_id,
            candidate_sha=candidate_sha,
            lease_id=lease_id,
            writer_generation_after=expected_writer_generation + 1,
        )

    def _terminalize_wake(
        self,
        connection: sqlite3.Connection,
        *,
        project_key: str,
        event_id: str,
        stamp: str,
    ) -> int:
        """Run the CAS that rejects exactly the pending, unbound wake row.

        The SET clause explicitly clears ``claim_token`` and
        ``claim_expires_at`` -- the WHERE clause already requires
        ``claim_token IS NULL`` going in, but a dangling
        ``claim_expires_at`` left over from an earlier, already-superseded
        claim is tolerated on the way IN (it does not block a fresh
        withdrawal) and must never survive on the way OUT, or a later
        replay of this exact row would see a non-terminal shape and
        refuse ``partial_prior_state`` against its own past self.

        Split out as its own method so a test can monkeypatch it to run a
        competing update between the predicate reads above and this CAS,
        proving the compare-and-swap -- not just the earlier reads --
        guards against a concurrent state change.
        """

        cursor = connection.execute(
            "UPDATE wake_deliveries SET state = 'rejected', "
            "claim_token = NULL, claim_expires_at = NULL, updated_at = ? "
            "WHERE project_key = ? AND event_id = ? AND state = 'pending' "
            "AND attempts = 0 AND thread_id IS NULL AND generation IS NULL "
            "AND claim_token IS NULL",
            (stamp, project_key, event_id),
        )
        return cursor.rowcount

    def _transfer_lease_to_fable(
        self,
        connection: sqlite3.Connection,
        *,
        lease_id: str,
        expected_writer_ref: str,
        expected_writer_generation: int,
        candidate_sha: str,
        stamp: str,
    ) -> int:
        """Run the CAS that returns the lease's writer role to fable.

        Bound to ``expected_writer_generation`` -- the caller's own
        assertion, not a value freshly read from the row -- exactly as
        the module docstring describes. Split out as its own method so a
        test can monkeypatch it to run a competing update immediately
        before this CAS, proving that a failure discovered HERE (after
        the wake was already terminalized and its event already appended
        in this same transaction) still rolls the whole transaction back.
        """

        cursor = connection.execute(
            "UPDATE worktree_leases SET writer_role = ?, "
            "writer_ref = NULL, writer_generation = writer_generation + 1, "
            "submitted_candidate_sha = NULL, transferred_at = ?, "
            "updated_at = ? WHERE lease_id = ? AND state = 'active' "
            "AND writer_role IN (?, ?) AND writer_ref = ? "
            "AND writer_generation = ? AND submitted_candidate_sha = ? "
            "AND cleanup_owner IS NULL",
            (
                minted_writer_role(BUILDER_WRITER),
                stamp,
                stamp,
                lease_id,
                *writer_role_spellings(REVIEWER_WRITER),
                expected_writer_ref,
                expected_writer_generation,
                candidate_sha,
            ),
        )
        return cursor.rowcount
