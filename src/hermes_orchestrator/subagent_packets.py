"""Durable subagent-packet ledger (INFRA-186).

Delegating implementation to disjoint Claude subagents needs a durable
contract, not a plan carried only in a prompt. Each packet binds one
bounded unit of work (allowed files, a red test, verification
commands, invariants) to an issue, cell, and lead session before any
subagent is spawned. Reservation is an exactly-once compare-and-swap
keyed on the PreToolUse ``tool_use_id``, so a crashed or duplicated
Agent invocation can never claim the same packet twice; settlement
must match that same ``tool_use_id``, so only the reserving invocation
can report its own outcome. Acceptance is a later, separate step gated
on reviewed evidence (diff scope, red/green proof references) — the
prompt and model output text are never stored here. A reservation
whose tool-use evidence is proven absent (the invocation is no longer
live) expires to ``failed`` so a stuck packet cannot block an issue
forever.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.execution_occupancy import active_workers, resolve_slot_limit
from hermes_orchestrator.graph_lifecycle import (
    CHECKOUT_MOVED,
    WORKTREE_IDENTITY_UNPROVABLE,
    CheckoutMoved,
    WorktreeIdentityUnprovable,
    _append_identity_reseeded,
    _reconciliation_aware,
    compute_worktree_identity,
    resolve_checkout_for_write,
    resolve_planned_checkout_for_write,
    revalidate_resolved_checkout,
)
from hermes_orchestrator.project_decommission import project_is_decommissioned

if TYPE_CHECKING:
    # INFRA-386: type-only -- ``worktrees`` imports ``intent_revision``
    # -> ``system_winddown`` -> ``checkpoints`` -> ``lead_children``,
    # which imports THIS module, so a runtime import here would cycle.
    # ``self.worktree_leases`` is only ever called through (duck-typed),
    # never constructed or isinstance-checked, so no runtime import is
    # needed at all.
    from hermes_orchestrator.worktrees import WorktreeLeases

#: The tiers a subagent packet may name. :meth:`SubagentPackets.plan`
#: validates ``model_tier`` against this tuple and refuses anything else
#: (``PacketRefused("unknown model tier ...")``), so a tier absent here
#: cannot be launched as a child at all.
#: INFRA-476: ``opus`` is admitted alongside the original three -- the
#: Builder lead now runs on Opus itself, and a child it delegates a
#: bounded implementation slice to must be able to name the same tier.
PACKET_MODEL_TIERS = ("haiku", "sonnet", "opus", "fable")

# INFRA-256 (silent out-of-claim return): a reader failure for the
# changed-path set is treated exactly like an unreadable worktree for
# ``_measure`` -- refuse the transition rather than guess.
_CHANGED_PATHS_READ_ERRORS = (OSError, subprocess.CalledProcessError)

# INFRA-215 (live six-child cap failure): the project contract permits
# at most this many actively executing Fable children for one project
# at a time. Enforced at the launch boundary -- inside reserve()'s own
# transaction, immediately before the planned -> reserved CAS -- so a
# durable "reserved" row can never outnumber the cap even under
# concurrent PreToolUse gate invocations racing the same sqlite
# transaction lock. Additional valid packets simply stay planned and
# reserve as soon as capacity is released by a settlement.
#
# INFRA-359: an alias of ``execution_occupancy.MAX_BUILDER_EXECUTION_
# SLOTS`` -- the gate itself no longer counts this cell's own reserved
# packets against a literal ``6``; it counts every current Builder
# WORKER project-wide (``execution_occupancy.active_workers``) against
# a resolved ``limit`` (default :func:`~hermes_orchestrator.
# execution_occupancy.resolve_slot_limit`). Kept as a module constant
# so every historical importer (``project_work_graph``, ``scheduler``,
# ``work_context``, dashboards) keeps working unchanged.
MAX_ACTIVE_CHILDREN = 6

_SETTLEMENT_OUTCOMES = ("completed", "failed", "capped")

_ABSENT_BLOB = "absent"

# INFRA-280 (Sol correction 3039b114, packet 3 rework): packet
# prerequisites are durable ``work_edges`` rows now, not the legacy
# ``depends_on_json`` column (kept only for historical readability --
# see migration 0108). They use the SAME ``kind='prerequisite'``
# ``WorkGraphStore.upsert_edge_in`` already writes by default for every
# other prerequisite edge -- there is only one durable prerequisite
# meaning, never a packet-specific ``kind`` -- so a packet dependency
# is identified by its endpoints alone: ``from_node``/``to_node`` use
# the exact ``packet:<packet_id>`` vocabulary
# ``project_work_graph.packet_node_id`` produces, and project ownership
# (enforced by ``WorkGraphStore.upsert_edge_in`` and the schema-108
# compatibility step) keeps one project from ever colliding with
# another's edge for the same pair. The node-id prefix is duplicated
# here, not imported, because ``project_work_graph`` already imports
# ``MAX_ACTIVE_CHILDREN`` from this module -- importing it back would
# cycle.
_PACKET_NODE_PREFIX = "packet:"


def _packet_node_id(packet_id: str) -> str:
    return f"{_PACKET_NODE_PREFIX}{packet_id}"


# INFRA-349 (vertical A): a packet's graph-visible parent is its own
# parent issue, named with the SAME ``issue:<issue_id>`` vocabulary
# ``project_work_graph.issue_node_id`` produces. Duplicated here rather
# than imported for the same reason ``_PACKET_NODE_PREFIX`` is
# duplicated above: ``project_work_graph`` already imports from this
# module (``MAX_ACTIVE_CHILDREN``), so importing back would cycle.
_ISSUE_NODE_PREFIX = "issue:"


def _issue_node_id(issue_id: str) -> str:
    return f"{_ISSUE_NODE_PREFIX}{issue_id}"


def _dependency_packet_id(from_node: str) -> str:
    """The dependency packet id encoded in a ``work_edges.from_node``
    naming a packet -- strips the ``packet:`` prefix, or returns the
    node id unchanged for a malformed/foreign one so a lookup against
    it simply misses rather than raising."""

    if from_node.startswith(_PACKET_NODE_PREFIX):
        return from_node[len(_PACKET_NODE_PREFIX) :]
    return from_node


# INFRA-359 (correction 138928fb, P3): ``_settle_in``'s boundary-
# violation refusal text embeds the exact offending-paths list it
# already journaled durably in the ``subagent_packet.boundary_violation``
# event (e.g. "... allowed_files: ['a.py', 'b.py']"). When a caller
# passes that same refusal text through as ``quarantine_by_invocation_in``'s
# ``reason``, this recovers the structured list so the
# ``subagent_packet.quarantined`` event can carry it as its own
# ``offending_paths`` field rather than leaving readers to re-parse
# prose. A ``reason`` that does not carry this exact shape (any other
# boundary reason, an operator note, a recovery-sweep message) simply
# has nothing to extract -- never an error.
_OFFENDING_PATHS_IN_REASON = re.compile(r"allowed_files:\s*(\[.*\])\s*$")


def _offending_paths_from_reason(reason: str) -> list[str] | None:
    match = _OFFENDING_PATHS_IN_REASON.search(reason)
    if match is None:
        return None
    try:
        parsed = ast.literal_eval(match.group(1))
    except (SyntaxError, ValueError):
        return None
    if not isinstance(parsed, list) or not all(
        isinstance(item, str) for item in parsed
    ):
        return None
    return parsed


class PacketRefused(ValueError):
    """The requested packet creation or transition violates the ledger's
    contract (unknown tier, foreign session, stale CAS, and similar)."""


class PacketWorktreeIdentityUnprovable(PacketRefused):
    """Typed refusal (finding 6, pre-submission critique correction
    18656c91) for :meth:`SubagentPackets.create` translating a raw
    :class:`~hermes_orchestrator.graph_lifecycle.WorktreeIdentityUnprovable`
    into its own durable, zero-write refusal. A :class:`PacketRefused`
    subclass, so an existing ``except PacketRefused`` catcher keeps
    working unchanged; ``code`` is the stable, string-match-free member
    a caller branches on instead, always
    :data:`~hermes_orchestrator.graph_lifecycle.WORKTREE_IDENTITY_UNPROVABLE`."""

    code = WORKTREE_IDENTITY_UNPROVABLE


class PacketCheckoutMoved(PacketWorktreeIdentityUnprovable):
    """Typed, zero-write refusal (INFRA-371 correction 34c0d70b, Sol
    packet 1, critical) for :meth:`SubagentPackets.create` when
    :func:`hermes_orchestrator.graph_lifecycle.revalidate_resolved_
    checkout` proves, immediately before the INSERT, that the checkout
    ``worktree`` named at resolution time no longer stands behind it (a
    symlink retarget, a rename swap, or a changed/removed identity
    marker in between). A :class:`PacketWorktreeIdentityUnprovable`
    (and so :class:`PacketRefused`) subclass, so every existing catcher
    keeps working; ``code`` is
    :data:`~hermes_orchestrator.graph_lifecycle.CHECKOUT_MOVED`. The
    whole transaction rolls back; a retry resolves the path afresh."""

    code = CHECKOUT_MOVED


#: INFRA-585 correction 9c01fce3 packet 4: the reservation-time proof
#: that a scratch checkout created for a pre-minted packet carries the
#: identity the packet was planned with failed.
CHECKOUT_IDENTITY_MISMATCH = "checkout_identity_mismatch"


class PacketCheckoutIdentityMismatch(PacketRefused):
    """Typed, zero-write reservation refusal (INFRA-585 correction
    9c01fce3 packet 4): the checkout a provisioned packet is reserved in
    does not compute the ``worktree_identity`` the packet was planned
    with, or its identity cannot be computed at all. The reservation
    transaction rolls back; the packet stays ``planned``. ``code`` is
    :data:`CHECKOUT_IDENTITY_MISMATCH`."""

    code = CHECKOUT_IDENTITY_MISMATCH


#: INFRA-585 correction 9c01fce3 packet 4: the scratch checkout a
#: packet is planned in could not be created at reservation.
CHECKOUT_UNPROVISIONED = "checkout_unprovisioned"


class PacketCheckoutUnprovisioned(PacketRefused):
    """Typed reservation refusal (INFRA-585 correction 9c01fce3 packet
    4): the correction group checkout a packet is planned in is missing
    and could not be created (a conflicting path or held branch, a git
    failure, the lane branch gone, or the correction no longer
    unresolved). Raised by the checkout provisioner before the
    reservation transaction opens, so the packet ledger has zero writes;
    the packet stays ``planned`` and a later reservation retries.
    ``code`` is :data:`CHECKOUT_UNPROVISIONED`."""

    code = CHECKOUT_UNPROVISIONED


class PacketBoundaryViolation(PacketRefused):
    """A settlement or acceptance refusal for an out-of-claim path --
    one or more changed paths lie outside the packet's ``allowed_files``
    (INFRA-359, correction 9ed4d43f, P3). Raised only where a durable
    ``subagent_packet.boundary_violation`` event has already been
    journaled, on the same transaction, before this is raised -- never
    for a reader/measurement failure (an unreadable worktree) or any
    other refusal, which stay plain :class:`PacketRefused`. A catcher
    that only names :class:`PacketRefused` still catches this (it is a
    subclass); a caller that must react differently to a proven
    boundary violation -- e.g. quarantining the reservation instead of
    deferring it -- narrows to this type specifically."""


def _read_file_from_disk(path: Path) -> bytes | None:
    """Default byte-reader: ``None`` when the path does not exist, else
    the file's raw bytes. Any other OS-level failure (permissions, a
    directory in place of a file, and similar) propagates as-is."""

    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def reject_packet_in(
    connection: sqlite3.Connection,
    *,
    events: EventStore,
    packet_id: str,
    reason: str,
    stamp: str,
    from_states: Sequence[str] = ("returned", "reserved"),
    detail: Mapping[str, object] | None = None,
) -> bool:
    """The shared ``-> rejected`` CAS core, on the CALLER's connection.

    Factored out of :meth:`SubagentPackets.reject` (INFRA-369) so the
    terminal ownership finalizer can terminalize obsolete packet residue
    inside its own ``BEGIN IMMEDIATE`` with the identical transition and
    journal entry. Never opens or commits a transaction. Only ``state``
    and ``updated_at`` change: evidence, blobs, invocation and linkage
    columns are preserved. Returns ``True`` when exactly this call moved
    the packet (and appended ONE ``subagent_packet.rejected`` event whose
    payload is ``{"reason": reason, **detail}``), ``False`` when the
    packet was not in ``from_states`` (already terminal, or never
    rejectable) -- zero writes in that case.
    """

    placeholders = ",".join("?" for _ in from_states)
    cursor = connection.execute(
        "UPDATE subagent_packets SET state = 'rejected', updated_at = ? "
        f"WHERE packet_id = ? AND state IN ({placeholders})",
        (stamp, packet_id, *from_states),
    )
    if cursor.rowcount != 1:
        return False
    payload: dict[str, object] = {"reason": reason}
    if detail is not None:
        payload.update(detail)
    events.append(
        connection,
        EventInput(
            event_type="subagent_packet.rejected",
            aggregate_type="subagent_packet",
            aggregate_id=packet_id,
            payload=payload,
        ),
    )
    return True


def git_changed_paths(worktree: str) -> frozenset[str]:
    """Default changed-path reader (INFRA-256): the COMPLETE set of
    paths, relative to ``worktree``'s repository root, that differ from
    the base commit or are untracked -- tracked modified, added,
    deleted, and renamed (both the old and the new name are included),
    plus every untracked path.

    Runs exactly one command:
    ``git -C <worktree> status --porcelain=v1 -z --untracked-files=all``.
    Porcelain v1 with ``-z`` NUL-terminates every record so paths with
    spaces or special characters parse unambiguously; a renamed or
    copied entry -- ``R`` or ``C`` appearing in EITHER column of the
    two-character status code, including a rename/copy paired with a
    worktree modification such as ``RM``/``CM`` -- is followed by
    exactly ONE extra NUL-terminated record carrying the old (source)
    path, which is exactly why a plain line-based parse would
    misattribute or drop rename/copy halves, and why treating only
    ``R`` (and not ``C``) as carrying a source token misparses the
    next status record's own path as a bogus source path.
    Both the index (staged) and working-tree (unstaged) dimensions of
    ``git status`` are covered by the two-character status code alone,
    so this single command already reports staged and unstaged
    modifications, staged and unstaged deletions, staged adds, and
    untracked adds -- no second ``git diff`` invocation is needed.

    A ``worktree`` that is not currently a directory measures as no
    changes (``frozenset()``) -- the same "nothing there to account
    for" convention :func:`_read_file_from_disk` applies to a single
    missing file, extended to a whole missing worktree. Any other git
    failure (not a git repository, git itself missing, a real
    permissions problem, and similar) propagates as
    ``subprocess.CalledProcessError`` or ``OSError`` so the caller
    refuses the transition instead of silently measuring nothing.
    """

    if not Path(worktree).is_dir():
        return frozenset()
    completed = subprocess.run(
        [
            "git",
            "-C",
            worktree,
            "status",
            "--porcelain=v1",
            "-z",
            "--untracked-files=all",
        ],
        check=True,
        capture_output=True,
    )
    tokens = completed.stdout.split(b"\x00")
    if tokens and tokens[-1] == b"":
        tokens.pop()
    paths: set[str] = set()
    index = 0
    while index < len(tokens):
        entry = tokens[index]
        index += 1
        if len(entry) < 3:
            continue
        code = entry[:2]
        paths.add(entry[3:].decode())
        if (
            code[0:1] in (b"R", b"C")
            or code[1:2] in (b"R", b"C")
        ):
            # Rename/copy: the next NUL-terminated record is the old
            # (source) path, carried with no status-code prefix of its
            # own. This applies equally to a plain ``R``/``C`` record
            # and to a two-column record where rename/copy shares a
            # column with a worktree modification (e.g. ``RM``/``CM``)
            # -- exactly one source-path token follows in every case.
            paths.add(tokens[index].decode())
            index += 1
    return frozenset(paths)


@dataclass(frozen=True, slots=True)
class SubagentPacket:
    """One durable, exactly-bound unit of delegated implementation work."""

    packet_id: str
    issue_id: str
    project_key: str
    cell_id: str
    session_id: str
    generation: int
    model_tier: str
    effort: str
    allowed_files: tuple[str, ...]
    worktree: str
    depends_on: tuple[str, ...]
    red_test: str
    verification: tuple[str, ...]
    invariants: str
    resource_note: str
    state: str
    evidence: dict[str, Any] | None
    reserved_blobs: Mapping[str, str] | None
    returned_blobs: Mapping[str, str] | None
    created_at: str
    updated_at: str
    package_hash: str | None
    #: INFRA-371 correction db630835 (resume decision): the typed,
    #: durable identity of ``worktree`` (``wt:phys:``, or ``wt:legacy:``
    #: for a pre-correction row unclassifiable at backfill), established
    #: by :meth:`SubagentPackets.create` at write time or backfilled on
    #: first comparison read; ``None`` only for a pre-0120 row nothing
    #: has compared yet.
    worktree_identity: str | None = None


def _optional_text_column(row: sqlite3.Row, name: str) -> str | None:
    """``row[name]`` as text, or ``None`` when the column is absent from
    the row (a caller-shaped SELECT) or NULL."""

    columns = row.keys()
    if name not in columns or row[name] is None:
        return None
    return str(row[name])


class SubagentPackets:
    """Create, reserve, settle, accept, reject, and expire packets."""

    def __init__(
        self,
        database: Database,
        *,
        events: EventStore,
        ids: Callable[[], str] | None = None,
        now: Callable[[], datetime] | None = None,
        read_file: Callable[[Path], bytes | None] | None = None,
        changed_paths: Callable[[str], frozenset[str]] | None = None,
        worktree_identity: Callable[[str], str] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._ids = ids or (lambda: uuid.uuid4().hex)
        self._now = now or (lambda: datetime.now(UTC))
        self._read_file = read_file or _read_file_from_disk
        self._changed_paths = changed_paths or git_changed_paths
        # INFRA-371 correction 18656c91 (P0): the ONE write-boundary
        # identity reader (see ``create``). Production always uses the
        # real :func:`compute_worktree_identity` -- a real checkout, or
        # an existing non-git directory, both get the ONE minted
        # ``wt:phys:<uuid>`` identity; a fake, never-materialized
        # worktree raises typed ``WorktreeIdentityUnprovable``,
        # translated by ``create`` into a zero-write ``PacketRefused``.
        # Injectable, like ``read_file``/``changed_paths`` above, only
        # so a test can supply a deterministic identity of its own.
        self._worktree_identity = worktree_identity or compute_worktree_identity
        # INFRA-386: optional durable worktree-cleanup-request queue,
        # a public, mutable, post-construction injection -- this
        # service is often built before the ``WorktreeLeases`` store it
        # would enqueue against exists. ``None`` (the default) keeps
        # ``accept``'s pre-386 behavior byte-for-byte: no cleanup
        # request is enqueued (a non-lease worktree still gets its
        # durable ``worktree.cleanup_candidate`` event either way, that
        # needs no injected collaborator).
        self.worktree_leases: WorktreeLeases | None = None
        # INFRA-585 correction 9c01fce3 packet 4: optional provisioner of
        # the scratch checkout a packet is planned in, a public,
        # post-construction injection like ``worktree_leases``. Called by
        # ``reserve``/``adopt`` with the packet BEFORE their transaction
        # opens (it may run ``git worktree add``, which never runs under
        # the writer lock). It answers True when it owns the packet's
        # checkout (created, recreated or found it), which makes the
        # reservation prove the checkout's computed identity equals the
        # packet's own before measuring; False leaves the reservation
        # exactly as before. It raises ``PacketRefused`` to refuse with
        # zero packet writes. ``None`` (the default) provisions nothing.
        self.checkout_provisioner: Callable[[SubagentPacket], bool] | None = None

    def _measure(
        self, worktree: str, allowed_files: Sequence[str]
    ) -> dict[str, str]:
        """Measure the sha256 hexdigest of each allowed file's raw bytes
        as read from ``worktree``; a missing file records the sentinel
        ``"absent"``. Propagates any OSError the reader raises for a
        file it cannot account for as simply missing."""

        blobs: dict[str, str] = {}
        for path in allowed_files:
            content = self._read_file(Path(worktree) / path)
            blobs[path] = (
                _ABSENT_BLOB
                if content is None
                else hashlib.sha256(content).hexdigest()
            )
        return blobs

    def create(
        self,
        *,
        issue_id: str,
        project_key: str,
        cell_id: str,
        session_id: str,
        generation: int,
        model_tier: str,
        effort: str,
        allowed_files: Sequence[str],
        worktree: str,
        red_test: str,
        verification: Sequence[str],
        invariants: str,
        resource_note: str,
        depends_on: Sequence[str] = (),
        package_hash: str | None = None,
        premint_repository_identity: str | None = None,
    ) -> SubagentPacket:
        """Plan one packet; refuses an unknown tier, empty ``allowed_files``,
        or a ``depends_on`` naming a packet that does not exist.

        ``package_hash`` (INFRA-215) is the resolved role-package
        snapshot hash active for the cell's seat generation at the
        moment this packet is planned, when known; ``None`` -- what
        every pre-existing packet reads -- means unknown, never "no
        package".

        INFRA-371 correction 18656c91 (P0, the minted physical
        identity): this is the authoritative write boundary for the
        packet's durable, typed, filesystem-independent
        ``worktree_identity``, computed exactly once here from
        ``worktree`` and stored beside the raw path -- every later
        conflict comparison (``build_graph``, ``PacketAdmission``, bind
        renewal, resource transfer, ``select_dispatch``) consumes the
        stored identity and never recomputes it from the path. A
        ``worktree`` that provably is a git checkout right now, or an
        existing non-git directory, both get the ONE minted
        ``wt:phys:<uuid>`` identity (:func:`hermes_orchestrator.
        graph_lifecycle.compute_worktree_identity`). A ``worktree``
        that does not exist AT ALL right now -- a packet planned before
        its worktree is materialized -- is refused typed, with ZERO
        writes, naming the recovery in its message: materialize the
        checkout and retry ``create``.

        Correction 4bb79c5b (Sol packet 1, critical): the identity read
        now runs on THIS method's own transaction's connection (moved
        inside it, rather than before it opens, precisely so it can
        consult durable evidence there first) -- a refusal still leaves
        ZERO rows or events written, since the whole transaction rolls
        back. Before minting a FRESH marker for a ``worktree`` that has
        none, it consults every OTHER live lease/packet row already
        naming this same realpath under a typed ``wt:phys:`` identity
        (:func:`hermes_orchestrator.graph_lifecycle.resolve_and_
        compute_worktree_identity_in`); more than one distinct durable
        identity refuses typed with zero writes, naming every
        conflicting row, rather than mint a THIRD identity and risk two
        live owners of the identical checkout -- exactly the collision
        Sol's packet 1 found in the documented historical-marker
        recovery.

        Correction 45505909 (Sol packet 1, critical): exactly one such
        durable identity reseeds the fresh marker with it instead of an
        ungrounded new uuid, and this method appends ONE
        ``subagent_packet.identity_reseeded`` event -- ever, per
        identity, no matter how many ordinary packets this or any other
        write boundary later plans against the identical
        already-reconciled checkout -- in this SAME transaction as the
        INSERT below, naming the reconciled identity and the durable
        rows it came from (:func:`hermes_orchestrator.graph_lifecycle.
        _append_identity_reseeded`, ``dedupe_by_identity=True``). This
        fires ONLY when ``resolve_and_compute_worktree_identity_in``
        reports actual reseed evidence (this call's own fresh mint from
        the durable seed, or a durable reseed-evidence sidecar surviving
        a rolled-back earlier attempt): an ordinary read of an
        already-established marker that merely happens to equal a live
        durable seed (every subsequent packet planned against a checkout
        some earlier write already reconciled, say) is NEVER treated as
        reconciliation and appends nothing, nor does a fresh mint with
        no durable evidence at all (a genuinely new checkout).

        INFRA-585 correction 9c01fce3 packet 4: ``premint_repository_
        identity`` (the owning project key) is passed ONLY by the rework
        planner for a CI group packet planned in its correction's shared
        scratch checkout, which is created lazily at the packet's first
        reservation (:attr:`checkout_provisioner`). When given (and the
        identity seam is the production one), the filesystem is not read
        at all: the packet is planned with the identity that checkout
        WILL have (or has, since a checkout created for it is seeded
        with it): the one live durable identity
        already naming the path (a sibling group packet), else
        :func:`~hermes_orchestrator.graph_lifecycle.
        premint_worktree_identity` of the project and path; its
        ``checkout_key`` is the path's realpath, so the cleanup sweep's
        pending-packet obligation sees it. The reservation then proves
        the created checkout computes exactly that identity. Every other
        caller (``None``, the default) is resolved exactly as above: a
        missing path is still refused."""

        if model_tier not in PACKET_MODEL_TIERS:
            raise PacketRefused(f"unknown model tier {model_tier!r}")
        allowed = tuple(allowed_files)
        if not allowed:
            raise PacketRefused("allowed_files must be non-empty")
        depends = tuple(depends_on)
        stamp = self._now().isoformat()
        packet_id = self._ids()
        with self._database.transaction() as connection:
            # INFRA-371 correction 34c0d70b (Sol packet 1, critical):
            # ONE resolution of ``worktree`` -- ``checkout_key`` (the
            # canonical comparison key ``durable_live_worktree_identity_
            # matches_in`` indexes on, migration 0123) AND the
            # marker-backed ``worktree_identity`` both derive from that
            # single ``os.path.realpath`` observation, never two (the
            # prior code realpath'd the path here, then let the identity
            # read resolve it AGAIN -- a symlink retarget in between
            # persisted checkout A's key beside checkout B's identity).
            # The result is consumed verbatim below and re-proven right
            # before the INSERT.
            try:
                if premint_repository_identity is not None and (
                    _reconciliation_aware(self._worktree_identity)
                ):
                    # INFRA-585 correction 9c01fce3 packet 4: a CI group
                    # rework packet is planned without touching its
                    # scratch checkout (which may not exist yet, or may
                    # be a stray directory no marker may be written
                    # into); the reservation creates or proves the
                    # checkout and this identity (``_prove_checkout_in``).
                    resolved = resolve_planned_checkout_for_write(
                        connection,
                        worktree,
                        repository_identity=premint_repository_identity,
                    )
                else:
                    resolved = resolve_checkout_for_write(
                        connection, worktree, self._worktree_identity
                    )
            except WorktreeIdentityUnprovable as error:
                raise PacketWorktreeIdentityUnprovable(
                    f"{WORKTREE_IDENTITY_UNPROVABLE}: {error}"
                ) from error
            worktree_identity = resolved.identity
            checkout_key = resolved.checkout_key
            reconciled_from = resolved.reconciled_from
            reseed_evidence = resolved.reseed_evidence_path
            # INFRA-331: a project with a retired team and no live team
            # is decommissioned; planning a packet against it is a
            # zero-effect refusal, proven on this same connection
            # before any write.
            if project_is_decommissioned(connection, project_key):
                raise PacketRefused(
                    f"project {project_key!r} is decommissioned"
                )
            for dependency_id in depends:
                exists = connection.execute(
                    "SELECT 1 FROM subagent_packets WHERE packet_id = ?",
                    (dependency_id,),
                ).fetchone()
                if exists is None:
                    raise PacketRefused(
                        "depends_on references unknown packet "
                        f"{dependency_id!r}"
                    )
            # Revalidated at the write boundary, inside this same
            # transaction and immediately before the INSERT: the path
            # still resolves to the checkout the identity/key pair
            # describes, or the whole transaction rolls back.
            try:
                revalidate_resolved_checkout(resolved)
            except CheckoutMoved as error:
                raise PacketCheckoutMoved(str(error)) from error
            connection.execute(
                "INSERT INTO subagent_packets("
                "packet_id, issue_id, project_key, cell_id, session_id, "
                "generation, model_tier, effort, allowed_files_json, "
                "worktree, depends_on_json, red_test, verification_json, "
                "invariants, resource_note, state, evidence_json, "
                "tool_use_id, created_at, updated_at, package_hash, "
                "worktree_identity, checkout_key) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "'planned', NULL, NULL, ?, ?, ?, ?, ?)",
                (
                    packet_id,
                    issue_id,
                    project_key,
                    cell_id,
                    session_id,
                    generation,
                    model_tier,
                    effort,
                    json.dumps(list(allowed)),
                    worktree,
                    # INFRA-280: the writer for a packet's live
                    # dependency list is now ``work_edges`` (below),
                    # written in this SAME transaction -- this column
                    # is never populated with real data by a new
                    # packet again, only ever this neutral empty
                    # array. It stays NOT NULL and is never dropped so
                    # a pre-108 row's original declaration stays
                    # legible (migration 0108).
                    "[]",
                    red_test,
                    json.dumps(list(verification)),
                    invariants,
                    resource_note,
                    stamp,
                    stamp,
                    package_hash,
                    worktree_identity,
                    checkout_key,
                ),
            )
            # INFRA-280: one ``work_edges`` row per dependency, on the
            # SAME connection/transaction as the packet insert above --
            # a failure anywhere in between rolls both back together,
            # so a packet can never durably exist without its
            # prerequisite edges (or vice versa). ``kind='prerequisite'``
            # is the SAME default ``WorkGraphStore.upsert_edge_in``
            # already writes for every other prerequisite edge (Sol
            # correction 3039b114) -- there is only one durable
            # prerequisite meaning.
            for dependency_id in depends:
                connection.execute(
                    "INSERT INTO work_edges "
                    "(from_node, to_node, project_key, kind, created_at) "
                    "VALUES (?, ?, ?, 'prerequisite', ?)",
                    (
                        _packet_node_id(dependency_id),
                        _packet_node_id(packet_id),
                        project_key,
                        stamp,
                    ),
                )
            # INFRA-349 (vertical A): one ``work_edges`` row of
            # ``kind='parent'`` from this packet to its own parent
            # issue (the same ``issue_id`` this row itself carries),
            # on the SAME connection/transaction as the packet insert
            # and its prerequisite edges above -- a failure anywhere in
            # between rolls everything back together, so a packet can
            # never durably exist without its parent edge (or vice
            # versa), and a subsequent identical ``create`` replays
            # this exact shape. Distinct ``kind`` from the
            # prerequisite edges above: a parent edge is graph-visible
            # parentage only, never a dependency -- it must never enter
            # readiness, eligibility, cycle detection, or claim
            # conflict (``project_work_graph.build_graph`` reads it
            # under a separate, explicitly ``kind = 'parent'`` query).
            #
            # Sol correction 518079a3 (packet 2): migration 0109 moved
            # ``work_edges``'s identity to
            # ``(from_node, to_node, kind)``, so this row and a
            # ``kind='prerequisite'`` row for the IDENTICAL
            # ``packet:<packet_id> -> issue:<issue_id>`` endpoint pair
            # are now two independent keys -- neither can collide with,
            # overwrite, or suppress the other. ``INSERT OR IGNORE``
            # (rather than a plain ``INSERT``) matches the same
            # converging idiom ``backfill_parent_edges`` and
            # ``graph_lifecycle.backfill_packet_parent_edges_in`` use
            # below, so a replay of this exact ``create`` call is a
            # no-op rather than an ``IntegrityError``.
            #
            # Sol correction 518079a3 (packet 2, rework): but "no
            # collision" is not the same as "no FOREIGN owner" -- issue:/
            # packet: node ids are shared grammar across projects, so a
            # different project could already own this EXACT endpoint
            # pair under the ``kind='prerequisite'`` (or a second,
            # unrelated ``kind='parent'``) row. Prove ownership with the
            # SAME shared predicate ``WorkGraphStore.upsert_edge_in``
            # applies, on this same connection, BEFORE the insert below
            # -- a foreign sibling raises ``WorkEdgeForeignOwner``
            # (uncaught here) and the ``with`` block above rolls back
            # the packet row and every prerequisite edge already
            # inserted this transaction, together with this parent
            # edge that never gets written.
            #
            # Sol correction 69e54e2a (packet 2, Important): proving
            # the EXPECTED endpoint pair has no foreign owner is not
            # the same as proving the packet has no DIFFERENT parent
            # already. ``classify_packet_parent_in`` reads EVERY
            # ``kind='parent'`` row for ``packet:<packet_id>`` -- exact
            # match is idempotent (no insert), no row at all is a
            # checked insert, and a row pointing anywhere else (same or
            # foreign project) is a typed refusal
            # (``PacketParentConflict``, zero writes) instead of
            # letting ``work_edges_single_parent_idx`` silently drop an
            # ``INSERT OR IGNORE`` while this method reports success.
            # Deferred import: this module is imported BY
            # ``project_work_graph`` (for ``MAX_ACTIVE_CHILDREN``), so
            # a module-level import the other way would be circular.
            from hermes_orchestrator.project_work_graph import (
                PacketParentConflict,
                assert_edge_pair_owner_in,
                classify_packet_parent_in,
                parse_packet_parent_conflict,
            )

            classification = classify_packet_parent_in(
                connection,
                packet_id=packet_id,
                issue_id=issue_id,
                project_key=project_key,
            )
            if classification.startswith("conflict:"):
                actual_to_node, actual_project_key = parse_packet_parent_conflict(
                    classification
                )
                raise PacketParentConflict(
                    packet_id,
                    expected_to_node=_issue_node_id(issue_id),
                    expected_project_key=project_key,
                    actual_to_node=actual_to_node,
                    actual_project_key=actual_project_key,
                )
            if classification == "missing":
                assert_edge_pair_owner_in(
                    connection,
                    from_node=_packet_node_id(packet_id),
                    to_node=_issue_node_id(issue_id),
                    project_key=project_key,
                )
                cursor = connection.execute(
                    "INSERT INTO work_edges "
                    "(from_node, to_node, project_key, kind, created_at) "
                    "VALUES (?, ?, ?, 'parent', ?)",
                    (
                        _packet_node_id(packet_id),
                        _issue_node_id(issue_id),
                        project_key,
                        stamp,
                    ),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError(
                        "expected exactly one parent edge insert for "
                        f"packet {packet_id!r}, got rowcount="
                        f"{cursor.rowcount}"
                    )
            # classification == "exact": the packet's parent edge
            # already durably exists -- idempotent, nothing to insert.
            self._events.append(
                connection,
                EventInput(
                    event_type="subagent_packet.planned",
                    aggregate_type="subagent_packet",
                    aggregate_id=packet_id,
                    payload={
                        "issue_id": issue_id,
                        "project_key": project_key,
                        "cell_id": cell_id,
                        "session_id": session_id,
                        "generation": generation,
                        "model_tier": model_tier,
                        "allowed_files": list(allowed),
                        "depends_on": list(depends),
                    },
                ),
            )
            if reconciled_from:
                appended = _append_identity_reseeded(
                    connection,
                    event_type="subagent_packet.identity_reseeded",
                    aggregate_type="subagent_packet",
                    aggregate_id=packet_id,
                    path=worktree,
                    identity=worktree_identity,
                    sources=reconciled_from,
                    dedupe_by_identity=True,
                )
                # Correction 45505909 (Sol packet 1, critical): the
                # durable event is the ONE thing that must ever be
                # committed exactly once per identity -- the sidecar
                # itself is disposable evidence. Not appended means an
                # earlier operation already committed the identical
                # identity's event, so removing the sidecar now is safe;
                # appended means THIS transaction is the one that
                # finally committed it, so the sidecar is left for a
                # later crash-recovery retry to find (harmless if none
                # ever comes -- a future operation's own dedupe check
                # finds the now-durable event and removes it then).
                if not appended and reseed_evidence is not None:
                    with suppress(FileNotFoundError):
                        os.remove(reseed_evidence)
        return self.get(packet_id)

    def backfill_parent_edges(self, project_key: str) -> int:
        """Idempotently insert the ``kind='parent'`` ``work_edges`` row
        (INFRA-349 vertical A) for every existing ``project_key`` packet
        that does not already have one -- migration-free repair for a
        packet row that predates :meth:`create` writing this edge (or
        one belonging to a database that has not run this repair yet).
        In this design's task/subtask vocabulary: every subtask (packet)
        gains a graph-visible link back to the task (issue) it belongs
        to, without waiting for a fresh :meth:`create` to give it one.

        Idempotent across repeated and interleaved calls -- a packet
        that already carries its parent edge (whether written by
        :meth:`create` itself or a prior call to this same method) is
        simply excluded from the affected set below, so calling this
        any number of times, in any order, relative to ordinary packet
        creation converges on the identical edge set -- the same idiom
        migration 0108's own backfill uses for prerequisite edges (see
        the module docstring above ``_PACKET_NODE_PREFIX``). Because
        ``kind`` is part of ``work_edges``'s key (migration 0109,
        INFRA-349 Sol correction 518079a3 packet 2), an existing
        ``kind='prerequisite'`` row for the identical endpoint pair
        never suppresses this insert.

        Sol correction 518079a3 (packet 2, rework): a bare ``INSERT OR
        IGNORE`` scan can durably plant a foreign-owned pair -- issue:/
        packet: node ids are shared grammar, so a different project can
        already own this exact endpoint pair under another kind. This
        preflights the WHOLE affected set on one connection: every
        candidate pair is proven same-project (or absent) with the
        SAME shared predicate ``WorkGraphStore.upsert_edge_in`` and
        :meth:`create` apply, and only once every one of them clears
        does any insert happen -- one foreign-owned pair refuses the
        entire call with ZERO insertions, never a partial backfill.

        Sol correction 69e54e2a (packet 2, Important): that preflight
        proved the EXPECTED endpoint pair had no foreign owner, but
        never proved the packet had no DIFFERENT durable parent
        already -- a same-project row for ``packet:<id>`` pointing at
        the wrong issue silently suppressed the ``INSERT OR IGNORE``
        below (``work_edges_single_parent_idx``) while this method
        still reported the packet as successfully backfilled. Every
        candidate is now ALSO classified with
        ``classify_packet_parent_in`` (reads every ``kind='parent'``
        row for the packet, not only the expected pair) in the SAME
        preflight sweep; any conflicting classification refuses the
        whole call (``PacketParentConflict``, zero writes) exactly
        like a foreign-owned pair does. Each surviving insert is
        checked (``rowcount == 1``, raising otherwise) rather than
        ``INSERT OR IGNORE``, so the returned count is always the
        ACTUAL number of rows inserted -- never a report of "handled"
        candidates that a silently-ignored insert left untouched.
        Returns 0 when every packet already had its exact parent edge.

        Sol correction 819f87ec (packet 1, Important): the affected-set
        query itself had a third blind spot, upstream of both proofs
        above -- its ``NOT EXISTS`` only matched the exact
        ``(from_node, to_node, kind)`` triple, never ``project_key``,
        so a packet whose exact parent row is durably owned by ANOTHER
        project was excluded from the candidate set entirely and never
        reached ``classify_packet_parent_in`` at all; this method
        reported it as already backfilled (implicitly, by omission)
        while the graph-visible parent for the packet's OWN project
        stayed ``None``. The affected set is now defined by the
        absence of an EXACT SAME-PROJECT parent row (``we.project_key
        = sp.project_key`` added to the ``NOT EXISTS`` predicate), so a
        foreign-owned exact-looking row no longer hides the packet --
        it surfaces, is classified, and raises
        ``PacketParentConflict`` exactly like any other conflicting
        parent.
        """

        # Deferred import: this module is imported BY
        # ``project_work_graph`` (for ``MAX_ACTIVE_CHILDREN``), so a
        # module-level import the other way would be circular.
        from hermes_orchestrator.project_work_graph import (
            PacketParentConflict,
            assert_edge_pair_owner_in,
            classify_packet_parent_in,
            parse_packet_parent_conflict,
        )

        with self._database.transaction() as connection:
            missing = connection.execute(
                "SELECT sp.packet_id AS packet_id, sp.issue_id AS issue_id, "
                "'packet:' || sp.packet_id AS from_node, "
                "'issue:' || sp.issue_id AS to_node, sp.created_at AS created_at "
                "FROM subagent_packets sp WHERE sp.project_key = ? "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM work_edges we "
                "  WHERE we.from_node = 'packet:' || sp.packet_id "
                "  AND we.to_node = 'issue:' || sp.issue_id "
                "  AND we.kind = 'parent'"
                "  AND we.project_key = sp.project_key"
                ")",
                (project_key,),
            ).fetchall()
            for row in missing:
                classification = classify_packet_parent_in(
                    connection,
                    packet_id=str(row["packet_id"]),
                    issue_id=str(row["issue_id"]),
                    project_key=project_key,
                )
                if classification.startswith("conflict:"):
                    actual_to_node, actual_project_key = (
                        parse_packet_parent_conflict(classification)
                    )
                    raise PacketParentConflict(
                        str(row["packet_id"]),
                        expected_to_node=str(row["to_node"]),
                        expected_project_key=project_key,
                        actual_to_node=actual_to_node,
                        actual_project_key=actual_project_key,
                    )
                assert_edge_pair_owner_in(
                    connection,
                    from_node=str(row["from_node"]),
                    to_node=str(row["to_node"]),
                    project_key=project_key,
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
                        project_key,
                        str(row["created_at"]),
                    ),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError(
                        "expected exactly one parent edge insert for "
                        f"packet {row['packet_id']!r}, got rowcount="
                        f"{cursor.rowcount}"
                    )
                inserted += 1
            return inserted

    def active_children(self, cell_id: str) -> int:
        """The count of packets currently ``reserved`` for this cell
        alone -- i.e. durably launched, as opposed to merely
        ``planned``. Every other state (``planned``, ``returned``,
        ``accepted``, ``failed``, ``rejected``) is deliberately
        excluded: only ``reserved`` is a durable launch.

        INFRA-359: this is NO LONGER the scope :meth:`reserve` enforces
        its cap against -- the gate now counts every current Builder
        WORKER project-wide, live executions included, through
        :func:`~hermes_orchestrator.execution_occupancy.active_workers`
        (see :meth:`_reserve_in`). This method stays as a cheap,
        cell-scoped reserved-packet count for display/reporting
        callers that want exactly that narrower number.
        """

        row = self._database.execute(
            "SELECT COUNT(*) AS active FROM subagent_packets "
            "WHERE cell_id = ? AND state = 'reserved'",
            (cell_id,),
        ).fetchone()
        return int(row["active"])

    def reserve(
        self,
        packet_id: str,
        *,
        session_id: str,
        tool_use_id: str,
        guard: Callable[[sqlite3.Connection], str | None] | None = None,
        after: Callable[[sqlite3.Connection], None] | None = None,
        limit: int | None = None,
    ) -> SubagentPacket:
        """CAS ``planned`` -> ``reserved``, exactly once.

        Refuses an unknown packet, a foreign ``session_id`` (one other
        than the packet's bound session), a packet already reserved
        (or otherwise not ``planned``), a ``depends_on`` entry that is
        not yet ``accepted``, a pre-work measurement of its
        ``allowed_files`` that raises (an unreadable worktree), or --
        INFRA-359 -- the packet's PROJECT already having ``limit``
        active Builder workers (:func:`~hermes_orchestrator.
        execution_occupancy.active_workers`, live executions and
        unbound reservations across every cell of the project, not
        merely this cell's own reserved packets) — in every refusal
        case the row is left completely untouched, still ``planned``,
        and free to reserve later once a worker completes.

        ``limit`` (INFRA-359) is the resolved effective slot limit the
        caller's own ``execution_occupancy.configured_slot_limit``
        produced; ``None`` (the default) resolves
        :func:`~hermes_orchestrator.execution_occupancy.
        resolve_slot_limit` with no narrowing, for a caller that has
        no ``Settings`` to thread one from.

        ``guard`` (INFRA-274), when given, is called on this same
        reservation connection immediately before the CAS -- inside the
        one ``BEGIN IMMEDIATE`` this method already holds -- so whatever
        authoritative predicate it proves (e.g. the packet's parent
        issue still has an active work-graph execution identity) is
        checked atomically with the reservation itself: nothing else
        can commit a conflicting state in between. It returns a
        refusal reason string to refuse (the transaction rolls back
        with zero writes, exactly like every other refusal path below)
        or ``None`` to proceed.

        ``after`` (INFRA-338), when given, is called on this same
        connection immediately after the CAS and its
        ``subagent_packet.reserved`` event -- still inside the one
        ``BEGIN IMMEDIATE`` this method holds -- so a scheduling-facts
        write (e.g. closing the cell's dispatch window) commits
        atomically WITH the reservation rather than in a separate,
        later transaction a crash between the two could leave
        inconsistent. Any exception ``after`` raises propagates out of
        ``reserve`` uncommitted (the whole transaction rolls back,
        reservation included, and no ``subagent_packet.reserved`` event
        is durably recorded). Sol correction (INFRA-338 packet 3): this
        is now the INTENDED fail-closed behavior for the connected
        write itself -- ``PacketAdmission`` no longer suppresses a
        window-close write/event failure; only its own OPTIONAL
        attribution lookup may default and swallow its own failure
        before calling into ``after``. A caller that truly needs a
        best-effort side effect that must never block or undo a
        reservation is still responsible for suppressing its OWN
        exceptions before returning from ``after``.

        INFRA-349: the ``planned`` -> ``reserved`` CAS core (session
        check, capacity check, prerequisite check, measurement,
        ``guard``/``after`` hooks, and the CAS itself) lives in
        :meth:`_reserve_in`, shared byte-for-byte with :meth:`adopt` --
        this method is now a thin wrapper that opens the transaction
        and delegates.
        """

        provisioned = self._provision_checkout(packet_id)
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            self._reserve_in(
                connection,
                packet_id,
                session_id=session_id,
                tool_use_id=tool_use_id,
                stamp=stamp,
                guard=guard,
                after=after,
                limit=limit,
                prove_checkout=provisioned,
            )
        return self.get(packet_id)

    def _provision_checkout(self, packet_id: str) -> bool:
        """INFRA-585 correction 9c01fce3 packet 4: run
        :attr:`checkout_provisioner` for ``packet_id`` outside any
        transaction. Only a ``planned`` packet is provisioned; an unknown
        or already-reserved one is left for :meth:`_reserve_in` to refuse
        exactly as before, with no git work."""

        provisioner = self.checkout_provisioner
        if provisioner is None:
            return False
        try:
            packet = self.get(packet_id)
        except KeyError:
            return False
        if packet.state != "planned":
            return False
        return bool(provisioner(packet))

    def _prove_checkout_in(
        self,
        connection: sqlite3.Connection,
        *,
        packet_id: str,
        worktree: str,
        expected: str | None,
    ) -> Any:
        """INFRA-585 correction 9c01fce3 packet 4: the provisioned
        checkout's identity, computed through the ordinary write-boundary
        resolution (:func:`resolve_checkout_for_write`, on this
        reservation's connection), must equal the packet's stored
        ``worktree_identity``. A freshly created checkout has no marker
        yet: the packet rows planned in it are the live durable seed, so
        the marker is minted with the pre-minted value. Anything else
        (the path is still missing, a different marker is already there,
        live rows disagree) raises :class:`PacketCheckoutIdentityMismatch`
        before any write. Answers the resolution, whose reseed evidence
        the caller journals after its CAS."""

        try:
            resolved = resolve_checkout_for_write(
                connection, worktree, self._worktree_identity
            )
            revalidate_resolved_checkout(resolved)
        except WorktreeIdentityUnprovable as error:
            raise PacketCheckoutIdentityMismatch(
                f"{CHECKOUT_IDENTITY_MISMATCH}: packet {packet_id!r} checkout "
                f"{worktree!r} has no provable identity: {error}"
            ) from error
        if resolved.identity != expected:
            raise PacketCheckoutIdentityMismatch(
                f"{CHECKOUT_IDENTITY_MISMATCH}: packet {packet_id!r} was "
                f"planned in {worktree!r} as {expected!r}, but the checkout "
                f"there is {resolved.identity!r}; nothing was reserved"
            )
        return resolved

    def _reserve_in(
        self,
        connection: sqlite3.Connection,
        packet_id: str,
        *,
        session_id: str,
        tool_use_id: str,
        stamp: str,
        guard: Callable[[sqlite3.Connection], str | None] | None,
        after: Callable[[sqlite3.Connection], None] | None,
        reserved_event_extra: Mapping[str, Any] | None = None,
        limit: int | None = None,
        is_adopt: bool = False,
        prove_checkout: bool = False,
    ) -> None:
        """The shared ``planned`` -> ``reserved`` CAS core (INFRA-349).

        Runs entirely on ``connection``, inside a transaction the
        caller already holds -- it never opens or commits one itself --
        so :meth:`reserve` (a launch-time reservation) and
        :meth:`adopt` (binding a planned packet to an invocation that
        is ALREADY running) share exactly one implementation of the
        session/cell/capacity/prerequisite/measurement/guard/CAS
        sequence, with no duplicated logic that could drift apart.
        Every refusal raises :class:`PacketRefused`, leaving the row
        untouched, for the caller's own transaction to roll back.

        ``reserved_event_extra``, when given, is merged into the
        durable ``subagent_packet.reserved`` event's payload -- this is
        how :meth:`adopt` truthfully marks that event ``adopted: True``
        without this core needing to know anything about adoption
        itself.

        ``limit`` (INFRA-359): ``None`` resolves
        :func:`~hermes_orchestrator.execution_occupancy.
        resolve_slot_limit` with no narrowing.

        ``is_adopt`` (INFRA-359, correction 9ed4d43f section 9.4,
        amending d1dc74cc section 7.4): set by :meth:`adopt` alone.
        The exact live pairing -- a ``started`` ``lead_children``
        execution in this SAME session already bound to exactly this
        ``tool_use_id`` -- is now an ADOPTION IDENTITY PRECONDITION,
        proven on THIS transaction, re-proven right here rather than
        trusted from an earlier read: absent (the execution already
        completed, was never started, is bound to a different
        invocation, or lives in another session) refuses immediately,
        typed, with zero writes -- regardless of capacity -- because
        without that live pairing there is no already-counted worker
        for this reservation to be zero-delta against, and treating it
        as an ordinary below-cap reservation would silently admit an
        extra worker for an invocation that has already stopped
        contributing to :func:`~hermes_orchestrator.
        execution_occupancy.active_workers`. Present -> the adoption is
        a ZERO-DELTA pairing of an already-counted worker with its own
        packet -- ``active_workers`` already counts that execution's
        invocation, and this reservation will carry the identical
        ``tool_use_id``, so the union in the section 7.3 formula does
        not grow -- and the capacity check is skipped for exactly that
        reason. The plain (non-adopt) reservation path never consults
        this precondition at all.
        """

        row = connection.execute(
            "SELECT session_id, cell_id, project_key, "
            "allowed_files_json, worktree, worktree_identity "
            "FROM subagent_packets WHERE packet_id = ?",
            (packet_id,),
        ).fetchone()
        if row is None:
            raise PacketRefused(f"unknown packet {packet_id!r}")
        if str(row["session_id"]) != session_id:
            raise PacketRefused(
                f"packet {packet_id!r} is bound to a different session"
            )
        cell_id = str(row["cell_id"])
        project_key = str(row["project_key"])
        # INFRA-359 (correction d1dc74cc, P1): the packet's exact
        # (cell_id, session_id) must be an ACTIVE project_cells row of
        # the same project BEFORE a reservation can be created --
        # otherwise the reservation this CAS is about to write would be
        # a durable ``reserved`` row that ``active_workers`` never sees
        # (it only iterates ACTIVE cells), letting reservations against
        # an inactive/nonexistent cell bypass the cap entirely.
        active_cell = connection.execute(
            "SELECT 1 FROM project_cells WHERE cell_id = ? AND "
            "session_id = ? AND project_key = ? AND state = 'active'",
            (cell_id, session_id, project_key),
        ).fetchone()
        if active_cell is None:
            raise PacketRefused(f"packet {packet_id!r} cell is not active")
        # INFRA-359: the count and the CAS below run inside the same
        # transaction, on the one connection sqlite already serializes
        # writers through, so two concurrent reserve() calls racing
        # the project's last slot can never both observe headroom and
        # both commit -- the durable worker count can never exceed the
        # cap. The count is now every current Builder WORKER for the
        # packet's PROJECT (live executions across every cell's
        # session, plus any reservation not yet paired with one) --
        # never just this cell's own reserved-packet count, which
        # undercounted a live child with no packet and overcounted a
        # reservation whose execution had already started.
        resolved_limit = resolve_slot_limit() if limit is None else int(limit)
        if is_adopt:
            # INFRA-359 (correction 9ed4d43f, P4/9.4): the live pairing
            # is a PRECONDITION for adoption, proven on this same
            # transaction as the CAS below -- not merely a switch that
            # decides whether capacity is checked. Absent, this refuses
            # BEFORE any write, regardless of available capacity: a
            # completed, missing, or replaced execution (or one bound
            # to a different invocation/session) must never fall back
            # to an ordinary below-cap reservation, which would admit
            # a worker for an invocation that has already stopped.
            paired_execution = connection.execute(
                "SELECT 1 FROM lead_children WHERE session_id = ? "
                "AND tool_use_id = ? AND state = 'started'",
                (session_id, tool_use_id),
            ).fetchone()
            if paired_execution is None:
                raise PacketRefused(
                    f"adopt refused: invocation {tool_use_id!r} is not "
                    f"a started execution of session {session_id!r}"
                )
        else:
            active = active_workers(connection, project_key=project_key).count
            if active >= resolved_limit:
                raise PacketRefused(
                    f"active child limit reached ({resolved_limit})"
                )
        # INFRA-280 (Sol correction 3039b114): prerequisites are now
        # read from ``work_edges``, not ``depends_on_json`` -- a new
        # packet's column is always the neutral ``'[]'`` and
        # carries no live dependency data any more. A packet
        # dependency is identified by its endpoints (both
        # ``packet:``-prefixed) and project ownership, NOT by
        # ``kind`` -- edges use the same ``kind='prerequisite'``
        # every other prerequisite edge does, so there is nothing
        # else to filter on.
        prerequisite_rows = connection.execute(
            "SELECT from_node FROM work_edges "
            "WHERE to_node = ? AND from_node LIKE 'packet:%' "
            "AND project_key = ? ORDER BY from_node ASC",
            (_packet_node_id(packet_id), str(row["project_key"])),
        ).fetchall()
        for prerequisite_row in prerequisite_rows:
            dependency_id = _dependency_packet_id(
                str(prerequisite_row["from_node"])
            )
            dependency = connection.execute(
                "SELECT state FROM subagent_packets WHERE packet_id = ?",
                (dependency_id,),
            ).fetchone()
            if dependency is None or str(dependency["state"]) != "accepted":
                raise PacketRefused(
                    f"dependency {dependency_id!r} is not accepted"
                )
        allowed_files = tuple(json.loads(str(row["allowed_files_json"])))
        worktree = str(row["worktree"])
        proven = (
            self._prove_checkout_in(
                connection,
                packet_id=packet_id,
                worktree=worktree,
                expected=_optional_text_column(row, "worktree_identity"),
            )
            if prove_checkout
            else None
        )
        try:
            reserved_blobs = self._measure(worktree, allowed_files)
        except OSError as exc:
            raise PacketRefused(
                f"packet {packet_id!r} worktree is unreadable: {exc}"
            ) from exc
        if guard is not None:
            refusal = guard(connection)
            if refusal is not None:
                raise PacketRefused(refusal)
        cursor = connection.execute(
            "UPDATE subagent_packets SET state = 'reserved', "
            "tool_use_id = ?, reserved_blobs_json = ?, updated_at = ? "
            "WHERE packet_id = ? AND state = 'planned'",
            (
                tool_use_id,
                json.dumps(reserved_blobs, sort_keys=True),
                stamp,
                packet_id,
            ),
        )
        if cursor.rowcount != 1:
            raise PacketRefused(f"packet {packet_id!r} is not reservable")
        payload: dict[str, Any] = {
            "session_id": session_id,
            "tool_use_id": tool_use_id,
            "measured_files": len(reserved_blobs),
        }
        if reserved_event_extra:
            payload.update(reserved_event_extra)
        self._events.append(
            connection,
            EventInput(
                event_type="subagent_packet.reserved",
                aggregate_type="subagent_packet",
                aggregate_id=packet_id,
                payload=payload,
            ),
        )
        if proven is not None and proven.reconciled_from:
            # The created checkout's marker was installed from the live
            # packet rows: journaled once per identity, as ``create``
            # journals a reseed.
            appended = _append_identity_reseeded(
                connection,
                event_type="subagent_packet.identity_reseeded",
                aggregate_type="subagent_packet",
                aggregate_id=packet_id,
                path=worktree,
                identity=proven.identity,
                sources=proven.reconciled_from,
                dedupe_by_identity=True,
            )
            if not appended and proven.reseed_evidence_path is not None:
                with suppress(FileNotFoundError):
                    os.remove(proven.reseed_evidence_path)
        if after is not None:
            after(connection)

    def adopt(
        self,
        packet_id: str,
        *,
        session_id: str,
        tool_use_id: str,
        reason: str,
        guard: Callable[[sqlite3.Connection], str | None] | None = None,
        after: Callable[[sqlite3.Connection], None] | None = None,
        limit: int | None = None,
    ) -> SubagentPacket:
        """Bind a ``planned`` packet to an invocation that is ALREADY
        running (INFRA-349).

        Production motive: a Builder can create a planned packet and a
        native child can start against its issue WITHOUT the packet
        ever having been reserved through the ordinary PreToolUse gate
        (no invocation binding) -- ``adopt`` is the truthful, explicit
        way to bind that already-running ``tool_use_id`` to its packet
        after the fact, rather than leaving the packet stuck ``planned``
        forever or reserving it through a fabricated pre-launch flow it
        never actually went through.

        Reuses :meth:`_reserve_in` -- the SAME session check, capacity
        check, prerequisite check, measurement, ``guard``/``after``
        hooks, and ``planned`` -> ``reserved`` CAS that :meth:`reserve`
        uses -- inside one transaction, so an adoption can never bypass
        any check a launch-time reservation would have applied. Two
        differences from an ordinary reservation:

        * the ``subagent_packet.reserved`` event's payload additionally
          carries ``"adopted": true`` and ``"adoption_reason": reason``;
        * a separate, durable ``subagent_packet.adopted`` event is
          appended in the SAME transaction, carrying ``tool_use_id``,
          ``reason``, and ``"measured_after_launch": true``.

        Refuses (zero writes, same transaction rolled back) an empty
        ``tool_use_id``, and a ``tool_use_id`` already bound to a
        DIFFERENT packet that is still ``reserved`` or ``returned``
        (non-terminal, still holding a live claim) -- one invocation
        may own at most one live packet. Every other refusal
        :meth:`reserve` documents (unknown packet, foreign session,
        already-reserved/non-``planned``, incomplete dependency,
        unreadable worktree, capacity, ``guard`` refusal) applies
        identically here, via :meth:`_reserve_in`.

        INFRA-359 (correction 9ed4d43f, section 9.4, amending d1dc74cc
        section 7.4): the child being adopted must be an ALREADY
        ``started`` ``lead_children`` execution in this SAME session
        bound to exactly this ``tool_use_id`` -- :meth:`_reserve_in`
        proves that EXACT pairing, on the same transaction as its
        ``planned`` -> ``reserved`` CAS, as an ADOPTION PRECONDITION,
        not merely a capacity switch. When proven, the capacity check
        is skipped entirely -- the reservation this call writes carries
        the identical ``tool_use_id`` the execution already contributes
        to :func:`~hermes_orchestrator.execution_occupancy.
        active_workers`'s union term, so the worker count is genuinely
        unchanged (zero delta), and a project sitting at the exact
        limit can still adopt paperwork for one of its own
        already-running workers. When ABSENT -- a different invocation,
        one with no matching ``started`` execution (completed before
        this call, never started, or bound to another session) --
        :meth:`_reserve_in` refuses immediately, typed, with zero
        writes, regardless of available capacity; it is never checked
        as an ordinary below-cap reservation.

        Honest caveat: unlike an ordinary reservation, ``reserved_blobs``
        measured here is taken AFTER the child already started, not
        before -- the child may have already touched files by the time
        this measurement runs, so it is a post-launch baseline, not a
        genuine pre-work boundary. This is recorded truthfully in the
        ``subagent_packet.adopted`` event as ``"measured_after_launch":
        true``; nothing about ``settle``/``accept``'s later boundary
        checks changes, but the very first snapshot they diff against
        may already include the child's own edits.
        """

        if not tool_use_id:
            raise PacketRefused("adopt requires a non-empty tool_use_id")
        provisioned = self._provision_checkout(packet_id)
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            conflict = connection.execute(
                "SELECT packet_id FROM subagent_packets "
                "WHERE tool_use_id = ? AND state IN ('reserved', 'returned') "
                "AND packet_id != ?",
                (tool_use_id, packet_id),
            ).fetchone()
            if conflict is not None:
                raise PacketRefused(
                    f"tool_use_id {tool_use_id!r} is already bound to "
                    f"packet {conflict['packet_id']!r}"
                )
            self._reserve_in(
                connection,
                packet_id,
                session_id=session_id,
                tool_use_id=tool_use_id,
                stamp=stamp,
                guard=guard,
                after=after,
                reserved_event_extra={
                    "adopted": True,
                    "adoption_reason": reason,
                },
                limit=limit,
                is_adopt=True,
                prove_checkout=provisioned,
            )
            self._events.append(
                connection,
                EventInput(
                    event_type="subagent_packet.adopted",
                    aggregate_type="subagent_packet",
                    aggregate_id=packet_id,
                    payload={
                        "tool_use_id": tool_use_id,
                        "reason": reason,
                        "measured_after_launch": True,
                    },
                ),
            )
        return self.get(packet_id)

    def settle(
        self, packet_id: str, *, outcome: str, tool_use_id: str
    ) -> SubagentPacket:
        """CAS ``reserved`` -> ``returned`` (completed) or ``failed``
        (failed/capped); the settling ``tool_use_id`` must match the
        one recorded at reservation. Exactly once.

        A ``completed`` settlement first derives the packet worktree's
        COMPLETE changed-path set (INFRA-256, via ``changed_paths`` --
        every tracked modified/added/deleted/renamed path plus every
        untracked one) and compares it against ``allowed_files``. Any
        path outside ``allowed_files`` REFUSES the settlement --
        ``returned_blobs_json`` stays untouched, the packet stays
        ``reserved`` (zero fold), and one durable
        ``subagent_packet.boundary_violation`` event is journaled in
        the same transaction naming the offending paths before the
        refusal is raised -- this is the fix for the incident where a
        packet returned with an out-of-claim file silently measured
        clean because the old code only ever looked at
        ``allowed_files``. When every changed path is allowed, the
        returned snapshot is measured over the changed-and-allowed
        intersection only (still sha256 per file, ``"absent"`` for a
        deleted one) -- never over the full ``allowed_files`` list
        regardless of whether each entry actually changed, so the
        stored snapshot can never be read as "nothing else could have
        changed here". A changed-path or blob measurement failure (an
        unreadable worktree) refuses the settlement and leaves the
        packet ``reserved``, untouched -- the same fail-closed
        behavior as before. A ``failed``/``capped`` settlement never
        measures and always leaves the returned snapshot ``NULL``.

        INFRA-359 (7.4): the transactional body is shared with
        :meth:`settle_by_invocation_in` via :meth:`_settle_in` -- both
        methods CAS the identical row shape and journal the identical
        events; this method is a thin wrapper that opens the
        transaction, resolves ``packet_id`` up front (rather than
        deriving it from ``(session_id, tool_use_id)``), and raises the
        refusal :meth:`_settle_in` returns.
        """

        if outcome not in _SETTLEMENT_OUTCOMES:
            raise PacketRefused(f"unknown settlement outcome {outcome!r}")
        stamp = self._now().isoformat()
        refusal: str | None = None
        with self._database.transaction() as connection:
            refusal = self._settle_in(
                connection,
                packet_id,
                outcome=outcome,
                tool_use_id=tool_use_id,
                stamp=stamp,
            )
        if refusal is not None:
            # ``_settle_in`` only ever returns a non-``None`` refusal for
            # the boundary-violation case -- every other refusal it
            # detects (reader failure, stale CAS) raises directly.
            raise PacketBoundaryViolation(refusal)
        return self.get(packet_id)

    def settle_by_invocation_in(
        self,
        connection: sqlite3.Connection,
        *,
        session_id: str,
        tool_use_id: str,
        outcome: str,
    ) -> str | None:
        """Settle whichever ``reserved`` packet is bound to EXACTLY
        ``(session_id, tool_use_id)``, on the caller's own already-open
        ``connection`` (INFRA-359, 7.4) -- this is what couples packet
        settlement to execution completion: whenever an execution bound
        to invocation ``T`` becomes ``completed`` (stop, notification,
        liveness reconciliation), the caller settles the reserved
        packet with ``tool_use_id = T`` in that SAME session, in the
        SAME transaction as the execution's own state change, through
        this method -- never by child or session guess.

        No packet is ever identified any other way: the lookup is the
        exact pair, not the session alone and not the most recent
        reservation.

        Replay-safe: when no ``reserved`` packet carries exactly this
        ``(session_id, tool_use_id)`` -- already settled, never
        reserved, or a foreign session/invocation -- this is a genuine
        no-op and returns ``None`` with zero writes, so a caller may
        call this unconditionally on every completion without first
        proving a packet exists.

        Otherwise runs the IDENTICAL settlement body :meth:`settle`
        runs (:meth:`_settle_in`, shared byte-for-byte) and returns the
        settled packet's id. A boundary violation raises
        :class:`PacketRefused` exactly as :meth:`settle` does -- the
        durable ``subagent_packet.boundary_violation`` event is still
        journaled on ``connection`` before the refusal propagates, for
        the caller's own transaction to commit or roll back as a whole.
        """

        if outcome not in _SETTLEMENT_OUTCOMES:
            raise PacketRefused(f"unknown settlement outcome {outcome!r}")
        row = connection.execute(
            "SELECT packet_id FROM subagent_packets "
            "WHERE session_id = ? AND tool_use_id = ? AND state = 'reserved'",
            (session_id, tool_use_id),
        ).fetchone()
        if row is None:
            return None
        packet_id = str(row["packet_id"])
        stamp = self._now().isoformat()
        refusal = self._settle_in(
            connection,
            packet_id,
            outcome=outcome,
            tool_use_id=tool_use_id,
            stamp=stamp,
        )
        if refusal is not None:
            # Same as :meth:`settle`: ``_settle_in`` only ever returns a
            # refusal for the boundary-violation case.
            raise PacketBoundaryViolation(refusal)
        return packet_id

    def _settle_in(
        self,
        connection: sqlite3.Connection,
        packet_id: str,
        *,
        outcome: str,
        tool_use_id: str,
        stamp: str,
    ) -> str | None:
        """The shared ``reserved`` -> ``returned``/``failed`` CAS core
        (INFRA-359, 7.4), factored out of :meth:`settle` so
        :meth:`settle_by_invocation_in` can run the identical body on a
        connection/transaction the CALLER already holds -- this method
        never opens or commits one itself.

        Returns a refusal reason string for a boundary violation --
        the ``subagent_packet.boundary_violation`` event is already
        durably appended on ``connection`` by the time this returns, so
        the caller must raise it as :class:`PacketRefused` AFTER its
        own transaction closes, exactly as :meth:`settle` does, so
        that event commits even though the settlement itself is
        refused. Every other refusal (an unreadable worktree, a stale
        CAS target) raises :class:`PacketRefused` directly, rolling
        back immediately -- there is nothing durable to preserve in
        those cases. Returns ``None`` on success, with the CAS and its
        ``subagent_packet.<state>`` event already committed on
        ``connection``.
        """

        target_state = "returned" if outcome == "completed" else "failed"
        returned_blobs_json: str | None = None
        measured_files = 0
        refusal: str | None = None
        if outcome == "completed":
            row = connection.execute(
                "SELECT worktree, allowed_files_json FROM subagent_packets "
                "WHERE packet_id = ? AND state = 'reserved' "
                "AND tool_use_id = ?",
                (packet_id, tool_use_id),
            ).fetchone()
            if row is not None:
                allowed_files = tuple(json.loads(str(row["allowed_files_json"])))
                worktree = str(row["worktree"])
                allowed_set = frozenset(allowed_files)
                try:
                    changed = self._changed_paths(worktree)
                except _CHANGED_PATHS_READ_ERRORS as exc:
                    raise PacketRefused(
                        f"packet {packet_id!r} worktree is unreadable: {exc}"
                    ) from exc
                offending = sorted(changed - allowed_set)
                if offending:
                    self._events.append(
                        connection,
                        EventInput(
                            event_type="subagent_packet.boundary_violation",
                            aggregate_type="subagent_packet",
                            aggregate_id=packet_id,
                            payload={
                                "transition": "settle",
                                "offending_paths": offending,
                                "allowed_files_count": len(allowed_files),
                            },
                        ),
                    )
                    refusal = (
                        f"packet {packet_id!r} settle refused: "
                        "out-of-claim paths changed outside "
                        f"allowed_files: {offending}"
                    )
                else:
                    relevant = sorted(changed & allowed_set)
                    try:
                        returned_blobs = self._measure(worktree, relevant)
                    except OSError as exc:
                        raise PacketRefused(
                            f"packet {packet_id!r} worktree is unreadable: "
                            f"{exc}"
                        ) from exc
                    returned_blobs_json = json.dumps(
                        returned_blobs, sort_keys=True
                    )
                    measured_files = len(returned_blobs)
        if refusal is None:
            cursor = connection.execute(
                "UPDATE subagent_packets SET state = ?, "
                "returned_blobs_json = ?, updated_at = ? "
                "WHERE packet_id = ? AND state = 'reserved' "
                "AND tool_use_id = ?",
                (
                    target_state,
                    returned_blobs_json,
                    stamp,
                    packet_id,
                    tool_use_id,
                ),
            )
            if cursor.rowcount != 1:
                raise PacketRefused(
                    f"packet {packet_id!r} cannot be settled by "
                    f"tool_use_id {tool_use_id!r}"
                )
            self._events.append(
                connection,
                EventInput(
                    event_type=f"subagent_packet.{target_state}",
                    aggregate_type="subagent_packet",
                    aggregate_id=packet_id,
                    payload={
                        "outcome": outcome,
                        "tool_use_id": tool_use_id,
                        "measured_files": measured_files,
                    },
                ),
            )
        return refusal

    def quarantine_by_invocation_in(
        self,
        connection: sqlite3.Connection,
        *,
        session_id: str,
        tool_use_id: str,
        reason: str,
    ) -> str | None:
        """CAS the ONE ``reserved`` packet bound to EXACTLY
        ``(session_id, tool_use_id)`` to ``failed``, on the caller's
        own already-open ``connection`` (INFRA-359, correction
        138928fb, P3/8.4).

        Production motive: when :meth:`settle_by_invocation_in` (or an
        equivalent completion path) refuses an execution's settlement
        for a boundary violation, the packet must not be left
        ``reserved`` forever holding a worker slot for an invocation
        that already ended badly -- the completion transaction calls
        this method in the SAME transaction as the execution's own
        terminal write, so the violation ends the reservation and
        frees exactly the one slot it held, without ever re-measuring
        (the boundary is already proven; ``returned_blobs_json`` stays
        untouched/``NULL``, matching every other ``failed`` outcome).

        Identity and revision check: the lookup and the CAS both key on
        the exact ``(session_id, tool_use_id)`` pair together with
        ``state = 'reserved'`` -- never the session alone, never "the
        most recently reserved packet" -- so this can never quarantine
        a packet some OTHER invocation is holding, even one in the
        same session.

        Replay-safe: no ``reserved`` packet carries exactly this pair
        (never reserved, a foreign session/invocation, already settled
        or already quarantined) is a genuine no-op -- returns ``None``
        with zero writes, so a recovery sweep may call this
        unconditionally.

        The ``subagent_packet.quarantined`` event's payload always
        carries ``packet_id``, ``session_id``, ``tool_use_id`` and
        ``reason``; when ``reason`` carries the offending-paths list a
        boundary-violation refusal text encodes (see
        :func:`_offending_paths_from_reason`), the same list is also
        carried as ``offending_paths`` so a reader never has to
        re-parse prose to recover it.
        """

        row = connection.execute(
            "SELECT packet_id FROM subagent_packets "
            "WHERE session_id = ? AND tool_use_id = ? AND state = 'reserved'",
            (session_id, tool_use_id),
        ).fetchone()
        if row is None:
            return None
        packet_id = str(row["packet_id"])
        stamp = self._now().isoformat()
        cursor = connection.execute(
            "UPDATE subagent_packets SET state = 'failed', updated_at = ? "
            "WHERE packet_id = ? AND session_id = ? AND tool_use_id = ? "
            "AND state = 'reserved'",
            (stamp, packet_id, session_id, tool_use_id),
        )
        if cursor.rowcount != 1:
            # Lost a race between the SELECT above and this UPDATE --
            # another connection already settled or quarantined the
            # SAME row first. Replay-safe: zero further writes, never
            # a second event for the same packet.
            return None
        payload: dict[str, Any] = {
            "packet_id": packet_id,
            "session_id": session_id,
            "tool_use_id": tool_use_id,
            "reason": reason,
        }
        offending_paths = _offending_paths_from_reason(reason)
        if offending_paths is not None:
            payload["offending_paths"] = offending_paths
        self._events.append(
            connection,
            EventInput(
                event_type="subagent_packet.quarantined",
                aggregate_type="subagent_packet",
                aggregate_id=packet_id,
                payload=payload,
            ),
        )
        return packet_id

    def accept(
        self, packet_id: str, *, evidence: dict[str, Any]
    ) -> SubagentPacket:
        """CAS ``returned`` -> ``accepted``, storing reviewed evidence
        (diff scope, red/green proof references — never prompt or model
        output text) as JSON. Terminal.

        INFRA-256: independently RE-derives the worktree's complete
        changed-path set (never trusts ``returned_blobs_json`` as a
        filter) and refuses when either:

        * a changed path now lies outside ``allowed_files`` -- an
          out-of-claim edit landed (or was only now discovered) after
          the packet returned. One durable
          ``subagent_packet.boundary_violation`` event is journaled
          naming the offending paths, in the same transaction as the
          refusal decision, before the refusal is raised; the packet
          stays ``returned``, untouched.
        * every changed path IS allowed, but the live sha256 snapshot
          of the changed-and-allowed intersection no longer matches
          the ``returned_blobs_json`` recorded at settlement -- the
          worktree moved after the packet returned, whether by further
          edits or a revert. The packet stays ``returned``, untouched.

        Only when the live changed-and-allowed set and its blobs
        exactly match what was recorded at settlement does the CAS
        proceed.

        INFRA-253: this CAS may be the last outstanding dependency of
        one or more ``planned`` dependents. In the same transaction,
        after the CAS succeeds, every such dependent whose dependencies
        are now ALL ``accepted`` gets one durable
        ``subagent_packet.released`` event -- this is the sole trigger
        that surfaces a dependency release; nothing else detects it.
        """

        stamp = self._now().isoformat()
        evidence_json = json.dumps(evidence, sort_keys=True)
        refusal: str | None = None
        boundary_violation = False
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT allowed_files_json, worktree, returned_blobs_json, "
                "project_key, issue_id "
                "FROM subagent_packets WHERE packet_id = ? "
                "AND state = 'returned'",
                (packet_id,),
            ).fetchone()
            if row is not None:
                allowed_files = tuple(json.loads(str(row["allowed_files_json"])))
                worktree = str(row["worktree"])
                project_key = str(row["project_key"])
                issue_id = str(row["issue_id"])
                allowed_set = frozenset(allowed_files)
                stored_json = row["returned_blobs_json"]
                stored_blobs: dict[str, str] = (
                    {} if stored_json is None else dict(json.loads(str(stored_json)))
                )
                try:
                    changed = self._changed_paths(worktree)
                except _CHANGED_PATHS_READ_ERRORS as exc:
                    raise PacketRefused(
                        f"packet {packet_id!r} worktree is unreadable: {exc}"
                    ) from exc
                offending = sorted(changed - allowed_set)
                if offending:
                    self._events.append(
                        connection,
                        EventInput(
                            event_type="subagent_packet.boundary_violation",
                            aggregate_type="subagent_packet",
                            aggregate_id=packet_id,
                            payload={
                                "transition": "accept",
                                "offending_paths": offending,
                                "allowed_files_count": len(allowed_files),
                            },
                        ),
                    )
                    refusal = (
                        f"packet {packet_id!r} accept refused: out-of-claim "
                        f"paths changed outside allowed_files: {offending}"
                    )
                    boundary_violation = True
                else:
                    relevant = sorted(changed & allowed_set)
                    try:
                        live_blobs = self._measure(worktree, relevant)
                    except OSError as exc:
                        raise PacketRefused(
                            f"packet {packet_id!r} worktree is unreadable: "
                            f"{exc}"
                        ) from exc
                    if live_blobs != stored_blobs:
                        refusal = (
                            f"packet {packet_id!r} accept refused: "
                            "worktree changed after return "
                            f"(expected {stored_blobs!r}, found {live_blobs!r})"
                        )
            if refusal is None:
                cursor = connection.execute(
                    "UPDATE subagent_packets SET state = 'accepted', "
                    "evidence_json = ?, updated_at = ? "
                    "WHERE packet_id = ? AND state = 'returned'",
                    (evidence_json, stamp, packet_id),
                )
                if cursor.rowcount != 1:
                    raise PacketRefused(f"packet {packet_id!r} is not acceptable")
                self._events.append(
                    connection,
                    EventInput(
                        event_type="subagent_packet.accepted",
                        aggregate_type="subagent_packet",
                        aggregate_id=packet_id,
                        payload={"evidence_keys": sorted(evidence.keys())},
                    ),
                )
                for released in self.released_dependents(packet_id):
                    self._events.append(
                        connection,
                        EventInput(
                            event_type="subagent_packet.released",
                            aggregate_type="subagent_packet",
                            aggregate_id=released.packet_id,
                            payload={
                                "issue_id": released.issue_id,
                                "released_by": packet_id,
                                "depends_on": list(released.depends_on),
                            },
                        ),
                    )
                # INFRA-386: child integration -- an accepted packet no
                # longer needs its checkout. When its worktree IS a live
                # lease path with no other nonterminal packet still
                # naming it, enqueue that lease's idempotent cleanup
                # request; a lease shared with another open packet gets
                # no request (the shared checkout is still in use). When
                # the worktree is not a lease path at all (a scratch or
                # child worktree), record a durable
                # ``worktree.cleanup_candidate`` event naming the path
                # instead, for S3's untracked-path inventory to reclaim
                # -- this method deletes nothing itself either way.
                self._request_worktree_cleanup_in(
                    connection,
                    packet_id,
                    project_key=project_key,
                    issue_id=issue_id,
                    worktree=worktree,
                )
        if refusal is not None:
            if boundary_violation:
                raise PacketBoundaryViolation(refusal)
            raise PacketRefused(refusal)
        return self.get(packet_id)

    def _request_worktree_cleanup_in(
        self,
        connection: sqlite3.Connection,
        packet_id: str,
        *,
        project_key: str,
        issue_id: str,
        worktree: str,
    ) -> None:
        """INFRA-386 child-integration cleanup hook, on the caller's own
        transaction (:meth:`accept` calls this immediately after its own
        CAS commits within the same connection).

        A live lease (``state IN ('active', 'checkpointed')``) at
        ``worktree`` gets exactly one :meth:`WorktreeLeases.
        request_cleanup_for_lease_in` call -- but ONLY when no OTHER
        ``planned``/``reserved``/``returned`` packet still names this
        same worktree; a checkout another open packet is still writing
        into is never queued for reclamation out from under it. No
        injected :attr:`worktree_leases` -> zero writes (request-only
        composition not wired here yet).

        A ``worktree`` that is not a lease path at all -- a scratch or
        child worktree this ledger never registered as one -- gets one
        durable ``worktree.cleanup_candidate`` event naming the path
        instead, unconditionally: S3's untracked-path inventory reclaims
        it later. This never deletes anything itself either way.
        """

        other_open = connection.execute(
            "SELECT 1 FROM subagent_packets WHERE worktree = ? "
            "AND packet_id != ? "
            "AND state IN ('planned', 'reserved', 'returned') LIMIT 1",
            (worktree, packet_id),
        ).fetchone()
        lease_row = connection.execute(
            "SELECT lease_id FROM worktree_leases WHERE path = ? "
            "AND project_key = ? AND state IN ('active', 'checkpointed')",
            (worktree, project_key),
        ).fetchone()
        if lease_row is None:
            self._events.append(
                connection,
                EventInput(
                    event_type="worktree.cleanup_candidate",
                    aggregate_type="subagent_packet",
                    aggregate_id=packet_id,
                    payload={
                        "project_key": project_key,
                        "issue_id": issue_id,
                        "path": worktree,
                    },
                ),
            )
            return
        if other_open is not None or self.worktree_leases is None:
            return
        self.worktree_leases.request_cleanup_for_lease_in(
            connection, str(lease_row["lease_id"]), reason="child_integrated"
        )

    def released_dependents(self, packet_id: str) -> tuple[SubagentPacket, ...]:
        """``planned`` packets in the same cell as ``packet_id`` whose
        ``depends_on`` names it and whose every dependency is now
        ``accepted``.

        INFRA-253's dependency-release read. Read-only and idempotent:
        an unchanged ledger returns the same set on every call. Safe to
        call from inside an already-open transaction on this instance's
        own connection -- :meth:`accept` relies on exactly that,
        calling this immediately after its own CAS commits within the
        same transaction, on the same single connection, so it observes
        that write without needing it to have committed first.
        """

        row = self._database.execute(
            "SELECT cell_id FROM subagent_packets WHERE packet_id = ?",
            (packet_id,),
        ).fetchone()
        if row is None:
            raise KeyError(packet_id)
        return self._released_in_cell(str(row["cell_id"]), requires=packet_id)

    def released_planned(self, cell_id: str) -> tuple[SubagentPacket, ...]:
        """Every ``planned`` packet in ``cell_id`` that declares at
        least one dependency and has every dependency ``accepted``.

        This is the sweep/watchdog read (INFRA-253): unlike
        :meth:`released_dependents`, it is not anchored to any one
        just-accepted packet, so a daemon tick or Stop hook can poll it
        directly without tracking which acceptance to ask about. A
        planned packet with NO dependencies is deliberately excluded --
        it was always launchable and was never "released" by anything.
        """

        return self._released_in_cell(cell_id, requires=None)

    def _released_in_cell(
        self, cell_id: str, *, requires: str | None
    ) -> tuple[SubagentPacket, ...]:
        rows = self._database.execute(
            "SELECT * FROM subagent_packets WHERE cell_id = ? "
            "AND state = 'planned' ORDER BY created_at ASC, rowid ASC",
            (cell_id,),
        ).fetchall()
        released: list[SubagentPacket] = []
        for row in rows:
            depends = self._dependencies_of(
                str(row["packet_id"]), str(row["project_key"])
            )
            if not depends:
                continue
            if requires is not None and requires not in depends:
                continue
            if all(self._is_accepted(dependency_id) for dependency_id in depends):
                released.append(self._record(row))
        return tuple(released)

    def _dependencies_of(
        self, packet_id: str, project_key: str
    ) -> tuple[str, ...]:
        """INFRA-280 (Sol correction 3039b114): ``packet_id``'s
        prerequisites, read from ``work_edges`` rather than the legacy
        ``depends_on_json`` column -- the durable representation every
        writer and reader in this module now shares with
        :func:`~hermes_orchestrator.project_work_graph.build_graph`. A
        packet dependency is identified by its endpoints (both
        ``packet:``-prefixed) and project ownership, NOT by ``kind`` --
        edges use the same ``kind='prerequisite'`` every other
        prerequisite edge does."""

        rows = self._database.execute(
            "SELECT from_node FROM work_edges "
            "WHERE to_node = ? AND from_node LIKE 'packet:%' "
            "AND project_key = ? ORDER BY from_node ASC",
            (_packet_node_id(packet_id), project_key),
        ).fetchall()
        return tuple(
            _dependency_packet_id(str(row["from_node"])) for row in rows
        )

    def _is_accepted(self, packet_id: str) -> bool:
        row = self._database.execute(
            "SELECT state FROM subagent_packets WHERE packet_id = ?",
            (packet_id,),
        ).fetchone()
        return row is not None and str(row["state"]) == "accepted"

    def reject(self, packet_id: str, *, reason: str) -> SubagentPacket:
        """CAS ``returned``|``reserved`` -> ``rejected``. Terminal."""

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            if not reject_packet_in(
                connection,
                events=self._events,
                packet_id=packet_id,
                reason=reason,
                stamp=stamp,
            ):
                raise PacketRefused(f"packet {packet_id!r} is not rejectable")
        return self.get(packet_id)

    def retire(
        self,
        packet_id: str,
        *,
        reason: str,
        observed_invocation: str | None = None,
    ) -> SubagentPacket:
        """CAS ``planned`` -> ``rejected``: retire a packet that was
        NEVER reserved or bound to an invocation (INFRA-349).

        Production motive: a Builder can plan a packet whose issue
        turns out not to need it any more (superseded scope, a
        duplicate plan, a stale Builder pass) before any invocation
        ever reserves it. Today's :meth:`reject` only accepts
        ``returned``/``reserved`` -- a planned packet that was never
        reserved has no truthful supported way off the ledger, so this
        is a SEPARATE, narrower CAS, not a widened ``reject``:
        ``reject`` stays completely unchanged and still refuses a
        ``planned`` packet -- a packet whose invocation has already
        reserved or returned must still go through ``reject``, never
        ``retire``.

        (Sol correction, INFRA-349 packet 2 / candidate be1caed):
        ``planned`` proves only one fact -- this packet was never
        reserved or bound to an invocation through :meth:`reserve` or
        :meth:`adopt`. It proves NOTHING about whether a native child
        actually started against the underlying issue -- a child can
        run entirely without ever reserving its packet (see
        :meth:`adopt`'s own motive), leaving the packet ``planned``
        while real work happened unbound. ``retire`` therefore asserts
        nothing about whether a native child ran or touched the work;
        it only records that THIS packet was never reserved/bound.
        When an unbound native invocation is separately known to have
        occurred, ``retire`` still applies -- retiring the obsolete
        planned packet -- and the caller MAY pass
        ``observed_invocation`` (e.g. a ``tool_use_id`` or agent id) so
        that fact is recorded verbatim alongside the retirement,
        purely informationally; it is never interpreted as a claim
        about what that invocation did. If that invocation's work
        should instead be bound to this packet, use :meth:`adopt`
        instead of (or in addition to) retiring it.

        Appends one durable ``subagent_packet.retired`` event in the
        SAME transaction as the CAS, with payload
        ``{"reason": reason, "retired_from": "planned",
        "never_reserved": true}`` plus, when ``observed_invocation`` is
        given, ``"observed_unbound_invocation": observed_invocation``.
        ``never_reserved`` is always ``true`` here because the CAS
        guard (``state = 'planned'``) makes it the only reachable case;
        the field exists so a reader of the event stream never has to
        cross-reference the packet's prior state to know the packet
        was retired without ever having been reserved or bound to an
        invocation -- NOT that no native child ever ran.

        Refuses (:class:`PacketRefused`, zero writes) an unknown packet
        or one that is not currently ``planned`` -- including
        ``reserved``, ``returned``, ``failed``, ``rejected``, and
        ``accepted``. Idempotency: a packet that was already retired is
        ``rejected``, so retiring it again refuses with the SAME
        "not retirable" shape as retiring any other non-``planned``
        packet -- there is no special-cased "already retired" success;
        the second call is simply not retirable any more.

        No active-parent prerequisite: unlike a launch-time reserve,
        retirement never requires an active parent session -- a stale
        planned packet must be retirable from any caller.
        """

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            cursor = connection.execute(
                "UPDATE subagent_packets SET state = 'rejected', "
                "updated_at = ? WHERE packet_id = ? AND state = 'planned'",
                (stamp, packet_id),
            )
            if cursor.rowcount != 1:
                raise PacketRefused(f"packet {packet_id!r} is not retirable")
            payload: dict[str, Any] = {
                "reason": reason,
                "retired_from": "planned",
                "never_reserved": True,
            }
            if observed_invocation is not None:
                payload["observed_unbound_invocation"] = observed_invocation
            self._events.append(
                connection,
                EventInput(
                    event_type="subagent_packet.retired",
                    aggregate_type="subagent_packet",
                    aggregate_id=packet_id,
                    payload=payload,
                ),
            )
        return self.get(packet_id)

    def expire_orphans(
        self, *, live_tool_use_ids: frozenset[str]
    ) -> tuple[SubagentPacket, ...]:
        """Fail every ``reserved`` packet whose ``tool_use_id`` is not
        in ``live_tool_use_ids``; a live reservation is preserved
        untouched. Returns the expired packets."""

        stamp = self._now().isoformat()
        expired_ids: list[str] = []
        with self._database.transaction() as connection:
            rows = connection.execute(
                "SELECT packet_id, tool_use_id FROM subagent_packets "
                "WHERE state = 'reserved'"
            ).fetchall()
            for row in rows:
                tool_use_id = row["tool_use_id"]
                if tool_use_id is not None and str(tool_use_id) in live_tool_use_ids:
                    continue
                packet_id = str(row["packet_id"])
                cursor = connection.execute(
                    "UPDATE subagent_packets SET state = 'failed', "
                    "updated_at = ? WHERE packet_id = ? AND state = 'reserved'",
                    (stamp, packet_id),
                )
                if cursor.rowcount != 1:
                    continue
                self._events.append(
                    connection,
                    EventInput(
                        event_type="subagent_packet.failed",
                        aggregate_type="subagent_packet",
                        aggregate_id=packet_id,
                        payload={"reason": "orphaned reservation expired"},
                    ),
                )
                expired_ids.append(packet_id)
        return tuple(self.get(packet_id) for packet_id in expired_ids)

    def handoff_summary(self, issue_id: str) -> dict[str, Any]:
        """Reconstruct a lead handoff view from the ledger alone.

        Everything a replacement lead needs to resume orchestration —
        each packet's objective boundary (allowed files, worktree),
        dependency order, verification commands, state, and the KEYS of
        its accepted evidence — derived purely from durable rows, never
        from conversation context, prompts, or model output.
        """

        packets = self.for_issue(issue_id)
        return {
            "issue_id": issue_id,
            "packets": [
                {
                    "packet_id": packet.packet_id,
                    "model_tier": packet.model_tier,
                    "effort": packet.effort,
                    "allowed_files": list(packet.allowed_files),
                    "worktree": packet.worktree,
                    "depends_on": list(packet.depends_on),
                    "red_test": packet.red_test,
                    "verification": list(packet.verification),
                    "invariants": packet.invariants,
                    "state": packet.state,
                    "evidence_keys": (
                        sorted(packet.evidence)
                        if packet.evidence is not None
                        else None
                    ),
                }
                for packet in packets
            ],
            "outstanding": [
                packet.packet_id
                for packet in packets
                if packet.state not in ("accepted", "rejected")
            ],
        }

    def for_issue(self, issue_id: str) -> tuple[SubagentPacket, ...]:
        rows = self._database.execute(
            "SELECT * FROM subagent_packets WHERE issue_id = ? "
            "ORDER BY created_at ASC, rowid ASC",
            (issue_id,),
        ).fetchall()
        return tuple(self._record(row) for row in rows)

    def get(self, packet_id: str) -> SubagentPacket:
        row = self._database.execute(
            "SELECT * FROM subagent_packets WHERE packet_id = ?",
            (packet_id,),
        ).fetchone()
        if row is None:
            raise KeyError(packet_id)
        return self._record(row)

    def _record(self, row: sqlite3.Row) -> SubagentPacket:
        # INFRA-280: ``depends_on`` is derived from ``work_edges``, not
        # read off ``depends_on_json`` -- this is the ONE place the
        # public dataclass field is built, so every caller (``get``,
        # ``for_issue``, ``_released_in_cell``) sees the edge-derived
        # value with no other change required.
        evidence_json = row["evidence_json"]
        reserved_blobs_json = row["reserved_blobs_json"]
        returned_blobs_json = row["returned_blobs_json"]
        return SubagentPacket(
            packet_id=str(row["packet_id"]),
            issue_id=str(row["issue_id"]),
            project_key=str(row["project_key"]),
            cell_id=str(row["cell_id"]),
            session_id=str(row["session_id"]),
            generation=int(row["generation"]),
            model_tier=str(row["model_tier"]),
            effort=str(row["effort"]),
            allowed_files=tuple(json.loads(str(row["allowed_files_json"]))),
            worktree=str(row["worktree"]),
            depends_on=self._dependencies_of(
                str(row["packet_id"]), str(row["project_key"])
            ),
            red_test=str(row["red_test"]),
            verification=tuple(json.loads(str(row["verification_json"]))),
            invariants=str(row["invariants"]),
            resource_note=str(row["resource_note"]),
            state=str(row["state"]),
            evidence=(
                None
                if evidence_json is None
                else dict(json.loads(str(evidence_json)))
            ),
            reserved_blobs=(
                None
                if reserved_blobs_json is None
                else dict(json.loads(str(reserved_blobs_json)))
            ),
            returned_blobs=(
                None
                if returned_blobs_json is None
                else dict(json.loads(str(returned_blobs_json)))
            ),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            package_hash=(
                None if row["package_hash"] is None else str(row["package_hash"])
            ),
            worktree_identity=_optional_text_column(row, "worktree_identity"),
        )
