"""Explicit roadmap execution and completion from authoritative domain ledgers.

Binding is a scope decision, never inferred from an issue_id display link.
Reconciliation only closes scope with the exact accepted review named by that
binding. Existing review/CI/verification owners retain their admission gates.

Three completion policies are supported by :func:`bind_node_in`:

* ``manual`` -- ``{"kind": "manual"}``, closed only by an explicit operator
  action elsewhere.
* ``review_merged`` -- ``{"kind": "review_merged", "review_id", "reviewed_sha"}``,
  closed by the exact named review reaching ``merged`` at that exact SHA.
* ``verification_receipt`` -- ``{"kind": "verification_receipt", "gate_id",
  "tree_hash", "candidate_sha", "dirty_patch_hash", "dependency_hash",
  "runner_fingerprint", "command"}`` (INFRA-339 packet 3; ``candidate_sha``
  added by Sol correction 03f54358), closed by an exact, green
  ``verification_receipts`` row matching the WHOLE 8-key tuple -- not
  merely gate_id and tree_hash, which alone under-specify what was
  actually tested: a receipt sharing a clean HEAD's tree_hash but carrying
  a non-empty ``dirty_patch_hash`` (tests ran over an uncommitted edit), a
  different ``dependency_hash``, ``runner_fingerprint`` or ``command``, OR
  a different ``candidate_sha`` (``git rev-parse HEAD``, runner-measured,
  never caller-asserted) -- is a DIFFERENT tested identity and never
  completes a binding for another one. ``candidate_sha`` is required
  because ``tree_hash`` alone (``HEAD^{tree}``) cannot distinguish the
  candidate COMMIT evidence was produced under: two different candidate
  SHAs can share one identical tree (an empty commit, say), and a node
  bound to candidate A's exact context must stay incomplete when the
  matching gate is run at a different candidate B, even though A and B's
  trees, dirty state, dependencies, runner and command are all identical.
  ``dirty_patch_hash`` for a clean tree is the empty string -- exactly what
  :meth:`hermes_orchestrator.verifier.Verifier._context` computes when
  ``git diff HEAD`` is empty; a dirty tree's is a 64-hex sha256 of that
  diff. Beyond the exact tuple match, the receipt's own signature must also
  verify through the receipt owner (``Verifier.validate_attested``), via an
  injectable ``receipt_validator`` that defaults to a ``Verifier`` built
  over the caller's own connection plus an optional ``state_dir`` (see
  ``reconcile_in``/``tick``); without a validator a matching receipt still
  cannot be proven and the node stays incomplete with reason "verification
  receipt cannot be attested" -- there is no trust-it-anyway fallback. A
  verification node is independent evidence, never inferred from an issue
  merging: it binds to the non-dispatching executor vocabulary
  ``verification:<gate_id>`` rather than an ``issue:`` executor, may have no
  ``issue_id`` link at all, and completes purely from the receipt's own
  attested identity -- a receipt for a different tree, candidate, gate,
  dirty state, dependency set, runner or command, a failing run, or an
  unattestable (forged) row, never completes it ("stale result for another
  SHA"). A ``verification_receipt`` policy stored before schema 106 --
  ``candidate_sha`` simply absent from its ``completion_json`` -- is
  recognized at read time (:func:`_verification_policy`) as a
  :class:`LegacyVerificationPolicy` (Sol correction 9422976a) rather than
  indexed for a key it never has: it reports the stable reason
  ``LEGACY_VERIFICATION_REASON`` and can never be satisfied by any
  receipt, including one at the same gate/tree under a different
  candidate. The only way out is an explicit renewal -- a fresh
  ``bind_node``/``bind_node_in`` call with the complete 8-key policy at
  the binding's current revision -- never an automatic migration, since
  no exact candidate can be recovered from a schema-105 row.

Repair (INFRA-336) is constant-cost on the producer side: ``EventStore.append``
performs one O(1) upsert advancing a durable event watermark, never a scan of
every bound node. ``tick`` is the sole place that walks ``work_node_bindings``,
in batches bounded by ``limit``, comparing each binding's own
``checked_sequence`` against that watermark.

A completion's journaled causation is derived from the evidence itself -- the
exact domain event that proved the bound condition (e.g. the review's own
``review.merged`` event, or the exact ``verification_receipt.recorded`` event
for a ``verification_receipt`` policy) -- never from whatever event happened
to trigger the check. When no such evidence event can be found (the condition
became true through a write that recorded no event), completion still
proceeds from the authoritative row, but the journal honestly records
``causation: "unresolved"`` rather than attributing it to an unrelated event.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, NamedTuple

from hermes_orchestrator import execution_occupancy
from hermes_orchestrator import verifier as _verifier_module
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.project_driver import TERMINAL_ISSUE_STATES
from hermes_orchestrator.review_custody import require_no_review_custody_in

# ``project_work_graph`` is imported lazily, inside the functions below
# that need ``assert_edge_pair_owner_in``/``WorkEdgeForeignOwner`` --
# it transitively imports this module (``project_work_graph`` ->
# ``cells`` -> ``queue`` -> ``graph_lifecycle``), so a module-level
# import here would be circular. ``project_driver`` (``TERMINAL_ISSUE_STATES``
# above) is safe at module level -- it only imports ``db``, ``domain`` and
# ``execution_occupancy``, none of which import this module.

#: Materialized once, in one fixed order, so the SAME order builds both
#: the SQL ``IN (...)`` placeholders and their bound parameters in
#: :func:`bind_node_in`'s terminal-classification query below (INFRA-377
#: packet 1/4) -- iterating the ``frozenset`` twice independently would
#: still almost certainly agree, but this removes any doubt.
_TERMINAL_ISSUE_STATES = tuple(TERMINAL_ISSUE_STATES)

#: The admitted-issue states in which a bound execution still HOLDS the
#: resource claims committed to it (in_development OR review); kept as a
#: literal to keep this module free of the cells import graph.
#:
#: INFRA-358/INFRA-359: this is a CLAIM-RETENTION axis, deliberately
#: NOT the Builder worker-capacity rule. Worker capacity is now a
#: purely per-EXECUTION count
#: (:func:`hermes_orchestrator.execution_occupancy.active_workers`) --
#: an issue never holds a worker slot at all, however long it sits in
#: development or review. Claim retention must stay wider regardless:
#: an issue in review still owns its files and worktree even though it
#: (and every execution that might once have run against it) consumes
#: no worker slot, so a renewal here still never drops a resource the
#: ongoing work may be using.
OCCUPYING_ISSUE_STATES = ("in_development", "review")


_WORKTREE_CLAIM_PREFIX = "worktree:"

#: Namespace prefixes for the typed worktree identity vocabulary (INFRA-371
#: correction db630835, correction 18656c91). None of these begins with
#: ``worktree:`` (:data:`_WORKTREE_CLAIM_PREFIX` above), so the typed
#: namespace and the raw ``worktree:<path>``/``worktree:<issue_id>`` claim
#: namespace can never collide on a shared prefix.
#:
#: ``wt:phys:<uuid>`` (correction 18656c91) is the ONE minted physical
#: identity for any real, existing checkout -- git or not -- and
#: replaces the earlier, defective ``wt:git:<hash>/<name>`` (a rename
#: changed its hash; a linked worktree named ``main`` collided with the
#: primary) and ``wt:path:<text>`` forms entirely. See
#: :func:`compute_worktree_identity`.
WORKTREE_IDENTITY_PHYS_PREFIX = "wt:phys:"
WORKTREE_IDENTITY_ISSUE_PREFIX = "wt:issue:"
WORKTREE_IDENTITY_LEGACY_PREFIX = "wt:legacy:"

#: An issue key's exact shape, and the UNAMBIGUOUS rule that tells a
#: synthetic ``worktree:<issue_id>`` marker apart from a raw
#: ``worktree:<path>`` claim sharing the identical ``worktree:`` prefix:
#: one uppercase letter, then zero or more uppercase letters/digits, a
#: literal hyphen, then one or more digits (``INFRA-371``, ``A1-2``). The
#: rule is applied to the WHOLE remainder after the ``worktree:`` prefix
#: is stripped, never to a path segment or substring, so a path that
#: merely contains an issue-shaped component is never misclassified --
#: and, symmetrically, this regex is the only test ever applied to that
#: remainder before it is treated as a synthetic marker: matching text is
#: NEVER passed to ``os.path`` (see :func:`parse_worktree_identity` and
#: :func:`typed_claim`).
_ISSUE_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]*-[0-9]+$")


class WorktreeIdentityUnprovable(ValueError):
    """A worktree's durable identity cannot be established.

    Raised by :func:`compute_worktree_identity`/:func:`compute_git_
    worktree_identity` when ``checkout_path`` does not exist AT ALL right
    now -- there is nothing to mint or read a physical identity marker
    from yet (correction 18656c91: a pre-materialization packet path is
    an explicit typed refusal, never a second, comparable identity) --
    and by :func:`worktree_identities_equal` whenever either side of the
    comparison is a typed ``wt:legacy:`` identity (a lease/packet row
    whose checkout path had already stopped existing when it was
    backfilled). A legacy identity is fundamentally unprovable: there is
    no filesystem evidence left to recompute its real identity from, so
    it can never be honestly said to equal -- OR differ from --
    anything, including another legacy identity for a different row.
    The message always names the recovery: materialize the checkout
    (e.g. ``git worktree add``, or otherwise create the directory) and
    retry the write that needs its identity. Callers are expected to
    catch this and turn it into a typed, zero-write refusal (the sibling
    ``worktree_identity_unprovable`` reason) rather than silently
    treating two unprovable rows as either equal or distinct.
    """


class _RootMarkerProvenanceRefusal(WorktreeIdentityUnprovable):
    """A plain-directory root identity marker's provenance could not be
    proven safe for :func:`compute_git_worktree_identity` to migrate
    (correction 97071647, Sol packet 1; refined by correction 1b5bd510,
    Sol packet 1) -- the common base of every such refusal, that exists
    ONLY so :func:`compute_worktree_identity`'s outer ``except
    WorktreeIdentityUnprovable`` (which exists to rewrite a genuine "not
    a git checkout at all" failure into the "admin dir unreachable"
    wording) passes any of these through UNCHANGED instead: the git
    administrative directory is perfectly reachable in every case below,
    so rewriting the message with that unrelated wording would
    misdescribe the refusal and lose the recovery it names. Callers
    outside this module never need to distinguish the subtypes below
    from the base class -- ``isinstance(exc, WorktreeIdentityUnprovable)``
    and ``pytest.raises(WorktreeIdentityUnprovable)`` both still match
    every one of them.
    """


class _RootMarkerTrackedByGit(_RootMarkerProvenanceRefusal):
    """A plain-directory root identity marker is tracked or staged in
    git's index right now (correction 97071647, Sol packet 1). Untracking
    it (``git rm --cached``) is NECESSARY but never sufficient on its
    own -- see :class:`_RootMarkerHistoricalProvenance`, which the same
    checkout's very next recomputation raises whenever the marker was
    ever committed, exactly the case here.
    """


class _RootMarkerHistoricalProvenance(_RootMarkerProvenanceRefusal):
    """A plain-directory root identity marker is untracked in git's
    index RIGHT NOW, but was committed at some point in
    ``checkout_path``'s own repository history (correction 1b5bd510, Sol
    packet 1, critical) -- proven by ``git log --all --diff-filter=A``
    finding at least one commit, on any ref, that added it. A clone (or
    any copy taken after that commit) necessarily carries the identical
    history and so the identical file: the untracked working-tree bytes
    sitting here right now are therefore NEVER safe provenance for this
    checkout alone, whether this checkout is itself the one that
    committed them (and later ran ``git rm --cached``) or a clone that
    received them ready-made -- the two are byte-for-byte
    indistinguishable, so both must refuse and both recover by deleting
    the marker file outright and minting a fresh, distinct identity.
    This is the exact defect Sol's packet 1 found: the previously
    documented ``git rm --cached`` recovery alone left these copied
    bytes in the working tree, where the prior code's next
    recomputation treated them as safe untracked provenance and
    silently re-imported the source's uuid.
    """


class _RootMarkerProvenanceUnknown(_RootMarkerProvenanceRefusal):
    """Whether a plain-directory root identity marker is safe provenance
    could not be established AT ALL (correction 1b5bd510, Sol packet 1,
    critical) -- either ``git ls-files --error-unmatch`` exited some way
    other than the ONE outcome that actually proves "no index entry"
    (exit 1 with git's exact "did not match any file(s) known to git"
    diagnostic), or the follow-on ``git log --all --diff-filter=A``
    history search failed the same way: a different nonzero exit, a
    timeout, an ``OSError``, or any other operational failure. Every
    such outcome is fail-closed here -- a corrupted index or an
    unreadable git command environment proves nothing about provenance
    either way, so this refuses exactly like a proven-tracked or
    proven-historical marker rather than risk treating an inconclusive
    result as a proven-safe one (the second defect Sol's packet 1 found:
    the prior code treated EVERY nonzero ``git ls-files`` exit as proof
    of "untracked").
    """


class _DurableWorktreeIdentitySeedRefusal(WorktreeIdentityUnprovable):
    """Common base for a refusal :func:`compute_git_worktree_identity`/
    :func:`compute_worktree_identity` raise AFTER already consulting
    live durable ``worktree_leases``/``subagent_packets`` evidence for a
    checkout's realpath (correction 4bb79c5b, Sol packet 1; refined by
    correction 3f756037, Sol packet 1, critical) -- exists ONLY so
    :func:`compute_worktree_identity`'s outer ``except
    WorktreeIdentityUnprovable`` (which exists to rewrite a genuine "not
    a git checkout at all"/"git administrative directory is
    unreachable" failure into that unrelated wording) passes every one
    of these through UNCHANGED instead: the git administrative
    directory is perfectly reachable in every case below, so rewriting
    the message would misdescribe the refusal and lose the recovery it
    names. Callers outside this module never need to distinguish the
    subtypes below from the base class -- ``isinstance(exc,
    WorktreeIdentityUnprovable)`` and ``pytest.raises(
    WorktreeIdentityUnprovable)`` both still match every one of them.
    """


class _DurableWorktreeIdentitySeedConflict(_DurableWorktreeIdentitySeedRefusal):
    """MORE THAN ONE distinct ``wt:phys:`` identity is still durably
    live (a ``worktree_leases`` row with ``state != 'reclaimed'``, or a
    ``subagent_packets`` row in :data:`NON_TERMINAL_PACKET_STATES`) for
    this checkout's own realpath (correction 4bb79c5b, Sol packet 1,
    critical; refined by correction 3f756037, Sol packet 1, critical) --
    raised whether a fresh identity marker is about to be minted OR an
    existing marker would otherwise simply be read: conflicting durable
    evidence is never safe to build on either way, since committing a
    write atop it (even one that happens to echo one of the conflicting
    values) risks compounding an already-inconsistent durable state
    rather than surfacing it for an operator to resolve.

    This is exactly the collision Sol's packet 1 found: the documented
    delete-and-mint historical-marker recovery can split one physical
    checkout from an identity already persisted for it -- a live lease
    keeps naming the OLD identity while a fresh marker (and whatever
    new row is being written right now) would otherwise mint a THIRD,
    different one, leaving two live rows that both believe they
    exclusively own the identical checkout. Rather than mint that third
    identity, this refuses typed, with zero writes, naming every
    conflicting identity and its owning row(s) -- the operator resolves
    which durable row is still actually valid (reclaiming or settling
    the stale one) and retries; only then does exactly one durable
    identity remain, and the write reseeds from it automatically (see
    :class:`WorktreeIdentityUnprovable`'s sibling success path in
    :func:`compute_git_worktree_identity`/:func:`compute_worktree_identity`).
    """


class _DurableWorktreeIdentitySeedMismatch(_DurableWorktreeIdentitySeedRefusal):
    """EXACTLY ONE distinct durable ``wt:phys:`` identity is still live
    for this checkout's own realpath, but the identity marker ALREADY
    persisted on disk (read via the ordinary existing-marker fast path,
    or reused from a prior plain-directory root marker across a
    plain-to-git transition) names a DIFFERENT value (correction
    3f756037, Sol packet 1, critical).

    This is the exact bypass Sol's packet 1 found: the documented
    seed-before-mint reconciliation (:class:`_DurableWorktreeIdentitySeedConflict`'s
    sibling) only ever consulted durable evidence at the moment a FRESH
    marker was about to be minted -- an existing marker (however it got
    there: a competing writer that raced ahead with an ungrounded
    value, a repair/backfill call that never consulted durable seed
    evidence at all, or a genuinely stale leftover) was always trusted
    unconditionally, silently committing a NEW row under a split
    identity with zero reseed events. This refuses typed instead, with
    ZERO writes -- a different existing marker is never accepted, and
    NEVER silently downgraded to a ``wt:legacy:`` identity either.
    Reconciling the marker itself onto the durable seed is an explicit,
    deliberate operation (journaled on the same durable boundary it
    writes), never an automatic side effect of a read that merely
    noticed the disagreement.
    """


class _DurableWorktreeIdentitySeedRaceLost(_DurableWorktreeIdentitySeedRefusal):
    """The atomic link-if-absent marker mint
    (:func:`_read_or_mint_identity_marker`) lost its race to a writer
    that installed a DIFFERENT value than the durable seed this call
    had already proven sound from live lease/packet evidence
    (correction 4bb79c5b, Sol packet 1). Rather than silently accept
    whatever that racing writer persisted -- which never consulted (or
    consulted, and disagreed with) the identical durable evidence --
    this refuses typed: the checkout's identity is now whatever the
    winner installed, and this call's own evidence no longer describes
    it. A retry re-reads the now-persisted marker and its own durable
    evidence fresh, and either converges (the winner used the same
    seed) or surfaces a genuine conflict for an operator to resolve.
    """


#: Stable, string-match-free refusal reasons (INFRA-371 correction
#: 34c0d70b, Sol packets 1 and 5) a caller branches on -- exposed as the
#: ``code`` member of :class:`CheckoutMoved`/:class:`WorktreeIdentity
#: OperationalRefusal` and of every write boundary's own translation of
#: them (``worktrees.WorktreeCheckoutMovedRefusal``,
#: ``subagent_packets.PacketCheckoutMoved``).
CHECKOUT_MOVED = "checkout_moved"
WORKTREE_IDENTITY_OPERATIONAL = "worktree_identity_operational"


class CheckoutMoved(WorktreeIdentityUnprovable):
    """The physical checkout a :class:`ResolvedCheckout` captured no
    longer stands behind the caller's path at the write/CAS boundary
    (INFRA-371 correction 34c0d70b, Sol packet 1, critical): the
    requested path's realpath changed (a symlink retarget), the
    directory at that realpath was replaced (a rename swap -- same text,
    different device/inode), or the identity marker under it no longer
    holds the captured value (deleted or rewritten in between).

    Raised ONLY by :func:`revalidate_resolved_checkout`, which every
    writer of ``worktree_identity``/``checkout_key`` calls immediately
    before its INSERT/CAS, inside its own open transaction, so the
    refusal is always a zero-write one: nothing about the captured
    resolution is ever persisted once it stopped describing the
    checkout the caller named. A retry re-resolves from scratch
    (:func:`resolve_checkout_for_write`) and either commits one coherent
    ``(checkout_key, worktree_identity)`` pair for whatever checkout the
    path names NOW, or refuses again. ``code`` is :data:`CHECKOUT_MOVED`,
    and every message carries it as its prefix.
    """

    code = CHECKOUT_MOVED

    def __init__(self, message: str) -> None:
        super().__init__(f"{CHECKOUT_MOVED}: {message}")


class WorktreeIdentityOperationalRefusal(WorktreeIdentityUnprovable):
    """A legacy (``worktree_identity IS NULL``) lease/packet row names a
    checkout that EXISTS right now, but its identity could not be
    established for an OPERATIONAL reason (INFRA-371 correction
    34c0d70b, Sol packet 5, important): ``git rev-parse`` exited
    non-zero, timed out or could not be spawned; the identity marker
    could not be read or written (an unreadable file, a read-only
    administrative directory); a plain-directory root marker's
    provenance could not be proven; or the durable-seed check itself
    refused. Every one of these is transient or repairable, so the row
    is NEVER stamped ``wt:legacy:<row_id>`` for it -- that would
    permanently record "unprovable" for a checkout whose identity is
    perfectly recoverable once the condition is repaired. Instead the
    row stays NULL (retryable), the refusal propagates typed and
    zero-write through both the standalone
    :func:`repair_worktree_identities` operation (``work-graph
    repair-worktree-identities`` exits 2 naming the row and the
    condition) and the composed :func:`backfill_worktree_identities_in`
    boundaries (``bind_node_in``/``transfer_resources_in``/
    ``upsert_node_in`` roll back with it), and ordinary replay after the
    repair converts the same row to ``wt:phys:<uuid>`` with its matching
    ``checkout_key``. Only durable evidence that the checkout is ABSENT
    (a positively missing absolute path) or UNANCHORABLE (a relative
    path with no recorded repository root) still yields ``wt:legacy:``
    -- see :func:`resolve_legacy_row_checkout_in`. ``code`` is
    :data:`WORKTREE_IDENTITY_OPERATIONAL` (every message carries it as
    its prefix); ``row_id`` and ``checkout_path`` name the exact row and
    the path it resolved to.
    """

    code = WORKTREE_IDENTITY_OPERATIONAL

    def __init__(self, message: str, *, row_id: str, checkout_path: str) -> None:
        super().__init__(f"{WORKTREE_IDENTITY_OPERATIONAL}: {message}")
        self.row_id = row_id
        self.checkout_path = checkout_path


@dataclass(frozen=True, slots=True)
class WorktreeIdentity:
    """One classified worktree identity, typed or raw-compatibility.

    ``kind`` is one of:

    * ``"phys"`` -- a typed ``wt:phys:<uuid>`` minted physical identity
      (see :func:`compute_worktree_identity`); ``value`` is the bare
      uuid payload. This is the ONE identity a real, existing checkout
      (git or not) ever gets.
    * ``"issue"`` -- an issue's own synthetic, non-path exclusive
      marker, whether written in its typed form
      (``wt:issue:<ISSUE-ID>``) or its raw compatibility form
      (``worktree:<ISSUE-ID>``, an issue-key-shaped remainder);
      ``value`` is the bare issue id, so both spellings of the
      identical identity carry the same ``value``.
    * ``"legacy"`` -- a typed ``wt:legacy:<row_id>`` marker recorded for
      a lease/packet row whose checkout path no longer existed at
      backfill; ``value`` is the row id. Fundamentally unprovable --
      see :func:`worktree_identities_equal`.
    * ``"path-legacy"`` -- the current raw ``worktree:<path>`` claim
      form, not yet converted to a typed ``wt:phys:`` identity; ``value``
      is the raw, UNNORMALIZED path text (resolve it through
      :class:`WorktreeClaimResolver`, against the project's lease/packet
      rows, if you need to compare it -- never normalize it yourself
      against the filesystem).

    ``text`` is the exact original string this identity was parsed from.
    """

    kind: str
    value: str
    text: str


def format_phys_worktree_identity(marker_uuid: str) -> str:
    """Format a typed ``wt:phys:<uuid>`` minted physical identity.

    ``marker_uuid`` must already be the exact uuid text read or minted
    from the checkout's own durable marker file (see
    :func:`compute_worktree_identity`); this function never touches the
    filesystem itself.
    """

    if not marker_uuid:
        raise ValueError("marker_uuid must be non-empty")
    return f"{WORKTREE_IDENTITY_PHYS_PREFIX}{marker_uuid}"


#: INFRA-585 correction 9c01fce3 packet 4: the uuid5 namespace of a
#: pre-minted scratch checkout identity (:func:`premint_worktree_identity`).
_PREMINT_IDENTITY_NAMESPACE = uuid.UUID("5b0e0c0e-9c01-4f3e-8585-a1b2c3d4e5f6")


def premint_worktree_identity(repository_identity: str, checkout_path: str) -> str:
    """INFRA-585 correction 9c01fce3 packet 4: the ``wt:phys:<uuid>``
    identity a scratch checkout that does not exist yet WILL have, so a
    packet can be planned in it before ``git worktree add`` runs.

    Pure: a uuid5 of ``repository_identity`` (the owning repository, in
    harness terms its project key) and ``checkout_path``'s realpath --
    the canonical path :func:`resolve_checkout_for_write` keys a
    checkout by. It is formatted by :func:`format_phys_worktree_identity`,
    the formatter :func:`compute_worktree_identity` returns through, and
    its value is exactly what :func:`_durable_seed_marker_value` writes
    into the marker once the checkout exists: the packet row carrying it
    is live durable evidence for that path, so the first identity
    computation on the created checkout seeds its fresh marker with it
    and returns the identical text (and, the value being deterministic,
    a checkout recreated after the cleanup sweep removed it is seeded
    with the same one again)."""

    if not repository_identity:
        raise ValueError("repository_identity must be non-empty")
    canonical = os.path.realpath(checkout_path)
    value = uuid.uuid5(
        _PREMINT_IDENTITY_NAMESPACE, f"{repository_identity}\n{canonical}"
    )
    return format_phys_worktree_identity(str(value))


def format_issue_worktree_identity(issue_id: str) -> str:
    """Format a typed ``wt:issue:<issue_id>`` synthetic marker.

    ``issue_id`` must match :data:`_ISSUE_KEY_RE` -- the identical shape
    check :func:`parse_worktree_identity` and :func:`typed_claim`
    apply to a raw ``worktree:<issue_id>`` marker's remainder.
    """

    if not _ISSUE_KEY_RE.match(issue_id):
        raise ValueError(f"not a valid issue id: {issue_id!r}")
    return f"{WORKTREE_IDENTITY_ISSUE_PREFIX}{issue_id}"


def format_legacy_worktree_identity(row_id: str) -> str:
    """Format a typed ``wt:legacy:<row_id>`` unprovable identity marker."""

    if not row_id:
        raise ValueError("row_id must be non-empty")
    return f"{WORKTREE_IDENTITY_LEGACY_PREFIX}{row_id}"


def parse_worktree_identity(text: str) -> WorktreeIdentity:
    """Classify ``text`` into a :class:`WorktreeIdentity`.

    Recognizes the three typed prefixes
    (:data:`WORKTREE_IDENTITY_PHYS_PREFIX`,
    :data:`WORKTREE_IDENTITY_ISSUE_PREFIX`,
    :data:`WORKTREE_IDENTITY_LEGACY_PREFIX`) verbatim, and, for
    compatibility, the current raw ``worktree:<...>`` claim form (as
    stored today in a ``claims_json`` column): the remainder after the
    ``worktree:`` prefix is classified as an ``"issue"`` identity when it
    matches :data:`_ISSUE_KEY_RE` end-to-end -- an issue-key shape is
    unambiguous, since no path this codebase ever stores as a
    ``worktree:`` claim matches it -- and as ``"path-legacy"`` otherwise.
    This function never touches the filesystem (no ``os.path`` call of
    any kind), so it never risks resolving a synthetic marker as if it
    were a path.

    Raises :class:`ValueError` for text that is in neither the typed nor
    the raw ``worktree:`` namespace.
    """

    if text.startswith(WORKTREE_IDENTITY_PHYS_PREFIX):
        value = text[len(WORKTREE_IDENTITY_PHYS_PREFIX) :]
        if not value:
            raise ValueError(f"malformed physical worktree identity: {text!r}")
        return WorktreeIdentity(kind="phys", value=value, text=text)
    if text.startswith(WORKTREE_IDENTITY_ISSUE_PREFIX):
        value = text[len(WORKTREE_IDENTITY_ISSUE_PREFIX) :]
        if not _ISSUE_KEY_RE.match(value):
            raise ValueError(f"malformed issue worktree identity: {text!r}")
        return WorktreeIdentity(kind="issue", value=value, text=text)
    if text.startswith(WORKTREE_IDENTITY_LEGACY_PREFIX):
        value = text[len(WORKTREE_IDENTITY_LEGACY_PREFIX) :]
        if not value:
            raise ValueError(f"malformed legacy worktree identity: {text!r}")
        return WorktreeIdentity(kind="legacy", value=value, text=text)
    if text.startswith(_WORKTREE_CLAIM_PREFIX):
        raw = text[len(_WORKTREE_CLAIM_PREFIX) :]
        if _ISSUE_KEY_RE.match(raw):
            return WorktreeIdentity(kind="issue", value=raw, text=text)
        return WorktreeIdentity(kind="path-legacy", value=raw, text=text)
    raise ValueError(f"not a worktree identity: {text!r}")


#: Bounded runtime for the ``git rev-parse`` call
#: :func:`compute_git_worktree_identity` makes -- a hung or wedged git
#: process (e.g. an interactive credential prompt against a filesystem
#: remote) must never block a write boundary indefinitely.
_GIT_IDENTITY_TIMEOUT = 10.0

#: The durable uuid marker filename for a real git checkout's OWN git
#: administrative directory (``<git_dir>/hermes-worktree-identity``) --
#: every checkout, including a linked worktree whose administrative
#: name is ``main``, has its own git dir, so this alone is injective.
_GIT_IDENTITY_MARKER_FILENAME = "hermes-worktree-identity"

#: The durable uuid marker filename for an existing NON-git directory
#: (``<dir>/.hermes-worktree-identity``).
_PLAIN_IDENTITY_MARKER_FILENAME = ".hermes-worktree-identity"

#: The sidecar filename suffix (correction 45505909, Sol packet 1,
#: critical) recording that a marker's persisted value came from
#: durable seed evidence -- written BEFORE the marker itself is
#: installed, so the evidence survives a crash between the marker mint
#: (a real filesystem write, never part of any SQL transaction) and the
#: row/event commit that was meant to journal it. See
#: :func:`reseed_evidence_path`/:func:`_write_reseed_evidence`/
#: :func:`_pending_reseed_evidence`.
_RESEED_EVIDENCE_SUFFIX = ".reseeded"


def reseed_evidence_path(marker_path: str) -> str:
    """The sidecar path recording that ``marker_path`` was (or is about
    to be) installed from durable seed evidence, next to the marker
    itself."""

    return marker_path + _RESEED_EVIDENCE_SUFFIX


def _write_reseed_evidence(marker_path: str, seed_value: str) -> None:
    """Durably record, at :func:`reseed_evidence_path`, that
    ``marker_path`` is about to be (or already has been) installed from
    the durable seed ``seed_value`` -- called BEFORE the marker's own
    ``os.link`` install (:func:`_read_or_mint_identity_marker`) so the
    evidence is on disk even when the marker mint outlives a rolled-back
    row/event commit (correction 45505909, Sol packet 1, critical).

    Temp file in the marker's own directory (so the final install stays
    on one filesystem) + ``os.replace`` -- unlike the marker's own
    ``os.link``, overwriting a stale sidecar left by an earlier,
    abandoned attempt is safe and expected here, since the sidecar is
    never the sole proof of anything by itself; it is only ever
    corroborated against the marker's OWN currently-persisted value
    (:func:`_pending_reseed_evidence`). Raises ``OSError`` on any
    failure -- never swallowed, exactly like the marker's own write."""

    sidecar = reseed_evidence_path(marker_path)
    directory = os.path.dirname(sidecar) or "."
    descriptor, tmp_path = tempfile.mkstemp(
        prefix=".hermes-worktree-identity-reseeded-", dir=directory
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(seed_value)
        os.replace(tmp_path, sidecar)
    except OSError:
        with suppress(OSError):
            os.unlink(tmp_path)
        raise


def _pending_reseed_evidence(marker_path: str, persisted_value: str) -> bool:
    """Whether :func:`reseed_evidence_path` for ``marker_path`` exists
    and its stripped content equals ``persisted_value`` -- the marker's
    OWN currently-persisted value, never the sidecar's own unverified
    text alone. True exactly when a PRIOR call already proved
    ``persisted_value`` came from durable seed evidence (this call's own
    fresh mint, or a rolled-back earlier attempt whose marker mint
    survived) and no later boundary has yet removed the sidecar after
    durably committing the reconciliation event
    (:func:`_append_identity_reseeded`). Any read failure (the sidecar
    does not exist, or cannot be read) is simply "no pending evidence",
    never an error -- the sidecar is a diagnostic aid, not itself the
    proof."""

    try:
        content = Path(reseed_evidence_path(marker_path)).read_text(
            encoding="utf-8"
        ).strip()
    except OSError:
        return False
    return bool(content) and content == persisted_value


def _read_or_mint_identity_marker(
    marker_path: str,
    *,
    reuse_from: str | None = None,
    seed_value: str | None = None,
) -> tuple[str, bool]:
    """Read the durable uuid marker at ``marker_path``, minting it
    exactly once if it does not yet exist -- the ONE seam every
    ``wt:phys:`` identity is read from or written through (correction
    18656c91). An existing marker is ALWAYS reused, never re-minted.
    Returns ``(persisted_value, seeded)`` -- ``seeded`` is ``True``
    exactly when ``marker_path`` did NOT already exist, ``reuse_from``
    supplied no value, ``seed_value`` was given, and ``seed_value`` is
    what ended up persisted (this call's own install won the race, or a
    concurrent minter installed the identical value) -- i.e. exactly
    the case a caller should durably record as "reconciled from durable
    evidence" rather than "read pre-existing" or "freshly minted its
    own, ungrounded uuid".

    Finding 5 (pre-submission critique, correction 18656c91): when
    ``reuse_from`` names a PRIOR marker file that already holds a value
    (a plain-directory ``.hermes-worktree-identity`` marker from before
    ``checkout_path`` became a git checkout -- see
    :func:`compute_git_worktree_identity`), that value is the candidate
    installed into ``marker_path``, not a freshly minted uuid: the
    plain-directory-to-git transition is a SUPPORTED one and must never
    mint a second, different identity for what is still the same
    physical checkout.

    Correction 4bb79c5b (Sol packet 1, critical): when ``reuse_from``
    provides no value, ``seed_value`` -- the durable identity a caller
    already proved is the ONE distinct ``wt:phys:`` identity still live
    for this checkout's own realpath among ``worktree_leases``/
    ``subagent_packets`` rows (:func:`resolve_durable_worktree_
    identity_seed_in`) -- is the candidate instead: a checkout whose own
    marker was lost (deleted by the documented historical-provenance
    recovery, say) but whose identity is still durably remembered
    elsewhere must reconcile back onto that SAME identity, never mint a
    third, different one. Only when NEITHER ``reuse_from`` nor
    ``seed_value`` provides a value does this fall back to minting a
    genuinely new, ungrounded uuid, exactly as before.

    Minting (or reuse) is atomic and race-safe: the candidate value is
    written to a sibling temp file in the same directory (so the link
    below stays on one filesystem), which is then installed as
    ``marker_path`` itself
    via ``os.link`` (atomic create-if-absent: it raises
    :class:`FileExistsError` instead of clobbering an already-installed
    marker, unlike ``os.replace``, which always overwrites and so cannot
    by itself prevent two concurrent winners -- this is exactly why
    ``os.link``, never ``os.replace``, is what installs the marker).
    When two (or more) writers race to mint the SAME new marker, at most
    one ``os.link`` call wins; every loser's :class:`FileExistsError` is
    caught and it simply re-reads ``marker_path`` and returns the
    winner's persisted text -- so all racing callers converge on the
    identical uuid, never a split-brain pair of markers. Correction
    4bb79c5b: when THIS call supplied ``seed_value`` (``reuse_from``
    gave no value) and a racing writer's persisted value differs from
    it, this raises :class:`_DurableWorktreeIdentitySeedRaceLost`
    instead of silently returning the winner's value -- that racing
    write never consulted (or consulted and disagreed with) the
    identical durable evidence this call already proved sound, so
    accepting it blindly could re-open the exact two-live-owners gap
    this correction closes.

    Correction 45505909 (Sol packet 1, critical): whenever ``seed_value``
    ends up the install candidate (``seed_is_candidate``, i.e.
    ``reuse_from`` gave no value), the durable seed evidence sidecar
    (:func:`_write_reseed_evidence`, :func:`reseed_evidence_path`) is
    written FIRST, before the marker install below -- this call's own
    install winning the race, or a concurrent minter installing the
    identical value, both leave identical, valid evidence, so the
    sidecar is written unconditionally for every ``seed_is_candidate``
    attempt, not only the eventual winner. This is what lets a caller's
    retry -- after the marker mint outlived a rolled-back row/event
    commit -- still recognize an EXISTING marker's persisted value as
    reconciled from durable evidence (:func:`_pending_reseed_evidence`),
    rather than silently treating it as an ordinary pre-existing read.

    Raises :class:`OSError` (never swallowed) when the marker can be
    neither read nor written -- callers translate that into a typed
    :class:`WorktreeIdentityUnprovable`.
    """

    with suppress(OSError):
        existing = Path(marker_path).read_text(encoding="utf-8").strip()
        if existing:
            return existing, False
    minted = None
    seed_is_candidate = False
    if reuse_from is not None:
        with suppress(OSError):
            prior = Path(reuse_from).read_text(encoding="utf-8").strip()
            if prior:
                minted = prior
    if minted is None and seed_value:
        minted = seed_value
        seed_is_candidate = True
    if minted is None:
        minted = uuid.uuid4().hex
    directory = os.path.dirname(marker_path) or "."
    if seed_is_candidate:
        # Correction 45505909 (Sol packet 1, critical): durably record
        # the seed evidence BEFORE the marker install below -- so a
        # crash between the marker mint (a real filesystem write) and
        # the caller's row/event commit still leaves proof, on disk,
        # that a retry's own already-installed marker came from durable
        # seed evidence rather than an ordinary read. Never swallowed:
        # an ``OSError`` here propagates exactly like the marker's own.
        _write_reseed_evidence(marker_path, minted)
    descriptor, tmp_path = tempfile.mkstemp(
        prefix=".hermes-worktree-identity-", dir=directory
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(minted)
        # Another writer's marker winning the race is expected and
        # fine -- re-read below picks up whichever text is persisted.
        with suppress(FileExistsError):
            os.link(tmp_path, marker_path)
    finally:
        with suppress(OSError):
            os.unlink(tmp_path)
    persisted = Path(marker_path).read_text(encoding="utf-8").strip()
    if not persisted:
        raise WorktreeIdentityUnprovable(
            f"identity marker {marker_path!r} could not be established"
        )
    if seed_is_candidate and persisted != minted:
        raise _DurableWorktreeIdentitySeedRaceLost(
            f"identity marker {marker_path!r}: a racing writer already "
            f"installed identity {persisted!r}, different from the "
            f"durable seed {minted!r} this call had already proven "
            "sound from live worktree_leases/subagent_packets evidence "
            "-- retry: re-read the now-persisted marker and this "
            "checkout's durable evidence fresh"
        )
    return persisted, seed_is_candidate


#: The EXACT diagnostic git prints on stderr for the ONE outcome that
#: actually proves a pathspec has no index entry at all (correction
#: 1b5bd510, Sol packet 1). Any other nonzero exit -- a different
#: message, a different code, a timeout, an ``OSError`` -- proves
#: nothing and must be treated as inconclusive, never as "untracked".
_GIT_LS_FILES_NO_MATCH_TEXT = "did not match any file(s) known to git"

#: Sentinel return values for :func:`_root_marker_ls_files_state` and
#: :func:`_root_marker_ever_committed` (correction 1b5bd510, Sol packet
#: 1): each distinguishes a POSITIVELY PROVEN outcome from "the check
#: itself could not be trusted", so a caller never has to fold "proven
#: false" and "unknown" into the same fail-open branch again.
_ROOT_MARKER_TRACKED = "tracked"
_ROOT_MARKER_UNTRACKED = "untracked"
_ROOT_MARKER_UNKNOWN = "unknown"


def _root_marker_ls_files_state(checkout_path: str) -> str:
    """Classify what ``git ls-files --error-unmatch`` proves about the
    plain-directory root identity marker
    (:data:`_PLAIN_IDENTITY_MARKER_FILENAME`) in ``checkout_path``'s git
    index right now (correction 97071647, Sol packet 1; refined by
    correction 1b5bd510, Sol packet 1, critical finding 2).

    Returns :data:`_ROOT_MARKER_TRACKED` when the index already has an
    entry for the marker -- committed, or merely ``git add``ed and not
    yet committed, either one is enough evidence to survive a ``git
    clone`` -- exit code 0.

    Returns :data:`_ROOT_MARKER_UNTRACKED` ONLY for the one outcome that
    actually proves the index has no entry for it at all: exit code 1
    with git's exact "did not match any file(s) known to git"
    diagnostic on stderr (:data:`_GIT_LS_FILES_NO_MATCH_TEXT`).

    Returns :data:`_ROOT_MARKER_UNKNOWN` for every other outcome -- any
    other nonzero exit code, unexpected stderr text, a timeout, an
    ``OSError``, or any other failure to run the command at all. The
    prior implementation folded every one of these into "not tracked",
    which is exactly the second defect Sol's packet 1 (critical) found:
    a corrupted index (or an unreadable git command environment) can
    make ``git ls-files`` fail operationally while a copied marker with
    untrustworthy provenance still sits in the working tree, and the
    caller must refuse rather than treat that failure as proof of
    safety.
    """

    try:
        completed = subprocess.run(
            (
                "git",
                "ls-files",
                "--error-unmatch",
                "--",
                _PLAIN_IDENTITY_MARKER_FILENAME,
            ),
            cwd=checkout_path,
            env={**os.environ, "LC_ALL": "C"},
            capture_output=True,
            text=True,
            timeout=_GIT_IDENTITY_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return _ROOT_MARKER_UNKNOWN
    if completed.returncode == 0:
        return _ROOT_MARKER_TRACKED
    if completed.returncode == 1 and _GIT_LS_FILES_NO_MATCH_TEXT in (
        completed.stderr or ""
    ):
        return _ROOT_MARKER_UNTRACKED
    return _ROOT_MARKER_UNKNOWN


def _root_marker_ever_committed(checkout_path: str) -> bool | None:
    """Whether the plain-directory root identity marker
    (:data:`_PLAIN_IDENTITY_MARKER_FILENAME`) was EVER added by a commit
    reachable from any ref in ``checkout_path``'s OWN repository history
    (correction 1b5bd510, Sol packet 1, critical finding 1) -- called
    only once :func:`_root_marker_ls_files_state` has already proven the
    marker UNTRACKED right now, to answer the further question the
    index alone cannot: could today's untracked working-tree bytes
    equally have come from a commit -- this checkout's own earlier
    commit-then-``git rm --cached``, or a clone/copy of a repository
    that committed it upstream? A clone necessarily carries the
    identical history, so any commit found here means these bytes are
    copyable, never exclusive evidence of THIS checkout's identity.

    ``git log --all --diff-filter=A -- <name>`` lists exactly the
    commits, on every ref, that ADDED this path -- the exact proof named
    in Sol's packet 1. Returns ``True`` when at least one such commit is
    found, ``False`` when the search cleanly proves none exists (a
    zero-commit repository, or a repository whose history never once
    added this path), and ``None`` when the search itself could not be
    trusted (a nonzero exit, a timeout, an ``OSError``) -- the caller
    treats ``None`` exactly like ``True``: provenance cannot be proven
    clean, so it must refuse rather than risk reusing copied bytes.
    """

    try:
        completed = subprocess.run(
            (
                "git",
                "log",
                "--all",
                "--diff-filter=A",
                "--pretty=%H",
                "--",
                _PLAIN_IDENTITY_MARKER_FILENAME,
            ),
            cwd=checkout_path,
            capture_output=True,
            text=True,
            timeout=_GIT_IDENTITY_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0:
        return None
    return bool(completed.stdout.strip())


def _retire_migrated_plain_marker(prior_plain_marker: str, git_dir: str) -> None:
    """After a plain-directory root marker's value has been migrated
    into the git-dir marker (:func:`compute_git_worktree_identity`),
    retire the ROOT file it came from -- correction 97071647, Sol
    packet 1 -- so ``.hermes-worktree-identity`` never sits in the
    working tree again waiting to be accidentally ``git add``ed: it is
    removed outright, and the checkout's own
    ``<git_dir>/info/exclude`` gets an anchored entry for it so git
    itself refuses to track it from here on, even if something later
    recreates the file at the checkout root.

    Both steps are best-effort idempotent cleanup, not a second
    write boundary for the identity itself: the identity is already
    durably fixed by the git-dir marker :func:`_read_or_mint_identity_
    marker` just installed, so a racing writer repeating (or partially
    completing) this cleanup is harmless -- removing an already-removed
    file, or appending an already-present exclude line twice, changes
    nothing observable. Failures here (a read-only filesystem, say) are
    swallowed: they leave the untracked root marker in place, which
    :func:`_root_marker_ls_files_state` will keep reporting as untracked
    (and :func:`_root_marker_ever_committed`, provided it was never
    committed, will keep reporting as having no historical provenance
    either), so a future recomputation still reuses it safely rather
    than refusing or re-minting.
    """

    with suppress(FileNotFoundError, OSError):
        os.remove(prior_plain_marker)
    exclude_path = os.path.join(git_dir, "info", "exclude")
    exclude_line = f"/{_PLAIN_IDENTITY_MARKER_FILENAME}\n"
    with suppress(OSError):
        os.makedirs(os.path.dirname(exclude_path), exist_ok=True)
        existing_lines: set[str] = set()
        with suppress(OSError), open(exclude_path, encoding="utf-8") as handle:
            existing_lines = set(handle.readlines())
        if exclude_line not in existing_lines:
            with open(exclude_path, "a", encoding="utf-8") as handle:
                handle.write(exclude_line)


@dataclass(frozen=True, slots=True)
class DurableWorktreeIdentityMatch:
    """One LIVE ``worktree_leases``/``subagent_packets`` row's own
    durably stored ``wt:phys:`` identity, found at a checkout's
    realpath (correction 4bb79c5b, Sol packet 1) -- the evidence
    :func:`resolve_durable_worktree_identity_seed_in` groups by
    ``identity`` before a fresh identity marker is minted for a
    checkout that currently has none.

    ``source`` names the exact owning row, e.g.
    ``"worktree_leases:<lease_id>"``/``"subagent_packets:<packet_id>"``,
    for a refusal message or a reconciliation event payload -- never a
    row to be mutated here; this module only ever READS these two
    tables at this seam."""

    identity: str
    source: str


@dataclass(frozen=True, slots=True)
class DurableWorktreeIdentitySeed:
    """The resolved outcome of consulting durable live evidence for one
    checkout's realpath before letting a fresh identity marker be
    minted (correction 4bb79c5b, Sol packet 1). Exactly one of two
    shapes:

    * ``identity`` set, ``conflicts`` empty -- EXACTLY one distinct
      durable ``wt:phys:`` identity is still live for this realpath;
      ``sources`` names every row that carries it (there may be
      several -- a lease and one or more non-terminal packets can all
      legitimately share the checkout's own identity). A fresh mint
      should seed from ``identity`` instead of an ungrounded new uuid.
    * ``identity`` ``None``, ``conflicts`` non-empty -- MORE THAN ONE
      distinct durable identity is live for this realpath; a fresh
      mint must refuse instead (:class:`_DurableWorktreeIdentitySeedConflict`),
      naming every row in ``conflicts``.

    Both empty (``identity`` ``None``, ``conflicts`` empty) means no
    durable evidence at all -- mint fresh exactly as before this
    correction."""

    identity: str | None
    sources: tuple[str, ...]
    conflicts: tuple[DurableWorktreeIdentityMatch, ...]


def durable_live_worktree_identity_matches_in(
    connection, checkout_path: str
) -> tuple[DurableWorktreeIdentityMatch, ...]:
    """Every LIVE ``worktree_leases`` row (``state != 'reclaimed'``) and
    LIVE ``subagent_packets`` row (``state`` in
    :data:`NON_TERMINAL_PACKET_STATES`) whose own stored path
    realpath-equals ``checkout_path``'s, and whose stored
    ``worktree_identity`` is a typed ``wt:phys:`` identity (correction
    4bb79c5b, Sol packet 1, critical).

    This is the durable evidence a write boundary (:meth:`hermes_
    orchestrator.worktrees.WorktreeLeases.register_in`,
    :meth:`hermes_orchestrator.subagent_packets.SubagentPackets.create`)
    consults, on this SAME connection, before letting
    :func:`compute_worktree_identity`/:func:`compute_git_worktree_identity`
    mint a FRESH identity marker for a checkout that currently has
    none: the documented delete-and-mint historical-marker recovery can
    otherwise split one physical checkout from an identity already
    durably persisted for it elsewhere, letting a second live row claim
    the SAME checkout under a THIRD, freshly minted identity -- two
    live owners of one checkout.

    A terminal packet (``failed``/``rejected``/``accepted``) or a
    ``reclaimed`` lease is durably settled and never consulted -- kept
    in exact sync with :func:`worktree_identity_or_legacy`'s own
    exclusion. A stored path that no longer exists is harmless here:
    ``os.path.realpath`` simply normalizes it without raising, and it
    will not match ``checkout_path``'s own (existing) realpath unless
    it is genuinely the identical path text.

    Correction 3f756037 (Sol packet 2, important): this used to scan
    EVERY live row across EVERY project and call ``os.path.realpath``
    once per row, under the writer lock -- 10/1,000/5,000 unrelated
    rows cost 10/1,000/5,000 realpath calls and a proportional VM-step
    count for a lookup that only ever cares about ONE checkout. Every
    live row's own ``checkout_key`` (``worktree_leases``/
    ``subagent_packets``, migration 0123) -- the row's canonical
    realpath, computed and persisted ONCE at ITS OWN write boundary,
    never recomputed here -- turns this into a single indexed lookup by
    THIS checkout's own realpath (canonicalized exactly once, right
    here, never per candidate row): ``checkout_key = ?`` seeks the
    partial index directly, with ZERO further ``os.path.realpath``
    calls needed for any row that already carries one -- an exact-path,
    dot-segment, or symlink-alias candidate all canonicalize to the
    identical stored key, so equality here is exactly as strong as the
    old per-row realpath comparison, without paying for it again. A
    SEPARATE, likewise indexed (``checkout_key IS NULL``) query still
    catches a row that predates this column (or was converted through a
    path this correction's scope does not touch) with the original
    per-row realpath fallback -- bounded by how many such NOT-YET-KEYED
    rows exist, never by the table's overall size, so a fully migrated
    database's lookup cost is entirely independent of how many OTHER,
    already-keyed live rows exist anywhere, in any project.

    Ordered by source (table then row id), so a multi-match refusal
    message is deterministic."""

    checkout_key = os.path.realpath(checkout_path)
    matches: list[DurableWorktreeIdentityMatch] = []

    keyed_lease_rows = connection.execute(
        "SELECT lease_id, worktree_identity FROM worktree_leases "
        "WHERE checkout_key = ? AND state != 'reclaimed' "
        "AND worktree_identity IS NOT NULL",
        (checkout_key,),
    ).fetchall()
    for row in keyed_lease_rows:
        identity = str(row["worktree_identity"])
        if not identity.startswith(WORKTREE_IDENTITY_PHYS_PREFIX):
            continue
        matches.append(
            DurableWorktreeIdentityMatch(
                identity=identity, source=f"worktree_leases:{row['lease_id']}"
            )
        )
    legacy_lease_rows = connection.execute(
        "SELECT lease_id, path, worktree_identity FROM worktree_leases "
        "WHERE checkout_key IS NULL AND state != 'reclaimed' "
        "AND worktree_identity IS NOT NULL"
    ).fetchall()
    for row in legacy_lease_rows:
        identity = str(row["worktree_identity"])
        if not identity.startswith(WORKTREE_IDENTITY_PHYS_PREFIX):
            continue
        if os.path.realpath(str(row["path"])) != checkout_key:
            continue
        matches.append(
            DurableWorktreeIdentityMatch(
                identity=identity, source=f"worktree_leases:{row['lease_id']}"
            )
        )

    packet_placeholders = ",".join("?" * len(NON_TERMINAL_PACKET_STATES))
    keyed_packet_rows = connection.execute(
        "SELECT packet_id, worktree_identity FROM subagent_packets "
        f"WHERE checkout_key = ? AND state IN ({packet_placeholders}) "
        "AND worktree_identity IS NOT NULL",
        (checkout_key, *NON_TERMINAL_PACKET_STATES),
    ).fetchall()
    for row in keyed_packet_rows:
        identity = str(row["worktree_identity"])
        if not identity.startswith(WORKTREE_IDENTITY_PHYS_PREFIX):
            continue
        matches.append(
            DurableWorktreeIdentityMatch(
                identity=identity, source=f"subagent_packets:{row['packet_id']}"
            )
        )
    legacy_packet_rows = connection.execute(
        "SELECT packet_id, worktree, worktree_identity FROM subagent_packets "
        f"WHERE checkout_key IS NULL AND state IN ({packet_placeholders}) "
        "AND worktree_identity IS NOT NULL",
        NON_TERMINAL_PACKET_STATES,
    ).fetchall()
    for row in legacy_packet_rows:
        identity = str(row["worktree_identity"])
        if not identity.startswith(WORKTREE_IDENTITY_PHYS_PREFIX):
            continue
        if os.path.realpath(str(row["worktree"])) != checkout_key:
            continue
        matches.append(
            DurableWorktreeIdentityMatch(
                identity=identity, source=f"subagent_packets:{row['packet_id']}"
            )
        )
    matches.sort(key=lambda match: match.source)
    return tuple(matches)


def resolve_durable_worktree_identity_seed_in(
    connection, checkout_path: str
) -> DurableWorktreeIdentitySeed:
    """:class:`DurableWorktreeIdentitySeed` for ``checkout_path``, from
    :func:`durable_live_worktree_identity_matches_in` (correction
    4bb79c5b, Sol packet 1) -- the ONE seam a write boundary calls,
    before computing this checkout's identity, to learn what to pass as
    :func:`compute_worktree_identity`/:func:`compute_git_worktree_identity`'s
    ``seed_identity``/``seed_conflict``."""

    matches = durable_live_worktree_identity_matches_in(connection, checkout_path)
    distinct = sorted({match.identity for match in matches})
    if len(distinct) == 1:
        identity = distinct[0]
        sources = tuple(
            sorted(match.source for match in matches if match.identity == identity)
        )
        return DurableWorktreeIdentitySeed(
            identity=identity, sources=sources, conflicts=()
        )
    if len(distinct) > 1:
        return DurableWorktreeIdentitySeed(identity=None, sources=(), conflicts=matches)
    return DurableWorktreeIdentitySeed(identity=None, sources=(), conflicts=())


def _durable_seed_marker_value(
    seed_identity: str | None, would_mint_fresh: bool
) -> str | None:
    """The raw marker-file payload for ``seed_identity`` -- the bare
    uuid a typed ``wt:phys:<uuid>`` identity's ``value`` carries, NEVER
    the full prefixed text -- when a fresh marker is actually about to
    be minted; ``None`` otherwise (an existing marker will simply be
    read, so any seed is irrelevant). :func:`_read_or_mint_identity_
    marker` writes exactly this raw payload to the marker file, and
    :func:`format_phys_worktree_identity` re-adds the ``wt:phys:``
    prefix when reading it back -- passing the full prefixed text
    through unchanged would double-prefix it."""

    if not would_mint_fresh or not seed_identity:
        return None
    return parse_worktree_identity(seed_identity).value


def _format_durable_identity_matches(
    matches: Sequence[DurableWorktreeIdentityMatch],
) -> str:
    """Render conflicting durable identity matches for a refusal
    message, grouped by identity so every owning row is named exactly
    once per identity (correction 4bb79c5b, Sol packet 1)."""

    grouped: dict[str, list[str]] = {}
    for match in matches:
        grouped.setdefault(match.identity, []).append(match.source)
    return "; ".join(
        f"{identity} <- {', '.join(sorted(sources))}"
        for identity, sources in sorted(grouped.items())
    )


def compute_git_worktree_identity(
    checkout_path: str,
    *,
    seed_identity: str | None = None,
    seed_conflict: Sequence[DurableWorktreeIdentityMatch] | None = None,
    on_identity_reseeded: Callable[[str], None] | None = None,
    on_reseed_evidence: Callable[[str], None] | None = None,
    on_marker_path: Callable[[str], None] | None = None,
) -> str:
    """The typed ``wt:phys:<uuid>`` minted physical identity of a real
    git checkout at ``checkout_path`` (correction 18656c91).

    ``on_marker_path`` (INFRA-371 correction 34c0d70b, Sol packet 1)
    fires exactly once, on success, with the git-dir marker file's own
    path -- the ONE file whose persisted bytes the returned identity
    was read from or minted into -- so :func:`resolve_checkout_for_write`
    can capture it in a :class:`ResolvedCheckout`'s revalidation token
    and :func:`revalidate_resolved_checkout` can prove, at the write
    boundary, that the checkout still carries this exact identity.

    ``seed_identity``/``seed_conflict``/``on_identity_reseeded``
    (correction 4bb79c5b, Sol packet 1, critical) are consulted at the
    exact moment this function is about to mint a brand-new git-dir
    marker for a checkout that currently has no marker AND no
    recoverable prior plain-directory marker (the fresh-mint branch
    below) -- and never during the plain-to-git ``reuse_from`` migration
    above, which always takes priority when it applies. A caller (a
    write boundary: :meth:`hermes_orchestrator.worktrees.WorktreeLeases.
    register_in`, :meth:`hermes_orchestrator.subagent_packets.
    SubagentPackets.create`) computes these from :func:`resolve_durable_
    worktree_identity_seed_in` on its OWN open transaction and passes
    them through unconditionally; they are simply ignored whenever
    minting turns out not to be necessary. ``seed_conflict`` non-empty
    means the caller found MORE THAN ONE distinct durable ``wt:phys:``
    identity still live for this checkout's realpath -- minting a
    fresh, THIRD identity in that state would risk exactly the
    two-live-owners collision Sol's packet 1 found, so this refuses
    typed (:class:`_DurableWorktreeIdentitySeedConflict`, zero writes)
    instead, naming every conflicting identity and row. ``seed_identity``
    (given only when the caller found EXACTLY one such durable identity)
    is the candidate installed into the fresh marker, in place of an
    ungrounded new uuid, so the checkout reconciles onto its
    already-persisted identity rather than orphaning it.

    Correction 45505909 (Sol packet 1, critical): ``on_identity_reseeded``
    fires -- exactly once, with the resulting ``wt:phys:`` identity text
    -- in TWO cases, never more: (1) this call's own git-dir marker was
    minted AND its persisted value came from ``seed_identity`` (this
    call's own install won the race, or a concurrent minter installed
    the identical value), or (2) an EXISTING marker's persisted value
    still matches a durable reseed-evidence sidecar
    (:func:`_pending_reseed_evidence`) left by an earlier, seeded mint
    whose row/event commit never durably landed (a crash between the
    marker install and the caller's own transaction commit). Case (2) is
    exactly the crash-recovery evidence a retry, through a genuine
    process restart, must still recognize -- an ORDINARY read of an
    already-established marker with no such pending sidecar never fires
    it, nor does the unrelated ``reuse_from`` plain-to-git migration.
    ``on_reseed_evidence`` fires in the identical two cases, with the
    sidecar's own path (:func:`reseed_evidence_path`) -- a write
    boundary uses it to remove the sidecar once (and only once) it has
    durably committed the reconciliation event, so a FOLLOWING ordinary
    operation on the identical checkout finds no pending evidence and
    reports nothing.

    Runs ``git rev-parse --git-dir`` as a bounded subprocess
    (:data:`_GIT_IDENTITY_TIMEOUT`, :func:`_git_rev_parse`) with
    ``cwd=checkout_path`` and resolves it to a real, absolute path.
    EVERY checkout has its own git dir -- a primary checkout's is its
    own ``.git`` directly; a linked worktree's (including one whose
    administrative name happens to be ``main``) is
    ``<common_dir>/worktrees/<name>`` -- so the git dir alone already
    tells two distinct checkouts apart; no hash of it, or of the
    worktree NAME, is folded into the identity any more (the earlier,
    defective ``wt:git:<hash>/<name>`` scheme changed hash on a rename
    of the primary checkout, and collided a linked worktree named
    ``main`` with the primary itself).

    The identity is a UUID read from -- or minted exactly once into --
    the marker file ``<git_dir>/hermes-worktree-identity``
    (:func:`_read_or_mint_identity_marker`). Because ``git worktree
    move`` relocates only a linked checkout's WORKING directory (the
    administrative git dir under the common ``.git`` stays put) and an
    ``os.rename`` of a primary checkout's own directory carries its
    ``.git`` -- and so this marker -- along with it, both supported
    moves keep the identity stable automatically; nothing here needs to
    special-case either.

    Finding 5 (pre-submission critique, correction 18656c91): a THIRD
    supported transition -- a checkout that was registered as a PLAIN
    (non-git) directory and only later becomes a git checkout (``git
    init``, or a bare repository cloned into the same path) -- is
    likewise never a second identity. When this git-dir marker does not
    exist yet, ``<realpath(checkout_path)>/.hermes-worktree-identity``
    (:data:`_PLAIN_IDENTITY_MARKER_FILENAME`) is checked first, and its
    value, when present, is what gets installed here (atomically, the
    identical race-safe path :func:`_read_or_mint_identity_marker`
    always uses) -- never a freshly minted, different uuid for what is
    still the same physical checkout.

    Correction 97071647 (Sol packet 1, critical), refined by correction
    1b5bd510 (Sol packet 1, critical): that root marker is a file inside
    the working tree, so it can ALSO end up ``git add``ed or committed
    -- by the same ``git init && git add -A && commit`` that performs
    the plain-to-git transition itself, or by an operator working in
    the checkout before this function is ever asked to migrate it. A
    tracked or staged root marker is no longer safe evidence of THIS
    checkout's identity: cloning (or copying) the repository carries
    that file's committed bytes into the clone verbatim, and blindly
    reusing it would silently mint the SOURCE's own uuid for a
    genuinely distinct checkout -- exactly the collision this
    correction closes. So the migration below only ever fires when
    BOTH of the following are PROVEN true, never merely assumed from an
    inconclusive check:

    1. ``git ls-files --error-unmatch`` on the root marker's path proves
       it untracked right now -- exit 1 with git's exact "did not match
       any file(s) known to git" diagnostic
       (:func:`_root_marker_ls_files_state`); ANY other outcome (tracked
       or staged, a different nonzero exit, unexpected stderr, a
       timeout, an ``OSError``) refuses rather than guess.
    2. ``git log --all --diff-filter=A`` on the root marker's path
       proves it was NEVER committed by any commit reachable from any
       ref in this repository's OWN history
       (:func:`_root_marker_ever_committed`) -- an untracked marker that
       WAS committed at some point (this checkout's own earlier
       commit-then-``git rm --cached``, or a clone/copy of a repository
       that committed it upstream) is byte-for-byte indistinguishable
       from a clone's copy, so it is never safe provenance either, even
       though the index has no entry for it right now.

    When check 1 fails to prove "untracked", or its outcome is
    inconclusive, this raises :class:`_RootMarkerTrackedByGit` or
    :class:`_RootMarkerProvenanceUnknown` respectively, naming the
    ``git rm --cached .hermes-worktree-identity`` recovery. When check 1
    proves "untracked" but check 2 finds (or cannot rule out) a
    historical commit, this raises :class:`_RootMarkerHistoricalProvenance`
    or :class:`_RootMarkerProvenanceUnknown` respectively, naming the
    DIFFERENT recovery: delete the marker file itself (``rm
    .hermes-worktree-identity``) so a fresh, distinct identity is
    minted, since the checkout's original identity can never again be
    proven exclusive to it once its marker has ever been committed.
    Only when BOTH checks cleanly prove "untracked, never committed" is
    reuse safe -- and rather than silently minting a second, different
    identity in every refusal case either, since a false "these are
    different checkouts" verdict is exactly as unsafe as a false "these
    are the same checkout" one when the evidence cannot tell them
    apart. When the migration DOES fire, the root marker is retired
    afterwards -- removed from the working tree and added to the
    checkout's own ``<git_dir>/info/exclude``
    (:func:`_retire_migrated_plain_marker`) -- so it can never be
    committed again from this point on. A checkout that never had a
    root marker at all (an ordinary fresh clone, once the source
    properly excludes it) mints its own fresh, distinct ``wt:phys:``
    identity exactly as before -- this correction only ever ADDS a
    refusal in place of what used to be a silent, wrong reuse; it never
    changes the fresh-mint path.

    Only ever call this AT A WRITE BOUNDARY, while ``checkout_path``
    still exists as a git checkout -- it is not safe to recompute later
    from a stored path once the checkout may be gone. Raises
    :class:`WorktreeIdentityUnprovable` when ``checkout_path`` is not
    (or is no longer) a git checkout -- ``git rev-parse`` fails, times
    out, or the path cannot be reached at all --, when its marker can be
    neither read nor minted, or when a prior plain-directory root marker
    exists but its provenance cannot be proven safe (above).
    """

    git_dir = _git_rev_parse(checkout_path, "--git-dir")
    marker_path = os.path.join(git_dir, _GIT_IDENTITY_MARKER_FILENAME)
    marker_absent = not os.path.exists(marker_path)
    reuse_from: str | None = None
    prior_plain_marker: str | None = None
    if marker_absent:
        prior_plain_marker = os.path.join(
            os.path.realpath(checkout_path), _PLAIN_IDENTITY_MARKER_FILENAME
        )
        if os.path.exists(prior_plain_marker):
            ls_files_state = _root_marker_ls_files_state(checkout_path)
            if ls_files_state == _ROOT_MARKER_TRACKED:
                raise _RootMarkerTrackedByGit(
                    f"{checkout_path!r} root identity marker "
                    f"{prior_plain_marker!r} is tracked or staged in "
                    "git, so its provenance cannot be proven -- a clone "
                    "or a source that committed the marker before the "
                    "plain-to-git transition was recomputed would carry "
                    "an identical file: run `git rm --cached "
                    ".hermes-worktree-identity` to untrack it, then "
                    "retry. If the marker was EVER committed (check "
                    "`git log --all --diff-filter=A -- "
                    ".hermes-worktree-identity`), untracking alone is "
                    "not enough -- retrying will refuse again naming the "
                    "further recovery: delete the marker file itself "
                    "(`rm .hermes-worktree-identity`), which mints a "
                    "fresh, distinct identity. Only a marker that was "
                    "NEVER committed recovers this checkout's own "
                    "pre-Git identity by untracking alone."
                )
            if ls_files_state == _ROOT_MARKER_UNKNOWN:
                raise _RootMarkerProvenanceUnknown(
                    f"{checkout_path!r} could not determine whether its "
                    f"root identity marker {prior_plain_marker!r} is "
                    "tracked in git: `git ls-files --error-unmatch` "
                    "failed operationally (a corrupted index, an "
                    "unreadable git command environment, or a timeout) "
                    "rather than cleanly proving it untracked -- its "
                    "provenance cannot be established either way, so "
                    "this refuses rather than risk reusing copied bytes: "
                    "repair the git index (or the git command "
                    "environment) and retry"
                )
            ever_committed = _root_marker_ever_committed(checkout_path)
            if ever_committed is False:
                reuse_from = prior_plain_marker
            elif ever_committed is None:
                raise _RootMarkerProvenanceUnknown(
                    f"{checkout_path!r} could not determine whether its "
                    f"untracked root identity marker "
                    f"{prior_plain_marker!r} was ever committed in this "
                    "repository's history: `git log --all "
                    "--diff-filter=A` failed operationally rather than "
                    "cleanly proving no such commit exists -- its "
                    "provenance cannot be established either way, so "
                    "this refuses rather than risk reusing copied bytes: "
                    "repair the git history search and retry"
                )
            else:
                raise _RootMarkerHistoricalProvenance(
                    f"{checkout_path!r} root identity marker "
                    f"{prior_plain_marker!r} is untracked right now, but "
                    "`git log --all --diff-filter=A` proves it was "
                    "committed at some point in this repository's "
                    "history -- a clone (or a copy taken after that "
                    "commit) necessarily carries the identical file, so "
                    "these working-tree bytes are never safe provenance "
                    "for this checkout alone (whether this checkout is "
                    "itself the one that committed and later "
                    "`git rm --cached`-ed it, or a clone that received "
                    "it ready-made -- the two are indistinguishable): "
                    "delete the marker file itself (`rm "
                    ".hermes-worktree-identity`) and retry -- a fresh, "
                    "distinct identity is minted for this checkout, "
                    "never the committed one"
                )
    retire_from = reuse_from
    # Correction 3f756037 (Sol packet 1, critical): the conflict check
    # used to be gated on ``would_mint_fresh`` -- an EXISTING marker's
    # fast-read path (below) never consulted ``seed_conflict`` at all,
    # so a retry after a losing race (see
    # :class:`_DurableWorktreeIdentitySeedRaceLost`) could silently read
    # back whatever a competing, non-seed-aware writer had already
    # installed once durable evidence itself became ambiguous (a SECOND
    # live row committed under a THIRD identity in between). The
    # durable seed check is now authoritative for BOTH an absent AND a
    # present marker: more than one distinct durable identity refuses
    # here regardless of whether a marker already exists.
    if seed_conflict:
        raise _DurableWorktreeIdentitySeedConflict(
            f"{checkout_path!r} has more than one distinct durable "
            "`wt:phys:` identity still live for this checkout's own "
            "path in worktree_leases/subagent_packets: "
            + _format_durable_identity_matches(seed_conflict)
            + " -- minting a fresh identity here would create a THIRD "
            "one (or committing atop an existing marker would build on "
            "an already-inconsistent durable state) and risk two live "
            "owners of one checkout: resolve which of the conflicting "
            "rows is still actually valid (reclaim or settle the stale "
            "one) and retry"
        )
    if reuse_from is not None and seed_identity is not None:
        try:
            reused = Path(reuse_from).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise WorktreeIdentityUnprovable(
                f"{checkout_path!r} prior plain identity marker "
                f"{reuse_from!r} could not be read ({type(exc).__name__})"
            ) from exc
        reused_identity = format_phys_worktree_identity(reused)
        if reused and reused_identity != seed_identity:
            raise _DurableWorktreeIdentitySeedMismatch(
                f"{checkout_path!r} prior plain identity marker "
                f"{reuse_from!r} names {reused_identity!r}, which "
                f"disagrees with the ONE durable `wt:phys:` identity "
                f"({seed_identity!r}) still live for this checkout -- "
                "the conflicting marker was not installed into git"
            )
        # The durable seed is now the install candidate. Do not re-read
        # a mutable root marker between validation and atomic install.
        reuse_from = None
    would_mint_fresh = marker_absent and reuse_from is None
    try:
        marker_uuid, seeded = _read_or_mint_identity_marker(
            marker_path,
            reuse_from=reuse_from,
            seed_value=_durable_seed_marker_value(seed_identity, would_mint_fresh),
        )
    except OSError as exc:
        raise WorktreeIdentityUnprovable(
            f"{checkout_path!r} identity marker {marker_path!r} could "
            f"not be read or minted ({type(exc).__name__}): materialize "
            "a writable git checkout and retry"
        ) from exc
    identity = format_phys_worktree_identity(marker_uuid)
    # Correction 3f756037 (Sol packet 1, critical): revalidate the
    # FINAL identity -- however it was obtained (an ordinary read of a
    # pre-existing marker, the plain-to-git ``reuse_from`` migration, or
    # a fresh mint) -- against the single durable seed, when one was
    # found. A fresh mint seeded from ``seed_identity`` trivially
    # matches (this is a no-op there); an existing marker or a reused
    # prior plain marker that DISAGREES with the durable seed is never
    # silently accepted, and never downgraded to ``wt:legacy`` --
    # reconciling the marker itself is an explicit operation, never an
    # automatic side effect of this read.
    if seed_identity is not None and identity != seed_identity:
        raise _DurableWorktreeIdentitySeedMismatch(
            f"{checkout_path!r} identity marker {marker_path!r} already "
            f"names {identity!r}, which disagrees with the ONE durable "
            f"`wt:phys:` identity ({seed_identity!r}) still live for "
            "this checkout's own path in worktree_leases/"
            "subagent_packets -- a different existing marker is never "
            "accepted and never downgraded to `wt:legacy`: resolve "
            "which is actually correct and apply the documented "
            "reconciliation as an explicit operation, journaled on the "
            "same durable boundary, then retry"
        )
    if retire_from is not None:
        _retire_migrated_plain_marker(retire_from, git_dir)
    if seeded or _pending_reseed_evidence(marker_path, marker_uuid):
        if on_identity_reseeded is not None:
            on_identity_reseeded(identity)
        if on_reseed_evidence is not None:
            on_reseed_evidence(reseed_evidence_path(marker_path))
    if on_marker_path is not None:
        on_marker_path(marker_path)
    return identity


def _git_rev_parse(checkout_path: str, arg: str) -> str:
    """Run ``git rev-parse <arg>`` in ``checkout_path`` and return the
    result resolved to a real, absolute path. Raises
    :class:`WorktreeIdentityUnprovable` on any failure -- non-zero exit,
    a timeout, or the checkout path being unreachable -- never a bare
    ``OSError``/``subprocess`` exception, so every caller has one typed
    outcome to catch.
    """

    try:
        completed = subprocess.run(
            ("git", "rev-parse", arg),
            cwd=checkout_path,
            capture_output=True,
            text=True,
            timeout=_GIT_IDENTITY_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorktreeIdentityUnprovable(
            f"{checkout_path!r} is not a git checkout: "
            f"git rev-parse {arg} failed ({type(exc).__name__})"
        ) from exc
    if completed.returncode != 0:
        raise WorktreeIdentityUnprovable(
            f"{checkout_path!r} is not a git checkout: "
            f"git rev-parse {arg} exited {completed.returncode}"
        )
    raw = completed.stdout.strip()
    if not raw:
        raise WorktreeIdentityUnprovable(
            f"{checkout_path!r} is not a git checkout: "
            f"git rev-parse {arg} produced no output"
        )
    return os.path.realpath(os.path.join(checkout_path, raw))


def compute_worktree_identity(
    checkout_path: str,
    *,
    seed_identity: str | None = None,
    seed_conflict: Sequence[DurableWorktreeIdentityMatch] | None = None,
    on_identity_reseeded: Callable[[str], None] | None = None,
    on_reseed_evidence: Callable[[str], None] | None = None,
    on_marker_path: Callable[[str], None] | None = None,
) -> str:
    """The write-boundary identity for ``checkout_path`` (correction
    18656c91: the minted physical identity, replacing the earlier
    mixed ``wt:path:``/``wt:git:`` scheme and its ancestor-resolution
    fallback for a not-yet-existing path).

    ``seed_identity``/``seed_conflict``/``on_identity_reseeded``/
    ``on_reseed_evidence`` (correction 4bb79c5b, Sol packet 1; correction
    45505909, Sol packet 1) are forwarded verbatim to
    :func:`compute_git_worktree_identity` for the git branch, and
    applied identically to THIS function's own plain-directory mint
    branch below (the same durable-reconciliation-before-minting rule,
    and the same reseed-evidence-sidecar rule, apply regardless of which
    kind of checkout is about to get a brand-new marker) -- see
    :func:`compute_git_worktree_identity`'s docstring for the full
    contract, including the two exact cases ``on_identity_reseeded``/
    ``on_reseed_evidence`` fire in (an ordinary read of an
    already-established marker with no pending reseed-evidence sidecar
    fires neither).

    ``checkout_path`` MUST exist right now -- a real git checkout gets
    its typed ``wt:phys:<uuid>`` identity via
    :func:`compute_git_worktree_identity`; an existing non-git
    directory gets the same ``wt:phys:<uuid>`` form, read from or
    minted into its own ``<dir>/.hermes-worktree-identity`` marker
    (:func:`_read_or_mint_identity_marker`), resolved through
    ``os.path.realpath`` first so a symlink alias and its target always
    agree on the identical marker file. A path that does NOT exist at
    all right now -- a packet planned before its worktree is
    materialized -- is an explicit, typed, zero-write refusal
    (:class:`WorktreeIdentityUnprovable`) naming the recovery, never a
    second, comparable identity: materialize the checkout (or register
    the lease/packet only AFTER ``git worktree add``) and retry.

    A path that HAS a ``.git`` entry (file or directory) but whose git
    administrative directory cannot be reached any more (an unsupported
    move or deletion of a linked worktree's admin dir, say) also
    refuses typed rather than silently minting a fresh, different
    ``.hermes-worktree-identity`` marker for what might still be the
    same physical checkout.

    Finding 5 (pre-submission critique, correction 18656c91): NOT every
    unsupported transition refuses -- only the ones the filesystem
    still leaves evidence for. A linked worktree whose ``.git`` FILE
    ITSELF (not merely its target) was deleted, or overwritten, is
    fundamentally undetectable at this call: nothing distinguishes it
    from a checkout that genuinely was always a plain, non-git
    directory, so it silently mints a plain ``wt:phys:`` identity in a
    NEW ``.hermes-worktree-identity`` marker instead of refusing --
    this is a known, accepted gap, not a claim that every unsupported
    transition is caught. The transitions that DO refuse typed are
    exactly: (1) the checkout path does not exist at all (above), and
    (2) a ``.git`` entry exists but its git administrative directory
    cannot be reached (this paragraph). The transitions that are
    SUPPORTED and keep the identical identity are: a rename or
    ``git worktree move`` of a git checkout
    (:func:`compute_git_worktree_identity`), and a plain directory that
    later becomes a git checkout while its ``.hermes-worktree-identity``
    marker is still present (:func:`_read_or_mint_identity_marker`'s
    ``reuse_from``).

    Only ever call this AT A WRITE BOUNDARY
    (:meth:`hermes_orchestrator.worktrees.WorktreeLeases.register_in`,
    :meth:`hermes_orchestrator.subagent_packets.SubagentPackets.create`)
    -- an existing marker is always reused, so calling this again for
    the SAME checkout is safe, but a caller must never recompute an
    identity from a stored path expecting the checkout to still exist.

    Correction 97071647 (Sol packet 1), refined by correction 1b5bd510
    (Sol packet 1): a plain (non-git) directory has no ``.git``
    administrative dir yet to protect its ``.hermes-worktree-identity``
    root marker with a ``git`` exclude entry -- there is no repository
    at all for git to exclude anything from. The marker written here is
    therefore exposed exactly as any other file in the directory: if
    this checkout is later turned into a git repository and its root
    marker gets ``git add``ed or committed before the git branch above
    ever recomputes the identity, that git branch
    (:func:`compute_git_worktree_identity`) detects it
    (:func:`_root_marker_ls_files_state`, :func:`_root_marker_ever_
    committed`) and refuses typed rather than reusing a marker whose
    provenance a clone could equally carry -- and once the marker has
    ever been committed, even ``git rm --cached`` cannot recover it:
    only deleting the file and minting a fresh identity does.
    Protection is applied retroactively, at the FIRST git-aware
    recomputation, not here. Operationally: register the lease/packet
    (which recomputes the identity) promptly after ``git init``/``git
    clone`` and before any ``git add`` of the checkout root, so the
    migration below has a chance to retire and exclude the marker while
    it is still untracked.
    """

    if not os.path.exists(checkout_path):
        raise WorktreeIdentityUnprovable(
            f"{checkout_path!r} does not exist yet: materialize the "
            "checkout (e.g. `git worktree add`, or otherwise create the "
            "directory) and retry -- register the lease/packet only "
            "after materialization"
        )
    try:
        return compute_git_worktree_identity(
            checkout_path,
            seed_identity=seed_identity,
            seed_conflict=seed_conflict,
            on_identity_reseeded=on_identity_reseeded,
            on_reseed_evidence=on_reseed_evidence,
            on_marker_path=on_marker_path,
        )
    except _RootMarkerProvenanceRefusal:
        # Correction 97071647 (refined by correction 1b5bd510): the git
        # admin dir IS reachable here -- only the root marker's
        # provenance is unprovable, in one of three distinct ways -- so
        # this must pass through verbatim, never be rewritten by the
        # "admin dir unreachable" branch below.
        raise
    except _DurableWorktreeIdentitySeedRefusal:
        # Correction 4bb79c5b, refined by correction 3f756037 (Sol
        # packet 1, critical): the git admin dir is reachable and the
        # ONLY reason this refused is durable-seed-before-mint
        # reconciliation (a conflict, a mismatch against an existing
        # marker, or a lost mint race) -- pass through verbatim for the
        # identical reason as the provenance refusals above. Before this
        # correction only :class:`_DurableWorktreeIdentitySeedConflict`
        # was caught here; :class:`_DurableWorktreeIdentitySeedRaceLost`
        # fell through to the generic handler below and was silently
        # rewritten into the unrelated "git administrative directory is
        # unreachable" wording, losing its own recovery instructions.
        raise
    except WorktreeIdentityUnprovable as error:
        if os.path.exists(os.path.join(checkout_path, ".git")):
            raise WorktreeIdentityUnprovable(
                f"{checkout_path!r} has a `.git` entry but its git "
                "administrative directory is unreachable (an "
                "unsupported move or deletion of a linked worktree's "
                "admin dir, say): restore it, or re-add the worktree "
                "(`git worktree add`/`git worktree repair`) against a "
                "reachable path, and retry"
            ) from error
    real_dir = os.path.realpath(checkout_path)
    marker_path = os.path.join(real_dir, _PLAIN_IDENTITY_MARKER_FILENAME)
    would_mint_fresh = not os.path.exists(marker_path)
    # Correction 3f756037 (Sol packet 1, critical): authoritative for
    # BOTH an absent and a present marker -- see the identical reasoning
    # in :func:`compute_git_worktree_identity`.
    if seed_conflict:
        raise _DurableWorktreeIdentitySeedConflict(
            f"{checkout_path!r} has more than one distinct durable "
            "`wt:phys:` identity still live for this checkout's own "
            "path in worktree_leases/subagent_packets: "
            + _format_durable_identity_matches(seed_conflict)
            + " -- minting a fresh identity here would create a THIRD "
            "one (or committing atop an existing marker would build on "
            "an already-inconsistent durable state) and risk two live "
            "owners of one checkout: resolve which of the conflicting "
            "rows is still actually valid (reclaim or settle the stale "
            "one) and retry"
        )
    try:
        marker_uuid, seeded = _read_or_mint_identity_marker(
            marker_path,
            seed_value=_durable_seed_marker_value(seed_identity, would_mint_fresh),
        )
    except OSError as exc:
        raise WorktreeIdentityUnprovable(
            f"{checkout_path!r} identity marker {marker_path!r} could "
            f"not be read or minted ({type(exc).__name__}): materialize "
            "a writable checkout directory and retry"
        ) from exc
    identity = format_phys_worktree_identity(marker_uuid)
    # Correction 3f756037 (Sol packet 1, critical): revalidate the FINAL
    # identity against the single durable seed, when one was found --
    # see the identical reasoning in :func:`compute_git_worktree_identity`.
    if seed_identity is not None and identity != seed_identity:
        raise _DurableWorktreeIdentitySeedMismatch(
            f"{checkout_path!r} identity marker {marker_path!r} already "
            f"names {identity!r}, which disagrees with the ONE durable "
            f"`wt:phys:` identity ({seed_identity!r}) still live for "
            "this checkout's own path in worktree_leases/"
            "subagent_packets -- a different existing marker is never "
            "accepted and never downgraded to `wt:legacy`: resolve "
            "which is actually correct and apply the documented "
            "reconciliation as an explicit operation, journaled on the "
            "same durable boundary, then retry"
        )
    if seeded or _pending_reseed_evidence(marker_path, marker_uuid):
        if on_identity_reseeded is not None:
            on_identity_reseeded(identity)
        if on_reseed_evidence is not None:
            on_reseed_evidence(reseed_evidence_path(marker_path))
    if on_marker_path is not None:
        on_marker_path(marker_path)
    return identity


def _reconciliation_aware(compute: Callable[..., str]) -> bool:
    """Whether ``compute`` accepts the durable-reconciliation keywords
    :func:`compute_worktree_identity`/:func:`compute_git_worktree_
    identity` expose (``seed_identity`` and friends) -- the production
    seams do; a bare ``Callable[[str], str]`` test double does not and
    is called exactly as it always was."""

    try:
        parameters = inspect.signature(compute).parameters
    except (TypeError, ValueError):
        parameters = {}
    return "seed_identity" in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


def resolve_and_compute_worktree_identity_in(
    connection,
    checkout_path: str,
    compute: Callable[..., str],
    *,
    report: Literal["reseed", "seed_match"] = "reseed",
    on_marker_path: Callable[[str], None] | None = None,
) -> tuple[str, tuple[str, ...], str | None]:
    """Call ``compute`` -- a write boundary's injected identity seam
    (:attr:`hermes_orchestrator.worktrees.WorktreeLeases._worktree_
    identity`/:attr:`hermes_orchestrator.subagent_packets.
    SubagentPackets._worktree_identity`) -- for ``checkout_path``,
    consulting durable live evidence on ``connection`` FIRST
    (:func:`resolve_durable_worktree_identity_seed_in`, correction
    4bb79c5b, Sol packet 1) exactly when ``compute`` is
    durable-reconciliation aware: it accepts the ``seed_identity``/
    ``seed_conflict``/``on_identity_reseeded``/``on_reseed_evidence``
    keywords :func:`compute_worktree_identity`/:func:`compute_git_
    worktree_identity` expose.

    A test double injected with a bare ``Callable[[str], str]``
    signature (as this codebase's test suites do throughout, for a
    worktree that never exists on disk at all) is called exactly as it
    always was, with no durable query at all -- it never touches real
    git-dir/plain-directory markers, so durable reconciliation is
    meaningless for it, and calling it with keywords it does not accept
    would simply raise ``TypeError``.

    Correction 45505909 (Sol packet 1, critical): ``report`` picks which
    of two distinct callers' rules governs when the returned
    ``reconciled_from`` is non-empty -- Sol's finding that the ordinary,
    unseeded case (an already-established marker that merely happens to
    equal the durable seed, exactly as it should on every ordinary
    packet/lease write against an already-registered checkout) is not
    itself reconciliation evidence, and must never be journaled as such.

    * ``"reseed"`` (the default -- :meth:`hermes_orchestrator.worktrees.
      WorktreeLeases.register_in`, :meth:`hermes_orchestrator.
      subagent_packets.SubagentPackets.create`): ``compute`` is called
      with ``on_identity_reseeded``/``on_reseed_evidence`` collectors.
      ``reconciled_from`` is ``seed.sources`` only when ``compute``
      actually reported reseed evidence (this call's own fresh mint from
      the seed, or a pending reseed-evidence sidecar surviving a
      rolled-back earlier attempt) AND the final identity still equals
      the one durable seed; otherwise empty. An ordinary read of an
      already-established marker with no pending sidecar reports no
      reseed evidence and so is NEVER treated as reconciliation, however
      many times it is repeated against the identical durable seed.
    * ``"seed_match"`` (:func:`worktree_identity_or_legacy`, converting a
      legacy ``worktree_identity IS NULL`` row): ``reconciled_from`` is
      ``seed.sources`` whenever the final identity equals the durable
      seed, exactly as before this correction -- converting a legacy row
      from durable evidence is ITSELF the one-time reconciliation of
      that row, CAS-gated on ``worktree_identity IS NULL`` at the
      caller's own UPDATE, so it can never repeat for the identical row.

    Returns ``(identity, reconciled_from, reseed_evidence_path)``:
    ``reconciled_from`` is the non-empty, sorted tuple of durable source
    row descriptors (``DurableWorktreeIdentitySeed.sources``) the
    identity came from, exactly per the ``report`` rule above, so the
    caller can journal reconciliation on the SAME transaction as the
    lease/packet write that finally commits; empty when no durable seed
    exists, for a non-reconciliation-aware double, or (``"reseed"``
    only) when ``compute`` reported no reseed evidence.
    ``reseed_evidence_path`` is the sidecar path ``compute`` reported
    through ``on_reseed_evidence`` exactly when ``reconciled_from`` is
    non-empty under ``"reseed"``; ``None`` otherwise (including always,
    under ``"seed_match"``) -- the caller removes it once it has durably
    committed the reconciliation event.

    ``on_marker_path`` (INFRA-371 correction 34c0d70b, Sol packet 1) is
    forwarded to a reconciliation-aware ``compute`` verbatim (see
    :func:`compute_git_worktree_identity`); a bare double never
    reports one."""

    if not _reconciliation_aware(compute):
        return compute(checkout_path), (), None
    seed = resolve_durable_worktree_identity_seed_in(connection, checkout_path)
    if report == "seed_match":
        identity = compute(
            checkout_path,
            seed_identity=seed.identity,
            seed_conflict=seed.conflicts or None,
            on_marker_path=on_marker_path,
        )
        # A matching durable seed is reconciliation evidence for this
        # operation even when the marker already exists. A retry after a
        # row/event rollback can therefore journal the marker installed
        # by the failed attempt on the operation that finally commits.
        return identity, (seed.sources if seed.identity == identity else ()), None
    reseed_reported: list[str] = []
    evidence_paths: list[str] = []
    identity = compute(
        checkout_path,
        seed_identity=seed.identity,
        seed_conflict=seed.conflicts or None,
        on_identity_reseeded=reseed_reported.append,
        on_reseed_evidence=evidence_paths.append,
        on_marker_path=on_marker_path,
    )
    if reseed_reported and seed.identity == identity:
        return (
            identity,
            seed.sources,
            evidence_paths[-1] if evidence_paths else None,
        )
    return identity, (), None


@dataclass(frozen=True, slots=True)
class CheckoutRevalidationToken:
    """What :func:`revalidate_resolved_checkout` re-proves at the write
    boundary (INFRA-371 correction 34c0d70b, Sol packet 1, critical) --
    every member captured by :func:`resolve_checkout_for_write` from
    the SAME single observation that produced the checkout's
    ``checkout_key`` and ``worktree_identity``:

    * ``requested_path``/``canonical_path`` -- the caller's exact
      spelling and its ``os.path.realpath`` at resolution time; a
      symlink retarget in between changes the former's realpath.
    * ``directory_id`` -- ``(st_dev, st_ino)`` of ``canonical_path`` at
      resolution time (``None`` when nothing existed there -- a bare
      test double's never-materialized path); a directory swapped in
      under the identical text (rename in, rename out) has a different
      inode.
    * ``marker_path``/``marker_value`` -- the identity marker file the
      identity was read from or minted into, and the bare uuid it must
      still hold (``None`` for a bare double, which has no marker);
      a marker deleted or rewritten in between no longer matches.
    """

    requested_path: str
    canonical_path: str
    directory_id: tuple[int, int] | None
    marker_path: str | None
    marker_value: str | None


@dataclass(frozen=True, slots=True)
class ResolvedCheckout:
    """ONE authoritative resolution of a caller's checkout path for a
    write (INFRA-371 correction 34c0d70b, Sol packet 1, critical) --
    the canonical checkout path/key AND the marker-backed identity,
    both derived from a single ``os.path.realpath`` observation, never
    two. Produced only by :func:`resolve_checkout_for_write`; consumed
    VERBATIM by every writer of ``worktree_identity``/``checkout_key``
    (:meth:`hermes_orchestrator.worktrees.WorktreeLeases.register_in`,
    :meth:`hermes_orchestrator.subagent_packets.SubagentPackets.create`,
    the composed :func:`backfill_worktree_identities_in` and the
    standalone :func:`repair_worktree_identities`), none of which
    re-resolves the caller's path on its own.

    Sol's reproduction: the direct writers persisted ``checkout_key``
    from one ``os.path.realpath`` and derived ``worktree_identity``
    through a SECOND observation (the identity read's own realpath /
    ``git rev-parse``); a symlink retarget between the two produced a
    real row whose key named checkout A while its identity came from B
    -- hidden from B's durable-seed lookup (keyed on A) after marker
    loss, so a later write at B minted a second identity and
    ``select_dispatch`` selected both same-checkout packets together.

    * ``requested_path`` -- the caller's exact spelling, stored
      verbatim in the row's ``path``/``worktree`` column exactly as
      before.
    * ``canonical_path`` -- its realpath at resolution time.
    * ``checkout_key`` -- ``canonical_path`` when the checkout existed
      at resolution time, else ``None`` (the identical rule the writers
      applied before; a bare double's never-materialized path stays
      unkeyed).
    * ``identity`` -- the typed ``wt:phys:`` identity (or a bare
      double's own answer), computed AGAINST ``canonical_path`` for a
      reconciliation-aware seam so the durable-seed lookup, the git
      probe and the marker all describe the ONE checkout the key names.
    * ``reseed_evidence_path``/``reconciled_from`` -- exactly what
      :func:`resolve_and_compute_worktree_identity_in` reports.
    * ``revalidation`` -- the :class:`CheckoutRevalidationToken`
      :func:`revalidate_resolved_checkout` re-proves immediately before
      the row INSERT/CAS.
    """

    requested_path: str
    canonical_path: str
    checkout_key: str | None
    identity: str
    reseed_evidence_path: str | None
    reconciled_from: tuple[str, ...]
    revalidation: CheckoutRevalidationToken


def _observe_directory_id(canonical_path: str) -> tuple[int, int] | None:
    """``(st_dev, st_ino)`` of ``canonical_path`` right now; ``None``
    when nothing exists there (a positively missing path -- the
    reconciliation-aware seams refuse it typed themselves a moment
    later, and a bare double never needed it). Any OTHER ``OSError`` (a
    permission failure, say) proves nothing about the checkout either
    way and refuses typed rather than being folded into "absent"."""

    try:
        stat = os.stat(canonical_path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise WorktreeIdentityUnprovable(
            f"{canonical_path!r} could not be observed "
            f"({type(exc).__name__}): repair the checkout's filesystem "
            "access and retry"
        ) from exc
    return (stat.st_dev, stat.st_ino)


def resolve_checkout_for_write(
    connection,
    path: str,
    compute: Callable[..., str],
    *,
    report: Literal["reseed", "seed_match"] = "reseed",
) -> ResolvedCheckout:
    """The ONE resolution every writer of ``worktree_identity``/
    ``checkout_key`` uses (INFRA-371 correction 34c0d70b, Sol packet 1,
    critical): ``os.path.realpath(path)`` is observed exactly ONCE, and
    that canonical path is what the durable-seed lookup, the identity
    computation and the persisted ``checkout_key`` are ALL derived from
    -- a symlink retarget after this observation can no longer split
    the key from the identity, because nothing downstream ever
    re-resolves ``path`` itself. The directory's device/inode and the
    identity marker's path/value are captured alongside, as the
    :class:`CheckoutRevalidationToken` the writer re-proves at its
    INSERT/CAS boundary (:func:`revalidate_resolved_checkout`).

    ``compute``/``report`` are exactly
    :func:`resolve_and_compute_worktree_identity_in`'s: a
    reconciliation-aware seam (the production
    :func:`compute_worktree_identity`/:func:`compute_git_worktree_
    identity`) is handed the CANONICAL path; a bare test double keeps
    receiving the caller's own spelling, exactly as before, since its
    answer is a function of that text and it consults no filesystem.
    Every :class:`WorktreeIdentityUnprovable` the identity computation
    raises (a missing checkout, an unreachable git dir, a marker I/O
    failure, a durable-seed refusal) propagates unchanged -- with zero
    writes, since nothing here writes to the database at all.

    Runs on ``connection`` (the caller's own open transaction, or
    autocommit for :func:`repair_worktree_identities`'s lock-free
    computation) -- the durable-seed lookup it performs is the one read
    it makes."""

    canonical_path = os.path.realpath(path)
    directory_id = _observe_directory_id(canonical_path)
    marker_paths: list[str] = []
    identity, reconciled_from, reseed_evidence = (
        resolve_and_compute_worktree_identity_in(
            connection,
            canonical_path if _reconciliation_aware(compute) else path,
            compute,
            report=report,
            on_marker_path=marker_paths.append,
        )
    )
    marker_path = marker_paths[-1] if marker_paths else None
    marker_value: str | None = None
    if marker_path is not None:
        parsed = parse_worktree_identity(identity)
        marker_value = parsed.value if parsed.kind == "phys" else None
        if marker_value is None:
            marker_path = None
    return ResolvedCheckout(
        requested_path=path,
        canonical_path=canonical_path,
        checkout_key=canonical_path if directory_id is not None else None,
        identity=identity,
        reseed_evidence_path=reseed_evidence,
        reconciled_from=reconciled_from,
        revalidation=CheckoutRevalidationToken(
            requested_path=path,
            canonical_path=canonical_path,
            directory_id=directory_id,
            marker_path=marker_path,
            marker_value=marker_value,
        ),
    )


def resolve_planned_checkout_for_write(
    connection, path: str, *, repository_identity: str
) -> ResolvedCheckout:
    """INFRA-585 correction 9c01fce3 packet 4: :func:`resolve_checkout_for_
    write` for a scratch checkout that is created (or proven) only when
    its packet is reserved, so it may not exist yet; the filesystem is
    not read, so no marker is ever written into a stray directory at the
    path at planning time. Only the rework packet of a correction's
    CI failure group checkout is planned through here
    (:meth:`hermes_orchestrator.subagent_packets.SubagentPackets.create`
    with ``premint_repository_identity``); every other missing path still
    refuses typed, exactly as :func:`compute_worktree_identity` says.

    ``path``'s realpath is observed once and becomes the row's
    ``checkout_key``. The identity is the ONE live durable identity other
    rows already hold for that key (a sibling group packet planned
    earlier), else :func:`premint_worktree_identity`. More than one
    distinct live identity refuses typed
    (:class:`_DurableWorktreeIdentitySeedConflict`), as the existing
    boundary does. Nothing is written here; the reservation proves the
    created checkout's own computed identity equals this one."""

    canonical_path = os.path.realpath(path)
    seed = resolve_durable_worktree_identity_seed_in(connection, canonical_path)
    if seed.conflicts:
        raise _DurableWorktreeIdentitySeedConflict(
            f"{path!r} has more than one distinct durable `wt:phys:` "
            "identity still live for this checkout's own path in "
            "worktree_leases/subagent_packets: "
            + _format_durable_identity_matches(seed.conflicts)
            + " -- a packet planned before the checkout exists cannot "
            "choose between them: settle or reclaim the stale row and retry"
        )
    identity = seed.identity or premint_worktree_identity(
        repository_identity, canonical_path
    )
    return ResolvedCheckout(
        requested_path=path,
        canonical_path=canonical_path,
        checkout_key=canonical_path,
        identity=identity,
        reseed_evidence_path=None,
        reconciled_from=(),
        revalidation=CheckoutRevalidationToken(
            requested_path=path,
            canonical_path=canonical_path,
            directory_id=None,
            marker_path=None,
            marker_value=None,
        ),
    )


def revalidate_resolved_checkout(resolved: ResolvedCheckout) -> None:
    """Prove, immediately before a writer's INSERT/CAS and inside its
    own open transaction, that ``resolved`` still describes the
    checkout its ``requested_path`` names (INFRA-371 correction
    34c0d70b, Sol packet 1, critical) -- or raise :class:`CheckoutMoved`
    (typed, ``code == CHECKOUT_MOVED``) so the writer commits nothing.
    Three independent proofs, each against the token captured by
    :func:`resolve_checkout_for_write`'s single observation: the
    requested path's realpath is unchanged (no symlink retarget), the
    directory at that realpath is the same device/inode (no rename
    swap), and the identity marker still holds the captured value (not
    deleted, not rewritten). Each is a handful of ``stat``/small-file
    reads -- cheap enough to hold under the writer lock, and the only
    filesystem access any writer performs after resolution."""

    token = resolved.revalidation
    current = os.path.realpath(token.requested_path)
    if current != token.canonical_path:
        raise CheckoutMoved(
            f"{token.requested_path!r} now resolves to {current!r}, not the "
            f"{token.canonical_path!r} its identity and checkout_key were "
            "resolved from (a symlink retarget between resolution and the "
            "write): nothing was written -- retry, and the checkout the path "
            "names NOW is resolved afresh"
        )
    if token.directory_id is not None:
        try:
            stat = os.stat(token.canonical_path)
        except OSError as exc:
            raise CheckoutMoved(
                f"{token.canonical_path!r} could no longer be observed at the "
                f"write boundary ({type(exc).__name__}): nothing was written "
                "-- restore or re-materialize the checkout and retry"
            ) from exc
        if (stat.st_dev, stat.st_ino) != token.directory_id:
            raise CheckoutMoved(
                f"{token.canonical_path!r} is a different directory than the "
                "one its identity and checkout_key were resolved from (a "
                "rename swap between resolution and the write): nothing was "
                "written -- retry, and the checkout now at this path is "
                "resolved afresh"
            )
    if token.marker_path is not None:
        try:
            persisted = (
                Path(token.marker_path).read_text(encoding="utf-8").strip()
            )
        except OSError as exc:
            raise CheckoutMoved(
                f"identity marker {token.marker_path!r} could no longer be "
                f"read at the write boundary ({type(exc).__name__}): nothing "
                "was written -- retry, and the checkout's durable seed "
                "evidence reconciles its identity afresh"
            ) from exc
        if persisted != token.marker_value:
            raise CheckoutMoved(
                f"identity marker {token.marker_path!r} now holds "
                f"{persisted!r}, not the {token.marker_value!r} this write's "
                "identity was resolved from: nothing was written -- retry, "
                "and the marker (and durable seed evidence) are resolved "
                "afresh"
            )


def worktree_identities_equal(
    a: str | WorktreeIdentity, b: str | WorktreeIdentity
) -> bool:
    """Compare two worktree identities for equality.

    Each side may be given as raw text (parsed through
    :func:`parse_worktree_identity`) or an already-parsed
    :class:`WorktreeIdentity`. Two identities of the SAME kind compare
    equal exactly when their ``value`` matches (exact-text semantics: a
    ``"phys"`` identity's ``value`` is its uuid, compared byte for
    byte); an ``"issue"`` identity is never compared against a
    ``"path-legacy"``/``"phys"`` identity as if it were a path --
    different kinds are simply unequal, never coerced through path
    canonicalization.

    A typed ``"legacy"`` identity on EITHER side always raises
    :class:`WorktreeIdentityUnprovable` instead of returning a boolean --
    including legacy-vs-legacy, since two unprovable rows can never be
    honestly proven equal (or distinct) from each other either, even
    when their row ids happen to match.
    """

    ident_a = a if isinstance(a, WorktreeIdentity) else parse_worktree_identity(a)
    ident_b = b if isinstance(b, WorktreeIdentity) else parse_worktree_identity(b)
    if ident_a.kind == "legacy" or ident_b.kind == "legacy":
        raise WorktreeIdentityUnprovable(
            "a legacy worktree identity cannot be proven equal (or unequal) "
            f"to anything: {ident_a.text!r} vs {ident_b.text!r}"
        )
    if ident_a.kind != ident_b.kind:
        return False
    return ident_a.value == ident_b.value


#: The typed, zero-write refusal reason (INFRA-371 correction db630835)
#: every equality-requiring comparison reports when a ``wt:legacy:``
#: identity is on either side -- see :class:`WorktreeIdentityUnprovable`.
#: It is a member of :class:`BindingClaimOverlap`'s reason vocabulary,
#: of :data:`RESOURCE_TRANSFER_REASONS`, the prefix of the
#: ``parked_reason`` :func:`hermes_orchestrator.project_work_graph.
#: build_graph` records (and so of the ``PacketAdmission`` refusal
#: reason, which reports that parked reason verbatim), and the exact
#: ``skipped`` reason :func:`hermes_orchestrator.scheduler.select_dispatch`
#: records.
WORKTREE_IDENTITY_UNPROVABLE = "worktree_identity_unprovable"

_WORKTREE_IDENTITY_PREFIXES = (
    WORKTREE_IDENTITY_PHYS_PREFIX,
    WORKTREE_IDENTITY_ISSUE_PREFIX,
    WORKTREE_IDENTITY_LEGACY_PREFIX,
    _WORKTREE_CLAIM_PREFIX,
)


def is_worktree_claim(claim: str) -> bool:
    """Whether ``claim`` is in the worktree namespace at all -- a typed
    identity (any ``wt:`` prefix) or the raw ``worktree:`` compatibility
    form -- as opposed to a ``file:`` edit-scope entry or another
    exclusive resource kind."""

    return claim.startswith(_WORKTREE_IDENTITY_PREFIXES)


#: Non-terminal ``subagent_packets.state`` values (INFRA-371 correction
#: 18656c91 P1/P3): a packet in one of these states still names a live
#: (or about-to-be-live) checkout, so it is usable evidence for the
#: legacy claim resolver and for backfill/repair. A terminal packet
#: (``failed``/``rejected``/``accepted``) is durably settled and is
#: never consulted again -- its own ``wt:legacy:`` fallback, if any,
#: stays on that packet alone (see :func:`bind_node_in`'s identical
#: terminal exclusion for bindings).
NON_TERMINAL_PACKET_STATES = ("planned", "reserved", "returned")

#: The bounded amount of NULL-``worktree_identity`` backfill work a
#: single write boundary (``bind_node_in``, ``transfer_resources_in``,
#: ``upsert_node_in``) performs inline, composed on the caller's own
#: transaction (correction 18656c91 P3: "never on the dispatch hot path
#: beyond one batch"). The bulk of a large historical backlog is instead
#: drained by the explicit, standalone :func:`repair_worktree_identities`
#: maintenance operation, batch by batch.
_HOT_PATH_BACKFILL_BATCH = 25

#: Finding 2 (pre-submission critique, correction 18656c91): the three
#: composed write boundaries (``bind_node_in``, ``transfer_resources_in``,
#: ``project_work_graph.upsert_node_in``) run this backfill's git
#: computation (``compute_worktree_identity``, up to
#: ``_GIT_IDENTITY_TIMEOUT`` seconds EACH) INSIDE the caller's own
#: ``BEGIN IMMEDIATE`` -- there is no way to hoist it outside without
#: restructuring every one of those callers' own transaction ownership,
#: so instead the in-transaction hot path is bounded far tighter than
#: the standalone repair op's own batch: at most 5 rows, never
#: :data:`_HOT_PATH_BACKFILL_BATCH`. Bulk conversion of a large backlog
#: is the standalone :func:`repair_worktree_identities` maintenance
#: operation's job, which computes identities BEFORE taking any write
#: lock at all (see its own docstring).
_COMPOSED_BACKFILL_LIMIT = 5


def _project_repo_root(connection, project_key: str) -> str | None:
    """The project's own durable repository root, exactly as recorded in
    ``project_teams.repo_path`` for its current LIVE team row (state not
    ``superseded``/``retired`` -- the same row :class:`~hermes_orchestrator.
    project_teams.ProjectTeamService.live_team` reads, queried here
    directly on the caller's connection to avoid depending on a
    :class:`~hermes_orchestrator.db.Database` wrapper).

    Correction 18656c91 P1: this -- NEVER the process's current working
    directory -- is the one durable anchor a relative legacy
    ``worktree:<path>`` claim may be resolved against, so the same claim
    resolves identically regardless of which directory the resolving
    process happens to be running from. ``None`` when the project has no
    live team row recorded (nothing durable to resolve against)."""

    row = connection.execute(
        "SELECT repo_path FROM project_teams WHERE project_key = ? "
        "AND state NOT IN ('superseded', 'retired') "
        "ORDER BY generation DESC LIMIT 1",
        (project_key,),
    ).fetchone()
    if row is None or row["repo_path"] is None:
        return None
    repo_path = str(row["repo_path"])
    return repo_path or None


def _resolve_checkout_path(connection, project_key: str, path: str) -> str | None:
    """``path`` anchored against ``project_key``'s own durable repo root
    when it is relative (:func:`_project_repo_root`, correction 97071647
    P2) -- ``None`` when it is relative and no repo root is recorded,
    the one case a caller has nothing durable to resolve against. An
    already-absolute ``path`` is returned unchanged. Shared by
    :func:`worktree_identity_or_legacy` and :func:`backfill_worktree_
    identities_in` (correction 3f756037, Sol packet 2) so both apply the
    identical anchoring rule when computing a row's ``checkout_key``
    (INFRA-371 correction 34c0d70b: that key now comes from
    :func:`resolve_checkout_for_write`'s single observation of the
    anchored path, never a second realpath of its own)."""

    if os.path.isabs(path):
        return path
    repo_root = _project_repo_root(connection, project_key)
    if repo_root is None:
        return None
    return os.path.normpath(os.path.join(repo_root, path))


def _checkout_positively_absent(resolved_path: str) -> bool:
    """Whether durable filesystem evidence PROVES ``resolved_path`` is
    absent right now (INFRA-371 correction 34c0d70b, Sol packet 5):
    ``os.stat`` raising ``FileNotFoundError``/``NotADirectoryError`` --
    nothing (or no directory) stands there, and a dangling symlink
    counts, since it resolves to nothing. Any OTHER ``OSError`` (a
    permission failure, an I/O error) proves nothing either way and is
    an operational condition: raised typed by the caller, never folded
    into "absent" the way ``os.path.exists`` (which swallows every
    ``OSError`` into ``False``) would."""

    try:
        os.stat(resolved_path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    return False


@dataclass(frozen=True, slots=True)
class LegacyRowResolution:
    """The outcome of :func:`resolve_legacy_row_checkout_in` for ONE
    ``worktree_identity IS NULL`` lease/packet row (INFRA-371
    correction 34c0d70b, Sol packets 1 and 5): either a
    :class:`ResolvedCheckout` (``resolved`` set -- the row names an
    existing checkout whose identity was established; ``identity``/
    ``checkout_key``/``reconciled_from`` mirror it) or the typed
    ``wt:legacy:<row_id>`` marker (``resolved`` ``None``, ``checkout_key``
    ``None``, ``reconciled_from`` empty) for the two -- and only two --
    durably-evidenced unprovable cases: a positively absent absolute
    path, or a relative path with no repository root to anchor it."""

    identity: str
    checkout_key: str | None
    reconciled_from: tuple[str, ...]
    resolved: ResolvedCheckout | None


def resolve_legacy_row_checkout_in(
    connection,
    project_key: str,
    path: str,
    row_id: str,
    *,
    compute: Callable[..., str] = compute_worktree_identity,
) -> LegacyRowResolution:
    """The bounded, deterministic compatibility rule for a lease/packet
    row written BEFORE migration 0123 (``worktree_identity IS NULL``),
    matching the write-boundary rule (:func:`compute_worktree_identity`,
    correction 18656c91) for every case the filesystem can still answer
    at backfill time -- returned as ONE :class:`LegacyRowResolution`
    the caller consumes verbatim at its CAS (INFRA-371 correction
    34c0d70b, Sol packet 1: the composed backfill and the standalone
    repair used to compute the row's ``checkout_key`` through a SECOND
    ``_resolve_checkout_path``/``os.path.realpath`` observation after
    the identity's own; both now come from :func:`resolve_checkout_
    for_write`'s single observation, and the caller revalidates it
    under its write lock via :func:`revalidate_resolved_checkout`).

    ``wt:legacy:<row_id>`` (correction 34c0d70b, Sol packet 5,
    important) is written ONLY when durable evidence proves the row can
    never be resolved: the stored ``path`` is relative and the project
    records no repository root to anchor it against (correction
    97071647 P2 -- cwd never enters this function), or the anchored
    path is POSITIVELY absent right now (:func:`_checkout_positively_
    absent`) -- nothing on disk is left to capture an identity from.
    An EXISTING checkout whose identity computation fails for an
    OPERATIONAL reason -- ``git rev-parse`` non-zero/timeout/spawn
    failure, a marker that cannot be read or written, a root marker
    whose provenance cannot be proven, an unobservable path, or a
    :class:`CheckoutMoved` revalidation failure downstream -- is NEVER
    downgraded to ``wt:legacy``: the prior rule caught the whole
    :class:`WorktreeIdentityUnprovable` class here and permanently
    stamped a checkout with a temporarily broken ``.git`` as
    ``wt:legacy:<row_id>``, which no later replay ever revisited (the
    CAS selects ``worktree_identity IS NULL`` only). Such a failure now
    raises :class:`WorktreeIdentityOperationalRefusal` (typed, zero
    writes, ``code == WORKTREE_IDENTITY_OPERATIONAL``), the row stays
    NULL, and ordinary replay after the condition is repaired converts
    it to ``wt:phys:<uuid>`` with its matching ``checkout_key``. A
    durable-seed refusal (:class:`_DurableWorktreeIdentitySeedRefusal`)
    propagates UNCHANGED, exactly as before: it names its own recovery.

    Routed through :func:`resolve_checkout_for_write` with
    ``report="seed_match"`` (correction 45505909): converting THIS NULL
    row from durable evidence is itself the one-time reconciliation of
    that row, CAS-gated on ``worktree_identity IS NULL`` at the caller's
    own UPDATE. A non-reconciliation-aware ``compute`` (a bare test
    double) is called exactly as before, with no durable query at all."""

    resolved_path = _resolve_checkout_path(connection, project_key, path)
    if resolved_path is None:
        return LegacyRowResolution(
            identity=format_legacy_worktree_identity(row_id),
            checkout_key=None,
            reconciled_from=(),
            resolved=None,
        )
    try:
        absent = _checkout_positively_absent(resolved_path)
    except OSError as error:
        raise WorktreeIdentityOperationalRefusal(
            f"row {row_id!r} names "
            f"{resolved_path!r}, which could not be observed "
            f"({type(error).__name__}: {error}) -- not proven absent, so it "
            "stays unconverted (worktree_identity NULL) for retry: repair "
            "filesystem access and rerun work-graph "
            "repair-worktree-identities",
            row_id=row_id,
            checkout_path=resolved_path,
        ) from error
    if absent:
        return LegacyRowResolution(
            identity=format_legacy_worktree_identity(row_id),
            checkout_key=None,
            reconciled_from=(),
            resolved=None,
        )
    try:
        resolved = resolve_checkout_for_write(
            connection, resolved_path, compute, report="seed_match"
        )
    except _DurableWorktreeIdentitySeedRefusal:
        raise
    except WorktreeIdentityOperationalRefusal:
        raise
    except WorktreeIdentityUnprovable as error:
        raise WorktreeIdentityOperationalRefusal(
            f"row {row_id!r} names an "
            f"EXISTING checkout at {resolved_path!r} whose identity could "
            f"not be established operationally ({error}) -- never "
            "downgraded to wt:legacy; the row stays unconverted "
            "(worktree_identity NULL) for retry: repair the condition and "
            "rerun work-graph repair-worktree-identities, which converts it "
            "to wt:phys",
            row_id=row_id,
            checkout_path=resolved_path,
        ) from error
    return LegacyRowResolution(
        identity=resolved.identity,
        checkout_key=resolved.checkout_key,
        reconciled_from=resolved.reconciled_from,
        resolved=resolved,
    )


def worktree_identity_or_legacy(
    connection,
    project_key: str,
    path: str,
    row_id: str,
    *,
    compute: Callable[..., str] = compute_worktree_identity,
    on_identity_reconciled: Callable[[tuple[str, ...]], None] | None = None,
) -> str:
    """:func:`resolve_legacy_row_checkout_in`'s identity alone -- the
    pre-correction-34c0d70b entry point, kept for callers that need
    only the classification (its legacy/operational rule is exactly
    that function's). ``on_identity_reconciled`` fires with the durable
    source rows when the identity came from durable seed evidence."""

    resolution = resolve_legacy_row_checkout_in(
        connection, project_key, path, row_id, compute=compute
    )
    if resolution.reconciled_from and on_identity_reconciled is not None:
        on_identity_reconciled(resolution.reconciled_from)
    return resolution.identity


#: Every event type an ``identity_reseeded`` durable-dedupe check
#: (``_append_identity_reseeded``, ``dedupe_by_identity=True``) must
#: search across -- a lease and a packet can each independently
#: reconcile the SAME checkout's identity, so a lease-side boundary must
#: also find (and defer to) an event a packet-side boundary already
#: committed for the identical identity, and vice versa.
_IDENTITY_RESEEDED_EVENT_TYPES = (
    "worktree.identity_reseeded",
    "subagent_packet.identity_reseeded",
)


def _append_identity_reseeded(
    connection,
    *,
    event_type: str,
    aggregate_type: str,
    aggregate_id: str,
    path: str,
    identity: str,
    sources: Sequence[str],
    dedupe_by_identity: bool = False,
) -> bool:
    """Append one ``identity_reseeded`` event naming ``sources`` for
    ``identity``, on the caller's own open transaction, and record it
    in the ``worktree_identity_reseeds`` reconciliation projection
    (migration 0124) in that SAME transaction. Returns ``True`` iff an
    event was actually appended.

    INFRA-371 correction 34c0d70b (Sol packet 6, important): the
    per-identity dedupe used to be ``SELECT ... FROM events WHERE
    event_type IN (...) AND json_extract(payload_json,
    '$.worktree_identity') = ?`` -- a full ``SCAN events`` (the table
    has only its aggregate index) run INSIDE the packet/lease writer's
    ``BEGIN IMMEDIATE``: 10/1,000/5,000 unrelated events cost
    5,074/9,034/25,034 VM steps under the sole SQLite writer lock. The
    authority is now ``worktree_identity_reseeds`` -- one row per
    reseeded identity, ``worktree_identity`` its PRIMARY KEY, naming the
    ONE durable event that journaled it -- written by ``INSERT OR
    IGNORE`` (an automatic-index PK seek; a conflict means the identity
    is already journaled) in the same statement sequence as the row and
    the event, so uniqueness and replay authority commit or roll back
    together with them. No JSON scan, no application-side cache: a
    retry through a genuine process restart consults the same durable
    row. Migration 0124 backfills the projection from every
    ``identity_reseeded`` event already journaled, so history that
    predates it dedupes identically.

    ``dedupe_by_identity=False`` (the default -- the standalone
    :func:`repair_worktree_identities` maintenance operation and the
    composed :func:`backfill_worktree_identities_in` boundaries) always
    appends the EVENT: each of THEIR callers already gates the append
    on its own per-row compare-and-set (``worktree_identity IS NULL``
    matching exactly one row), which is already a one-shot, row-scoped
    guarantee (a large backlog legitimately reconciles many DISTINCT
    rows onto the SAME durable identity, each with its own honest
    event). The projection row is still recorded (first event wins) so
    a LATER live write boundary's own dedupe finds the identity already
    journaled -- exactly what the old cross-type event scan found.

    ``dedupe_by_identity=True`` (correction 45505909, Sol packet 1,
    critical -- the live write boundaries, :meth:`hermes_orchestrator.
    worktrees.WorktreeLeases.register_in`, :meth:`hermes_orchestrator.
    subagent_packets.SubagentPackets.create`) appends nothing when the
    projection already names this exact ``identity`` (the INSERT's
    rowcount is the whole check). This is what makes reseed evidence
    durable exactly once per identity across every ordinary
    packet/lease write that ever reads the identical already-reconciled
    marker again -- not merely once per row -- so a rare, one-time
    diagnostic never turns into unbounded per-write noise. The caller
    uses the return value to decide the reseed evidence sidecar's fate
    (:func:`reseed_evidence_path`): appended (``True``) means the
    sidecar is left in place for whichever operation next finds the
    now-durable event; not appended (``False``) means the event was
    already committed by an earlier operation, so the caller removes
    the sidecar immediately -- safe, since the event it would have
    evidenced is itself already durably committed."""

    event = EventInput(
        event_type=event_type,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        payload={
            "path": path,
            "worktree_identity": identity,
            "source_rows": list(sources),
        },
    )
    cursor = connection.execute(
        "INSERT OR IGNORE INTO worktree_identity_reseeds("
        "worktree_identity, event_id, aggregate_type, aggregate_id, "
        "recorded_at) VALUES (?, ?, ?, ?, ?)",
        (identity, event.event_id, aggregate_type, aggregate_id, event.occurred_at),
    )
    if dedupe_by_identity and cursor.rowcount == 0:
        return False
    EventStore(connection).append(connection, event)
    return True


def backfill_worktree_identities_in(
    connection, project_key: str, *, limit: int | None = _HOT_PATH_BACKFILL_BATCH
) -> int:
    """Persist :func:`worktree_identity_or_legacy` for up to ``limit``
    ``worktree_leases`` rows and up to ``limit`` ``subagent_packets`` rows
    of ``project_key`` still carrying ``worktree_identity IS NULL``, on
    the CALLER's connection (its own open transaction, or autocommit).
    Each write is a CAS on ``worktree_identity IS NULL`` keyed by the
    row's primary key, so a concurrent backfill of the same row converges
    on exactly one stored value and a replay writes nothing. Returns the
    number of rows this call wrote.

    ``limit`` (correction 18656c91 P3) bounds the work a single write
    boundary composing this inline (``bind_node_in``,
    ``transfer_resources_in``, ``upsert_node_in``) performs -- never the
    whole project's backlog, however large; those three composed callers
    pass :data:`_COMPOSED_BACKFILL_LIMIT` (finding 2), never the larger
    :data:`_HOT_PATH_BACKFILL_BATCH`, since their git computation runs
    inside the CALLER's own write lock. Pass ``limit=None`` only from the
    explicit, standalone backfill/repair path
    (:func:`repair_worktree_identities`), which drains a large backlog
    itself, batch by batch, in its OWN bounded calls.

    Finding 8: a reclaimed lease or a terminal
    (failed/rejected/accepted) packet is durably settled -- no later
    consumer ever reads its identity again -- so both queries below skip
    it, kept in exact sync with the partial indexes' own predicates
    (migration 0123) and with :data:`NON_TERMINAL_PACKET_STATES`.

    Correction 3f756037 (Sol packet 2): each write also persists
    ``checkout_key`` -- the row's own canonical realpath -- so a row
    converted through this composed backfill participates in
    :func:`durable_live_worktree_identity_matches_in`'s indexed lookup
    exactly like a row written directly through a live write boundary.

    INFRA-371 correction 34c0d70b (Sol packet 1, critical): that key and
    the identity used to come from TWO observations (``worktree_
    identity_or_legacy``'s own, then a second ``_resolve_checkout_path``
    + ``os.path.realpath``). Both now come from the ONE
    :class:`LegacyRowResolution` :func:`resolve_legacy_row_checkout_in`
    returns, and an existing checkout's resolution is revalidated
    (:func:`revalidate_resolved_checkout`) immediately before the CAS --
    a retarget/rename/marker change in between raises
    :class:`CheckoutMoved` out of the caller's own transaction, which
    rolls back with zero writes. Sol packet 5: an existing checkout
    whose identity fails operationally raises
    :class:`WorktreeIdentityOperationalRefusal` the same way (the row
    stays NULL for retry) rather than being stamped ``wt:legacy``."""

    written = 0
    lease_sql = (
        "SELECT lease_id, path FROM worktree_leases "
        "WHERE project_key = ? AND worktree_identity IS NULL "
        "AND state != 'reclaimed'"
    )
    lease_params: tuple = (project_key,)
    if limit is not None:
        lease_sql += " LIMIT ?"
        lease_params = (project_key, limit)
    lease_rows = connection.execute(lease_sql, lease_params).fetchall()
    for row in lease_rows:
        lease_id = str(row["lease_id"])
        raw_path = str(row["path"])
        resolution = resolve_legacy_row_checkout_in(
            connection, project_key, raw_path, lease_id
        )
        if resolution.resolved is not None:
            revalidate_resolved_checkout(resolution.resolved)
        cursor = connection.execute(
            "UPDATE worktree_leases SET worktree_identity = ?, "
            "checkout_key = ? WHERE lease_id = ? AND worktree_identity IS NULL",
            (resolution.identity, resolution.checkout_key, lease_id),
        )
        written += int(cursor.rowcount)
        if cursor.rowcount and resolution.reconciled_from:
            _append_identity_reseeded(
                connection,
                event_type="worktree.identity_reseeded",
                aggregate_type="worktree_lease",
                aggregate_id=lease_id,
                path=raw_path,
                identity=resolution.identity,
                sources=resolution.reconciled_from,
            )
    packet_state_placeholders = ",".join("?" * len(NON_TERMINAL_PACKET_STATES))
    packet_sql = (
        "SELECT packet_id, worktree FROM subagent_packets "
        "WHERE project_key = ? AND worktree_identity IS NULL "
        f"AND state IN ({packet_state_placeholders})"
    )
    packet_params: tuple = (project_key, *NON_TERMINAL_PACKET_STATES)
    if limit is not None:
        packet_sql += " LIMIT ?"
        packet_params = (*packet_params, limit)
    packet_rows = connection.execute(packet_sql, packet_params).fetchall()
    for row in packet_rows:
        packet_id = str(row["packet_id"])
        raw_worktree = str(row["worktree"])
        resolution = resolve_legacy_row_checkout_in(
            connection, project_key, raw_worktree, packet_id
        )
        if resolution.resolved is not None:
            revalidate_resolved_checkout(resolution.resolved)
        cursor = connection.execute(
            "UPDATE subagent_packets SET worktree_identity = ?, "
            "checkout_key = ? WHERE packet_id = ? AND worktree_identity IS NULL",
            (resolution.identity, resolution.checkout_key, packet_id),
        )
        written += int(cursor.rowcount)
        if cursor.rowcount and resolution.reconciled_from:
            _append_identity_reseeded(
                connection,
                event_type="subagent_packet.identity_reseeded",
                aggregate_type="subagent_packet",
                aggregate_id=packet_id,
                path=raw_worktree,
                identity=resolution.identity,
                sources=resolution.reconciled_from,
            )
    return written


def _connection_in_transaction(reader) -> bool:
    """Whether ``reader`` -- a :class:`~hermes_orchestrator.db.Database`
    or a bare ``sqlite3.Connection`` -- currently sits inside an open
    transaction (a ``BEGIN``/``BEGIN IMMEDIATE`` or, in SQLite, a
    ``SAVEPOINT`` taken while none was open). Used exclusively to decide
    whether composing a write here would nest a second ``BEGIN`` on top
    of a caller's own boundary (correction 18656c91 P2)."""

    connection = getattr(reader, "_connection", reader)
    return bool(getattr(connection, "in_transaction", False))


def backfill_worktree_identities(
    database, project_key: str, *, limit: int | None = _HOT_PATH_BACKFILL_BATCH
) -> int:
    """:func:`backfill_worktree_identities_in` for a caller that may or
    may not already own an open transaction.

    Correction 18656c91 P2: a caller whose connection is ALREADY inside
    an open transaction or savepoint (:func:`_connection_in_transaction`)
    -- a bare ``sqlite3.Connection`` a write boundary handed straight
    through, or a full ``Database`` whose own ``BEGIN``/``SAVEPOINT`` a
    graph read already issued -- gets the backfill composed directly on
    THAT connection: never a second, nested ``BEGIN``, which SQLite
    refuses outright. Only when ``database`` is a ``Database`` with NO
    transaction open yet does this take its own short ``BEGIN
    IMMEDIATE``, after first peeking (no write lock) for any NULL row of
    ``project_key`` -- a reader that finds nothing to backfill therefore
    takes no write lock at all. A graph READ never reaches this function
    at all any more (see ``project_work_graph.build_graph``): backfill is
    now exclusively a write-boundary or explicit-repair concern."""

    if _connection_in_transaction(database):
        return backfill_worktree_identities_in(database, project_key, limit=limit)
    transaction = getattr(database, "transaction", None)
    if transaction is None:
        return backfill_worktree_identities_in(database, project_key, limit=limit)
    pending = database.execute(
        "SELECT 1 FROM worktree_leases "
        "WHERE project_key = ? AND worktree_identity IS NULL LIMIT 1",
        (project_key,),
    ).fetchone()
    if pending is None:
        pending = database.execute(
            "SELECT 1 FROM subagent_packets "
            "WHERE project_key = ? AND worktree_identity IS NULL "
            "AND worktree IS NOT NULL LIMIT 1",
            (project_key,),
        ).fetchone()
    if pending is None:
        return 0
    with transaction() as connection:
        return backfill_worktree_identities_in(connection, project_key, limit=limit)


def _historical_identities_for_path(
    connection, project_key: str, path: str
) -> set[str]:
    """Every DISTINCT ``worktree_identity`` EVER recorded -- live or
    terminal -- for a ``worktree_leases``/``subagent_packets`` row of
    ``project_key`` whose stored path/worktree TEXT equals ``path``
    exactly (finding 3, pre-submission critique correction 18656c91).

    Deliberately UNLIKE :class:`WorktreeClaimResolver`'s LIVE-only
    evidence, which is the right rule for an ordinary READ that only
    needs a currently valid answer: a ONE-TIME, IRREVERSIBLE conversion
    of a legacy ``claims_json`` entry must also count a now-terminal
    row's identity, because path TEXT can be reused -- a lease is
    reclaimed and a DIFFERENT issue later registers a new lease at the
    identical path -- and treating that reuse as a fresh, unambiguous
    match would durably misattribute a stale claim to the wrong
    physical checkout forever. Two or more distinct identities ever
    seen for this exact path text makes it unprovable; so does none."""

    identities: set[str] = set()
    for row in connection.execute(
        "SELECT worktree_identity FROM worktree_leases "
        "WHERE project_key = ? AND path = ? AND worktree_identity IS NOT NULL",
        (project_key, path),
    ).fetchall():
        identities.add(str(row["worktree_identity"]))
    for row in connection.execute(
        "SELECT worktree_identity FROM subagent_packets "
        "WHERE project_key = ? AND worktree = ? AND worktree_identity IS NOT NULL",
        (project_key, path),
    ).fetchall():
        identities.add(str(row["worktree_identity"]))
    return identities


def _is_pending_worktree_claim(claim: object) -> bool:
    """Whether ``claim`` is a shape :func:`_convert_legacy_claims_json`
    ever rewrites: a string that starts with the raw ``worktree:``
    compatibility prefix (:data:`_WORKTREE_CLAIM_PREFIX`), case-
    sensitively -- SQLite's ``LIKE`` is ASCII case-insensitive, but a
    Python ``str.startswith`` never is, and this is the exact test every
    writer below and the migration 0123 backfill's own SQL predicate
    must agree on (INFRA-371 correction 4bb79c5b P3).

    Correction 3f756037 (P4): an issue-shaped remainder
    (``worktree:<ISSUE-ID>``) counts as pending TOO -- it is no longer
    excluded. It IS resolved correctly at READ time either way
    (:func:`typed_claim` handles both the raw and the typed spelling
    transparently), but :func:`_convert_legacy_claims_json` still
    durably REWRITES it to ``wt:issue:<ISSUE-ID>`` (its own docstring:
    "MUST also count as a conversion"), and the prior exclusion here
    meant this column -- and the migration 0123 backfill computing it
    for existing rows -- never counted such a row pending in the first
    place: the standalone repair's own batch select (``WHERE
    claims_worktree_pending = 1``) never even saw it, so ``work-graph
    repair-worktree-identities`` reported ``converted=0``/``remaining=0``
    while the row's claims_json stayed raw ``worktree:`` text forever --
    a false completion through the CLI, not a correct exemption. Every
    raw ``worktree:`` remainder, issue-shaped or not, is therefore
    pending until :func:`_convert_legacy_claims_json` actually rewrites
    it."""

    return isinstance(claim, str) and claim.startswith(_WORKTREE_CLAIM_PREFIX)


def claims_worktree_pending(claims: str | Sequence[object] | None) -> int:
    """The exact ``claims_worktree_pending`` value (0 or 1) a
    ``claims_json`` write must store in the SAME statement as the write
    itself (INFRA-371 correction 4bb79c5b P2/P3) -- STORED, never a
    generated column SQLite recomputes on its own, so every writer
    (``project_work_graph.upsert_node_in``, :func:`bind_node_in`'s own
    upsert AND its terminal-binding claims release,
    :func:`transfer_resources_in`'s two binding writes, and this
    module's own :func:`repair_worktree_identities` third batch) calls
    this alongside its own ``claims_json`` encoding, never leaving the
    two to drift apart.

    Accepts either the already-loaded claims (a list/tuple/set a caller
    already has in hand -- the common case, since every writer above
    already holds one before encoding it to JSON) or a raw
    ``claims_json`` TEXT blob (parsed here for a caller, like the
    repair batch, that only has the stored text). Malformed or
    non-array JSON is treated as holding nothing pending, matching
    ``json.loads(... or "[]")``'s own empty-array default elsewhere in
    this module."""

    if claims is None:
        return 0
    if isinstance(claims, str):
        try:
            items = json.loads(claims or "[]")
        except (TypeError, ValueError):
            return 0
    else:
        items = claims
    if not isinstance(items, (list, tuple, set, frozenset)):
        return 0
    return 1 if any(_is_pending_worktree_claim(claim) for claim in items) else 0


def _convert_legacy_path_claim(
    connection, project_key: str, raw_path: str, row_id: str
) -> str:
    """The one-time conversion outcome (finding 3) for a raw
    ``worktree:<raw_path>`` claim: the UNIQUE historical identity for
    that exact path text (:func:`_historical_identities_for_path`) when
    there is exactly one, else the typed, fundamentally unprovable
    ``wt:legacy:<row_id>`` -- durable and never re-derived, exactly like
    :func:`worktree_identity_or_legacy`'s own backfill rule."""

    identities = _historical_identities_for_path(connection, project_key, raw_path)
    if len(identities) == 1:
        return next(iter(identities))
    return format_legacy_worktree_identity(row_id)


def _convert_legacy_claims_json(
    connection, project_key: str, row_id: str, claims_json_text: str
) -> str | None:
    """Rewrite every raw ``worktree:<...>`` entry in ``claims_json_text``
    to its typed form: a raw issue-shaped marker (``worktree:<ISSUE-ID>``)
    becomes ``wt:issue:<ISSUE-ID>`` by shape alone
    (:func:`typed_claim`), and a raw path (``worktree:<path>``) becomes
    its resolved identity (:func:`_convert_legacy_path_claim`); every
    other entry (already typed, or a non-``worktree:`` claim) is kept
    BYTE FOR BYTE. Returns the new JSON text, or ``None`` when nothing
    in this row's claims needed conversion at all.

    An issue-shaped marker MUST also count as a conversion (``changed``
    below) even though :func:`typed_claim` handles both spellings
    transparently at read time: leaving it as raw ``worktree:`` text
    forever would keep tripping the ``claims_worktree_pending`` batch
    predicate (:func:`repair_worktree_identities`) for a row that has
    nothing left a path lookup could ever resolve, so the batch would
    never converge to zero for it."""

    claims = json.loads(claims_json_text or "[]")
    changed = False
    converted: list[str] = []
    for claim in claims:
        if isinstance(claim, str) and claim.startswith(_WORKTREE_CLAIM_PREFIX):
            raw = claim[len(_WORKTREE_CLAIM_PREFIX) :]
            if _ISSUE_KEY_RE.match(raw):
                converted.append(format_issue_worktree_identity(raw))
            else:
                converted.append(
                    _convert_legacy_path_claim(connection, project_key, raw, row_id)
                )
            changed = True
            continue
        converted.append(claim)
    if not changed:
        return None
    return json.dumps(converted, separators=(",", ":"))


def repair_worktree_identities(
    database, *, batch_size: int = 25, project_key: str | None = None
) -> dict:
    """Explicit, standalone maintenance operation (correction 18656c91
    P2/P3): drains the ``worktree_identity IS NULL`` backlog across
    ``worktree_leases``/``subagent_packets`` -- every project, or only
    ``project_key`` when given -- in fixed-size batches of at most
    ``batch_size`` rows PER TABLE, one bounded ``BEGIN IMMEDIATE`` per
    call. Never a side effect of a read, and never composed inline on a
    dispatch caller's own transaction -- an operator (or the ``work-graph
    repair-worktree-identities`` CLI wiring) calls this repeatedly until
    ``remaining`` reaches zero.

    Durable, crash-safe progress needs no separate ledger: each row's
    OWN ``worktree_identity IS NULL`` predicate is the resumption marker.
    A crash between two calls loses nothing -- every row this call
    already committed is no longer NULL, so the next call's ``SELECT ...
    LIMIT`` naturally excludes it and never re-scans or reprocesses it;
    a row this call had not yet reached is simply picked up next time.
    Ordered by primary key so repeated calls sweep forward deterministically
    rather than skipping around under concurrent writers.

    Finding 2 (pre-submission critique, correction 18656c91): this
    operation's bound was ROW COUNT, not TIME -- each row's
    ``compute_worktree_identity`` call may run ``git rev-parse`` for up
    to ``_GIT_IDENTITY_TIMEOUT`` seconds, and a whole batch of those used
    to run INSIDE this call's own ``BEGIN IMMEDIATE``, holding the write
    lock for the batch's entire git wall-clock time. Every identity for
    the batch is now computed FIRST, in autocommit (no lock held at
    all -- a peek read, then git, entirely outside any transaction); the
    write lock is taken only afterward, for the CAS updates and the
    remaining-count reads, which never touch the filesystem and so are
    fast regardless of batch size.

    Finding 8: a reclaimed lease or a terminal
    (failed/rejected/accepted) packet is durably settled -- no later
    consumer ever reads its identity again -- so both the conversion and
    the remaining count skip it, in exact sync with migration 0123's
    partial indexes and with :data:`NON_TERMINAL_PACKET_STATES`.

    Finding 3: a THIRD batch, over EVERY ``work_nodes``/
    ``work_node_bindings`` row whose ``claims_json`` still holds a raw
    ``worktree:`` entry -- issue-shaped or not (correction 3f756037 P4:
    both count pending) -- the pre-0120 storage form -- converts each
    such entry EXACTLY ONCE and durably
    (:func:`_convert_legacy_claims_json`/:func:`_convert_legacy_path_claim`),
    compare-and-set on the row's own EXACT prior ``claims_json`` text
    (never a revision alone, which a legacy row predating :func:
    `bind_node_in`'s own CAS may not meaningfully carry), bumping
    ``work_node_bindings.revision`` the way :func:`transfer_resources_in`
    does for any other durable claims rewrite. Progress is durable the
    same way as the other two batches: a row whose claims no longer
    contain any raw ``worktree:`` text is never selected again.

    Correction 1b5bd510 (P2): this batch is no longer scoped to a live
    ``state`` (previously ``NOT IN ('done', 'cancelled')``). A
    terminal node's claims are never read by anything live again, so
    converting them is inert -- but SKIPPING them, as the prior
    implementation did, left them permanently matching the pending
    predicate with no path to ever leave it: as more nodes reached a
    terminal state while still holding an unconverted raw claim, every
    future call's candidate set (and the temp sort SQLite needed to
    honor ``ORDER BY node_id`` over it) grew without bound, however
    small ``batch_size`` was. Converting terminal rows too RETIRES them
    from the pending projection the same way a live conversion does, so
    the backlog this batch draws from is exactly the fixed set of
    still-unconverted pre-0120 rows, never one that grows as history
    accumulates. ``work_node_bindings`` has no ``state`` column of its
    own to filter on regardless (the repair's old predicate joined onto
    ``work_nodes.state``, which a generated column on the OTHER table
    cannot see), so this also removes the one predicate migration
    0120's generated column could never have indexed for that table.

    Correction 1b5bd510 (P2): the candidate LIKE predicate itself is
    anchored on the claims_json ELEMENT boundary (migration 0123's
    ``claims_worktree_pending`` now tests ``'%"worktree:%'``, not the
    bare ``'%worktree:%'``), so a claim whose VALUE merely CONTAINS the
    text ``worktree:`` in its middle (e.g. a file claim named
    ``file:src/worktree:adapter.py``) is never selected, counted, or
    misclassified as convertible -- only a claims_json array element
    that actually STARTS with ``worktree:`` (the one shape
    :func:`_convert_legacy_claims_json` ever rewrites) matches.

    Correction 97071647 (P3): the third batch's candidate rows are
    selected through ``claims_worktree_pending`` -- a VIRTUAL generated
    column (migration 0123) SQLite recomputes from ``claims_json``
    itself on every write, with no application code involved -- and its
    partial index (now keyed ``(claims_worktree_pending, node_id)`` so
    the index itself satisfies the batch's ``ORDER BY node_id`` and
    ``LIMIT`` without a temp B-tree sort over the whole pending set),
    instead of an unindexed ``claims_json LIKE '%worktree:%'`` scan: a
    batch call inspects at most ``batch_size`` pending rows regardless
    of how many converted rows the table also holds (proven with
    ``EXPLAIN QUERY PLAN`` in ``tests/test_graph_lifecycle.py``). Every
    ``remaining`` count below is also read AFTER the write lock is
    released, in autocommit, over the same indexed predicates the batch
    selects use -- never a whole-backlog ``COUNT`` held under this
    call's ``BEGIN IMMEDIATE``.

    Correction 4bb79c5b (P3): ``claims_worktree_pending`` is now a
    STORED, real column on both tables (migration 0123), not a VIRTUAL
    one SQLite recomputes on its own -- every writer of ``claims_json``
    (this function's own two conversions above, :func:`bind_node_in`'s
    upsert and its terminal-binding claims release, ``project_work_
    graph.upsert_node_in``, and :func:`transfer_resources_in`) computes
    it via :func:`claims_worktree_pending` in the SAME statement as its
    own ``claims_json`` write. This closes two failure modes the prior
    generated-column predicate (``claims_json LIKE '%"worktree:%'``)
    had: SQLite's ``LIKE`` is ASCII case-insensitive (so a claim like
    ``"WorkTree:/x"`` matched the predicate forever, even though
    :func:`_convert_legacy_claims_json`'s own case-sensitive
    ``str.startswith`` check never converts it -- an unfixable
    perpetual false positive), and the element-boundary anchor
    (``'%"worktree:%'``) itself matched an escaped quote INSIDE a valid
    claim's own value (``file:src/"worktree:adapter.py`` serializes as
    ``["file:src/\\"worktree:adapter.py"]"``, containing the literal
    text ``"worktree:`` even though no array element starts with it).
    :func:`claims_worktree_pending`/:func:`_is_pending_worktree_claim`
    test each DECODED array element directly (never the raw JSON TEXT),
    so neither false positive is reachable.

    Correction 4bb79c5b (P2): a project-scoped call's THIRD batch no
    longer risks walking another project's whole pending backlog under
    this call's own ``BEGIN IMMEDIATE``. ``work_nodes`` now has a
    dedicated partial index keyed ``(project_key, node_id) WHERE
    claims_worktree_pending = 1`` (migration 0123), so its scoped batch
    select and remaining count stay a direct index range scan.

    Correction 3f756037 (P3): that same correction's ``work_node_
    bindings`` fix (driving discovery from ``work_nodes``' plain
    project-ordered index, CROSS JOINed onto ``work_node_bindings``'
    own pending flag) still cost discovery work proportional to the
    target project's own NODE count, pending or not -- a project with a
    large but overwhelmingly non-pending node history still walked every
    one of its own nodes, in ``node_id`` order, until it found one whose
    binding was pending (or exhausted its own history with none).
    ``work_node_bindings`` now durably carries its own ``project_key``
    column, populated by every writer of its ``claims_json`` in the SAME
    statement (:func:`bind_node_in`'s own upsert AND its
    terminal-binding claims release, :func:`transfer_resources_in`'s two
    claims_json writes) and backfilled in migration 0123 from the
    owning ``work_nodes`` row, WITH a dedicated partial index keyed
    ``(project_key, node_id) WHERE claims_worktree_pending = 1`` --
    exactly mirroring ``work_nodes``' own. A project-scoped call's
    binding candidates are therefore discovered directly against THIS
    index (still outside the write lock, in autocommit, before
    ``binding_candidates`` below is used inside it), bounded by the
    target project's own PENDING binding count alone, never by its
    total node count or by another project's pending backlog. The
    GLOBAL (``project_key`` is ``None``) path is unchanged: ``work_node_
    bindings_worktree_pending_idx`` alone already bounds it to
    ``batch_size`` regardless of table size.
    """

    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    lease_filter = " AND project_key = ?" if project_key is not None else ""
    lease_params = (project_key,) if project_key is not None else ()
    packet_state_placeholders = ",".join("?" * len(NON_TERMINAL_PACKET_STATES))
    packet_filter = " AND project_key = ?" if project_key is not None else ""
    packet_params = (
        (*NON_TERMINAL_PACKET_STATES, project_key)
        if project_key is not None
        else tuple(NON_TERMINAL_PACKET_STATES)
    )
    node_filter = " AND project_key = ?" if project_key is not None else ""
    node_params = (project_key,) if project_key is not None else ()
    # Correction 4bb79c5b (P2): WITHOUT a fresh ``ANALYZE``, SQLite's
    # cost estimator has no ``sqlite_stat1`` data for either partial
    # index and can pick the WRONG one for a project-scoped call -- the
    # global ``(claims_worktree_pending, node_id)`` index, satisfying
    # ``ORDER BY node_id`` directly, over the project-keyed one, then
    # walking ``project_key`` as a residual filter over EVERY pending
    # row of every OTHER project sorted ahead of this project's own in
    # ``node_id`` order. This is exactly the unbounded-walk failure mode
    # this correction exists to close, so the index is pinned
    # explicitly with ``INDEXED BY`` rather than left to a heuristic
    # that a stats-free (or stats-stale) database can get wrong.
    node_index = (
        "work_nodes_worktree_pending_project_idx"
        if project_key is not None
        else "work_nodes_worktree_pending_idx"
    )

    def resolved_identity(
        row_project: str, raw_path: str, row_id: str
    ) -> tuple[LegacyRowResolution, str]:
        # INFRA-371 correction 34c0d70b (Sol packets 1 and 5): ONE
        # resolution per row -- identity, checkout_key and the
        # revalidation token from a single observation -- computed
        # lock-free here (finding 2) and revalidated under the write
        # lock below, immediately before the row's own CAS. An existing
        # checkout whose identity fails operationally raises
        # ``WorktreeIdentityOperationalRefusal`` out of this call before
        # any write lock is taken: the batch writes nothing, the row
        # stays NULL for retry, and the CLI reports the typed reason.
        return (
            resolve_legacy_row_checkout_in(database, row_project, raw_path, row_id),
            raw_path,
        )

    # Compute every identity for this batch BEFORE any write lock is
    # taken (finding 2): both selects run on the caller's connection in
    # autocommit, never inside a transaction. Each row's OWN
    # ``project_key`` is carried along so a global (no ``--project``)
    # repair anchors a relative stored path against THAT row's project
    # root, never a project_key from a different row in the same batch
    # (correction 97071647 P2).
    lease_rows = database.execute(
        "SELECT lease_id, project_key, path FROM worktree_leases "
        "WHERE worktree_identity IS NULL AND state != 'reclaimed'"
        + lease_filter
        + " ORDER BY lease_id LIMIT ?",
        (*lease_params, batch_size),
    ).fetchall()
    lease_identities = {
        str(row["lease_id"]): resolved_identity(
            str(row["project_key"]), str(row["path"]), str(row["lease_id"])
        )
        for row in lease_rows
    }
    packet_rows = database.execute(
        "SELECT packet_id, project_key, worktree FROM subagent_packets "
        f"WHERE worktree_identity IS NULL AND state IN ({packet_state_placeholders})"
        + packet_filter
        + " ORDER BY packet_id LIMIT ?",
        (*packet_params, batch_size),
    ).fetchall()
    packet_identities = {
        str(row["packet_id"]): resolved_identity(
            str(row["project_key"]),
            str(row["worktree"]),
            str(row["packet_id"]),
        )
        for row in packet_rows
    }

    # Correction 3f756037 (P3): ``work_node_bindings`` now durably
    # carries its own ``project_key`` column (migration 0123, populated
    # by every writer of its claims_json in the same statement) with a
    # dedicated partial index keyed ``(project_key, node_id) WHERE
    # claims_worktree_pending = 1`` -- so a project-scoped third batch's
    # candidates are discovered directly against THIS table's own
    # pending index, in autocommit (no write lock held), bounded by the
    # target project's own PENDING binding count alone. The prior design
    # (correction 4bb79c5b P2) drove this from a CROSS JOIN onto
    # ``work_nodes``' plain project-ordered index instead -- bounded by
    # the target project's own total NODE count, pending or not, which
    # still cost discovery work proportional to a large but
    # overwhelmingly non-pending node history. Only the candidate
    # node_ids are trusted from this read; the actual conversion
    # re-reads each row's CURRENT ``claims_json`` fresh, inside the
    # write lock below, immediately before its own compare-and-set. A
    # GLOBAL (``project_key`` is ``None``) call needs none of this:
    # ``work_node_bindings_worktree_pending_idx`` alone already bounds a
    # global batch to ``batch_size`` rows regardless of table size, so
    # it stays the single indexed SELECT taken INSIDE the write lock,
    # exactly as before.
    binding_candidates = (
        database.execute(
            "SELECT node_id, project_key FROM work_node_bindings "
            "INDEXED BY work_node_bindings_worktree_pending_project_idx "
            "WHERE project_key = ? AND claims_worktree_pending = 1 "
            "ORDER BY node_id LIMIT ?",
            (project_key, batch_size),
        ).fetchall()
        if project_key is not None
        else None
    )

    with database.transaction() as connection:
        leases_converted = 0
        for lease_id, (resolution, raw_path) in lease_identities.items():
            # Correction 34c0d70b (Sol packet 1): the lock-free
            # resolution above is re-proven HERE, under this call's own
            # write lock and immediately before the row's CAS -- a
            # concurrent retarget/rename/marker change since raises
            # ``CheckoutMoved`` and rolls this whole transaction back
            # with zero writes; the next call resolves afresh.
            if resolution.resolved is not None:
                revalidate_resolved_checkout(resolution.resolved)
            cursor = connection.execute(
                "UPDATE worktree_leases SET worktree_identity = ?, checkout_key = ? "
                "WHERE lease_id = ? AND worktree_identity IS NULL",
                (resolution.identity, resolution.checkout_key, lease_id),
            )
            leases_converted += int(cursor.rowcount)
            if cursor.rowcount and resolution.reconciled_from:
                _append_identity_reseeded(
                    connection,
                    event_type="worktree.identity_reseeded",
                    aggregate_type="worktree_lease",
                    aggregate_id=lease_id,
                    path=raw_path,
                    identity=resolution.identity,
                    sources=resolution.reconciled_from,
                )
        packets_converted = 0
        for packet_id, (resolution, raw_path) in packet_identities.items():
            if resolution.resolved is not None:
                revalidate_resolved_checkout(resolution.resolved)
            cursor = connection.execute(
                "UPDATE subagent_packets SET worktree_identity = ?, checkout_key = ? "
                "WHERE packet_id = ? AND worktree_identity IS NULL",
                (resolution.identity, resolution.checkout_key, packet_id),
            )
            packets_converted += int(cursor.rowcount)
            if cursor.rowcount and resolution.reconciled_from:
                _append_identity_reseeded(
                    connection,
                    event_type="subagent_packet.identity_reseeded",
                    aggregate_type="subagent_packet",
                    aggregate_id=packet_id,
                    path=raw_path,
                    identity=resolution.identity,
                    sources=resolution.reconciled_from,
                )

        # Finding 3: the third batch, converting raw legacy ``claims_json``
        # entries on EVERY matching ``work_nodes``/``work_node_bindings``
        # row -- correction 1b5bd510 (P2) drops the prior ``state NOT IN
        # ('done', 'cancelled')`` scope: a terminal node's raw claim is
        # never read live again, but leaving it unconverted left it
        # permanently in the pending projection with no way to leave,
        # which is exactly what let a growing terminal backlog inflate
        # every later call's candidate set without bound.
        node_rows = connection.execute(
            "SELECT node_id, project_key, claims_json FROM work_nodes "
            f"INDEXED BY {node_index} "
            "WHERE claims_worktree_pending = 1" + node_filter + " "
            "ORDER BY node_id LIMIT ?",
            (*node_params, batch_size),
        ).fetchall()
        nodes_converted = 0
        for row in node_rows:
            row_project = str(row["project_key"])
            prior_text = str(row["claims_json"])
            new_text = _convert_legacy_claims_json(
                connection, row_project, str(row["node_id"]), prior_text
            )
            if new_text is None:
                continue
            cursor = connection.execute(
                "UPDATE work_nodes SET claims_json = ?, "
                "claims_worktree_pending = 0 "
                "WHERE node_id = ? AND claims_json = ?",
                (new_text, str(row["node_id"]), prior_text),
            )
            nodes_converted += int(cursor.rowcount)

        bindings_converted = 0
        if project_key is None:
            binding_rows = connection.execute(
                "SELECT b.node_id AS node_id, n.project_key AS project_key, "
                "b.claims_json AS claims_json FROM work_node_bindings b "
                "JOIN work_nodes n USING(node_id) "
                "WHERE b.claims_worktree_pending = 1 "
                "ORDER BY b.node_id LIMIT ?",
                (batch_size,),
            ).fetchall()
            for row in binding_rows:
                row_project = str(row["project_key"])
                prior_text = str(row["claims_json"])
                new_text = _convert_legacy_claims_json(
                    connection, row_project, str(row["node_id"]), prior_text
                )
                if new_text is None:
                    continue
                cursor = connection.execute(
                    "UPDATE work_node_bindings SET claims_json = ?, "
                    "claims_worktree_pending = 0, revision = revision + 1 "
                    "WHERE node_id = ? AND claims_json = ?",
                    (new_text, str(row["node_id"]), prior_text),
                )
                bindings_converted += int(cursor.rowcount)
        else:
            # Correction 4bb79c5b (P2): re-read each discovered
            # candidate's CURRENT ``claims_json`` fresh, inside this
            # same write lock, right before converting it -- never
            # trusting the autocommit snapshot read a moment earlier
            # outside the lock. A row already converted (or no longer
            # pending) by the time the lock is held is simply skipped
            # here: the CAS below would refuse a stale write anyway, but
            # re-checking ``claims_worktree_pending = 1`` fresh also
            # avoids running the conversion/lookup logic on a row that
            # no longer needs it at all.
            for candidate in binding_candidates:
                node_id = str(candidate["node_id"])
                row_project = str(candidate["project_key"])
                fresh = connection.execute(
                    "SELECT claims_json FROM work_node_bindings "
                    "WHERE node_id = ? AND claims_worktree_pending = 1",
                    (node_id,),
                ).fetchone()
                if fresh is None:
                    continue
                prior_text = str(fresh["claims_json"])
                new_text = _convert_legacy_claims_json(
                    connection, row_project, node_id, prior_text
                )
                if new_text is None:
                    continue
                cursor = connection.execute(
                    "UPDATE work_node_bindings SET claims_json = ?, "
                    "claims_worktree_pending = 0, revision = revision + 1 "
                    "WHERE node_id = ? AND claims_json = ?",
                    (new_text, node_id, prior_text),
                )
                bindings_converted += int(cursor.rowcount)

    # Correction 97071647 (P3): read after the transaction above has
    # committed and released its write lock -- an index range scan over
    # the identical predicates the batch selects use, never a
    # whole-backlog scan held under the write lock.
    remaining_leases = database.execute(
        "SELECT COUNT(*) FROM worktree_leases "
        "WHERE worktree_identity IS NULL AND state != 'reclaimed'" + lease_filter,
        lease_params,
    ).fetchone()[0]
    remaining_packets = database.execute(
        "SELECT COUNT(*) FROM subagent_packets "
        "WHERE worktree_identity IS NULL "
        f"AND state IN ({packet_state_placeholders})" + packet_filter,
        packet_params,
    ).fetchone()[0]
    remaining_nodes = database.execute(
        "SELECT COUNT(*) FROM work_nodes "
        f"INDEXED BY {node_index} "
        "WHERE claims_worktree_pending = 1" + node_filter,
        node_params,
    ).fetchone()[0]
    # Correction 3f756037 (P3): the project-scoped count is driven from
    # ``work_node_bindings``' own project-keyed partial index directly,
    # for the identical reason the batch select above is -- never a
    # residual filter over the WHOLE bindings pending backlog, and never
    # bounded by the target project's own total node count either.
    remaining_bindings = (
        database.execute(
            "SELECT COUNT(*) FROM work_node_bindings "
            "WHERE claims_worktree_pending = 1"
        ).fetchone()[0]
        if project_key is None
        else database.execute(
            "SELECT COUNT(*) FROM work_node_bindings "
            "INDEXED BY work_node_bindings_worktree_pending_project_idx "
            "WHERE project_key = ? AND claims_worktree_pending = 1",
            (project_key,),
        ).fetchone()[0]
    )
    return {
        "leases_converted": leases_converted,
        "packets_converted": packets_converted,
        "nodes_converted": nodes_converted,
        "bindings_converted": bindings_converted,
        "remaining": (
            int(remaining_leases)
            + int(remaining_packets)
            + int(remaining_nodes)
            + int(remaining_bindings)
        ),
    }


def typed_claim(claim: str) -> str:
    """The one spelling every typed comparison uses for a claim that
    needs no row lookup: a raw ``worktree:<ISSUE-ID>`` synthetic marker
    becomes ``wt:issue:<ISSUE-ID>``; everything else (a typed ``wt:``
    identity, a raw ``worktree:<path>`` still awaiting
    :class:`WorktreeClaimResolver`, a ``file:`` entry, any other
    resource) is returned unchanged. Never touches the filesystem."""

    if claim.startswith(_WORKTREE_CLAIM_PREFIX):
        raw = claim[len(_WORKTREE_CLAIM_PREFIX) :]
        if _ISSUE_KEY_RE.match(raw):
            return format_issue_worktree_identity(raw)
    return claim


class WorktreeClaimResolver:
    """Resolves ``claims_json`` entries of ONE project to typed worktree
    identities, from the project's LIVE ``worktree_leases``/
    ``subagent_packets`` rows alone (run
    :func:`backfill_worktree_identities_in` first so none is NULL) --
    never from the filesystem.

    Correction 97071647 (P2): :meth:`resolve` (and :meth:`resolve_all`,
    used by every READ-side ownership decision -- ``build_graph``,
    ``scheduler.select_dispatch``, ``PacketAdmission``, bind renewal and
    resource transfer's comparisons against an EXISTING, already-stored
    claim) NEVER consults live lease/packet evidence at all for a raw,
    still-unconverted ``worktree:<path>`` entry: it resolves
    unconditionally to ``wt:legacy:<row_id>``, the typed, fundamentally
    unprovable identity every equality-requiring comparison then refuses
    on. This is deliberate and unconditional, not merely the ambiguous-
    or-no-match case: the prior "resolve against whichever lease/packet
    rows happen to be live right now" rule let an UNCHANGED stored claim
    silently retarget from one physical checkout to a completely
    different one merely because the original lease was reclaimed and a
    new, unrelated lease later registered at the identical path text --
    a live-evidence lookup recomputed fresh on every read can never
    prevent that, however carefully it tracks ambiguity, because
    "ambiguous" and "provable" both depend on which rows happen to be
    live AT READ TIME. The only way a raw claim ever becomes anything
    other than ``wt:legacy:`` is the ONE-TIME, IRREVERSIBLE durable
    conversion (:func:`_convert_legacy_claims_json`/
    :func:`_convert_legacy_path_claim`, run by
    :func:`repair_worktree_identities` or composed at a write boundary
    that touches the row) that rewrites the row's OWN ``claims_json`` to
    a typed identity using the row's FULL historical evidence (live OR
    terminal, :func:`_historical_identities_for_path`) -- never a live-
    only snapshot -- and only when that history uniquely names one
    checkout. Once a claim IS already a typed identity (any ``wt:``
    prefix, including a durably converted ``wt:legacy:``), :meth:`resolve`
    never touches any lookup at all -- see its early return below -- so
    a row converted once, whether to a real identity or to a legacy
    marker, is never re-derived on a later read.

    The WRITE side (:meth:`resolve_for_write`) is different in kind, not
    merely stricter: it resolves a claim a caller is declaring RIGHT NOW
    for a NEW write (a fresh ``bind_node``/``upsert_node``/
    ``transfer_resources`` claim, never an already-stored historical
    entry), so proving it against CURRENT live evidence is the correct,
    intended behavior -- there is nothing to "retarget" since nothing
    was durably stored yet. It resolves to the stored identity of the
    lease or packet whose stored path TEXT equals ``<path>`` exactly,
    ONLY when exactly ONE live row (a non-``reclaimed`` lease, or a
    :data:`NON_TERMINAL_PACKET_STATES` packet) matches that text with a
    stored identity -- a terminal (reclaimed/settled) row is never
    consulted at all, and TWO live rows sharing the identical path text
    under DIFFERENT identities leave that path AMBIGUOUS rather than
    silently picking one arbitrarily. Either way -- no match, or an
    ambiguous match -- :meth:`resolve_for_write` raises
    :class:`WorktreeIdentityUnprovable` so the caller refuses typed with
    zero writes: a raw path that names no UNIQUELY provable checkout is
    never durably stored. A raw ``worktree:<ISSUE-ID>`` marker is typed
    by shape alone (:func:`typed_claim`) on BOTH sides and never enters
    the path lookup.

    A RELATIVE raw path (``not os.path.isabs``) the write side is
    proving is additionally tried, when the exact text finds nothing,
    joined (pure string join -- never touching the filesystem or the
    process's current working directory) onto the project's own durable
    repository root (:func:`_project_repo_root`, ``project_teams.
    repo_path`` for its live team). No repo root recorded -> that
    fallback is simply unavailable, same as no match.
    """

    def __init__(
        self, connection, project_key: str, *, repo_root: str | None = None
    ) -> None:
        # ``None`` here means "no repo root recorded"; a caller may pass
        # one explicitly (tests, or a caller that already resolved it)
        # to skip the extra query.
        self._repo_root = (
            repo_root
            if repo_root is not None
            else _project_repo_root(connection, project_key)
        )
        self._by_path: dict[str, str] = {}
        self._ambiguous: set[str] = set()
        for row in connection.execute(
            "SELECT path, worktree_identity FROM worktree_leases "
            "WHERE project_key = ? AND worktree_identity IS NOT NULL "
            "AND state != 'reclaimed'",
            (project_key,),
        ).fetchall():
            self._record_evidence(str(row["path"]), str(row["worktree_identity"]))
        packet_state_placeholders = ",".join("?" * len(NON_TERMINAL_PACKET_STATES))
        for row in connection.execute(
            "SELECT worktree, worktree_identity FROM subagent_packets "
            "WHERE project_key = ? AND worktree_identity IS NOT NULL "
            f"AND state IN ({packet_state_placeholders})",
            (project_key, *NON_TERMINAL_PACKET_STATES),
        ).fetchall():
            self._record_evidence(str(row["worktree"]), str(row["worktree_identity"]))

    def _record_evidence(self, path: str, identity: str) -> None:
        """Record ``path -> identity`` LIVE evidence, tracking ambiguity
        (correction 18656c91 P1) instead of picking a winner: a path
        already proven ambiguous stays ambiguous; a path seen with a
        DIFFERENT identity than previously recorded becomes ambiguous
        (and is dropped from :attr:`_by_path` -- an ambiguous path proves
        nothing); the identical identity seen twice (e.g. a lease and a
        packet legitimately sharing one checkout) is simply confirmed,
        not a conflict."""

        if path in self._ambiguous:
            return
        existing = self._by_path.get(path)
        if existing is None:
            self._by_path[path] = identity
        elif existing != identity:
            del self._by_path[path]
            self._ambiguous.add(path)

    def _lookup_path(self, raw_path: str) -> str | None:
        found = self._by_path.get(raw_path)
        if found is not None:
            return found
        if raw_path in self._ambiguous:
            return None
        if not os.path.isabs(raw_path) and self._repo_root:
            resolved = os.path.normpath(os.path.join(self._repo_root, raw_path))
            found = self._by_path.get(resolved)
            if found is not None:
                return found
        return None

    def resolve(self, claim: str, *, row_id: str) -> str:
        """Read-side resolution for an EXISTING, already-stored claim;
        never raises, never touches disk, never consults live lease/
        packet evidence for a raw path (correction 97071647 P2 -- see
        this class's own docstring for why: a live lookup recomputed on
        every read can retarget an unchanged stored claim as evidence
        churns, which this method must never do)."""

        typed = typed_claim(claim)
        if not typed.startswith(_WORKTREE_CLAIM_PREFIX):
            return typed
        return format_legacy_worktree_identity(row_id)

    def resolve_all(self, claims: Sequence[str], *, row_id: str) -> list[str]:
        return [self.resolve(claim, row_id=row_id) for claim in claims]

    def resolve_for_write(self, claim: str, *, row_id: str) -> str:
        """Write-side resolution for a claim being declared NOW, for a
        NEW write -- proven against CURRENT live evidence (never a
        historical/terminal row), since nothing was durably stored yet
        for this exact declaration. A raw path that names no uniquely
        provable live checkout raises :class:`WorktreeIdentityUnprovable`
        so the caller refuses typed with zero writes rather than durably
        storing an identity nothing can ever compare. Deliberately NOT
        implemented in terms of :meth:`resolve`, which never performs
        this live lookup at all."""

        typed = typed_claim(claim)
        if not typed.startswith(_WORKTREE_CLAIM_PREFIX):
            return typed
        raw_path = typed[len(_WORKTREE_CLAIM_PREFIX) :]
        found = self._lookup_path(raw_path)
        if found is not None:
            return found
        raise WorktreeIdentityUnprovable(
            f"{claim!r} names no lease or packet whose stored path matches "
            "it exactly, or only one whose own identity is unprovable; "
            "declare the typed wt:phys identity, or the exact stored path "
            "of a provable live lease or packet"
        )

    def resolve_all_for_write(
        self, claims: Sequence[str], *, row_id: str
    ) -> list[str]:
        return [self.resolve_for_write(claim, row_id=row_id) for claim in claims]


def exclusive_claim_overlap(
    declared: Sequence[str] | set[str], others: Sequence[str] | set[str]
) -> set[str]:
    """The ONE comparison every exclusive-claim conflict site uses (bind
    renewal, resource transfer, ``build_graph``'s packet/cross-executor/
    claim conflict finders, ``select_dispatch``): the set of typed
    claims ``declared`` shares with ``others``, by exact typed-identity
    membership -- no path normalization, no filesystem.

    Raises :class:`WorktreeIdentityUnprovable` instead of answering
    whenever the answer would rest on a ``wt:legacy:`` identity: one in
    ``declared`` itself (an unprovable claim can never be proven free),
    or -- when ``declared`` carries any worktree identity at all -- one
    in ``others`` (an unprovable holder can never be proven distinct
    from it). ``declared`` with no worktree claim never needs a
    worktree equality decision, so a legacy holder elsewhere does not
    affect it.
    """

    declared_set = {typed_claim(claim) for claim in declared}
    others_set = {typed_claim(claim) for claim in others}
    own_legacy = sorted(
        claim
        for claim in declared_set
        if claim.startswith(WORKTREE_IDENTITY_LEGACY_PREFIX)
    )
    if own_legacy:
        raise WorktreeIdentityUnprovable(
            f"declared claim(s) {own_legacy!r} carry an unprovable legacy "
            "worktree identity"
        )
    if any(is_worktree_claim(claim) for claim in declared_set):
        other_legacy = sorted(
            claim
            for claim in others_set
            if claim.startswith(WORKTREE_IDENTITY_LEGACY_PREFIX)
        )
        if other_legacy:
            raise WorktreeIdentityUnprovable(
                f"held claim(s) {other_legacy!r} carry an unprovable legacy "
                "worktree identity; no worktree claim can be proven distinct "
                "from them"
            )
    return declared_set & others_set


#: 40 lowercase hex characters -- a git tree object id, exactly as
#: ``git rev-parse HEAD^{tree}`` prints it (see ``verifier._context``). The
#: same shape also validates ``candidate_sha`` (``git rev-parse HEAD``,
#: INFRA-339 packet 3) -- a git commit object id is the identical 40-hex
#: format, so no separate pattern is needed.
_TREE_HASH_RE = re.compile(r"[0-9a-f]{40}")

#: 64 lowercase hex characters -- a sha256 hexdigest, exactly as
#: ``verifier._dependency_hash`` and a dirty ``verifier._context`` produce
#: (see ``dirty_patch_hash``'s own empty-string clean-tree exception below).
_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")

#: ``(receipt_id, gate_id) -> bool`` -- proves ``receipt_id`` is THIS
#: runner's own attested green receipt for ``gate_id`` (INFRA-339 packet
#: 3), via :meth:`hermes_orchestrator.verifier.Verifier.validate_attested`.
#: Injectable on ``reconcile_in``/``tick``/``drift_report`` so a caller
#: that already holds a ``Verifier`` (e.g. ``Verifier.run_verified`` itself,
#: validating the receipt it just signed) never rebuilds one, and so tests
#: can substitute a fake without a real signing key or state directory.
ReceiptValidator = Callable[[str, str], bool]

#: Sol correction 9422976a: the stable, explicit reason reported for a
#: stored ``verification_receipt`` policy that predates schema 106
#: (migrations/0106_verification_receipt_candidate.sql added
#: ``candidate_sha`` only to ``verification_receipts``, never to a policy
#: already stored in ``work_node_bindings`` at schema 105) -- see
#: :class:`LegacyVerificationPolicy`.
LEGACY_VERIFICATION_REASON = (
    "binding renewal required: verification policy predates candidate "
    "identity (schema 106); rebind with candidate_sha"
)


class LegacyVerificationPolicy:
    """A stored ``verification_receipt`` completion policy recorded before
    schema 106 added ``candidate_sha`` (Sol correction 9422976a on
    INFRA-339 packet 3's own ``candidate_sha`` addition, evidenced by a
    disposable upgraded-schema diagnostic: a legacy binding built by
    removing only ``candidate_sha`` from an otherwise-complete
    ``completion_json`` made ``observe_binding`` raise ``KeyError:
    'candidate_sha'`` the first time ``drift_report``/``tick`` walked it).

    Such a policy's exact tested candidate commit was never recorded, so
    it can never be reconstructed after the fact -- there is no migration
    that safely fills it in. It therefore:

    * is never indexed for ``candidate_sha`` (or any of the other keys
      schema 106 assumes present) -- only ``gate_id`` and ``tree_hash``,
      which a schema-105 policy always has, are read off it;
    * can NEVER be satisfied by any receipt, including one recorded at
      the identical ``gate_id``/``tree_hash`` under a DIFFERENT
      ``candidate_sha`` -- exact-candidate completion is exactly what
      schema 106 exists to enforce, and a legacy row is not an exemption
      from it;
    * reports the single stable reason :data:`LEGACY_VERIFICATION_REASON`
      through the same "not satisfied" result shape every other
      completion policy already uses (the node stays planned/incomplete;
      no event is journaled from this alone).

    The only supported way out of this state is an explicit renewal: a
    fresh ``bind_node``/``bind_node_in`` call with a complete 8-key
    ``verification_receipt`` policy (``candidate_sha`` included) at the
    binding's current ``expected_revision`` -- never an automatic
    migration, since no exact candidate can be honestly recovered from a
    schema-105 row.
    """

    __slots__ = ("gate_id", "reason", "tree_hash")

    def __init__(self, gate_id: str, tree_hash: str) -> None:
        self.gate_id = gate_id
        self.tree_hash = tree_hash
        self.reason = LEGACY_VERIFICATION_REASON


def _verification_policy(policy: dict) -> dict | LegacyVerificationPolicy:
    """Parse a stored ``verification_receipt`` completion policy exactly
    once, so every read path that would otherwise index
    ``policy["candidate_sha"]`` -- ``observe_binding``, ``_evidence_event``,
    and transitively ``drift_report``, ``tick``'s sweep, and
    ``Verifier.run_verified``'s own restricted ``reconcile_in`` call --
    goes through this single recognition instead of indexing the field
    directly.

    A policy already carrying ``candidate_sha`` (every policy
    ``bind_node_in`` accepts from schema 106 onward always does; the
    8-key shape check there refuses a fresh bind without it) is returned
    unchanged. A policy stored before schema 106 -- ``candidate_sha`` is
    simply ABSENT from the key set, never merely an empty string, which
    ``bind_node_in``'s ``_TREE_HASH_RE`` check already refuses at bind
    time -- is recognized as legacy and returned as a
    :class:`LegacyVerificationPolicy` instead, so the missing key is never
    indexed and never crashes a restart or maintenance reconciliation.
    """
    if "candidate_sha" not in policy:
        return LegacyVerificationPolicy(policy["gate_id"], policy["tree_hash"])
    return policy


class _ExistingConnectionDatabase:
    """Adapts the CALLER's own open connection -- already inside its own
    transaction -- to the narrow read-only surface
    :class:`hermes_orchestrator.verifier.Verifier` needs (``execute``), so
    building the default validator never opens a second sqlite connection
    or nests a transaction on top of the caller's."""

    def __init__(self, connection) -> None:
        self._connection = connection

    def execute(self, sql, parameters=()):
        return self._connection.execute(sql, parameters)


def _state_dir_of(connection) -> Path | None:
    """The state directory of the OPEN connection's own main database
    file (``PRAGMA database_list``): the durable ``state.db`` always lives
    directly in the deployment's state directory, which is also where
    :class:`~hermes_orchestrator.verifier.Verifier` keeps its signing key.
    Deriving it here lets every caller that only holds the connection --
    the daemon maintenance tick, ``work-graph tick``/``drift``, and the
    completion barrier -- attest receipts without threading the directory
    through. An in-memory or unnamed database yields ``None`` (no key can
    exist for it), which keeps the fail-closed "cannot be attested" path.
    """

    try:
        for row in connection.execute("PRAGMA database_list").fetchall():
            if str(row[1]) != "main":
                continue
            file = str(row[2] or "")
            if not file:
                return None
            return Path(file).resolve().parent
    except Exception:
        return None
    return None


def _default_receipt_validator(
    connection, state_dir: Path | None
) -> ReceiptValidator | None:
    """The ``Verifier``-backed validator ``observe_binding``/
    ``reconcile_in``/``drift_report`` fall back to when no
    ``receipt_validator`` is injected -- or ``None`` when one cannot be
    built.

    ``state_dir`` is where :class:`hermes_orchestrator.verifier.Verifier`
    reads its signing key from (see ``Verifier._signing_key``); without it
    no signature can be recomputed, so NO receipt can be proven attested --
    there is no trust-it-anyway fallback. Returning ``None`` here, rather
    than a validator that always answers ``False``, keeps that distinction
    visible to the caller: a missing validator reports the specific reason
    "verification receipt cannot be attested", never conflated with
    "checked and it failed"."""

    if state_dir is None:
        state_dir = _state_dir_of(connection)
    if state_dir is None:
        return None
    database = _ExistingConnectionDatabase(connection)
    verifier = _verifier_module.Verifier(
        database, events=EventStore(database), state_dir=state_dir
    )

    def _validate(receipt_id: str, gate_id: str) -> bool:
        ok, _reason = verifier.validate_attested(receipt_id, gate_id=gate_id)
        return ok

    return _validate


def bind_node(
    database,
    *,
    node_id: str,
    execution_node: str,
    completion: dict,
    expected_revision: int,
    now: datetime,
) -> dict:
    """CAS a binding to an admitted issue in its own transaction.

    Standalone entry for work that is already admitted; the combined
    admission+binding path (``queue-add --roadmap-node``) composes
    :func:`bind_node_in` onto the admission's own transaction instead.

    Finding 4 (pre-submission critique, correction 18656c91): this used
    to pre-commit the project's pre-0116 lease/packet backfill in its
    OWN short ``BEGIN IMMEDIATE`` before this function's real
    transaction even opened -- a non-zero write on a refused bind.
    ``bind_node_in`` already composes the identical backfill
    (:data:`_COMPOSED_BACKFILL_LIMIT`-bounded) on ITS OWN transaction
    below, so a refusal now writes nothing at all, including to the
    identity columns.
    """
    with database.transaction() as connection:
        return bind_node_in(
            connection,
            node_id=node_id,
            execution_node=execution_node,
            completion=completion,
            expected_revision=expected_revision,
            now=now,
        )


def validate_completion_policy_in(
    connection, *, project_key: str, issue_id: str, policy: dict
) -> None:
    """The ONE completion-policy validator every graph binding authority
    enforces (INFRA-348, Sol correction 3bf22222 packet 2): exactly the
    supported ``manual`` (``{"kind": "manual"}`` and nothing else) or
    ``review_merged`` (exactly ``kind``, ``review_id``, ``reviewed_sha``,
    each a non-empty string) shapes, with ``review_merged``'s named
    review proved -- on THIS connection -- to belong to the exact
    ``project_key``/``issue_id`` and to name the exact ``reviewed_sha``.
    Used by both :func:`bind_node_in` (establishing a binding) and
    :func:`current_issue_binding_in` (a coordinator refresh's scope
    authority) -- there is no second, looser definition of a valid
    graph binding anywhere in this codebase.

    Raises ``ValueError`` on any violation, before any write. Never
    weakens ``bind_node_in``'s existing invariant -- this function IS
    that invariant, extracted so ``current_issue_binding_in`` enforces
    the identical rule rather than a parseable-JSON-object approximation
    of it.
    """
    if not isinstance(policy, dict):
        raise ValueError("completion policy must be a JSON object")
    kind = policy.get("kind")
    if kind == "manual":
        if set(policy) != {"kind"}:
            raise ValueError("manual policy accepts only kind")
    elif kind == "review_merged":
        if set(policy) != {"kind", "review_id", "reviewed_sha"} or not all(
            isinstance(policy.get(key), str) and policy[key].strip()
            for key in ("review_id", "reviewed_sha")
        ):
            raise ValueError("review_merged requires exact review_id and reviewed_sha")
        review = connection.execute(
            "SELECT * FROM reviews WHERE review_id=?", (policy["review_id"],)
        ).fetchone()
        if review is None or any(
            (
                review["issue_id"] != issue_id,
                review["project_key"] != project_key,
                review["reviewed_sha"] != policy["reviewed_sha"],
            )
        ):
            raise ValueError("review must match exact project, issue and reviewed SHA")
    else:
        raise ValueError("supported completion policies are manual and review_merged")


#: Holder-class refusal vocabulary (INFRA-371 correction 34c0d70b,
#: packets 2 and 4): WHICH kind of live holder already owns an exclusive
#: claim the caller is trying to take. ``worktree_held_by_lease`` is a
#: member of :data:`RESOURCE_TRANSFER_REASONS` (a transfer had no lease
#: check at all before this correction); ``worktree_held_by_binding`` /
#: ``worktree_held_by_packet`` are the ``code`` of
#: :class:`hermes_orchestrator.worktrees.WorktreeHeldRefusal` (lease
#: registration had no binding/packet check at all). :class:`Binding
#: ClaimOverlap` keeps its established ``claim_overlap_with_other_
#: binding`` reason for every holder kind (existing callers branch on
#: it) and reports the kind through ``holders`` instead.
WORKTREE_HELD_BY_BINDING = "worktree_held_by_binding"
WORKTREE_HELD_BY_LEASE = "worktree_held_by_lease"
WORKTREE_HELD_BY_PACKET = "worktree_held_by_packet"

#: The holder classes :func:`_exclusive_holders_in` knows, in the fixed
#: order its conflicts are reported.
EXCLUSIVE_HOLDER_KINDS = ("binding", "lease", "packet")


class ExclusiveHolderConflict(NamedTuple):
    """One live holder of an exclusive claim the caller tried to take
    (INFRA-371 correction 34c0d70b): ``kind`` is a member of
    :data:`EXCLUSIVE_HOLDER_KINDS`, ``holder_id`` its row id (a binding's
    ``node_id``, a lease's ``lease_id``, a packet's ``packet_id``),
    ``issue_id`` the issue that holder executes for (``None`` for a
    non-issue binding) and ``claims`` the TYPED claims of the caller's
    own set this holder also holds, sorted."""

    kind: str
    holder_id: str
    issue_id: str | None
    claims: tuple[str, ...]


def _binding_holder_rows_in(connection, project_key: str, *, except_node_ids=()):
    """ONE set-based SQL statement classifying every binding in
    ``project_key`` other than ``except_node_ids`` as ``terminal`` (1) or
    live (0) -- the identity-bound terminal classification of INFRA-377
    correction ee8375b7 packet 1, shared verbatim by every exclusive-
    holder decision (:func:`_exclusive_holders_in`) and by
    :func:`bind_node_in`'s terminal-holder release:

    * (a) ``execution_node`` is EXACTLY ``issue:<X>``, non-empty X;
    * (b) the joined ``work_nodes`` row has ``issue_id == X`` exactly
      (NULL, empty or a DIFFERENT issue stays live -- linkage must
      agree, never trusted from the stored ``execution_node`` alone);
    * (c) ``admitted_issues`` has a row for ``(project_key, X)`` whose
      state is in :data:`_TERMINAL_ISSUE_STATES` (no row at all is an
      ABSENCE of graph data, never proof of termination -- live).

    The claim-holding node's OWN ``work_nodes.state`` is deliberately
    irrelevant (never required, never sufficient alone). Packet 4 of
    that correction: exactly one statement regardless of how many
    bindings exist -- never a per-binding fan-out."""

    except_node_ids = tuple(except_node_ids)
    exclusion = (
        f"AND b.node_id NOT IN ({','.join('?' * len(except_node_ids))}) "
        if except_node_ids
        else ""
    )
    return connection.execute(
        "SELECT b.node_id AS other_node_id, b.execution_node, "
        "b.claims_json, b.revision AS other_revision, "
        "CASE WHEN substr(b.execution_node, 1, 6) = 'issue:' "
        "AND length(b.execution_node) > 6 "
        "AND n.issue_id = substr(b.execution_node, 7) "
        f"AND a.state IN ({','.join('?' * len(_TERMINAL_ISSUE_STATES))}) "
        "THEN 1 ELSE 0 END AS terminal "
        "FROM work_node_bindings b "
        "JOIN work_nodes n ON n.node_id = b.node_id "
        "LEFT JOIN admitted_issues a "
        "ON a.project_key = n.project_key "
        "AND a.issue_id = substr(b.execution_node, 7) "
        f"WHERE n.project_key = ? {exclusion}"
        "ORDER BY b.node_id",
        (*_TERMINAL_ISSUE_STATES, project_key, *except_node_ids),
    ).fetchall()


def _exclusive_holders_in(
    connection,
    project_key: str,
    claims,
    *,
    except_node_ids=(),
    except_execution_node: str | None = None,
    except_issue: str | None = None,
    holder_kinds=EXCLUSIVE_HOLDER_KINDS,
    resolver: WorktreeClaimResolver | None = None,
    binding_rows=None,
) -> list[ExclusiveHolderConflict]:
    """The ONE transaction-local exclusive-claim authority (INFRA-371
    correction 34c0d70b, packets 2 and 4) shared by :func:`bind_node_in`
    (initial bind AND renewal), :func:`transfer_resources_in` and
    :meth:`hermes_orchestrator.worktrees.WorktreeLeases.register_in`:
    every live holder in ``project_key`` of any EXCLUSIVE claim in
    ``claims`` (:func:`hermes_orchestrator.project_work_graph.
    exclusive_claims` -- ``file:`` edit scope is shareable across
    isolated worktrees and never reported), compared by exact typed
    identity through :func:`exclusive_claim_overlap`, never the
    filesystem. Runs on the CALLER's open connection, inside the
    caller's own ``BEGIN IMMEDIATE``, so the decision and the write it
    guards are one transaction and two competing writers serialize on
    SQLite's writer lock -- the second always observes the first's
    committed holder row.

    Holder classes, each read by one bounded statement:

    * ``"binding"`` -- every NON-terminal binding (classified by
      :func:`_binding_holder_rows_in`, or the caller-supplied
      ``binding_rows`` from that same function) whose ``node_id`` is not
      in ``except_node_ids`` and whose ``execution_node`` is not
      ``except_execution_node``; its ``claims_json`` resolved through
      ``resolver`` (read side: a raw stored path is ``wt:legacy:``).
    * ``"lease"`` -- every ``worktree_leases`` row with ``state !=
      'reclaimed'`` (the identical liveness :func:`hermes_orchestrator.
      project_work_graph.build_graph` uses) whose ``issue_id`` is not
      ``except_issue``; identity is its stored ``worktree_identity``,
      or ``wt:legacy:<lease_id>`` when still NULL.
    * ``"packet"`` -- every ``subagent_packets`` row in ``reserved``/
      ``returned`` state naming a ``worktree`` (a returned packet holds
      its claim until settlement -- the SAME claim-holding set
      ``build_graph`` uses); deliberately NO issue exclusion (INFRA-371
      packet 1: a same-issue parent/child pair is never exempt from an
      exclusive worktree conflict).

    Returns the conflicts in :data:`EXCLUSIVE_HOLDER_KINDS` order, then
    by holder id; an empty list means every exclusive claim is free.
    Raises :class:`WorktreeIdentityUnprovable` (naming the holder)
    whenever the answer would rest on a ``wt:legacy:`` identity on
    either side, exactly as :func:`exclusive_claim_overlap` does -- an
    own unprovable claim raises even with no holder at all. ``claims``
    with no exclusive member performs no read.
    """

    from hermes_orchestrator.project_work_graph import exclusive_claims

    declared = exclusive_claims({typed_claim(claim) for claim in claims})
    if not declared:
        return []
    # An unprovable claim of the caller's own can never be proven free:
    # refuse before (and regardless of) any holder lookup.
    exclusive_claim_overlap(declared, ())
    if resolver is None:
        resolver = WorktreeClaimResolver(connection, project_key)
    conflicts: list[ExclusiveHolderConflict] = []

    def compare(kind: str, holder_id: str, issue_id: str | None, held) -> None:
        try:
            overlap = exclusive_claim_overlap(declared, held)
        except WorktreeIdentityUnprovable as error:
            raise WorktreeIdentityUnprovable(
                f"against {kind} {holder_id!r}: {error}"
            ) from error
        if overlap:
            conflicts.append(
                ExclusiveHolderConflict(
                    kind, holder_id, issue_id, tuple(sorted(overlap))
                )
            )

    if "binding" in holder_kinds:
        rows = (
            binding_rows
            if binding_rows is not None
            else _binding_holder_rows_in(
                connection, project_key, except_node_ids=except_node_ids
            )
        )
        for row in rows:
            if row["terminal"]:
                continue
            other_node_id = str(row["other_node_id"])
            execution_node = str(row["execution_node"])
            if other_node_id in except_node_ids or (
                except_execution_node is not None
                and execution_node == except_execution_node
            ):
                continue
            compare(
                "binding",
                other_node_id,
                execution_node[6:] if execution_node.startswith("issue:") else None,
                exclusive_claims(
                    resolver.resolve_all(
                        json.loads(row["claims_json"] or "[]"), row_id=other_node_id
                    )
                ),
            )
    if "lease" in holder_kinds:
        lease_exclusion = "AND issue_id != ? " if except_issue is not None else ""
        for lease_row in connection.execute(
            "SELECT lease_id, issue_id, worktree_identity FROM worktree_leases "
            "WHERE project_key = ? AND state != 'reclaimed' "
            f"{lease_exclusion}ORDER BY lease_id",
            (project_key, *(() if except_issue is None else (except_issue,))),
        ).fetchall():
            compare(
                "lease",
                str(lease_row["lease_id"]),
                str(lease_row["issue_id"]),
                {
                    str(lease_row["worktree_identity"])
                    if lease_row["worktree_identity"] is not None
                    else format_legacy_worktree_identity(str(lease_row["lease_id"]))
                },
            )
    if "packet" in holder_kinds:
        for packet_row in connection.execute(
            "SELECT packet_id, issue_id, worktree_identity FROM subagent_packets "
            "WHERE project_key = ? AND state IN ('reserved', 'returned') "
            "AND worktree IS NOT NULL ORDER BY packet_id",
            (project_key,),
        ).fetchall():
            compare(
                "packet",
                str(packet_row["packet_id"]),
                str(packet_row["issue_id"]),
                {
                    str(packet_row["worktree_identity"])
                    if packet_row["worktree_identity"] is not None
                    else format_legacy_worktree_identity(str(packet_row["packet_id"]))
                },
            )
    return conflicts


class BindingClaimOverlap(ValueError):
    """Typed refusal (INFRA-368 pre-submission correction, narrowed by
    INFRA-371) for :func:`bind_node_in`: a renewal's DECLARED scope, or
    the resources its claim-retention union would otherwise keep, now
    overlaps an EXCLUSIVE resource (see :func:`hermes_orchestrator.
    project_work_graph.exclusive_claims` -- ``worktree:`` and other
    non-``file:`` kinds) ANOTHER node's binding currently holds -- most
    notably an exclusive resource :func:`transfer_resources_in` already
    moved away, which a mere declared-scope edit must never silently
    resurrect. ``file:`` resources describe edit SCOPE, not an
    exclusive lock: isolated worktrees make concurrent file scope
    safe, so a renewal that re-declares a ``file:`` another binding
    also lists -- including one :func:`transfer_resources_in` moved
    away from this node -- is ordinary shared scope, never this
    refusal. Raised as a ``ValueError`` subclass so every existing
    ``bind_node``/``bind_node_in`` caller's ``except ValueError``
    handling (e.g. ``cli.py``'s ``work-graph bind``) keeps working
    unchanged; ``reason``/``resources`` carry the stable typed detail
    for a caller that wants to branch on it without string-matching
    the message.
    """

    #: The default reason. INFRA-371 correction db630835 adds a second
    #: member to this vocabulary, :data:`WORKTREE_IDENTITY_UNPROVABLE`:
    #: the renewal's declared/retained worktree claim, or one held by
    #: another live binding/lease/packet it must be compared against,
    #: carries a ``wt:legacy:`` identity that can never be proven equal
    #: or distinct -- refused typed, zero writes, never a silent
    #: ownership change. ``reason`` on the INSTANCE names which one.
    reason = "claim_overlap_with_other_binding"

    def __init__(
        self,
        resources: Sequence[str],
        *,
        reason: str = "claim_overlap_with_other_binding",
        detail: str = "",
        holders: Sequence[ExclusiveHolderConflict] = (),
    ) -> None:
        assert reason in (
            "claim_overlap_with_other_binding",
            WORKTREE_IDENTITY_UNPROVABLE,
        )
        self.resources = tuple(sorted(resources))
        self.reason = reason
        self.detail = detail
        #: INFRA-371 correction 34c0d70b: the live holders that refused
        #: this bind -- ``kind`` (binding/lease/packet), id, issue and the
        #: typed claims each holds -- so a caller can tell WHICH holder
        #: class refused without changing ``reason``'s established value.
        self.holders = tuple(holders)
        if reason == WORKTREE_IDENTITY_UNPROVABLE:
            super().__init__(
                f"{reason}: {list(self.resources)!r} cannot be compared -- "
                f"{detail or 'an unprovable legacy worktree identity is involved'}"
            )
        else:
            super().__init__(
                f"claim_overlap_with_other_binding: {list(self.resources)!r} "
                "already claimed by another node's binding"
            )


def bind_node_in(
    connection,
    *,
    node_id: str,
    execution_node: str,
    completion: dict,
    expected_revision: int,
    now: datetime,
) -> dict:
    """``bind_node``'s validation, CAS and event on the CALLER's open
    connection (INFRA-336, Linear comment fbc26722). No implicit scope
    or issue creation. An identical established binding (same executor,
    completion policy and scope hash) is returned untouched whatever
    ``expected_revision`` says, so a retried combined admission never
    duplicates or overwrites an established completion policy; a
    DIFFERENT binding still requires the exact current revision.

    Sol correction eeea1057 (packet 1): :func:`validate_completion_policy_in`
    runs BEFORE that identical-existing-binding return, not after it --
    an identical retry naming byte-for-byte the same (possibly already
    corrupted, e.g. by direct row surgery) policy text must be rejected
    by the shared validator exactly like a first-time bind, never
    short-circuited back to the existing row untested.

    INFRA-371 (Fable correction 00c02a8b follow-up, packet 2): a renewal's
    exclusive-claim overlap check (below) queries reserved/returned
    ``subagent_packets`` with NO same-issue exclusion -- a packet of
    THIS binding's own issue is a claim holder exactly like any other
    packet, binding, or lease. Under the corrected one-rule contract
    (INFRA-371 packet 1: a same-issue parent/child pair is never exempt
    from an EXCLUSIVE worktree/shared-resource conflict), the only way
    a same-issue packet can hold the exact canonical worktree this
    renewal is trying to declare is a LEGACY row predating that
    contract -- current admission (:func:`~hermes_orchestrator.
    project_work_graph._find_cross_executor_conflict`) refuses a NEW
    child packet from ever reserving its own parent's live checkout in
    the first place. So a renewal refusing here is not a false
    positive: it is the same rule, applied to a legacy shared-checkout
    packet that must settle (accept/reject/fail, or be returned then
    settled) before the parent issue's own binding can claim that exact
    worktree. There is no same-issue exemption to add.
    """
    if not isinstance(completion, dict):
        raise ValueError("completion policy must be a JSON object")
    kind = completion.get("kind")
    if kind == "manual":
        if set(completion) != {"kind"}:
            raise ValueError("manual policy accepts only kind")
    elif kind == "review_merged":
        if set(completion) != {"kind", "review_id", "reviewed_sha"} or not all(
            isinstance(completion.get(key), str) and completion[key].strip()
            for key in ("review_id", "reviewed_sha")
        ):
            raise ValueError("review_merged requires exact review_id and reviewed_sha")
    elif kind == "verification_receipt":
        required_keys = {
            "kind",
            "gate_id",
            "tree_hash",
            "candidate_sha",
            "dirty_patch_hash",
            "dependency_hash",
            "runner_fingerprint",
            "command",
        }
        if set(completion) != required_keys:
            raise ValueError(
                "verification_receipt requires exactly kind, gate_id, tree_hash, "
                "candidate_sha, dirty_patch_hash, dependency_hash, "
                "runner_fingerprint and command"
            )
        gate_id = completion.get("gate_id")
        tree_hash = completion.get("tree_hash")
        candidate_sha = completion.get("candidate_sha")
        dirty_patch_hash = completion.get("dirty_patch_hash")
        dependency_hash = completion.get("dependency_hash")
        runner_fingerprint = completion.get("runner_fingerprint")
        command = completion.get("command")
        if not isinstance(gate_id, str) or not gate_id.strip():
            raise ValueError("verification_receipt requires a non-empty gate_id")
        if not isinstance(tree_hash, str) or not _TREE_HASH_RE.fullmatch(tree_hash):
            raise ValueError("verification_receipt requires a 40-hex git tree_hash")
        if not isinstance(candidate_sha, str) or not _TREE_HASH_RE.fullmatch(
            candidate_sha
        ):
            raise ValueError(
                "verification_receipt requires a 40-hex git candidate_sha "
                "(the runner-measured candidate commit, never caller-asserted)"
            )
        if not isinstance(dependency_hash, str) or not _SHA256_HEX_RE.fullmatch(
            dependency_hash
        ):
            raise ValueError(
                "verification_receipt requires a 64-hex sha256 dependency_hash"
            )
        if not isinstance(dirty_patch_hash, str) or not (
            dirty_patch_hash == "" or _SHA256_HEX_RE.fullmatch(dirty_patch_hash)
        ):
            raise ValueError(
                "verification_receipt requires dirty_patch_hash to be the empty "
                "string (Verifier._context's value for a clean HEAD tree) or a "
                "64-hex sha256 patch hash"
            )
        if not isinstance(runner_fingerprint, str) or not runner_fingerprint.strip():
            raise ValueError(
                "verification_receipt requires a non-empty runner_fingerprint"
            )
        if not isinstance(command, str) or not command.strip():
            raise ValueError("verification_receipt requires a non-empty command")
        command = _verifier_module._normalize_command(command)
        authorized_command = _verifier_module.AUTHORIZED_GATES.get(gate_id)
        if authorized_command is not None and command != (
            _verifier_module._normalize_command(authorized_command)
        ):
            raise ValueError(
                f"gate {gate_id!r} is authorized only for the command "
                f"{_verifier_module._normalize_command(authorized_command)!r}; "
                f"refusing to bind verification_receipt to {completion['command']!r}"
            )
        # Store the NORMALIZED command: matching in ``observe_binding``/
        # ``_evidence_event`` compares this field directly against
        # ``verification_receipts.command``, which ``Verifier._context``
        # always stores normalized -- an equivalent but differently
        # whitespaced/quoted command must still match, and a repeat bind
        # with such a command must still be recognized as the identical
        # established binding.
        completion = {**completion, "command": command}
    else:
        raise ValueError(
            "supported completion policies are manual, review_merged and "
            "verification_receipt"
        )
    if kind == "verification_receipt":
        # Evidence-only executor vocabulary (INFRA-339): a verification
        # node is never dispatched as work, so it binds to
        # "verification:<gate_id>" rather than an admitted issue --
        # ``project_work_graph.build_graph`` already refuses dispatch of
        # any bound alias whose executor does not resolve to a graph
        # node (this vocabulary deliberately never does), so no separate
        # dispatch refusal is needed here.
        expected_executor = f"verification:{completion['gate_id']}"
        if execution_node != expected_executor:
            raise ValueError(
                "verification_receipt binds to the non-dispatching executor "
                f"{expected_executor!r}"
            )
    elif not execution_node.startswith("issue:") or not execution_node[6:]:
        raise ValueError("supported execution binding is issue:<admitted issue id>")
    encoded = json.dumps(completion, sort_keys=True, separators=(",", ":"))
    node = connection.execute(
        "SELECT * FROM work_nodes WHERE node_id=?", (node_id,)
    ).fetchone()
    if node is None:
        raise ValueError("unknown roadmap node")
    issue = None
    if kind != "verification_receipt":
        # A verification node stays a distinct evidence node -- no issue
        # link is required (it may have ``issue_id IS NULL``).
        issue = connection.execute(
            "SELECT * FROM admitted_issues WHERE issue_id=? AND project_key=?",
            (execution_node[6:], node["project_key"]),
        ).fetchone()
        if issue is None or node["issue_id"] != issue["issue_id"]:
            raise ValueError(
                "execution must name the linked admitted issue in the same project"
            )
        # Sol correction eeea1057 (packet 1, shared-validator regression): run
        # the ONE completion-policy validator before the identical-existing-
        # binding early return below, not after it. Otherwise a retry naming
        # the byte-identical (already-corrupted) policy text would match the
        # existing row and short-circuit back to it, never reaching this
        # validator at all -- an identical retry must reject a policy the
        # normal writer would itself refuse, exactly like a first-time bind.
        # A verification_receipt policy is validated inline above (INFRA-339)
        # and binds to an evidence executor, never an issue.
        validate_completion_policy_in(
            connection,
            project_key=node["project_key"],
            issue_id=node["issue_id"],
            policy=completion,
        )
    existing = connection.execute(
        "SELECT * FROM work_node_bindings WHERE node_id=?", (node_id,)
    ).fetchone()
    # INFRA-371 correction db630835: every claim this renewal declares,
    # retains, releases or compares is a TYPED worktree identity (or a
    # non-worktree claim passed through). The project's lease/packet
    # rows are the only source of a raw ``worktree:<path>`` claim's
    # identity (never the filesystem), so any NULL-identity row is
    # backfilled first -- on this same connection, inside the caller's
    # transaction, a CAS on ``IS NULL`` -- before any decision below.
    #
    # Correction 97071647 (P2): ``node["claims_json"]`` is the roadmap
    # node's OWN EXISTING, already-durable declared scope -- read fresh
    # from the row on every ``bind_node_in`` call, never a value THIS
    # call's caller is authoring right now (``bind_node`` takes no
    # ``claims`` argument at all) -- so it is resolved through the
    # plain, read-side :meth:`WorktreeClaimResolver.resolve_all`, the
    # SAME method every other ownership decision in this function uses
    # for an existing stored row, never :meth:`resolve_for_write`'s live
    # proof: proving THIS unconverted raw text against whichever
    # lease/packet rows are live at THIS particular bind/renewal call
    # would let the identical stored text answer differently across two
    # renewals as evidence churns -- precisely the retargeting this
    # correction closes. A node whose OWN declared scope still holds an
    # unconverted raw claim resolves it to this node's stable
    # ``wt:legacy:<node_id>``, which :func:`exclusive_claim_overlap`
    # below refuses on (as ``declared``'s own unprovable claim) exactly
    # like any other ownership decision -- never a live re-proof.
    from hermes_orchestrator.project_work_graph import exclusive_claims

    backfill_worktree_identities_in(
        connection, node["project_key"], limit=_COMPOSED_BACKFILL_LIMIT
    )
    resolver = WorktreeClaimResolver(connection, node["project_key"])
    declared_raw = list(json.loads(node["claims_json"] or "[]"))
    declared_claims = set(resolver.resolve_all(declared_raw, row_id=node_id))
    # INFRA-377 correction (Sol correction ee8375b7, packet 2): the
    # identical-binding return additionally requires that this binding
    # still HOLDS every claim its declared scope names. A terminal
    # binding whose reused claims were durably released to a later
    # renewal (below) no longer does, so a renewal of that node after
    # the issue is reactivated (``QueueService.reactivate``) must fall
    # through to the ordinary path and refuse ``BindingClaimOverlap``
    # against the live owner with zero writes -- never silently return
    # the released row as if the renewal had re-established ownership.
    # The stored snapshot is read through the same resolver (a row
    # written before this correction may still hold raw text).
    if (
        existing
        and existing["execution_node"] == execution_node
        and existing["completion_json"] == encoded
        and existing["scope_hash"] == scope_hash(node)
        and declared_claims
        <= set(
            resolver.resolve_all(
                json.loads(existing["claims_json"] or "[]"), row_id=node_id
            )
        )
    ):
        return dict(existing)
    revision = existing["revision"] if existing else 0
    if expected_revision != revision:
        raise ValueError("binding revision changed")
    if node["state"] in ("done", "cancelled"):
        raise ValueError("terminal scope cannot be rebound")
    current_claims = set(declared_claims)
    # INFRA-371 correction 34c0d70b (Sol packet 4): the exclusive-claim
    # authority below runs for an INITIAL bind (``existing is None``,
    # expected revision 0 -- the standalone ``work-graph bind`` entry
    # docs/graph-lifecycle-implementation.md keeps for already-admitted
    # work) exactly as for a renewal. Previously every holder check sat
    # inside ``if existing is not None``, so a first bind wrote directly
    # over a live binding's shared resource or physical worktree with no
    # refusal at all. The ONLY thing that genuinely needs an existing
    # binding is the claim-RETENTION union (Sol correction on 86fdbd2):
    # while the executor still occupies its lane (in_development/review)
    # a renewal may add resources but never drop one the ongoing work
    # may still be using, so the snapshot is the union of the prior
    # snapshot and the node's current claims. Once the execution has
    # finished (or never started) the snapshot is simply the node's
    # current claims. That union, and nothing else, stays gated on
    # ``existing``.
    #
    # File claims authorize scope in isolated worktrees and may overlap.
    # Only genuinely shared resources remain exclusive across bindings.
    occupying = issue is not None and issue["state"] in OCCUPYING_ISSUE_STATES
    this_issue_id = issue["issue_id"] if issue is not None else None
    # The claims this renewal would keep from its prior snapshot while
    # the execution still occupies its lane are proven against the other
    # holders in the SAME comparison as the declared scope: an
    # unprovable identity on either side refuses the whole bind typed,
    # with zero writes.
    retained_typed: set[str] = set()
    if existing is not None and occupying:
        retained_typed = set(
            resolver.resolve_all(
                json.loads(existing["claims_json"] or "[]"), row_id=node_id
            )
        )
    # INFRA-377 correction (Sol correction ee8375b7): ``work_node_
    # bindings`` has no state column and completion never clears
    # ``claims_json``, so a historical binding whose issue finished long
    # ago would otherwise block (and, below, would never be excludable
    # from) every later bind that re-declares the same resource. ONE
    # set-based statement (:func:`_binding_holder_rows_in`, packets 1
    # and 4 of that correction) classifies every OTHER binding in the
    # project as terminal or live; the live ones, another issue's live
    # ``worktree_leases`` row and every reserved-or-returned
    # ``subagent_packets`` worktree are the exclusive-claim holders this
    # bind's declared AND retained exclusive claims are proven against,
    # on this SAME connection/transaction, through the one shared
    # authority :func:`_exclusive_holders_in` (INFRA-371 corrections
    # 00c02a8b packet 2, db630835 and 34c0d70b packets 2/4): a live
    # binding's claims are narrowed through :func:`exclusive_claims`
    # (file: edit-scope claims stay shareable, exactly as
    # :func:`build_graph` and :func:`transfer_resources_in` treat
    # them); every worktree claim is compared as a TYPED identity by
    # :func:`exclusive_claim_overlap`; a ``wt:legacy:`` identity on
    # either side refuses typed instead of deciding. This node's own
    # issue's own lease is the one holder excluded (its lane IS this
    # binding's worktree); a same-issue packet is deliberately NOT
    # excluded (see this function's own docstring).
    holder_rows = _binding_holder_rows_in(
        connection, node["project_key"], except_node_ids=(node_id,)
    )
    try:
        conflicts = _exclusive_holders_in(
            connection,
            node["project_key"],
            declared_claims | retained_typed,
            except_node_ids=(node_id,),
            except_issue=this_issue_id,
            resolver=resolver,
            binding_rows=holder_rows,
        )
    except WorktreeIdentityUnprovable as error:
        raise BindingClaimOverlap(
            sorted(
                claim
                for claim in exclusive_claims(declared_raw)
                | exclusive_claims(retained_typed)
                if is_worktree_claim(claim)
            ),
            reason=WORKTREE_IDENTITY_UNPROVABLE,
            detail=str(error),
        ) from error
    overlap: set[str] = set()
    for conflict in conflicts:
        overlap.update(conflict.claims)
    declared_overlap = overlap & declared_claims
    if declared_overlap:
        # Report the caller's OWN declared spelling back, never the
        # resolved identity text, for whichever claim(s) collided.
        raw_overlap = {
            claim
            for claim in declared_raw
            if resolver.resolve(claim, row_id=node_id) in declared_overlap
        }
        raise BindingClaimOverlap(
            raw_overlap,
            holders=[
                conflict
                for conflict in conflicts
                if set(conflict.claims) & declared_overlap
            ],
        )
    if existing is not None and occupying:
        retained = {claim for claim in retained_typed if claim not in overlap}
        current_claims = declared_claims | retained

    # Packet 2 (durable single ownership, INFRA-377 correction
    # ee8375b7): every refusal above has already happened with zero
    # writes -- from here on this bind WILL commit. In this SAME
    # transaction as the CAS below, durably remove exactly the claims
    # this bind reuses from each TERMINAL historical binding, anchored
    # on that binding's own node_id + revision + current claims_json
    # (exact identity, never a timestamp), bumping ITS revision too --
    # the same "any claims_json change bumps revision" invariant
    # :func:`transfer_resources_in` already keeps for its own two
    # claims_json writes, so a caller holding this historical binding's
    # old revision as a CAS token correctly observes it changed. Without
    # this release, the historical binding keeps the claim in its own
    # ``claims_json`` forever: a later ``transfer_resources_in`` from
    # the new owner would refuse ``resource_overlap`` against it, and
    # reactivating the terminal issue (``QueueService.reactivate``,
    # INFRA-227) would leave two durable owners of the same resource.
    # INFRA-371 correction 34c0d70b (packet 4): this release decision
    # runs for an initial bind exactly as for a renewal -- the first
    # bind that reuses a terminal holder's claim is the one that takes
    # ownership. A terminal holder's ``wt:legacy:`` claim is never
    # reused here (a legacy identity matches nothing -- see
    # :func:`exclusive_claim_overlap`): it stays on the terminal
    # binding, where no live comparison ever consults it.
    for other_row in holder_rows:
        if not other_row["terminal"]:
            continue
        held = set(json.loads(other_row["claims_json"] or "[]"))
        other_node_id = str(other_row["other_node_id"])
        reused = {
            claim
            for claim in held
            if resolver.resolve(claim, row_id=other_node_id) in current_claims
        }
        if not reused:
            continue
        remaining = sorted(held - reused)
        cursor = connection.execute(
            "UPDATE work_node_bindings SET claims_json=?, "
            "claims_worktree_pending=?, project_key=?, revision=? "
            "WHERE node_id=? AND revision=? AND claims_json=?",
            (
                json.dumps(remaining, separators=(",", ":")),
                claims_worktree_pending(remaining),
                node["project_key"],
                int(other_row["other_revision"]) + 1,
                other_row["other_node_id"],
                other_row["other_revision"],
                other_row["claims_json"],
            ),
        )
        if cursor.rowcount != 1:
            # The historical binding changed underneath this exact
            # read, inside the SAME ``BEGIN IMMEDIATE`` transaction
            # -- cannot happen absent a bug, but this is refused
            # rather than assumed: never durably reuse a claim this
            # bind can no longer prove is safely released.
            raise BindingClaimOverlap(reused)
        EventStore(connection).append(
            connection,
            EventInput(
                event_type="work_graph.binding.claims_released",
                aggregate_type="work_node",
                aggregate_id=other_row["other_node_id"],
                payload={
                    "node_id": other_row["other_node_id"],
                    "execution_node": other_row["execution_node"],
                    "released_claims": sorted(reused),
                    "new_owner_node_id": node_id,
                },
                occurred_at=now.isoformat(),
            ),
        )
    claims_encoded = json.dumps(sorted(current_claims), separators=(",", ":"))
    connection.execute(
        "INSERT INTO work_node_bindings(node_id, execution_node, "
        "completion_json, revision, updated_at, scope_hash, claims_json, "
        "claims_worktree_pending, project_key) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(node_id) DO UPDATE SET "
        "execution_node=excluded.execution_node, "
        "completion_json=excluded.completion_json, revision=excluded.revision, "
        "updated_at=excluded.updated_at, scope_hash=excluded.scope_hash, "
        "claims_json=excluded.claims_json, "
        "claims_worktree_pending=excluded.claims_worktree_pending, "
        "project_key=excluded.project_key",
        (
            node_id,
            execution_node,
            encoded,
            revision + 1,
            now.isoformat(),
            scope_hash(node),
            claims_encoded,
            claims_worktree_pending(current_claims),
            node["project_key"],
        ),
    )
    EventStore(connection).append(
        connection,
        EventInput(
            event_type="work_graph.binding_changed",
            aggregate_type="work_node",
            aggregate_id=node_id,
            payload={
                "execution_node": execution_node,
                "completion": completion,
                "revision": revision + 1,
                # INFRA-563 (critique S2): the node's exact declared
                # claims text this binding's ``scope_hash`` committed,
                # so an automatic renewal can prove every OTHER scope
                # field unchanged by recomputing :func:`scope_hash`.
                "scope_claims_json": node["claims_json"],
            },
            occurred_at=now.isoformat(),
        ),
    )
    return dict(
        connection.execute(
            "SELECT * FROM work_node_bindings WHERE node_id=?", (node_id,)
        ).fetchone()
    )


#: The one readiness ``parked_reason`` :func:`renew_stale_binding_in`
#: can cure (``project_work_graph.build_graph``/:func:`observe_binding`
#: park a roadmap alias with it when its binding's ``scope_hash`` no
#: longer matches the node).
STALE_BINDING_REASON = "scope changed; explicit binding renewal required"

#: INFRA-563 part 4: the journaled receipt of one automatic renewal,
#: written in the SAME transaction as :func:`bind_node_in`'s own
#: ``work_graph.binding_changed`` event and revision bump.
BINDING_AUTO_RENEWED_EVENT = "work_graph.binding_auto_renewed"



class StaleBindingRenewal(NamedTuple):
    """The outcome of :func:`renew_stale_binding_in` for one node.

    ``renewed`` is ``True`` only when this call bumped the revision;
    otherwise ``refusal`` names why the hold stays (``None`` on success).
    """

    node_id: str
    renewed: bool
    refusal: str | None
    from_revision: int | None
    to_revision: int | None


def _committed_claims_texts(connection, node_id: str, binding) -> tuple[str, ...]:
    """The candidate declared-claims texts ``binding``'s ``scope_hash``
    may have committed: the text journaled on the ``work_graph.
    binding_changed`` event of this exact revision (every bind since
    INFRA-563 records it), else -- for an older binding -- the binding's
    own committed claims snapshot. Either one only counts when
    :func:`scope_hash` proves it (:func:`_stale_binding_refusal`)."""

    candidates: list[str] = []
    row = connection.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'work_graph.binding_changed' AND aggregate_type = 'work_node' "
        "AND aggregate_id = ? ORDER BY sequence DESC LIMIT 1",
        (node_id,),
    ).fetchone()
    if row is not None:
        payload = json.loads(str(row["payload_json"]))
        recorded = payload.get("scope_claims_json")
        if payload.get("revision") == binding["revision"] and isinstance(
            recorded, str
        ):
            candidates.append(recorded)
    committed = str(binding["claims_json"] or "[]")
    candidates.append(committed)
    # ``upsert_node_in`` stores node claims with json.dumps' default
    # separators, so an older binding's scope hash was computed over
    # that spelling, not the binding's compact snapshot.
    candidates.append(json.dumps(json.loads(committed)))
    return tuple(candidates)


def _stale_binding_refusal(connection, node, binding) -> str | None:
    """Why ``binding`` is NOT merely a stale revision of ``node``, or
    ``None`` when it is (INFRA-563 part 4).

    Only a stale revision means: the execution node the binding names is
    still exactly the one the node links (same issue, same project), the
    stored completion policy is already in its canonical form (the
    renewal re-submits it byte for byte, so its digest cannot change),
    every scope field except the declared claims is PROVEN unchanged --
    :func:`scope_hash` of the node with its claims text replaced by the
    committed one equals the binding's ``scope_hash`` (critique S2: a
    cleared deliverable or acceptance, an ``optional`` or ``authorized``
    flip, an owner change all fail it as ``scope_changed``) -- and the
    declared claims are a subset of the binding's committed claims
    snapshot. Anything else is a real scope change and keeps the hold.
    """

    if binding is None:
        return "no_binding"
    if binding["scope_hash"] == scope_hash(node):
        return "not_stale"
    if node["kind"] != "roadmap" or node["state"] in ("done", "cancelled"):
        return "not_open_roadmap"
    if not node["issue_id"] or binding["execution_node"] != (
        f"issue:{node['issue_id']}"
    ):
        return "execution_node_changed"
    if binding["project_key"] not in (None, node["project_key"]):
        return "execution_node_changed"
    try:
        completion = json.loads(binding["completion_json"])
    except (TypeError, ValueError):
        return "completion_changed"
    if not isinstance(completion, dict) or binding["completion_json"] != (
        json.dumps(completion, sort_keys=True, separators=(",", ":"))
    ):
        return "completion_changed"
    current = dict(node)
    if not any(
        scope_hash({**current, "claims_json": committed}) == binding["scope_hash"]
        for committed in _committed_claims_texts(
            connection, str(node["node_id"]), binding
        )
    ):
        return "scope_changed"
    declared = set(json.loads(node["claims_json"] or "[]"))
    committed = set(json.loads(binding["claims_json"] or "[]"))
    if not declared <= committed:
        return "claims_widened"
    return None


def renew_stale_binding_in(
    connection,
    *,
    node_id: str,
    now: datetime,
    trigger: dict,
) -> StaleBindingRenewal:
    """Renew ``node_id``'s binding on the CALLER's transaction when its
    only defect is a stale revision (:func:`_stale_binding_refusal`).

    INFRA-563 part 4. The renewal IS ``work-graph bind``: it calls
    :func:`bind_node_in` with the binding's own execution node, its own
    stored completion policy and its own current revision as the CAS
    token -- never a second renewal mechanism -- inside a savepoint, so
    a bind refusal (claim overlap, a completion policy that no longer
    validates, a revision that moved) rolls back everything, including
    the identity backfill ``bind_node_in`` composes first, and the hold
    stays with zero writes. On success one
    :data:`BINDING_AUTO_RENEWED_EVENT` receipt is journaled beside
    ``bind_node_in``'s ``work_graph.binding_changed``. A binding that is
    not stale is ``not_stale`` with zero writes, so a replay is a no-op.
    """

    node = connection.execute(
        "SELECT * FROM work_nodes WHERE node_id=?", (node_id,)
    ).fetchone()
    binding = connection.execute(
        "SELECT * FROM work_node_bindings WHERE node_id=?", (node_id,)
    ).fetchone()
    if node is None:
        return StaleBindingRenewal(node_id, False, "no_node", None, None)
    revision = int(binding["revision"]) if binding is not None else None
    refusal = _stale_binding_refusal(connection, node, binding)
    if refusal is not None:
        return StaleBindingRenewal(node_id, False, refusal, revision, None)
    assert binding is not None and revision is not None
    connection.execute("SAVEPOINT renew_stale_binding")
    try:
        renewed = bind_node_in(
            connection,
            node_id=node_id,
            execution_node=str(binding["execution_node"]),
            completion=json.loads(binding["completion_json"]),
            expected_revision=revision,
            now=now,
        )
        if (
            int(renewed["revision"]) != revision + 1
            or renewed["execution_node"] != binding["execution_node"]
            or renewed["completion_json"] != binding["completion_json"]
        ):
            raise ValueError("renewal changed more than the revision")
    except ValueError as error:
        connection.execute("ROLLBACK TO renew_stale_binding")
        connection.execute("RELEASE renew_stale_binding")
        return StaleBindingRenewal(
            node_id, False, f"bind_refused: {error}", revision, None
        )
    EventStore(connection).append(
        connection,
        EventInput(
            event_type=BINDING_AUTO_RENEWED_EVENT,
            aggregate_type="work_node",
            aggregate_id=node_id,
            payload={
                "node_id": node_id,
                "project_key": node["project_key"],
                "issue_id": node["issue_id"],
                "execution_node": binding["execution_node"],
                "completion_sha256": hashlib.sha256(
                    str(binding["completion_json"]).encode()
                ).hexdigest(),
                "from_revision": revision,
                "to_revision": revision + 1,
                "from_scope_hash": binding["scope_hash"],
                "to_scope_hash": renewed["scope_hash"],
                "trigger": trigger,
            },
            occurred_at=now.isoformat(),
        ),
    )
    connection.execute("RELEASE renew_stale_binding")
    return StaleBindingRenewal(node_id, True, None, revision, revision + 1)


def renew_stale_review_bindings_in(
    connection,
    *,
    project_key: str,
    issue_id: str,
    now: datetime,
    trigger: dict,
) -> tuple[StaleBindingRenewal, ...]:
    """:func:`renew_stale_binding_in` for every stale roadmap binding of
    ``project_key`` that delegates to ``issue:<issue_id>`` -- exactly the
    aliases ``project_work_graph.review_readiness`` inspects for that
    issue's review. Bindings whose scope still matches are skipped
    without a write."""

    rows = connection.execute(
        "SELECT n.*, b.scope_hash AS binding_scope_hash FROM work_nodes n "
        "JOIN work_node_bindings b USING(node_id) "
        "WHERE n.project_key=? AND n.kind='roadmap' AND b.execution_node=? "
        "ORDER BY n.node_id",
        (project_key, f"issue:{issue_id}"),
    ).fetchall()
    return tuple(
        renew_stale_binding_in(
            connection, node_id=str(row["node_id"]), now=now, trigger=trigger
        )
        for row in rows
        if row["binding_scope_hash"] != scope_hash(row)
    )


def admit_bound_in(
    connection,
    *,
    queue,
    request,
    node_id: str,
    completion: dict,
    expected_revision: int,
    now: datetime,
) -> tuple[object, dict]:
    """Admit an issue AND bind its roadmap node in the caller's one
    transaction (INFRA-336, Linear comments fbc26722 / 086c84b6).

    ``queue-add`` alone followed later by ``work-graph bind`` leaves a
    window in which the new issue is dispatchable without its graph
    prerequisites. Here the ``admitted_issues`` row, the node's issue
    link, the binding and every event commit together; any refusal
    unwinds all of them. Repeating the identical operation is
    idempotent: ``QueueService.admit_in`` returns the existing admission
    for the same instruction id, the node link is a no-op, and an
    identical established binding is returned untouched.
    """
    issue = queue.admit_in(connection, request)
    node = connection.execute(
        "SELECT project_key, issue_id FROM work_nodes WHERE node_id=?", (node_id,)
    ).fetchone()
    if node is None or node["project_key"] != request.project_key:
        raise ValueError(
            f"roadmap node {node_id!r} is not in project {request.project_key!r}"
        )
    if node["issue_id"] not in (None, "", issue.issue_id):
        raise ValueError(
            f"roadmap node {node_id!r} is already linked to issue {node['issue_id']!r}"
        )
    if node["issue_id"] != issue.issue_id:
        cursor = connection.execute(
            "UPDATE work_nodes SET issue_id=?, updated_at=? WHERE node_id=? "
            "AND (issue_id IS NULL OR issue_id='')",
            (issue.issue_id, now.isoformat(), node_id),
        )
        if cursor.rowcount != 1:
            raise ValueError(f"roadmap node {node_id!r} changed underneath")
    binding = bind_node_in(
        connection,
        node_id=node_id,
        execution_node=f"issue:{issue.issue_id}",
        completion=completion,
        expected_revision=expected_revision,
        now=now,
    )
    return issue, binding


#: Typed refusal reasons :func:`transfer_resources_in` raises through
#: :class:`ResourceTransferRefused`. ``replayed`` is deliberately NOT one
#: of them: an identical replay is never an error (see
#: :attr:`ResourceTransferReceipt.replayed`) -- it returns the existing
#: receipt with zero writes instead of raising.
RESOURCE_TRANSFER_REASONS = frozenset(
    {
        "unknown_node",
        "terminal_node",
        "resource_not_held_by_source",
        "resource_overlap",
        "stale_source_revision",
        "stale_destination_revision",
        "source_worker_active",
        "source_worker_unprovable",
        "unexpected_owner",
        "conflicting_reservation",
        # INFRA-371 correction 34c0d70b (packet 2): a transferred exclusive
        # worktree identity is ANOTHER issue's live ``worktree_leases``
        # row -- the holder class a transfer never checked before.
        WORKTREE_HELD_BY_LEASE,
        # INFRA-371 correction db630835: a named resource, a source-held
        # claim, another binding's exclusive claim or a reserved packet
        # carries a ``wt:legacy:`` identity -- unprovable, so the
        # transfer is refused typed rather than decided either way.
        WORKTREE_IDENTITY_UNPROVABLE,
    }
)

#: The one durable event type a committed transfer journals -- the same
#: ``EventStore.append`` idiom :func:`bind_node_in` (``work_graph.
#: binding_changed``) and :func:`complete_bound_node_in`
#: (``NODE_STATE_EVENT``) already use, never a second, parallel claim
#: ledger. Its ``event_id`` is minted DETERMINISTICALLY from the exact
#: transfer identity (see :func:`transfer_resources_in`), which is what
#: makes an identical replay findable by a plain lookup rather than a
#: second table.
RESOURCE_TRANSFER_EVENT = "work_graph.resources_transferred"


class ResourceTransferRefused(Exception):
    """Typed, zero-write refusal for :func:`transfer_resources_in` /
    :func:`transfer_resources`. ``reason`` is one of
    :data:`RESOURCE_TRANSFER_REASONS`. Every raise site here runs before
    any row in THIS transaction has been written, with one narrow
    exception: the two binding ``UPDATE ... WHERE revision=?`` CAS
    statements re-check their own row count and raise the matching stale
    reason if a concurrent writer won underneath them -- by the time
    that can happen the caller's own ``database.transaction()`` (or the
    caller's own transaction, for the ``_in`` form) rolls the WHOLE
    transaction back on the raise, so the durable, committed effect is
    still zero writes either way.
    """

    def __init__(self, reason: str, *, detail: str = "") -> None:
        assert reason in RESOURCE_TRANSFER_REASONS, reason
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}" if detail else reason)


class ResourceTransferReceipt(NamedTuple):
    """The durable, idempotent outcome of one committed
    :func:`transfer_resources_in` call.

    ``transfer_id`` is the stable sha256 digest of the EXACT transfer
    identity -- ``project_key``, ``source_node``, ``destination_node``,
    ``expected_source_owner``, the ``expected_source_revision``/
    ``expected_destination_revision`` the caller went in with, and the
    sorted resource set -- never a timestamp or an autoincrement id, and
    deliberately never the audit-only ``by`` (Merger correction
    fb662feb, INFRA-368: ``project_key``/``expected_source_owner`` were
    omitted from the original identity, which let a replay for a
    DIFFERENT project or a DIFFERENT claimed owner match the same
    node-ids/revisions/resources and return the first caller's receipt
    instead of refusing ``unknown_node``/``unexpected_owner``).
    Replaying the identical identity (same project, same node ids, same
    claimed owner, same expected revisions, same resource set) returns
    a byte-identical receipt with ``replayed=True`` and zero writes;
    only the first call any identity ever settles for makes a durable
    change. ``source_revision``/``destination_revision`` here are
    therefore the NEW, post-transfer revisions (one higher than the
    identity's own ``expected_*_revision`` inputs), so a caller chaining
    a second transfer off this one has the right CAS token without a
    second read.
    """

    transfer_id: str
    source_node: str
    destination_node: str
    source_revision: int
    destination_revision: int
    resources: tuple[str, ...]
    transferred_at: str
    by: str
    replayed: bool


def _resource_transfer_binding_row(connection, *, project_key: str, node_id: str):
    """The exact durable identity :func:`transfer_resources_in` reads
    for one side of a transfer: the roadmap node joined to its ONE
    current binding, in this exact ``project_key`` -- the identical join
    :func:`_rows` uses, narrowed to the columns this operation needs."""

    return connection.execute(
        "SELECT n.node_id AS node_id, n.project_key AS project_key, "
        "n.issue_id AS issue_id, n.state AS node_state, "
        "b.execution_node AS execution_node, "
        "b.revision AS revision, b.claims_json AS claims_json "
        "FROM work_nodes n JOIN work_node_bindings b USING(node_id) "
        "WHERE n.node_id=? AND n.project_key=?",
        (node_id, project_key),
    ).fetchone()


def _prove_source_quiescent(connection, *, project_key: str, issue_id: str) -> None:
    """Direct, exact proof of source-execution quiescence (INFRA-368
    pre-submission correction) for :func:`transfer_resources_in`.

    Deliberately NEVER :func:`hermes_orchestrator.execution_occupancy.
    active_workers`'s own ``issue_ids`` membership on its own: that
    attribution is documented as best-effort REPORTING -- a live
    execution is attributed to an issue only when its cell has EXACTLY
    ONE active ``development`` claim, so a live execution in a cell with
    ZERO (or several) claims for the source issue is silently
    UNattributed there. Trusting membership alone would let a transfer
    proceed while that unattributed execution is, in fact, the source
    issue's own worker.

    Two durable, EXACT facts refuse outright, zero writes:

    * a ``lead_children`` row in state ``started``/``reserved``, for the
      session currently bound (``project_cells.session_id``) to ANY
      cell holding an active ``development`` :data:`work_claims` row
      for THIS issue -- ``started``/``reserved`` are the same states
      ``execution_occupancy.ACTIVE_EXECUTION_STATES`` names, resolved
      here through the issue's OWN claimed cells instead of best-effort
      attribution;
    * a ``subagent_packets`` row in state ``reserved`` naming THIS issue
      directly -- a reservation always names its own issue, no
      attribution needed at all.

    When the source issue holds no active development claim in ANY cell
    (so neither exact fact above could ever fire for it) AND the
    project has some OTHER live execution ``active_workers`` itself
    cannot attribute to any single issue (its cell has zero or several
    active development claims), quiescence cannot be proven either way
    from claim-scoped evidence: that unattributed execution might be
    this very issue's, working from a cell whose claim was never opened
    or already closed. Fail CLOSED with ``source_worker_unprovable``
    rather than silently treat "could not attribute" as "therefore
    quiescent".
    """

    claimed_cell_rows = connection.execute(
        "SELECT DISTINCT cell_id FROM work_claims WHERE project_key=? "
        "AND issue_id=? AND role='development' AND state='active'",
        (project_key, issue_id),
    ).fetchall()
    claimed_cell_ids = tuple(str(row["cell_id"]) for row in claimed_cell_rows)

    if claimed_cell_ids:
        cell_placeholders = ",".join("?" * len(claimed_cell_ids))
        session_rows = connection.execute(
            "SELECT session_id FROM project_cells WHERE cell_id IN "
            f"({cell_placeholders}) AND session_id IS NOT NULL",
            claimed_cell_ids,
        ).fetchall()
        session_ids = tuple({str(row["session_id"]) for row in session_rows})
        if session_ids:
            session_placeholders = ",".join("?" * len(session_ids))
            live = connection.execute(
                "SELECT 1 FROM lead_children WHERE session_id IN "
                f"({session_placeholders}) AND state IN "
                f"({','.join('?' * len(execution_occupancy.ACTIVE_EXECUTION_STATES))}) "
                "LIMIT 1",
                (*session_ids, *execution_occupancy.ACTIVE_EXECUTION_STATES),
            ).fetchone()
            if live is not None:
                raise ResourceTransferRefused(
                    "source_worker_active",
                    detail=f"issue {issue_id!r} has a live worker execution",
                )

    reserved_packet = connection.execute(
        "SELECT 1 FROM subagent_packets WHERE project_key=? AND issue_id=? "
        "AND state='reserved' LIMIT 1",
        (project_key, issue_id),
    ).fetchone()
    if reserved_packet is not None:
        raise ResourceTransferRefused(
            "source_worker_active",
            detail=f"issue {issue_id!r} has a reserved launch",
        )

    if claimed_cell_ids:
        # This issue's own claimed cells were just proven, above, to
        # have no live execution and no reserved launch -- quiescence
        # is fully proven, whatever else is running elsewhere in the
        # project.
        return

    workers = execution_occupancy.active_workers(connection, project_key=project_key)
    for session in workers.sessions:
        if session.live_executions <= 0:
            continue
        claim_count = connection.execute(
            "SELECT COUNT(DISTINCT issue_id) FROM work_claims WHERE "
            "cell_id=? AND role='development' AND state='active'",
            (session.cell_id,),
        ).fetchone()[0]
        if claim_count != 1:
            raise ResourceTransferRefused(
                "source_worker_unprovable",
                detail=(
                    f"issue {issue_id!r} holds no development claim and a live "
                    "execution in the project cannot be attributed to any "
                    "single issue"
                ),
            )


def transfer_resources_in(
    connection,
    *,
    project_key: str,
    source_node: str,
    destination_node: str,
    resources: Sequence[str],
    expected_source_revision: int,
    expected_destination_revision: int,
    expected_source_owner: str,
    by: str,
    now: datetime,
) -> ResourceTransferReceipt:
    """Release the EXACT named resources a quiescent source execution
    holds and transfer them to an authorized destination, in the
    CALLER's one owning transaction (INFRA-368).

    This is deliberately NOT a scope edit through :func:`bind_node_in`:
    that path's own claim-retention union (Sol correction on 86fdbd2 --
    see ``OCCUPYING_ISSUE_STATES``) exists so an in-flight execution
    never loses a resource merely because its roadmap node's DECLARED
    scope narrowed; a narrowing rebind while the issue still occupies
    its lane is therefore unioned back up, which is exactly the INFRA-368
    incident (a node narrowed to 13 files but its binding renewal still
    held 15). Only THIS function actually releases a resource from what
    a binding holds, and only under the checks below -- never a side
    effect of editing ``work_nodes.claims_json`` (narrative scope edits
    never count as release).

    What is checked, all inside this one transaction, before any write:

    * **Identity.** ``source_node``/``destination_node`` each resolve to
      a work node bound in ``project_key`` (:data:`unknown_node`
      otherwise), and neither node's OWN ``work_nodes.state`` may be
      ``done``/``cancelled`` (:data:`terminal_node` otherwise -- the
      same terminal guard :func:`bind_node_in` already applies to a
      rebind). The source binding's CURRENT ``execution_node`` must
      equal ``expected_source_owner`` exactly (:data:`unexpected_owner`
      otherwise) -- this is an EXECUTION-identity check (which durable
      binding the caller believes it is acting on), not a session
      authentication boundary: it proves the caller read the binding it
      thinks it did, never who is allowed to call this function.
    * **Revision CAS.** The source and destination bindings' CURRENT
      ``revision`` must equal ``expected_source_revision``/
      ``expected_destination_revision`` exactly (:data:`stale_
      source_revision`/:data:`stale_destination_revision` otherwise).
    * **Exact holding.** Every named resource must already be in the
      source binding's OWN ``claims_json`` -- what it durably HOLDS,
      the same union-retained snapshot :func:`bind_node_in` maintains,
      never merely the node's current declared ``claims_json``
      (:data:`resource_not_held_by_source` otherwise).
    * **Source quiescence.** Proven from DURABLE rows directly (see
      ``_source_worker_evidence``), never from :func:`hermes_
      orchestrator.execution_occupancy.active_workers`'s own
      ``issue_ids`` membership alone -- that attribution is
      best-effort (a live execution in a cell with zero or several
      active development claims for the source issue is silently
      UNattributed there) and trusting it here would let a transfer
      proceed under a genuinely running worker. A ``lead_children`` row
      in state ``started``/``reserved`` for the session bound to ANY
      cell holding an active development claim for the source issue,
      or a ``reserved`` ``subagent_packets`` row naming the source issue
      directly, refuses :data:`source_worker_active`. When the source
      issue holds no active claim in ANY cell at all AND the project has
      a live execution ``active_workers`` itself cannot attribute to any
      single issue, quiescence cannot be proven either way -- fail
      CLOSED with :data:`source_worker_unprovable` rather than treat
      "could not attribute" as "therefore quiescent" (never
      ``OCCUPYING_ISSUE_STATES``, which is a claim-RETENTION axis this
      module's own docs distinguish from worker liveness: an issue can
      sit in ``review`` with zero live workers, and must still be
      transferable).
    * **No overlap.** None of the named resources may already be held,
      as an EXCLUSIVE claim (see :func:`hermes_orchestrator.
      project_work_graph.exclusive_claims` -- ``worktree:`` and other
      non-``file:`` kinds), in ANY other node's binding ``claims_json``
      in this project (:data:`resource_overlap` otherwise). INFRA-371:
      ``file:`` resources are edit SCOPE, not an exclusive lock --
      isolated worktrees make concurrent file scope safe, so a
      ``file:`` resource already declared by another binding never
      refuses a transfer; only an exclusive kind (a ``worktree:``, the
      other half of the original INFRA-368 incident) does, compared as
      TYPED worktree identities through :func:`exclusive_claim_overlap`/
      :class:`WorktreeClaimResolver` so a caller-supplied alias of the
      identical real checkout still refuses. A later
      :func:`bind_node_in` renewal of either binding may likewise
      re-declare a ``file:`` this transfer moved -- that is ordinary
      shared scope, not theft of a lock -- while an exclusive resource
      this transfer moved away still cannot be reclaimed by a renewal.
    * **No conflicting reservation.** No OTHER issue's claim-holding
      ``subagent_packets`` row (``state IN ('reserved', 'returned')`` --
      a returned packet still holds its claim until settlement, the
      SAME claim-holding set :func:`hermes_orchestrator.
      project_work_graph.build_graph` uses) names one of the resources
      as its own ``worktree`` (:data:`conflicting_reservation`
      otherwise): an in-flight or not-yet-settled Agent invocation
      already occupying that exact physical checkout under a THIRD
      node's issue, which claims_json has not caught up to yet.
      INFRA-371: this is now an EXCLUSIVE-claim check like the one
      above -- a packet's overlapping ``file:`` scope alone never
      refuses a transfer any more; only its own ``worktree:`` does,
      through the same canonical identity.

    Recovery: replaying the IDENTICAL transfer identity -- same
    ``project_key``, same node ids, same ``expected_source_owner``, same
    expected revisions, same resource set (the audit-only ``by`` is
    deliberately NOT part of the identity) -- is not an error; it
    returns the previously-committed receipt with zero writes, checked
    before any of the validation above (a resource this replay would
    otherwise refuse ``resource_not_held_by_source`` for, because the
    first call already moved it, must still replay cleanly, and without
    re-running any post-transfer holding/revision/quiescence check).
    ``project_key`` and ``expected_source_owner`` are part of the hash
    (Merger correction fb662feb, INFRA-368): a caller that changes
    EITHER -- a different project, or a different claimed owner -- gets
    a DIFFERENT ``transfer_id`` and therefore no replay match at all, so
    it falls straight through to the ordinary validation below and is
    refused honestly (``unknown_node`` for a project that does not own
    these nodes, ``unexpected_owner`` for a wrong owner), never a stale
    receipt from a same-shaped call in a different project or under a
    different claimed owner. The replay lookup additionally re-proves
    the found event's own stored ``project_key``/``expected_source_
    owner`` and its project-scoped ``aggregate_id`` against this call's
    inputs before ever returning it as a replay -- belt and braces past
    the hash itself, since those are exactly the fields the hash already
    covers; any of those failing to match is treated as no replay found
    (fall through to ordinary validation), never a fabricated receipt.
    That replayed receipt is the HISTORICAL outcome of that exact
    identity at the instant it first committed -- proof this transfer
    happened, not proof of the resources' CURRENT placement: a later,
    different transfer (a different identity -- different revisions
    and/or different resource set) may have moved one of them again
    since. A
    caller that needs current placement rereads the binding, never
    infers it from a replayed receipt. Two concurrent callers racing the
    identical identity converge the same way: SQLite's ``BEGIN
    IMMEDIATE`` serializes them, the loser observes the winner's
    committed event and returns its receipt untouched. Two callers
    racing a DIFFERENT identity over the same resource lose the
    ordinary way, via the revision CAS.

    On success, updates ONLY the two binding rows' ``claims_json`` and
    ``revision`` -- the authoritative claim projection every reader
    (:func:`bind_node_in`, :func:`current_issue_binding_in`,
    :func:`observe_binding`) already reads off ``work_node_bindings`` --
    together in this one transaction, so no reader can ever observe the
    resources held by both bindings or by neither. ``work_nodes.
    claims_json`` (declared scope) and ``scope_hash`` are untouched: a
    transfer is a claims-HELD change, never a scope edit, and
    :func:`scope_hash` never reads ``work_node_bindings.claims_json`` in
    the first place. The source issue's own state is likewise never
    touched -- the source stays truthfully unresolved, with no synthetic
    terminal transition.
    """

    if source_node == destination_node:
        raise ValueError("source_node and destination_node must differ")
    sorted_resources = tuple(sorted(set(resources)))
    if not sorted_resources:
        raise ValueError("resources must name at least one resource")

    # Merger correction fb662feb (INFRA-368, Critical): project_key and
    # expected_source_owner MUST be part of the durable identity -- their
    # prior omission let a replay call naming the same node ids/
    # revisions/resources but a DIFFERENT project_key or a DIFFERENT
    # claimed owner match this identity and return the FIRST caller's
    # receipt instead of being refused ``unknown_node``/
    # ``unexpected_owner``. ``by`` stays out on purpose -- it is
    # audit-only provenance, never part of what makes two calls "the
    # same transfer".
    identity_payload = {
        "project_key": project_key,
        "source_node": source_node,
        "destination_node": destination_node,
        "expected_source_owner": expected_source_owner,
        "source_revision": expected_source_revision,
        "destination_revision": expected_destination_revision,
        "resources": list(sorted_resources),
    }
    transfer_id = hashlib.sha256(
        json.dumps(identity_payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    transfer_event_id = f"work_graph.resource_transfer:{transfer_id}"
    # The aggregate scope a replay re-proves itself against below: since
    # ``project_key`` is already baked into ``transfer_id`` this can only
    # ever mismatch on a hash collision or corrupted data, but it is
    # still checked rather than assumed (see the replay lookup).
    transfer_aggregate_id = f"{project_key}:{transfer_id}"

    replay_row = connection.execute(
        "SELECT aggregate_id, payload_json FROM events "
        "WHERE event_id=? AND event_type=?",
        (transfer_event_id, RESOURCE_TRANSFER_EVENT),
    ).fetchone()
    if replay_row is not None:
        payload = json.loads(replay_row["payload_json"])
        # Belt and braces past the hash itself: prove the STORED
        # event's own project_key/expected_source_owner and its
        # project-scoped aggregate_id against THIS call's inputs before
        # ever returning it as a replay. A mismatch here is never
        # possible without a hash collision or direct row corruption --
        # but it is proven, not assumed, and a failure falls straight
        # through to the ordinary validation below (never a fabricated
        # "replay" of inputs that did not actually produce this event).
        if (
            str(replay_row["aggregate_id"]) == transfer_aggregate_id
            and payload.get("project_key") == project_key
            and payload.get("expected_source_owner") == expected_source_owner
        ):
            return ResourceTransferReceipt(
                transfer_id=transfer_id,
                source_node=payload["source_node"],
                destination_node=payload["destination_node"],
                source_revision=payload["new_source_revision"],
                destination_revision=payload["new_destination_revision"],
                resources=tuple(payload["resources"]),
                transferred_at=payload["transferred_at"],
                by=payload["by"],
                replayed=True,
            )

    source_row = _resource_transfer_binding_row(
        connection, project_key=project_key, node_id=source_node
    )
    if source_row is None:
        raise ResourceTransferRefused(
            "unknown_node",
            detail=f"no bound source node {source_node!r} in project {project_key!r}",
        )
    destination_row = _resource_transfer_binding_row(
        connection, project_key=project_key, node_id=destination_node
    )
    if destination_row is None:
        raise ResourceTransferRefused(
            "unknown_node",
            detail=(
                f"no bound destination node {destination_node!r} in project "
                f"{project_key!r}"
            ),
        )

    if source_row["node_state"] in ("done", "cancelled"):
        raise ResourceTransferRefused(
            "terminal_node",
            detail=f"source {source_node!r} is {source_row['node_state']!r}",
        )
    if destination_row["node_state"] in ("done", "cancelled"):
        raise ResourceTransferRefused(
            "terminal_node",
            detail=(
                f"destination {destination_node!r} is "
                f"{destination_row['node_state']!r}"
            ),
        )

    if str(source_row["execution_node"]) != expected_source_owner:
        raise ResourceTransferRefused(
            "unexpected_owner",
            detail=(
                f"source {source_node!r} is currently owned by "
                f"{source_row['execution_node']!r}, not {expected_source_owner!r}"
            ),
        )

    if int(source_row["revision"]) != int(expected_source_revision):
        raise ResourceTransferRefused(
            "stale_source_revision",
            detail=(
                f"source {source_node!r} is at revision {source_row['revision']}, "
                f"not {expected_source_revision}"
            ),
        )
    if int(destination_row["revision"]) != int(expected_destination_revision):
        raise ResourceTransferRefused(
            "stale_destination_revision",
            detail=(
                f"destination {destination_node!r} is at revision "
                f"{destination_row['revision']}, not {expected_destination_revision}"
            ),
        )

    # INFRA-371 correction db630835: the named resources, the source's
    # held claims, every other binding's exclusive claims and every
    # reserved/returned packet are compared as TYPED worktree identities
    # (:func:`exclusive_claim_overlap`), resolved through the project's
    # lease/packet rows only -- never the filesystem. A named resource
    # that resolves to nothing provable, or a ``wt:legacy:`` identity on
    # either side of any comparison below, refuses typed
    # (``worktree_identity_unprovable``) with zero writes.
    from hermes_orchestrator.project_work_graph import exclusive_claims

    backfill_worktree_identities_in(
        connection, project_key, limit=_COMPOSED_BACKFILL_LIMIT
    )
    resolver = WorktreeClaimResolver(connection, project_key)
    try:
        resource_typed_by_raw = {
            raw: resolver.resolve_for_write(raw, row_id=source_node)
            for raw in sorted_resources
        }
    except WorktreeIdentityUnprovable as error:
        raise ResourceTransferRefused(
            WORKTREE_IDENTITY_UNPROVABLE, detail=str(error)
        ) from error
    resource_typed = set(resource_typed_by_raw.values())
    source_claims_raw = list(json.loads(source_row["claims_json"] or "[]"))
    source_typed_by_raw = {
        raw: resolver.resolve(raw, row_id=source_node) for raw in source_claims_raw
    }
    held_typed = set(source_typed_by_raw.values())
    missing = sorted(
        raw for raw, typed in resource_typed_by_raw.items() if typed not in held_typed
    )
    if missing:
        raise ResourceTransferRefused(
            "resource_not_held_by_source",
            detail=f"{source_node!r} does not hold {missing!r}",
        )

    if source_row["issue_id"] is not None:
        _prove_source_quiescent(
            connection, project_key=project_key, issue_id=str(source_row["issue_id"])
        )

    # INFRA-371 (Fable correction 00c02a8b packet 2): file scope may be
    # shared across isolated worktrees, so only EXCLUSIVE claim kinds
    # (worktree identities, etc -- never file:) can refuse this
    # transfer, on EITHER another binding's account or a reserved/
    # returned packet's own worktree.
    exclusive_resources = exclusive_claims(resource_typed)

    def _raw_spelling(typed_claims: set[str]) -> list[str]:
        return sorted(
            raw for raw, typed in resource_typed_by_raw.items() if typed in typed_claims
        )

    # INFRA-371 correction 34c0d70b (Sol packet 2): the ONE shared
    # exclusive-holder authority (:func:`_exclusive_holders_in`, also
    # :func:`bind_node_in`'s and ``WorktreeLeases.register_in``'s)
    # proves the transferred exclusive identities, on this SAME
    # transaction, against every live holder OTHER than the two
    # bindings this transfer moves between: another binding's exclusive
    # claims (``resource_overlap``), ANOTHER issue's live
    # ``worktree_leases`` row (``worktree_held_by_lease`` -- previously
    # never checked at all, which let a destination binding and another
    # issue's active lease both commit holding one ``wt:phys``
    # identity) and a reserved/returned packet's own worktree
    # (``conflicting_reservation``). The destination issue's OWN live
    # lease is the one lease excluded: its lane IS the checkout the
    # destination binding legitimately holds. The file-based
    # ``allowed_files_json`` reservation check is gone: a THIRD packet's
    # overlapping ``file:`` scope never refuses (isolated worktrees make
    # it safe); only its EXCLUSIVE worktree identity does, from BOTH
    # ``reserved`` and ``returned`` packets (a returned packet still
    # holds its claim until settlement -- the SAME claim-holding set
    # ``project_work_graph.build_graph`` uses).
    destination_issue = (
        str(destination_row["issue_id"])
        if destination_row["issue_id"] is not None
        else None
    )
    try:
        conflicts = _exclusive_holders_in(
            connection,
            project_key,
            exclusive_resources,
            except_node_ids=(source_node, destination_node),
            except_issue=destination_issue,
            resolver=resolver,
        )
    except WorktreeIdentityUnprovable as error:
        raise ResourceTransferRefused(
            WORKTREE_IDENTITY_UNPROVABLE, detail=str(error)
        ) from error
    for conflict in conflicts:
        overlap = set(conflict.claims)
        if conflict.kind == "binding":
            raise ResourceTransferRefused(
                "resource_overlap",
                detail=(
                    f"{_raw_spelling(overlap)!r} already claimed by "
                    f"{conflict.holder_id!r}"
                ),
            )
        if conflict.kind == "lease":
            raise ResourceTransferRefused(
                WORKTREE_HELD_BY_LEASE,
                detail=(
                    f"{_raw_spelling(overlap)[0]!r} is held by live worktree "
                    f"lease {conflict.holder_id!r} of issue {conflict.issue_id!r}"
                ),
            )
        raise ResourceTransferRefused(
            "conflicting_reservation",
            detail=(
                f"{_raw_spelling(overlap)[0]!r} reserved by packet "
                f"{conflict.holder_id!r} for issue {conflict.issue_id!r}"
            ),
        )

    # The two claims_json writes store the TYPED identity for every
    # transferred resource; a claim NOT part of this transfer keeps its
    # stored spelling byte for byte (a pre-correction raw row is never
    # rewritten by a transfer of something else).
    destination_claims_raw = list(json.loads(destination_row["claims_json"] or "[]"))
    destination_typed = {
        resolver.resolve(raw, row_id=destination_node) for raw in destination_claims_raw
    }
    new_source_claims = sorted(
        raw
        for raw in source_claims_raw
        if source_typed_by_raw[raw] not in resource_typed
    )
    new_destination_claims = sorted(
        set(destination_claims_raw)
        | {typed for typed in resource_typed if typed not in destination_typed}
    )
    new_source_revision = int(source_row["revision"]) + 1
    new_destination_revision = int(destination_row["revision"]) + 1
    now_iso = now.isoformat()

    cursor = connection.execute(
        "UPDATE work_node_bindings SET claims_json=?, "
        "claims_worktree_pending=?, project_key=?, revision=?, updated_at=? "
        "WHERE node_id=? AND revision=?",
        (
            json.dumps(new_source_claims, separators=(",", ":")),
            claims_worktree_pending(new_source_claims),
            project_key,
            new_source_revision,
            now_iso,
            source_node,
            expected_source_revision,
        ),
    )
    if cursor.rowcount != 1:
        raise ResourceTransferRefused(
            "stale_source_revision",
            detail=f"source {source_node!r} changed underneath the transfer",
        )

    cursor = connection.execute(
        "UPDATE work_node_bindings SET claims_json=?, "
        "claims_worktree_pending=?, project_key=?, revision=?, updated_at=? "
        "WHERE node_id=? AND revision=?",
        (
            json.dumps(new_destination_claims, separators=(",", ":")),
            claims_worktree_pending(new_destination_claims),
            project_key,
            new_destination_revision,
            now_iso,
            destination_node,
            expected_destination_revision,
        ),
    )
    if cursor.rowcount != 1:
        raise ResourceTransferRefused(
            "stale_destination_revision",
            detail=f"destination {destination_node!r} changed underneath the transfer",
        )

    payload = {
        "project_key": project_key,
        "source_node": source_node,
        "destination_node": destination_node,
        "expected_source_owner": expected_source_owner,
        "expected_source_revision": expected_source_revision,
        "expected_destination_revision": expected_destination_revision,
        "new_source_revision": new_source_revision,
        "new_destination_revision": new_destination_revision,
        "resources": list(sorted_resources),
        "by": by,
        "transferred_at": now_iso,
    }
    EventStore(connection).append(
        connection,
        EventInput(
            event_id=transfer_event_id,
            event_type=RESOURCE_TRANSFER_EVENT,
            aggregate_type="resource_transfer",
            aggregate_id=transfer_aggregate_id,
            payload=payload,
            occurred_at=now_iso,
        ),
    )

    return ResourceTransferReceipt(
        transfer_id=transfer_id,
        source_node=source_node,
        destination_node=destination_node,
        source_revision=new_source_revision,
        destination_revision=new_destination_revision,
        resources=sorted_resources,
        transferred_at=now_iso,
        by=by,
        replayed=False,
    )


def transfer_resources(
    database,
    *,
    project_key: str,
    source_node: str,
    destination_node: str,
    resources: Sequence[str],
    expected_source_revision: int,
    expected_destination_revision: int,
    expected_source_owner: str,
    by: str,
    now: datetime,
) -> ResourceTransferReceipt:
    """CAS a resource transfer in its own owning transaction -- the thin
    wrapper :func:`bind_node` is for :func:`bind_node_in`.

    Finding 4 (pre-submission critique, correction 18656c91): this used
    to pre-commit the compatibility backfill in its OWN short
    transaction before this function's real transaction even opened --
    a non-zero write on a refused transfer. ``transfer_resources_in``
    already composes the identical backfill
    (:data:`_COMPOSED_BACKFILL_LIMIT`-bounded) on ITS OWN transaction
    below, so a refusal now writes nothing at all, including to the
    identity columns."""

    with database.transaction() as connection:
        return transfer_resources_in(
            connection,
            project_key=project_key,
            source_node=source_node,
            destination_node=destination_node,
            resources=resources,
            expected_source_revision=expected_source_revision,
            expected_destination_revision=expected_destination_revision,
            expected_source_owner=expected_source_owner,
            by=by,
            now=now,
        )


def scope_hash(row) -> str:
    """Bind completion authority to deliverable and executor scope, not
    display metadata: ``title`` is deliberately excluded, so renaming a
    roadmap node is never scope drift and never demands a rebind. Ordinary
    progress-state changes are likewise not a new scope."""
    fields = (
        "project_key",
        "issue_id",
        "deliverable",
        "authorized",
        "optional",
        "owner_role",
        "claims_json",
    )
    scoped = {key: row[key] for key in fields}
    # INFRA-352: acceptance criteria are scope, but only a SET value joins
    # the hash -- every binding recorded before migration 0133 (and every
    # node that never gets acceptance text) keeps its exact prior digest.
    keys = row.keys() if hasattr(row, "keys") else ()
    if "acceptance" in keys and row["acceptance"] is not None:
        scoped["acceptance"] = row["acceptance"]
    return hashlib.sha256(json.dumps(scoped, sort_keys=True).encode()).hexdigest()


class BindingAuthority(NamedTuple):
    """The single, scope-validated graph binding backing an execution
    node, as returned by :func:`current_issue_binding_in` (INFRA-348
    packet 1). A coordinator refresh must be authorized by this exact
    scope for the same active issue, never merely by a matching
    revision integer -- ``scope_valid`` carries that authority so a
    caller can refuse a scope-drifted binding before it does anything
    else with ``revision``.
    """

    node_id: str
    execution_node: str
    revision: int
    updated_at: str
    scope_valid: bool
    node: dict


def current_issue_binding_in(
    connection, *, project_key: str, issue_id: str
) -> BindingAuthority:
    """The one current graph binding for ``issue:<issue_id>`` in
    ``project_key``, carrying the SAME scope-drift authority
    :func:`observe_binding` applies: the binding's own stored
    ``scope_hash`` is compared against :func:`scope_hash` of the bound
    work node's CURRENT fields, never against the display metadata or
    the revision integer alone.

    Sol correction eeea1057 (packet 1): a row whose ``execution_node``
    text names ``issue:<issue_id>`` is not itself proof of that
    binding -- this re-proves the exact identity relationship
    :func:`bind_node_in` requires before it will ever write such a
    row: the joined work node's own ``issue_id`` must equal the
    requested ``issue_id``, and that issue must be admitted in this
    exact ``project_key``. A binding minted for a DIFFERENT issue,
    then relabeled only at ``execution_node`` -- its stored
    ``scope_hash`` still matching the (unrelated) node it actually
    describes -- is malformed and must never authorize coordinator
    provenance for the issue named only in that text.

    Raises ``ValueError`` -- callers translate this into their own
    closed-refusal codes -- when: no binding names this exact
    execution_node in this project (unbound), more than one row does
    (ambiguous: a malformed or duplicated project/execution binding
    must never let ``fetchone`` silently pick an arbitrary authority),
    the joined work node's ``issue_id`` disagrees with the requested
    issue or that issue is not admitted in this project (malformed /
    unbound -- the identity re-proof above), or the binding's own
    ``completion_json`` fails :func:`validate_completion_policy_in` --
    not merely unparsable JSON, but also a parseable object that
    violates ``bind_node_in``'s own completion-policy invariant
    (unsupported kind, extra/missing/empty fields, or a
    ``review_merged`` review that no longer matches this exact
    project, issue, and reviewed SHA) -- all reported as ``malformed``
    (Sol correction 3bf22222 packet 2: only a binding the supported
    graph composition recognizes as valid may authorize coordinator
    provenance; there is no second, looser definition of a valid graph
    binding here). None of these raise with any write already made --
    this is a read.
    """
    execution_node = f"issue:{issue_id}"
    rows = connection.execute(
        "SELECT n.*, b.revision AS binding_revision, "
        "b.updated_at AS binding_updated_at, "
        "b.scope_hash AS binding_scope_hash, "
        "b.completion_json AS binding_completion_json "
        "FROM work_node_bindings b JOIN work_nodes n USING(node_id) "
        "WHERE n.project_key=? AND b.execution_node=?",
        (project_key, execution_node),
    ).fetchall()
    if not rows:
        raise ValueError(
            f"no graph binding for {execution_node!r} in project {project_key!r}"
        )
    if len(rows) > 1:
        raise ValueError(
            f"ambiguous graph binding for {execution_node!r} in project "
            f"{project_key!r}: {len(rows)} candidate rows"
        )
    row = rows[0]
    # Sol correction eeea1057 (packet 1): the SAME identity relationship
    # bind_node_in requires (lines ~142-149) before it will ever write
    # this row -- the joined work node must itself link this exact
    # issue, and that issue must be admitted in this exact project.
    # ``execution_node`` naming the issue in TEXT is never enough on
    # its own: a binding minted for a different issue, then relabeled
    # only at ``execution_node`` while its stored ``scope_hash`` still
    # matches the (unrelated) node it actually describes, must never
    # authorize coordinator provenance for the named issue.
    if row["issue_id"] != issue_id:
        raise ValueError(
            f"malformed graph binding for {execution_node!r} in project "
            f"{project_key!r}: execution_node names issue {issue_id!r} but "
            f"the node links issue {row['issue_id']!r}"
        )
    admitted = connection.execute(
        "SELECT 1 FROM admitted_issues WHERE issue_id=? AND project_key=?",
        (issue_id, project_key),
    ).fetchone()
    if admitted is None:
        raise ValueError(
            f"no graph binding for {execution_node!r} in project "
            f"{project_key!r}: issue {issue_id!r} is not admitted in this "
            "project"
        )
    try:
        completion = json.loads(row["binding_completion_json"])
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"malformed graph binding for {execution_node!r} in project "
            f"{project_key!r}: {exc}"
        ) from exc
    try:
        validate_completion_policy_in(
            connection,
            project_key=project_key,
            issue_id=issue_id,
            policy=completion,
        )
    except ValueError as exc:
        raise ValueError(
            f"malformed graph binding for {execution_node!r} in project "
            f"{project_key!r}: {exc}"
        ) from exc
    return BindingAuthority(
        node_id=row["node_id"],
        execution_node=execution_node,
        revision=int(row["binding_revision"]),
        updated_at=str(row["binding_updated_at"]),
        scope_valid=row["binding_scope_hash"] == scope_hash(row),
        node=dict(row),
    )


def observe_binding(
    connection, row, *, receipt_validator: ReceiptValidator | None = None
) -> dict:
    """``receipt_validator``, when given, is consulted ONLY after a
    ``verification_receipt`` policy already found a structurally exact
    match (the whole gate/command/tree/candidate/dirty/dependency/runner
    tuple, exit code 0) -- it proves that receipt's signature, never
    widening or narrowing which row counts as a candidate. ``None`` means
    no validator could be built (see ``_default_receipt_validator``): a
    candidate row still exists but cannot be proven attested, which is
    reported as its own distinct reason rather than silently treated as
    either a pass or the ordinary "no matching receipt yet" wait state."""

    policy = json.loads(row["completion_json"])
    evidence = None
    reason = "manual completion required"
    if policy["kind"] == "review_merged":
        review = connection.execute(
            "SELECT * FROM reviews WHERE review_id=?", (policy["review_id"],)
        ).fetchone()
        if (
            review is not None
            and review["state"] == "merged"
            and review["merge_sha"]
            and all(
                (
                    review["project_key"] == row["project_key"],
                    review["issue_id"] == row["issue_id"],
                    review["reviewed_sha"] == policy["reviewed_sha"],
                )
            )
        ):
            evidence = {
                key: review[key]
                for key in ("review_id", "reviewed_sha", "merge_sha", "updated_at")
            }
            reason = "exact reviewed candidate merged"
        else:
            reason = "waiting for exact merged review"
    elif policy["kind"] == "verification_receipt":
        # INFRA-339 packet 3: match the WHOLE attested tuple, not merely
        # gate_id and tree_hash -- a receipt sharing this tree_hash but
        # carrying a different candidate_sha, dirty_patch_hash,
        # dependency_hash, runner_fingerprint or command tested a
        # DIFFERENT identity and is never a candidate here. ``candidate_sha``
        # (Sol correction 03f54358) is what stops two different candidate
        # commits sharing one identical tree from satisfying each other's
        # binding. Sol correction 9422976a: a policy stored before schema
        # 106 never has ``candidate_sha`` at all -- ``_verification_policy``
        # recognizes that case as legacy so it is never indexed here, and
        # such a policy can never be satisfied by ANY receipt.
        verification_policy = _verification_policy(policy)
        if isinstance(verification_policy, LegacyVerificationPolicy):
            reason = verification_policy.reason
        else:
            receipt = connection.execute(
                "SELECT * FROM verification_receipts WHERE gate_id=? AND "
                "command=? AND tree_hash=? AND candidate_sha=? AND "
                "dirty_patch_hash=? AND dependency_hash=? AND "
                "runner_fingerprint=? AND exit_code=0 "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (
                    verification_policy["gate_id"],
                    verification_policy["command"],
                    verification_policy["tree_hash"],
                    verification_policy["candidate_sha"],
                    verification_policy["dirty_patch_hash"],
                    verification_policy["dependency_hash"],
                    verification_policy["runner_fingerprint"],
                ),
            ).fetchone()
            if receipt is None:
                reason = "waiting for exact verification receipt"
            elif receipt_validator is None:
                reason = "verification receipt cannot be attested"
            elif not receipt_validator(
                str(receipt["receipt_id"]), verification_policy["gate_id"]
            ):
                reason = "verification receipt failed attestation"
            else:
                evidence = {
                    key: receipt[key]
                    for key in (
                        "receipt_id",
                        "gate_id",
                        "tree_hash",
                        "candidate_sha",
                        "exit_code",
                        "created_at",
                    )
                }
                reason = "exact verification receipt recorded and attested"
    if row["scope_hash"] != scope_hash(row):
        evidence = None
        reason = "scope changed; explicit binding renewal required"
    revision = hashlib.sha256(
        json.dumps(dict(row), sort_keys=True).encode()
    ).hexdigest()
    return {
        "node_id": row["node_id"],
        "state": row["state"],
        "binding_revision": row["revision"],
        "graph_revision": revision,
        "evidence": evidence,
        "reason": reason,
        "drift": evidence is not None
        and row["state"] in ("planned", "running", "blocked"),
    }


def _rows(
    connection,
    *,
    project_key=None,
    issue_id=None,
    node_id=None,
    verification: tuple[str, str] | None = None,
):
    sql = (
        "SELECT n.*, b.execution_node, b.completion_json, b.revision, b.scope_hash "
        "FROM work_nodes n JOIN work_node_bindings b USING(node_id) WHERE 1=1"
    )
    args = []
    for column, value in (
        ("project_key", project_key),
        ("issue_id", issue_id),
        ("node_id", node_id),
    ):
        if value is not None:
            sql += f" AND n.{column}=?"
            args.append(value)
    if verification is not None:
        # INFRA-339: a receipt's own transaction reconciles only the
        # bindings it can actually prove -- exactly the
        # ``verification_receipt`` policies naming this gate_id and
        # tree_hash -- never a full walk of every binding.
        gate_id, tree_hash = verification
        sql += (
            " AND json_extract(b.completion_json,'$.kind')='verification_receipt'"
            " AND json_extract(b.completion_json,'$.gate_id')=?"
            " AND json_extract(b.completion_json,'$.tree_hash')=?"
        )
        args.extend([gate_id, tree_hash])
    return connection.execute(sql + " ORDER BY n.node_id", args).fetchall()


def drift_report(
    database,
    *,
    project_key: str,
    state_dir: Path | None = None,
    receipt_validator: ReceiptValidator | None = None,
) -> list[dict]:
    """``state_dir``/``receipt_validator`` are the same INFRA-339 packet 3
    knobs ``reconcile_in`` takes -- passed through so a report honestly
    reflects "cannot be attested" rather than reporting stale-looking
    evidence as complete when no validator is available."""

    if receipt_validator is None:
        receipt_validator = _default_receipt_validator(database, state_dir)
    results = [
        observe_binding(database, row, receipt_validator=receipt_validator)
        for row in _rows(database, project_key=project_key)
    ]
    results.extend(
        {
            "node_id": row["node_id"],
            "state": row["state"],
            "binding_revision": 0,
            "evidence": None,
            "drift": False,
            "reason": "missing execution binding; manual scope",
        }
        for row in database.execute(
            "SELECT node_id, state FROM work_nodes WHERE project_key=? "
            "AND NOT EXISTS (SELECT 1 FROM work_node_bindings b "
            "WHERE b.node_id=work_nodes.node_id)",
            (project_key,),
        ).fetchall()
    )
    return sorted(results, key=lambda item: item["node_id"])


def _evidence_event(
    connection,
    policy: dict,
    *,
    observed_watermark: int,
    receipt_validator: ReceiptValidator | None = None,
):
    """The exact domain event that proved this policy's bound condition,
    at or before ``observed_watermark`` -- never a later, unrelated one.

    For ``review_merged`` this is the review's own ``review.merged``
    event (appended by :meth:`ReviewQueue._transition` in ``reviews.py``
    the moment its state row becomes ``merged``). For
    ``verification_receipt`` (INFRA-339 packet 3) this is the exact
    matching receipt's own ``verification_receipt.recorded`` event
    (appended by
    :meth:`hermes_orchestrator.verifier.Verifier.run_verified`), keyed by
    that receipt's own ``receipt_id`` as ``aggregate_id`` -- selected by
    the WHOLE attested tuple (gate_id, command, tree_hash, candidate_sha,
    dirty_patch_hash, dependency_hash, runner_fingerprint), exit_code 0,
    AND only once ``receipt_validator`` confirms its signature -- never any
    other receipt for a different gate, tree, candidate, or tested
    identity, and never an unattested (forged) row. Returns
    ``(sequence, event_id)``, or
    ``(None, None)`` when the condition became true through a write that
    recorded no event -- e.g. a review row updated directly, outside the
    normal transition path -- or when the matching receipt cannot be
    attested (no validator, or a failed one).
    """
    kind = policy.get("kind")
    if kind == "review_merged":
        row = connection.execute(
            "SELECT sequence, event_id FROM events WHERE aggregate_type='review' "
            "AND aggregate_id=? AND event_type='review.merged' AND sequence<=? "
            "ORDER BY sequence DESC LIMIT 1",
            (policy["review_id"], observed_watermark),
        ).fetchone()
    elif kind == "verification_receipt":
        # Sol correction 9422976a: a legacy (pre-schema-106) policy has no
        # ``candidate_sha`` to index and can never be proven satisfied by
        # any receipt -- see ``_verification_policy``/
        # ``LegacyVerificationPolicy``. ``observe_binding`` already keeps
        # such a binding from ever reaching "drift" (and therefore from
        # ever calling this function for real), so this is belt-and-braces
        # against a caller invoking ``_evidence_event`` directly.
        verification_policy = _verification_policy(policy)
        if isinstance(verification_policy, LegacyVerificationPolicy):
            return None, None
        receipt = connection.execute(
            "SELECT receipt_id FROM verification_receipts WHERE gate_id=? "
            "AND command=? AND tree_hash=? AND candidate_sha=? AND "
            "dirty_patch_hash=? AND dependency_hash=? AND "
            "runner_fingerprint=? AND exit_code=0 "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (
                verification_policy["gate_id"],
                verification_policy["command"],
                verification_policy["tree_hash"],
                verification_policy["candidate_sha"],
                verification_policy["dirty_patch_hash"],
                verification_policy["dependency_hash"],
                verification_policy["runner_fingerprint"],
            ),
        ).fetchone()
        if receipt is None:
            return None, None
        receipt_id = str(receipt["receipt_id"])
        if receipt_validator is None or not receipt_validator(
            receipt_id, verification_policy["gate_id"]
        ):
            return None, None
        row = connection.execute(
            "SELECT sequence, event_id FROM events WHERE "
            "aggregate_type='verification_receipt' AND aggregate_id=? "
            "AND event_type='verification_receipt.recorded' AND sequence<=? "
            "ORDER BY sequence DESC LIMIT 1",
            (receipt_id, observed_watermark),
        ).fetchone()
    else:
        return None, None
    if row is None:
        return None, None
    return int(row["sequence"]), str(row["event_id"])


def reconcile_in(
    connection,
    *,
    project_key=None,
    issue_id=None,
    node_id=None,
    verification: tuple[str, str] | None = None,
    observed_watermark: int | None = None,
    trigger_sequence: int | None = None,
    state_dir: Path | None = None,
    receipt_validator: ReceiptValidator | None = None,
    now: datetime,
) -> list[dict]:
    """Called inside the evidence owner's transaction, including Done pre-check.

    ``observed_watermark`` is the event sequence this check is entitled to
    see; evidence after it is not yet observed and is never claimed as the
    cause (default: the current event ledger maximum, for callers -- like
    the completion barrier -- that reconcile ad hoc rather than from a
    tick's own watermark read). ``trigger_sequence``, when supplied, is
    journaled purely as observation context (what prompted this check) --
    it is never treated as, or mixed up with, the evidence that actually
    proves completion (INFRA-336 finding 4).

    ``verification``, when supplied as ``(gate_id, tree_hash)`` (INFRA-339),
    restricts the walk to exactly the ``verification_receipt`` bindings
    naming that gate and tree -- so
    :meth:`hermes_orchestrator.verifier.Verifier.run_verified` can call
    this on its own receipt-recording connection and do bounded work
    (never a full walk of every binding) in the SAME transaction that
    inserts the receipt and its event. This is only a coarse pre-filter;
    the exact match against a candidate binding's WHOLE attested tuple
    still happens in ``observe_binding``/``_evidence_event``.

    ``receipt_validator``/``state_dir`` (INFRA-339 packet 3): a
    ``verification_receipt`` policy completes only once its exact matching
    receipt also proves attested (``Verifier.validate_attested``).
    ``receipt_validator``, when given, is used directly -- e.g.
    ``Verifier.run_verified`` passes its own instance's validator so the
    receipt it just signed, in this same transaction, is confirmed by the
    same runner that signed it. Otherwise a default is built from
    ``state_dir`` (see ``_default_receipt_validator``); with neither, no
    ``verification_receipt`` binding can ever be proven and each stays
    incomplete with reason "verification receipt cannot be attested" --
    ``review_merged`` and ``manual`` bindings are entirely unaffected.
    """
    if observed_watermark is None:
        observed_watermark = connection.execute(
            "SELECT COALESCE(MAX(sequence), 0) FROM events"
        ).fetchone()[0]
    if receipt_validator is None:
        receipt_validator = _default_receipt_validator(connection, state_dir)
    results = []
    for row in _rows(
        connection,
        project_key=project_key,
        issue_id=issue_id,
        node_id=node_id,
        verification=verification,
    ):
        observed = observe_binding(connection, row, receipt_validator=receipt_validator)
        if not observed["drift"]:
            continue
        cursor = connection.execute(
            "UPDATE work_nodes SET state='done', parked_reason=NULL, "
            f"{CLEAR_CANCELLATION_SQL}, updated_at=? "
            "WHERE node_id=? AND state=? AND updated_at=? AND EXISTS "
            "(SELECT 1 FROM work_node_bindings WHERE node_id=? AND revision=?)",
            (
                now.isoformat(),
                row["node_id"],
                row["state"],
                row["updated_at"],
                row["node_id"],
                row["revision"],
            ),
        )
        if cursor.rowcount != 1:
            continue
        policy = json.loads(row["completion_json"])
        evidence_sequence, evidence_event_id = _evidence_event(
            connection,
            policy,
            observed_watermark=observed_watermark,
            receipt_validator=receipt_validator,
        )
        causation = "evidence" if evidence_sequence is not None else "unresolved"
        EventStore(connection).append(
            connection,
            EventInput(
                event_type="work_graph.reconciled",
                aggregate_type="work_node",
                aggregate_id=row["node_id"],
                payload={
                    **observed,
                    "causation": causation,
                    "evidence_sequence": evidence_sequence,
                    "evidence_event_id": evidence_event_id,
                    "observed_watermark": int(observed_watermark),
                    "trigger_sequence": trigger_sequence,
                    "to_state": "done",
                },
                occurred_at=now.isoformat(),
            ),
        )
        results.append(observed)
    return results


#: INFRA-349 vertical A: the SAME affected-set query
#: ``SubagentPackets.backfill_parent_edges`` runs per project, applied
#: globally (every project) by the repair tick so a packet row that
#: predates ``create`` writing its ``kind='parent'`` edge gains one on
#: the existing reconcile cadence -- never a separate command or
#: migration.
#:
#: Sol correction 819f87ec (packet 1, Important): the ``NOT EXISTS``
#: predicate matches on ``we.project_key = sp.project_key`` as well as
#: the ``(from_node, to_node, kind)`` triple -- an exact-looking parent
#: row owned by a DIFFERENT project no longer excludes the packet from
#: this affected set. Without that clause a foreign-owned exact row
#: hid the packet from ``classify_packet_parent_in`` entirely, and
#: ``backfill_packet_parent_edges_in`` reported 0 (nothing to do) while
#: the packet stayed permanently parentless in its own project's graph.
_MISSING_PACKET_PARENT_EDGES_SQL = (
    "SELECT sp.packet_id AS packet_id, sp.issue_id AS issue_id, "
    "'packet:' || sp.packet_id AS from_node, "
    "'issue:' || sp.issue_id AS to_node, sp.project_key AS project_key, "
    "sp.created_at AS created_at "
    "FROM subagent_packets sp WHERE NOT EXISTS ("
    "  SELECT 1 FROM work_edges we "
    "  WHERE we.from_node = 'packet:' || sp.packet_id "
    "  AND we.to_node = 'issue:' || sp.issue_id "
    "  AND we.kind = 'parent'"
    "  AND we.project_key = sp.project_key"
    ")"
)


def backfill_packet_parent_edges_in(connection) -> int:
    """Insert the missing ``kind='parent'`` edge for every packet that
    has none, on the caller's connection. Idempotent: a repeat inserts
    nothing. Returns the number of edges inserted by this call.

    Sol correction 518079a3 (INFRA-349 packet 2): migration 0109 moved
    ``work_edges``'s identity to ``(from_node, to_node, kind)``, so a
    missing parent edge is never suppressed by an existing
    ``kind='prerequisite'`` row for the identical
    ``packet:<id> -> issue:<id>`` endpoint pair -- the parent fact is
    inserted and exposed alongside it.

    Sol correction 518079a3 (packet 2, rework): a bare ``INSERT OR
    IGNORE`` scan (the prior shape) can durably plant a foreign-owned
    pair -- issue:/packet: node ids are shared grammar, so a different
    project can already own this exact endpoint pair under another
    kind. This preflights the WHOLE affected set (every packet still
    missing its parent edge, across every project) on this one
    connection with the SAME shared ownership predicate
    ``WorkGraphStore.upsert_edge_in`` and :meth:`SubagentPackets.create`
    apply, and only once every candidate pair clears does any insert
    happen. Raises :class:`~hermes_orchestrator.project_work_graph.WorkEdgeForeignOwner`
    (no write at all -- not even the pairs that would have been fine)
    when any single pair is foreign-owned; :func:`tick` catches it and
    reports the refusal rather than letting one foreign pair abort the
    rest of that tick's repair work.

    Sol correction 69e54e2a (packet 2, Important): the ownership proof
    above only ever compared the EXPECTED endpoint pair against
    itself -- it never proved a packet had no DIFFERENT durable parent
    already. A same-project row for ``packet:<id>`` pointing at the
    wrong issue used to silently suppress the ``INSERT OR IGNORE``
    below (``work_edges_single_parent_idx`` allows at most one
    ``kind='parent'`` row per packet) while this function still
    reported that packet as successfully backfilled. Every candidate
    is now ALSO classified with
    :func:`~hermes_orchestrator.project_work_graph.classify_packet_parent_in`
    (reads every ``kind='parent'`` row for the packet) in the SAME
    preflight sweep; a conflicting classification raises
    :class:`~hermes_orchestrator.project_work_graph.PacketParentConflict`
    (also caught by :func:`tick`, zero writes) exactly like a
    foreign-owned pair does. Each surviving insert is checked
    (``rowcount == 1``, raising ``RuntimeError`` otherwise) instead of
    ``INSERT OR IGNORE``, so the return value is always the ACTUAL
    number of rows inserted.
    """

    from hermes_orchestrator.project_work_graph import (
        PacketParentConflict,
        assert_edge_pair_owner_in,
        classify_packet_parent_in,
        parse_packet_parent_conflict,
    )

    missing = connection.execute(_MISSING_PACKET_PARENT_EDGES_SQL).fetchall()
    for row in missing:
        classification = classify_packet_parent_in(
            connection,
            packet_id=str(row["packet_id"]),
            issue_id=str(row["issue_id"]),
            project_key=str(row["project_key"]),
        )
        if classification.startswith("conflict:"):
            actual_to_node, actual_project_key = parse_packet_parent_conflict(
                classification
            )
            raise PacketParentConflict(
                str(row["packet_id"]),
                expected_to_node=str(row["to_node"]),
                expected_project_key=str(row["project_key"]),
                actual_to_node=actual_to_node,
                actual_project_key=actual_project_key,
            )
        assert_edge_pair_owner_in(
            connection,
            from_node=str(row["from_node"]),
            to_node=str(row["to_node"]),
            project_key=str(row["project_key"]),
        )
    inserted = 0
    for row in missing:
        cursor = connection.execute(
            "INSERT INTO work_edges "
            "(from_node, to_node, project_key, kind, created_at) "
            "VALUES (?, ?, ?, 'parent', ?)",
            (
                str(row["from_node"]),
                str(row["to_node"]),
                str(row["project_key"]),
                str(row["created_at"]),
            ),
        )
        if cursor.rowcount != 1:
            raise RuntimeError(
                "expected exactly one parent edge insert for packet "
                f"{row['packet_id']!r}, got rowcount={cursor.rowcount}"
            )
        inserted += 1
    return inserted


def tick(
    database,
    *,
    now: datetime,
    limit: int = 64,
    state_dir: Path | None = None,
    receipt_validator: ReceiptValidator | None = None,
) -> list[dict]:
    """Bounded repair driven by the durable event watermark.

    ``state_dir``/``receipt_validator`` (INFRA-339 packet 3) are threaded
    straight through to each ``reconcile_in`` call this tick makes -- see
    that function's docstring. Without either, a ``verification_receipt``
    binding a restart repair sweep revisits can never be proven attested
    and stays incomplete (reason "verification receipt cannot be
    attested"); ``review_merged`` and ``manual`` bindings are unaffected.

    Producers never fan out over bindings (see ``EventStore.append``);
    this is the sole place ``work_node_bindings`` is walked, and it never
    processes more than ``limit`` per call. A binding is stale when its
    own ``checked_sequence`` trails ``work_graph_repair.event_watermark``.
    Every binding this tick considers -- reconciled or not -- advances to
    at least the watermark observed when the tick began, so a quiet
    binding is not reconsidered until a later event moves the watermark
    past it again. When a binding's own reconciliation appends a
    ``work_graph.reconciled`` event, that event advances the watermark
    too (repair is not hidden from the ledger it repairs); this binding's
    ``checked_sequence`` is advanced to include that effect so it is not
    mistaken for stale again by its own repair on the very next tick.

    A durable 60-second sweep additionally forces a bounded batch of
    bindings to be reconsidered even when nothing looks stale by
    watermark -- the one case genuine drift can hide from it entirely: a
    write recording no event at all (e.g. a review row updated directly).
    On a quiet ledger (no new events, nothing completing) every binding
    the sweep visits collapses back to the same ``checked_sequence``, so
    ordering candidates by ``checked_sequence`` alone would pick the same
    low-``node_id`` batch every 60 seconds forever and never reach the
    rest. Instead the sweep tracks its own durable position,
    ``work_graph_repair.sweep_cursor`` (the last ``node_id`` it visited),
    and each due sweep continues strictly after it -- wrapping back to
    the start once exhausted -- so it costs no more than an ordinary tick
    and every binding is guaranteed to be revisited over successive
    sweeps, quiet ledger or not.
    """

    # INFRA-349 vertical A: repair missing packet parent edges first, on
    # the same cadence, so the graph read below already sees them.
    #
    # Sol correction 518079a3 (packet 2, rework): a foreign-owned pair
    # anywhere in the affected set makes ``backfill_packet_parent_edges_in``
    # raise ``WorkEdgeForeignOwner`` with zero writes (the transaction
    # below rolls back, harmlessly, over nothing) -- caught here so one
    # foreign pair never aborts this tick's OTHER repair work (the
    # binding reconciliation loop below still runs); the refusal is
    # reported instead of a silent partial backfill.
    #
    # Sol correction 69e54e2a (packet 2, Important): a packet whose
    # durable parent already conflicts with its expected
    # issue/project -- a fact ``WorkEdgeForeignOwner`` alone never
    # catches -- makes the same function raise
    # ``PacketParentConflict`` instead, with the identical zero-write
    # guarantee; caught here the same way.
    from hermes_orchestrator.project_work_graph import (
        PacketParentConflict,
        WorkEdgeForeignOwner,
    )

    backfill_refusal: str | None = None
    try:
        with database.transaction() as _backfill_connection:
            backfilled_parent_edges = backfill_packet_parent_edges_in(
                _backfill_connection
            )
    except (WorkEdgeForeignOwner, PacketParentConflict) as exc:
        backfilled_parent_edges = 0
        backfill_refusal = str(exc)
    if limit < 1:
        raise ValueError("limit must be positive")
    # INFRA-609: a cancelled roadmap node never blocks live work. Every
    # prerequisite link still leaving one is moved onto its live
    # replacement (duplicate/superseded) or removed (obsolete) -- one
    # transaction of its own, like the backfill above, so the graph read
    # below already sees the released links. Replay writes nothing: a
    # released node has no outgoing prerequisite link left to find.
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.project_work_graph import WorkGraphStore

    release_store = WorkGraphStore(
        database, events=EventStore(database), now=lambda: now
    )
    with database.transaction() as _release_connection:
        released = release_store.release_cancelled_prerequisites_in(
            _release_connection
        )
    with database.transaction() as connection:
        repair = connection.execute(
            "SELECT event_watermark, repaired_at, sweep_cursor "
            "FROM work_graph_repair WHERE singleton=1"
        ).fetchone()
        watermark = int(repair["event_watermark"]) if repair is not None else 0
        repaired_at = repair["repaired_at"] if repair is not None else None
        cursor = repair["sweep_cursor"] if repair is not None else ""
        due = repaired_at is None or now - datetime.fromisoformat(
            repaired_at
        ) >= timedelta(seconds=60)
        if due:
            candidates = connection.execute(
                "SELECT node_id FROM work_node_bindings WHERE node_id>? "
                "ORDER BY node_id LIMIT ?",
                (cursor, limit),
            ).fetchall()
            if len(candidates) < limit:
                candidates = (
                    candidates
                    + connection.execute(
                        "SELECT node_id FROM work_node_bindings WHERE node_id<=? "
                        "ORDER BY node_id LIMIT ?",
                        (cursor, limit - len(candidates)),
                    ).fetchall()
                )
            next_cursor = candidates[-1]["node_id"] if candidates else ""
            connection.execute(
                "INSERT INTO work_graph_repair(singleton, event_watermark, "
                "repaired_at, sweep_cursor) VALUES (1, ?, ?, ?) ON CONFLICT"
                "(singleton) DO UPDATE SET repaired_at=excluded.repaired_at, "
                "event_watermark=MAX(event_watermark, excluded.event_watermark), "
                "sweep_cursor=excluded.sweep_cursor",
                (watermark, now.isoformat(), next_cursor),
            )
        else:
            candidates = connection.execute(
                "SELECT node_id FROM work_node_bindings WHERE checked_sequence<? "
                "ORDER BY checked_sequence, node_id LIMIT ?",
                (watermark, limit),
            ).fetchall()
        results = []
        if backfill_refusal is not None:
            results.append(
                {
                    "repair": "packet_parent_edges",
                    "refused": backfill_refusal,
                }
            )
        elif backfilled_parent_edges:
            results.append(
                {
                    "repair": "packet_parent_edges",
                    "inserted": backfilled_parent_edges,
                }
            )
        if released:
            results.append(
                {"repair": "cancelled_prerequisites", **released.as_dict()}
            )
        for candidate in candidates:
            node_id = candidate["node_id"]
            results.extend(
                reconcile_in(
                    connection,
                    node_id=node_id,
                    observed_watermark=watermark,
                    state_dir=state_dir,
                    receipt_validator=receipt_validator,
                    now=now,
                )
            )
            advanced = connection.execute(
                "SELECT event_watermark FROM work_graph_repair WHERE singleton=1"
            ).fetchone()[0]
            connection.execute(
                "UPDATE work_node_bindings SET checked_sequence=? WHERE node_id=?",
                (max(watermark, int(advanced)), node_id),
            )
        return results


#: Event type journaled when :func:`complete_bound_node_in` completes a
#: roadmap node because its bound issue reached Done -- the SAME event
#: type :meth:`~hermes_orchestrator.project_work_graph.WorkGraphStore.
#: set_state` appends for its own (now narrowed, see that method's
#: docstring) manual-recovery path, so a reader walking a roadmap node's
#: state history sees one vocabulary regardless of which of the two ever
#: wrote a given row (INFRA-349).
NODE_STATE_EVENT = "work_graph.node_state"

#: INFRA-609: the ``SET`` fragment every writer that moves
#: ``work_nodes.state`` to a non-cancelled state appends, so a node that
#: leaves ``cancelled`` never carries its old cancellation record
#: forward. (``set_node_state_in`` clears the same three columns for any
#: non-cancelled target; ``upsert_node_in`` keeps them only while the
#: node stays cancelled.)
CLEAR_CANCELLATION_SQL = (
    "cancel_reason = NULL, replaced_by = NULL, cancelled_at = NULL"
)

#: Event type journaled -- purely a diagnostic trail, never the row of
#: record -- when an issue reaches Done but its bound node's own
#: completion policy is NOT satisfied by that alone: a
#: ``verification_receipt`` policy (always) or a ``review_merged`` policy
#: whose named review is not (yet) proven merged at the exact bound sha.
#: The node stays exactly as found; only :func:`reconcile_in` (already
#: composed ahead of every Done write via
#: ``CompletionBarrier.check_in``/``guard_done_in``) or a fresh
#: ``verification_receipt.recorded``/``review.merged`` event can move it
#: from here -- never a second manual alias-completion command.
COMPLETION_DEFERRED_EVENT = "work_graph.completion_deferred"


def _issue_bound_node_row(connection, *, project_key: str, issue_id: str):
    """The one roadmap node bound to ``issue:<issue_id>`` in
    ``project_key``, re-proving the SAME identity
    :func:`current_issue_binding_in` requires (the joined node's own
    ``issue_id`` column must equal ``issue_id``, never merely the
    ``execution_node`` text) -- or ``None`` when no such binding exists,
    which is a legitimate shape (not every admitted issue has a roadmap
    node) rather than an error worth raising into a Done-transition
    caller.

    ``work_node_bindings.execution_node`` is NOT unique (``node_id`` is
    its primary key), so an issue CAN be bound by more than one node.
    INFRA-408: the row is therefore ordered by ``node_id`` and bounded
    to one, so the node this returns is a durable identity rather than
    whichever row SQLite's plan reached first. Both readers -- the Done
    transition (:func:`complete_bound_node_in`) and the residual
    inventory's skip (:func:`node_settled_by_issue_completion_in`) --
    go through this function, so they always name the SAME node. Any
    OTHER node bound to the same issue is left untouched and keeps
    blocking as a nonterminal residual, which holds the issue with
    ``completion.scope_required`` exactly as it should.

    INFRA-454: with no binding at all, the issue's own node is its one
    unbound, non-cancelled node carrying ``issue_id`` (see below), under
    the implicit ``manual`` policy. The terminal ownership finalizer
    (``terminal_ownership._work_node_active``) asks through this same
    function too, so all three readers agree.
    """

    bound = connection.execute(
        "SELECT n.*, b.completion_json, b.revision AS binding_revision "
        "FROM work_node_bindings b JOIN work_nodes n USING(node_id) "
        "WHERE n.project_key=? AND b.execution_node=? AND n.issue_id=? "
        "ORDER BY n.node_id LIMIT 1",
        (project_key, f"issue:{issue_id}", issue_id),
    ).fetchone()
    if bound is not None:
        return bound
    # INFRA-454: most roadmap nodes are never bound -- import and upsert
    # set ``work_nodes.issue_id`` and nothing else (live 2026-09-22: 103
    # of 107 planned/running issue nodes had no binding row). With no
    # binding, the ONE non-cancelled node carrying this issue's id and no
    # binding to anything is the issue's own node under the implicit
    # ``manual`` policy: the issue reaching Done is its completion. Two
    # or more such nodes are ambiguous and name none, so each keeps
    # blocking as a residual, exactly as before.
    unbound = connection.execute(
        "SELECT n.*, '{\"kind\":\"manual\"}' AS completion_json, "
        "NULL AS binding_revision FROM work_nodes n "
        "WHERE n.project_key=? AND n.issue_id=? AND n.state != 'cancelled' "
        "AND NOT EXISTS (SELECT 1 FROM work_node_bindings b "
        "WHERE b.node_id = n.node_id) "
        "ORDER BY n.node_id LIMIT 2",
        (project_key, issue_id),
    ).fetchall()
    return unbound[0] if len(unbound) == 1 else None


def _defer_completion_once(
    connection, row, *, reason: str, issue_id: str, evidence: str
) -> None:
    """Journal :data:`COMPLETION_DEFERRED_EVENT` for ``row`` at most once
    per distinct ``reason`` -- a replayed Done write for an issue whose
    bound node is already durably deferred for the identical reason (the
    caller's own transition retried, or a second Done path reaching the
    same issue) never re-appends an identical diagnostic row, mirroring
    :meth:`completion_barrier.CompletionBarrier._append_scope_required_once`'s
    own dedup shape. This is purely a diagnostic trail -- the row of
    record for the node's own state is always ``work_nodes.state``
    itself, never re-derived from this event.
    """

    newest = connection.execute(
        "SELECT payload_json FROM events WHERE event_type=? "
        "AND aggregate_type='work_node' AND aggregate_id=? "
        "ORDER BY sequence DESC LIMIT 1",
        (COMPLETION_DEFERRED_EVENT, row["node_id"]),
    ).fetchone()
    if newest is not None:
        existing = json.loads(str(newest["payload_json"]))
        if existing.get("reason") == reason:
            return
    EventStore(connection).append(
        connection,
        EventInput(
            event_type=COMPLETION_DEFERRED_EVENT,
            aggregate_type="work_node",
            aggregate_id=row["node_id"],
            payload={
                "node_id": row["node_id"],
                "issue_id": issue_id,
                "reason": reason,
                "evidence": evidence,
            },
        ),
    )


#: :func:`_issue_done_settles_bound_node`'s deferral reason when the
#: bound node carries a ``verification_receipt`` policy -- independent
#: evidence that only its own attested receipt can close.
VERIFICATION_NODE_DEFERRED = (
    "verification_receipt policy completes only through its own "
    "attested receipt (graph_lifecycle.reconcile_in), never "
    "through the bound issue reaching done directly"
)

#: :func:`_issue_done_settles_bound_node`'s deferral reason when the
#: bound node names a ``review_merged`` policy the reviews table does
#: not (yet) prove.
REVIEW_MERGED_NODE_DEFERRED = "review-merged proof absent for the bound review"


def _issue_done_settles_bound_node(
    connection, row
) -> tuple[str | None, dict[str, str] | None, str | None]:
    """Would this issue's OWN Done write complete its bound roadmap node?

    The single decision behind :func:`complete_bound_node_in`'s policy
    branch, extracted (INFRA-408) so the residual inventory can ask the
    same question without a second copy of the rule. ``row`` is
    :func:`_issue_bound_node_row`'s row.

    Returns ``(policy kind, review identity, deferral reason)``. A
    deferral reason means the node is NOT settled by the issue's
    completion and stays exactly as found -- a
    ``verification_receipt`` policy (always: only its own attested
    receipt closes it) or a ``review_merged`` policy the reviews table
    does not yet prove at the exact bound ``reviewed_sha``. ``None``
    means the issue reaching Done IS the explicit action this policy
    requires (``manual``, and any future kind not special-cased here).
    """

    policy = json.loads(row["completion_json"])
    kind = policy.get("kind")
    if kind == "verification_receipt":
        return kind, None, VERIFICATION_NODE_DEFERRED
    if kind == "review_merged":
        review = connection.execute(
            "SELECT * FROM reviews WHERE review_id=?", (policy["review_id"],)
        ).fetchone()
        satisfied = review is not None and all(
            (
                review["state"] == "merged",
                bool(review["merge_sha"]),
                review["project_key"] == row["project_key"],
                review["issue_id"] == row["issue_id"],
                review["reviewed_sha"] == policy["reviewed_sha"],
            )
        )
        if not satisfied:
            return kind, None, REVIEW_MERGED_NODE_DEFERRED
        return (
            kind,
            {
                "review_id": str(review["review_id"]),
                "reviewed_sha": str(review["reviewed_sha"]),
                "merge_sha": str(review["merge_sha"]),
            },
            None,
        )
    return kind, None, None


def node_settled_by_issue_completion_in(
    connection, *, project_key: str, issue_id: str
) -> str | None:
    """INFRA-408: the roadmap node id the issue's own Done write will
    complete in the SAME transaction, or ``None``.

    The deadlock this exists to break: ``queue.py``'s Done branch
    completes the bound roadmap node through
    :func:`complete_bound_node_in`, in the same transaction as the
    ``admitted_issues`` update -- so for a ``manual`` policy the issue
    reaching Done IS how that node reaches Done. But
    ``residual_completion.observe_residuals`` reported that very node,
    still ``planned``, as a blocking residual of the very issue whose
    completion would close it, and
    ``completion_barrier.CompletionBarrier.check_in`` therefore held
    the issue short of Done forever. The only way out was a human
    running ``completion-dispose --disposition obsolete`` -- which is
    exactly what stranded 1ALL-3434, 3340, 3042, 2986 and 3027 on
    2026-09-20.

    A node this function names is not residual work at all: it is the
    issue's own completion bookkeeping, settled atomically with the
    Done write. A node it does NOT name -- no binding, an already-done
    node, a ``verification_receipt`` policy, or a ``review_merged``
    policy still short of its proof -- is genuinely outstanding after
    the issue completes and keeps blocking exactly as before.
    """

    row = _issue_bound_node_row(
        connection, project_key=project_key, issue_id=issue_id
    )
    if row is None or row["state"] == "done":
        return None
    _, _, defer_reason = _issue_done_settles_bound_node(connection, row)
    return None if defer_reason is not None else str(row["node_id"])


def complete_bound_node_in(
    connection,
    project_key: str,
    issue_id: str,
    *,
    evidence: str,
    now: datetime,
) -> dict | None:
    """The ONE shared completion path composed on the SAME transaction as
    every durable admitted-issue Done write (INFRA-349): ``queue.py``'s
    ``QueueService.complete`` and ``QueueService._apply_transition``'s
    ``IssueState.DONE`` branch -- reached by every ``transition``/
    ``transition_if``/``transition_if_in`` caller, including
    ``reviews.py``'s ``_transition_after_merge`` (the post-merge Done
    CAS) and every residual completion disposition's own follow-on
    ``queue.complete`` call -- all route through this single helper
    instead of leaving roadmap-node completion to a second, manual
    ``work-graph set-state`` command (the production acceptance fixture:
    a supported completion disposition settled an admitted issue Done
    while its bound roadmap node stayed ``planned``, and a successor
    waiting on that node needed an explicit ``set-state`` to become
    eligible -- exactly the duplicate ownership this closes).

    Looks up the roadmap node bound to ``issue:<issue_id>`` in
    ``project_key`` (see :func:`_issue_bound_node_row`). No binding at
    all is a legitimate shape (not every admitted issue has a roadmap
    node) and is a silent no-op, returning ``None``. An already-``done``
    node is idempotent -- also a no-op (``changed: False``): replaying an
    issue's completion (or reaching this helper a second time after
    :func:`reconcile_in` already completed the SAME node earlier in the
    SAME transaction, e.g. via ``CompletionBarrier.check_in``'s own
    ``reconcile_in`` call immediately ahead of the Done CAS) never
    double-writes or double-journals.

    A ``verification_receipt`` policy is NEVER settled here -- it is
    independent evidence that completes purely through its own attested
    receipt (:func:`reconcile_in`); this call journals
    :data:`COMPLETION_DEFERRED_EVENT` explaining why the node stayed
    planned and returns without writing ``work_nodes.state``. A
    ``review_merged`` policy is settled here ONLY when the review table
    already proves the named review ``merged`` at the exact bound
    ``reviewed_sha`` (the identical proof :func:`observe_binding`
    requires) -- when that proof is absent the node likewise stays
    planned, journaled the same way, so a caller can never race ahead of
    the review actually merging. Every other policy kind (``manual``, and
    any future kind this module has not yet special-cased) completes
    immediately: the bound issue reaching Done IS the explicit action a
    ``manual`` policy has always required -- this helper is that action's
    one durable expression, never a second competing writer.

    ``evidence`` is a plain string -- the disposition id, merge sha, or
    completion evidence/reason text already at hand in the caller's own
    Done-transition context -- journaled verbatim under BOTH ``reason``
    and ``evidence`` on the ``work_graph.node_state`` event, mirroring
    every other writer of that event type (``WorkGraphStore.set_state``,
    ``graph_same_scope``). This is deliberately the same top-level string
    shape ``ReviewService``'s own external-integration recovery already
    reads back off this exact event type (matching a candidate/
    integration sha pair by substring containment) -- never a nested
    structure that would need its own separate reader.

    INFRA-361 (Sol correction 0d222b2c, packet 2): this is also the ONE
    place the review-custody fence is composed for every admitted-issue
    Done write. Because ``QueueService.complete`` and
    ``QueueService._apply_transition``'s ``IssueState.DONE`` branch both
    call this on the SAME connection as their own ``admitted_issues``
    update, a :class:`~hermes_orchestrator.review_custody.
    ReviewCustodyActive` raised here rolls back the WHOLE completion --
    the Done row, its ``issue.completed``/``issue.transitioned`` event,
    the closed work claims, and this node write alike -- so an issue
    whose current candidate is still held by a delivered/admitted wake
    or an unsettled submitted verdict can never be completed out from
    under its own review. The check runs BEFORE the bound-node lookup,
    so it fences an issue with no roadmap node exactly as it fences one
    with a node. The verdict's own settlement is exempt by the durable
    merged-review discriminator documented in ``review_custody``; the
    supported way out of a fenced completion whose channel or lease is
    gone is ``ReviewService.recover_submitted_verdict``.
    """

    require_no_review_custody_in(
        connection,
        project_key=project_key,
        issue_id=issue_id,
        action="issue completion",
    )
    row = _issue_bound_node_row(connection, project_key=project_key, issue_id=issue_id)
    if row is None:
        return None
    if row["state"] == "done":
        return {"node_id": row["node_id"], "state": "done", "changed": False}

    kind, review_identity, defer_reason = _issue_done_settles_bound_node(
        connection, row
    )
    if defer_reason is not None:
        _defer_completion_once(
            connection,
            row,
            issue_id=issue_id,
            evidence=evidence,
            reason=defer_reason,
        )
        return {"node_id": row["node_id"], "state": row["state"], "changed": False}

    cursor = connection.execute(
        "UPDATE work_nodes SET state='done', parked_reason=NULL, "
        f"{CLEAR_CANCELLATION_SQL}, updated_at=? "
        "WHERE node_id=? AND state=? AND updated_at=?",
        (now.isoformat(), row["node_id"], row["state"], row["updated_at"]),
    )
    if cursor.rowcount != 1:
        # Concurrently completed already -- e.g. ``reconcile_in`` closed
        # the same node earlier in THIS transaction (``CompletionBarrier.
        # check_in`` runs it immediately ahead of the Done CAS every
        # caller composes). Idempotent no-op, never a second event.
        return {"node_id": row["node_id"], "state": "done", "changed": False}
    payload: dict[str, object] = {
        "node_id": row["node_id"],
        "state": "done",
        "reason": evidence,
        "evidence": evidence,
        "issue_id": issue_id,
        "completion_policy": kind,
    }
    if review_identity is not None:
        payload.update(review_identity)
    EventStore(connection).append(
        connection,
        EventInput(
            event_type=NODE_STATE_EVENT,
            aggregate_type="work_node",
            aggregate_id=row["node_id"],
            payload=payload,
            occurred_at=now.isoformat(),
        ),
    )
    return {"node_id": row["node_id"], "state": "done", "changed": True}



#: The roadmap state an issue's own node reopens to, by the non-terminal
#: issue state it left Done for: ``planned`` while queued, ``blocked``
#: while blocked or paused, ``running`` otherwise (in development, and
#: review/QA/post-merge acceptance, which still hold the lane).
_REOPENED_NODE_STATE = {
    "queued": "planned",
    "blocked": "blocked",
    "paused": "blocked",
}


def reopen_bound_node_in(
    connection,
    project_key: str,
    issue_id: str,
    *,
    issue_state: str,
    evidence: str,
    now: datetime,
) -> dict | None:
    """Reopen the issue's own roadmap node from ``done`` -- the inverse of
    :func:`complete_bound_node_in`, composed by ``QueueService.
    _apply_transition`` on the SAME connection as every admitted-issue
    write that moves the issue OUT of Done (INFRA-500): a post-merge CI
    escalation, a same-scope return, a corrections return, or any other
    ``transition``/``transition_if``/``transition_if_in`` caller.

    Identity: the node is :func:`_issue_bound_node_row`'s -- the exact
    node every Done write completes for ``issue_id`` in ``project_key``
    -- and it moves through ``project_work_graph.set_node_state_in``'s
    compare-and-set on ``done`` to the state ``issue_state`` implies
    (:data:`_REOPENED_NODE_STATE`), with no parked reason; ``evidence``
    is the ``work_graph.node_state`` event's reason.

    Only a node the issue's NEXT Done write settles again is reopened:
    the ``manual`` policy, explicit or implicit (an unbound node). A
    ``review_merged`` node is proof its named review merged, and a
    ``verification_receipt`` node closes only through its own receipt;
    reopening either would leave it unsettleable by the rework's Done
    write and strand that write in the completion barrier, so both stay
    ``done``. ``None`` (no write) for those, for no node, and for a node
    not ``done`` -- so a replay writes nothing.

    Dependents need no write: ``build_graph`` derives readiness from the
    prerequisite's live state, so an unstarted dependent is parked
    "waiting on" the node from this commit on, and a started one keeps
    running.
    """

    from hermes_orchestrator.project_work_graph import set_node_state_in

    row = _issue_bound_node_row(connection, project_key=project_key, issue_id=issue_id)
    if row is None or row["state"] != "done":
        return None
    if json.loads(row["completion_json"]).get("kind") != "manual":
        return None
    node_id = str(row["node_id"])
    state = _REOPENED_NODE_STATE.get(issue_state, "running")
    set_node_state_in(
        connection,
        EventStore(connection),
        node_id,
        state,
        reason=evidence,
        expected_state="done",
        now=now,
        clear_parked_reason=True,
    )
    return {"node_id": node_id, "state": state}
