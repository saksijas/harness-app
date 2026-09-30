"""Explicit, reversible review ordering without settling an approval.

A hold keeps its exact approval, wake identity and custody in the journal.
It releases only the reviewer slot. Normal submission remains necessary
and rechecks the advanced integration base after the prerequisite settles.

INFRA-360 adds the third operation, :meth:`ReviewHolds.reassess`: when the
exact prerequisite candidate is durably replaced rather than integrated,
the Merger explicitly rebinds the ordering dependency to that
prerequisite's same-issue successor. It changes the ordering only. It
never infers approval of the successor, manufactures a settlement, moves
a claim or lease, or touches ``wake_deliveries.state`` -- release still
runs through :meth:`ReviewHolds.resume`, whose unchanged predicate demands
the (new) prerequisite's own merged and settled proof.

Durable lineage (Sol corrections a10f4f51 and fcc2a4e3, packet 1)
-----------------------------------------------------------------
Reassessment is authorized ONLY by durable evidence that the exact
recorded prerequisite was REPLACED and that the named wake is its actual
forward successor. Succession is NEVER inferred -- not from issue
equality, candidate inequality, a wall-clock timestamp, row order,
journal-sequence ordering, or uniqueness among an issue's unreviewed
wakes. It is read from ONE durable edge that the real lifecycle produced.

**The chain.** A succession chain exists only because a hold is waiting
behind a candidate, so its ANCHOR is the exact prerequisite the real hold
lifecycle accepted and still records: for every ``review_hold`` journal
in THIS project whose newest entry is ``review.hold.created`` or
``review.hold.reassessed``, that entry's CURRENT ``before_event``
(:func:`hold_anchors_in`). A reassessed hold therefore anchors on its
current prerequisite, not its original one. Every further member is the
successor named by a CONSUMED, project-bound ``wake.succession_recorded``
edge from the previous member; :func:`succession_chain_in` walks that
path and stops at the first member with no outgoing edge -- the active
TAIL. Older completed, integrated, blocked, withdrawn or legacy wakes for
the same issue are never anchors and are never walked, so they can no
longer strand a hold. If no live hold in this project names the issue,
there is no chain to advance and registration journals nothing
(``no_chain_anchor``).

Every reader goes through ONE authoritative decoder,
:func:`decode_succession_edge`, so an edge is only ever what its COMPLETE
durable row proves, never what its payload claims. The decoder verifies
the event type, actor and aggregate type; the exact payload key set; the
payload's ``project_key``; that ``aggregate_id`` is
``succession_aggregate(project, payload.successor_event)``; that
``correlation_id`` is that same successor; that ``event_id`` equals both
``payload.authority_id`` and the authority id RECOMPUTED from the
predecessor's own durable replacement proof read fresh from the database;
and that both endpoints resolve to real ``wake_deliveries`` rows in this
project whose issue and candidate sha match the edge. A row belonging to
another project is INVISIBLE (filtered before validation, never
malformed); a same-project row that purports to participate but fails any
check raises :class:`SuccessionEdgeMalformed`, which refuses the whole
registration transactionally and answers reassessment with the typed
zero-write ``succession_edge_malformed`` refusal.

The walk is bounded by this project's own wake count for the issue and
raises :class:`SuccessionChainMalformed` on a member with two outgoing
edges, a repeated member or an over-long path -- which refuses the WHOLE
enclosing registration (see below).

**The edge.** ``CodexMerger.register_wake`` is the single transaction in
which a candidate wake comes into existence (its ``INSERT INTO
wake_deliveries``). Inside that same transaction,
:func:`record_succession_in` resolves the anchored tail and tries to
CONSUME its successor authority for the tail's exact replacement EPOCH.

The authority is a single durable slot, keyed by
:func:`succession_authority_id` on the PROJECT, the PREDECESSOR and its
epoch (``wake-succession-authority:<project>:<predecessor_event>:<
replacement kind>:<replacement sequence>``). The edge event is journaled
UNDER that id, and ``events.event_id`` is UNIQUE -- so the id itself is
the compare-and-set. The payload carries ``{project_key, issue_id,
predecessor_event, predecessor_candidate, successor_event,
successor_candidate, authority_id, replacement, replacement_review_id,
replacement_review_state, replacement_sequence, withdrawal_lease_id,
withdrawal_writer_generation}``.

Exactly one successor can ever hold a given epoch:

* no live hold in this project names the issue -- NOTHING is journaled
  (``no_chain_anchor``);
* every anchored tail is still live and no edge was ever followed --
  NOTHING is journaled (``no_replaced_predecessor``);
* exactly one anchored tail is durably replaced with a free authority --
  the one edge is journaled (``succession_recorded``);
* this exact successor already holds an edge -- an idempotent no-op
  returning it (``succession_replayed``);
* the chain already advanced and its tail is a live candidate -- B3
  arriving while B2 holds the slot, or the loser of a registration race
  -- NOTHING at all is journaled, not even a partial event
  (``succession_authority_consumed``);
* two anchors each offer a replaced, unconsumed tail -- NOTHING is
  journaled (``succession_anchor_ambiguous``);
* the recorded edges are not a simple path -- the WHOLE registration is
  refused and rolled back (``succession_chain_malformed``).

Because the anchor is the held prerequisite itself, a hold whose
prerequisite is live (pending or delivered) is always advanceable:
correcting or withdrawing that exact prerequisite opens its authority and
the next registration for the issue consumes it. :meth:`ReviewHolds.hold`
refuses, typed and with zero writes, to create a hold behind a
prerequisite that is ALREADY durably replaced
(``prerequisite_not_holdable``), naming the recovery -- hold behind that
replacement's successor candidate instead -- so an unadvanceable hold
cannot be created in the first place.

**What counts as already replaced** (:func:`replacement_proof_in`), two
shapes and no others:

1. **Reviewed predecessor.** Its ``reviews`` row -- found by (project,
   event) and carrying that wake's exact issue and reviewed sha -- is in
   one of :data:`REPLACED_REVIEW_STATES`, anchored by
   :func:`recorded_review_sequence_in`: the ``review.recorded`` event on
   aggregate type ``review`` with aggregate id equal to that exact
   ``review_id``, correlation id equal to that exact wake event, and a
   payload whose ``issue_id`` and ``reviewed_sha`` equal the review's
   own. A receipt on a foreign aggregate, or naming a different sha or
   issue, is not this review's evidence.
2. **Never-reviewed predecessor.** The wake is in
   ``candidate_withdrawal``'s strict terminal shape (``rejected``, no
   attempts, no thread/generation/claim/expiry) AND
   :func:`candidate_withdrawal.prove_withdrawal_receipts` -- the very
   predicate ``CandidateWithdrawal._replay_outcome`` itself now calls --
   proves the complete correlated receipt PAIR: exactly one
   ``wake_delivery.withdrawn`` and exactly one
   ``worktree.writer_transferred``, each with the exact key set and
   genuine integer generations, correlated to the same event on the lease
   the withdrawal names, agreeing on every shared identity field, with
   the sol -> fable return recorded at exactly one generation past the
   withdrawal. Absence of a review row is never, by itself, evidence.

**What reassessment then requires.** The recorded prerequisite must still
prove replacement by the same predicate (typed refusals), and the named
wake must carry a succession edge whose ``issue_id``,
``predecessor_event``, ``predecessor_candidate``, ``successor_event`` and
``successor_candidate`` equal this hold's exact prerequisite and the named
wake, whose recorded replacement identity equals the one proven now, and
whose ``authority_id`` is exactly the authority this prerequisite's
current epoch owns -- so the edge that authorizes the move is provably
the one that CONSUMED that slot (``successor_not_linked`` /
``successor_edge_mismatch`` otherwise). The
successor must additionally never have been traversed by THIS hold's own
journal -- not the original ``before_event``, not any later one, and not
any recorded ``superseded_prerequisite.event`` -- which is what refuses a
repeated successor and every cycle, including corrected B1 -> B2 -> B1.
A chain works because B3's own registration finds B2 replaced: each link
is recorded once, by the lifecycle, at the moment it became true.

Exact identity (packet 2)
-------------------------
Both the predecessor and the successor are re-proven against their sealed
immutable manifests -- read with the stored digest, and required to agree
on event, candidate, base, branch and issue -- inside the same
transaction that writes, and the proven digests/base/branch of both are
carried in the reassessment event instead of copied unverified wake
fields.

Custody (packet 3)
------------------
When the held issue has a live worktree lease, the leased checkout is
measured once with the existing bounded read-only git pattern
(:class:`hermes_orchestrator.candidate_withdrawal.LaneHeadProbe`) BEFORE
the transaction -- clean tree, recorded branch, local head and live
remote head both equal to the held candidate -- and the lease's own Sol
writer identity (role, ref, generation, submitted sha) is re-proven
INSIDE the transaction, together with the project's aggregate pull
request designation/head revisions and publication intent. Any drift, or
a publication intent that is not ``none``, refuses with a typed reason,
zero writes, and ``aggregate-pr reconcile`` named as the recovery path.
Nothing here ever mutates the checkout, the lease, the aggregate or the
pull request.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hermes_orchestrator.candidate_withdrawal import (
    GitLaneHeadProbe,
    LaneHeadProbe,
    WithdrawalRefused,
    prove_withdrawal_receipts,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.manifests import (
    read_manifest_snapshot,
)
from hermes_orchestrator.transport_state import next_pending_wake_id
from hermes_orchestrator.verdicts import ReviewVerdict, VerdictBinding
from hermes_orchestrator.writer_roles import (
    REVIEWER_WRITER,
    canonical_writer_role,
)


class ReviewHoldRefused(ValueError):
    """One ordering predicate failed; nothing was written.

    ``code`` is the stable machine reason a scripted caller matches on
    (the CLI serializes it as ``{"refused": code, "detail": ...}`` under
    ``--json``); ``str(error)`` stays the human recovery text.
    """

    def __init__(self, code: str, detail: str | None = None) -> None:
        self.code = code
        self.detail = code if detail is None else detail
        super().__init__(self.detail)


#: The prerequisite review states that prove the exact prerequisite
#: candidate was durably REPLACED rather than integrated. ``merged``
#: (or any live, non-terminal state) is deliberately absent: a settled
#: prerequisite is released by ``resume``, never reassessed away from.
REPLACED_REVIEW_STATES = ("superseded", "corrections_required", "qa_rejected")

#: The exactly-once journal receipt a recorded review leaves behind. It
#: is appended in the SAME transaction that inserts the ``reviews`` row,
#: carries that review's issue and reviewed sha, and correlates to the
#: wake event -- so its ``events.sequence`` is a durable, monotonic
#: stand-in for "when this review was adjudicated" that no clock skew,
#: row rewrite or re-ordering can forge.
REVIEW_RECORDED_EVENT = "review.recorded"


#: The exact worktree-lease columns a reassessment pins: measured once
#: before the transaction, re-proven inside it, never written.
LEASE_IDENTITY = (
    "lease_id",
    "state",
    "path",
    "branch",
    "remote",
    "repo_path",
    "writer_role",
    "writer_ref",
    "writer_generation",
    "submitted_candidate_sha",
    "cleanup_owner",
)

#: The exact aggregate pull-request columns a reassessment pins. The
#: designation revision and the head-publication revision are distinct
#: counters (migration 0110); both are proven, along with the durable
#: publication intent.
AGGREGATE_IDENTITY = (
    "pr_number",
    "revision",
    "designation_revision",
    "head_sha",
    "state",
    "intent_state",
)

#: The one supported recovery when a publication is pending or its
#: outcome is uncertain.
AGGREGATE_RECOVERY = "aggregate-pr reconcile"


#: The durable predecessor -> successor EDGE this module journals at
#: successor registration time (Sol corrections fcc2a4e3 and a989bb4d).
#: It is the only thing that authorizes a reassessment's successor:
#: nothing is ever inferred from same-issue membership, candidate
#: inequality, a timestamp, row order, journal-sequence ordering, or
#: uniqueness among the issue's unreviewed wakes.
SUCCESSION_EVENT = "wake.succession_recorded"

#: The actor on the edge event, so a hand-written row from elsewhere is
#: not read as one of ours.
SUCCESSION_ACTOR = "review_holds"

#: The typed outcomes :func:`record_succession_in` reports back through
#: ``CodexMerger.register_wake``'s ``WakeRegistration.succession``.
SUCCESSION_RECORDED = "succession_recorded"
SUCCESSION_REPLAYED = "succession_replayed"
SUCCESSION_AUTHORITY_CONSUMED = "succession_authority_consumed"
SUCCESSION_NO_REPLACED_PREDECESSOR = "no_replaced_predecessor"
SUCCESSION_NO_CHAIN_ANCHOR = "no_chain_anchor"
SUCCESSION_ANCHOR_AMBIGUOUS = "succession_anchor_ambiguous"
SUCCESSION_CHAIN_MALFORMED = "succession_chain_malformed"

#: TEST-ONLY seam, called with the authority id after the active chain
#: tail and its FREE authority have been read and immediately before the
#: edge is inserted, so a test can widen the window in which two
#: production registrations overlap. Production leaves it ``None`` and
#: the call is a single ``is not None`` check.
authority_write_hook: Callable[[str], None] | None = None

#: Namespace for the edge's DETERMINISTIC event id. The id is derived
#: from the PREDECESSOR and its replacement EPOCH, never from the
#: successor: ``events.event_id`` is UNIQUE, so that id IS the
#: compare-and-set that lets one replacement epoch authorize exactly one
#: forward successor (Sol correction a989bb4d).
_SUCCESSION_NAMESPACE = uuid.UUID("6f1b0d1a-6d3f-5a2c-9d0e-4b1e2f3a5c70")


def succession_aggregate(project_key: str, event_id: str) -> str:
    """The ``wake_delivery`` aggregate one wake's receipts live on."""

    return f"wake:{project_key}:{event_id}"


def succession_authority_id(
    project_key: str,
    predecessor_event: str,
    replacement: str,
    replacement_sequence: int,
) -> str:
    """The id of one predecessor's successor AUTHORITY for one epoch.

    The "epoch" is the exact durable replacement fact already proven for
    that predecessor: the replaced review's own ``review.recorded``
    sequence, or the withdrawal receipt pair's sequence. Because
    ``events.event_id`` is UNIQUE, journaling the edge under this id is
    an atomic consume-once: the first successor registration to commit
    takes the slot, and every later registration for the same predecessor
    epoch finds it taken and records nothing.
    """

    return str(
        uuid.uuid5(
            _SUCCESSION_NAMESPACE,
            f"wake-succession-authority:{project_key}:{predecessor_event}:"
            f"{replacement}:{replacement_sequence}",
        )
    )


@dataclass(frozen=True, slots=True)
class SuccessionOutcome:
    """What one wake registration did about this issue's succession."""

    kind: str
    edge: dict[str, Any] | None = None


def recorded_review_sequence_in(
    connection: sqlite3.Connection,
    *,
    review_id: str,
    event_id: str,
    issue_id: str,
    reviewed_sha: str,
) -> int | None:
    """The journal sequence of THIS review's own recording receipt.

    ``review.recorded`` is appended exactly once, in the same transaction
    that inserts the ``reviews`` row. The receipt is bound on every
    available identity before its sequence is trusted: the aggregate type
    AND the exact ``review_id`` as aggregate id, the exact wake event as
    correlation, and a payload whose issue and reviewed sha equal the
    review's own. A receipt on a foreign aggregate, or one naming a
    different sha or issue, is not this review's replacement evidence.
    """

    row = connection.execute(
        "SELECT max(sequence) AS sequence FROM events "
        "WHERE aggregate_type='review' AND event_type=? AND aggregate_id=? "
        "AND correlation_id=? "
        "AND json_extract(payload_json,'$.issue_id')=? "
        "AND json_extract(payload_json,'$.reviewed_sha')=?",
        (REVIEW_RECORDED_EVENT, review_id, event_id, issue_id, reviewed_sha),
    ).fetchone()
    return None if row is None or row["sequence"] is None else int(row["sequence"])


def replacement_proof_in(
    connection: sqlite3.Connection,
    *,
    project_key: str,
    event_id: str,
    issue_id: str,
    candidate_sha: str,
) -> dict[str, Any] | None:
    """The durable proof that THIS exact wake is already replaced, or None.

    Two shapes, and no others:

    * its own ``reviews`` row -- matched on the wake event AND carrying
      this exact issue and reviewed sha -- in one of
      :data:`REPLACED_REVIEW_STATES`, anchored by
      :func:`recorded_review_sequence_in`;
    * the complete correlated ``CandidateWithdrawal`` receipt pair
      (:func:`candidate_withdrawal.prove_withdrawal_receipts`) over a wake
      that is in that service's strict terminal shape.

    Returns ``None`` -- never a guess -- when neither is durable yet. It
    is deliberately total and side-effect free so the registration path
    can ask "is this issue's prior candidate already replaced?" without
    having to interpret refusals.
    """

    review = connection.execute(
        "SELECT review_id,state,reviewed_sha,issue_id FROM reviews "
        "WHERE project_key=? AND event_id=?",
        (project_key, event_id),
    ).fetchone()
    if review is not None:
        if (
            str(review["reviewed_sha"]) != candidate_sha
            or str(review["issue_id"]) != issue_id
            or str(review["state"]) not in REPLACED_REVIEW_STATES
        ):
            return None
        sequence = recorded_review_sequence_in(
            connection,
            review_id=str(review["review_id"]),
            event_id=event_id,
            issue_id=issue_id,
            reviewed_sha=candidate_sha,
        )
        if sequence is None:
            return None
        return {
            "replacement": "review",
            "replacement_review_id": str(review["review_id"]),
            "replacement_review_state": str(review["state"]),
            "replacement_sequence": sequence,
            "withdrawal_lease_id": None,
            "withdrawal_writer_generation": None,
        }
    wake = connection.execute(
        "SELECT * FROM wake_deliveries WHERE project_key=? AND event_id=?",
        (project_key, event_id),
    ).fetchone()
    if wake is None or not _terminally_withdrawn_shape(wake):
        return None
    try:
        proof = prove_withdrawal_receipts(
            connection,
            project_key=project_key,
            issue_id=issue_id,
            event_id=event_id,
            candidate_sha=candidate_sha,
        )
    except WithdrawalRefused:
        return None
    return {
        "replacement": "withdrawal",
        "replacement_review_id": None,
        "replacement_review_state": None,
        "replacement_sequence": proof.sequence,
        "withdrawal_lease_id": proof.lease_id,
        "withdrawal_writer_generation": proof.writer_generation,
    }


def _terminally_withdrawn_shape(wake) -> bool:
    """``candidate_withdrawal``'s own strict post-withdrawal wake shape."""

    return (
        str(wake["state"]) == "rejected"
        and int(wake["attempts"]) == 0
        and wake["thread_id"] is None
        and wake["generation"] is None
        and wake["claim_token"] is None
        and wake["claim_expires_at"] is None
    )


@dataclass(frozen=True, slots=True)
class SuccessionEdge:
    """One succession edge, proven from its COMPLETE durable row."""

    project_key: str
    issue_id: str
    predecessor_event: str
    predecessor_candidate: str
    successor_event: str
    successor_candidate: str
    authority_id: str
    payload: dict[str, Any]


class SuccessionChainMalformed(RuntimeError):
    """This project's recorded succession edges are not a simple path.

    Raised OUT of :func:`record_succession_in` so the enclosing
    ``CodexMerger.register_wake`` transaction rolls back: a malformed
    chain refuses the WHOLE registration -- no wake row, no event, no
    claim, no delivery state -- rather than committing an unlinked wake
    and reporting a "zero-write" outcome that was not one.
    """


class SuccessionEdgeMalformed(SuccessionChainMalformed):
    """One same-project row purports to be a succession edge but is not.

    A subclass of :class:`SuccessionChainMalformed`, so during
    ``register_wake`` it refuses the whole registration transactionally;
    ``ReviewHolds.reassess`` catches it separately and answers with the
    typed zero-write ``succession_edge_malformed`` refusal.
    """


def hold_anchors_in(
    connection: sqlite3.Connection, *, project_key: str, issue_id: str
) -> list[str]:
    """The prerequisites this project's LIVE review holds currently name.

    A succession chain exists only because a hold is waiting behind a
    candidate. The anchor is therefore the exact prerequisite the real
    hold lifecycle accepted and still records: for every ``review_hold``
    journal in THIS project whose newest entry is ``review.hold.created``
    or ``review.hold.reassessed`` (a released hold's newest entry is
    ``review.hold.resumed``), the anchor is that entry's current
    ``before_event`` -- so a hold that has already been reassessed
    anchors on its CURRENT prerequisite, not its original one.

    Older completed, integrated, blocked, withdrawn or legacy wakes for
    the same issue are irrelevant: they are not anchors and are never
    walked.
    """

    anchors: list[str] = []
    for row in connection.execute(
        "SELECT aggregate_id, event_type, payload_json FROM events e "
        "WHERE aggregate_type='review_hold' AND sequence=("
        "  SELECT max(sequence) FROM events x "
        "  WHERE x.aggregate_type='review_hold' AND x.aggregate_id=e.aggregate_id"
        ") ORDER BY aggregate_id",
    ).fetchall():
        if str(row["event_type"]) not in (
            "review.hold.created",
            "review.hold.reassessed",
        ):
            continue
        try:
            payload = json.loads(row["payload_json"])
        except ValueError:  # pragma: no cover - the journal is ours
            continue
        if not isinstance(payload, dict):  # pragma: no cover
            continue
        if (
            payload.get("project_key") != project_key
            or payload.get("before_issue") != issue_id
        ):
            continue
        before = payload.get("before_event")
        if isinstance(before, str) and before not in anchors:
            anchors.append(before)
    return anchors


#: Every key one succession edge payload must carry, exactly.
_EDGE_KEYS = frozenset(
    {
        "project_key",
        "issue_id",
        "predecessor_event",
        "predecessor_candidate",
        "successor_event",
        "successor_candidate",
        "authority_id",
        "replacement",
        "replacement_review_id",
        "replacement_review_state",
        "replacement_sequence",
        "withdrawal_lease_id",
        "withdrawal_writer_generation",
    }
)

#: The payload keys that exist ONLY on a succession edge: a row carrying
#: any of them purports to be one, however else it has been corrupted.
_EDGE_IDENTITY_KEYS = frozenset(
    {"predecessor_event", "successor_event", "authority_id"}
)

#: The full row every edge reader selects, so the decoder always sees the
#: complete durable identity rather than the payload's own claims.
_EDGE_COLUMNS = (
    "event_id, event_type, actor, aggregate_type, aggregate_id, "
    "correlation_id, payload_json"
)


def _aggregate_project(aggregate_id: str) -> str | None:
    """The project a ``wake:<project>:<event>`` aggregate names, or None."""

    parts = aggregate_id.split(":", 2)
    if len(parts) != 3 or parts[0] != "wake" or not parts[1]:
        return None
    return parts[1]


def decode_succession_edge(
    connection: sqlite3.Connection,
    project_key: str,
    row: Any,
    *,
    expected_aggregates: frozenset[str] = frozenset(),
    expected_authorities: frozenset[str] = frozenset(),
) -> SuccessionEdge | None:
    """THE one authoritative succession-edge decoder.

    Every reader -- outgoing traversal, the replay lookup, the chain walk
    and reassessment's own binding -- goes through here, so an edge is
    only ever what the COMPLETE durable row proves, never what its
    payload claims.

    PROJECT CLASSIFICATION happens here too, never in SQL. The payload is
    untrusted input, so it is parsed under ``try``/``except`` first. A row
    CLAIMS this project when its ``wake:<project>:`` aggregate prefix
    names it OR its parsed ``payload.project_key`` names it. A claiming
    row is validated in full; anything unprovable -- including an
    unreadable or structurally invalid payload, or a SPLIT identity where
    only one half names this project -- raises
    :class:`SuccessionEdgeMalformed`.

    ``None`` (invisible) is returned only when the row does NOT claim
    this project AND its complete project-bearing identity binds it
    coherently to one OTHER project: its aggregate names that project and
    its payload either names the same project or is unreadable. An
    unreadable payload on a foreign aggregate is deliberately invisible
    rather than malformed -- it cannot claim this project, and the
    project that owns that aggregate is the one that must answer for it.
    A foreign aggregate with a readable payload naming no project, or a
    third project, is a split identity and refuses.

    For a claiming row, every one of the following must also hold, or
    :class:`SuccessionEdgeMalformed` is raised:

    1. ``event_type`` is ``wake.succession_recorded``, ``actor`` is
       ``review_holds`` and ``aggregate_type`` is ``wake_delivery``;
    2. the payload is an object carrying EXACTLY :data:`_EDGE_KEYS`, with
       string endpoints and an integer replacement sequence;
    3. both halves of the project identity name THIS project;
    4. ``aggregate_id`` equals
       ``succession_aggregate(project, payload.successor_event)`` -- the
       row must live on the successor's own project-bound aggregate;
    5. ``correlation_id`` equals ``payload.successor_event``;
    6. the recorded replacement epoch (``replacement`` and
       ``replacement_sequence``) is the predecessor's OWN, and
       ``event_id`` equals ``payload.authority_id`` AND both equal the
       authority id RECOMPUTED from this project, the predecessor event
       and that same durable replacement proof read fresh from the
       database (never from the payload) -- so the edge is provably the
       one that consumed that predecessor's epoch slot;
    7. both endpoints resolve to real ``wake_deliveries`` rows in THIS
       project whose ``issue_id`` equals the payload's issue and whose
       ``candidate_sha`` equals the payload's recorded candidate.
    """

    aggregate_id = str(row["aggregate_id"])
    aggregate_project = _aggregate_project(aggregate_id)
    # The payload is UNTRUSTED input: it is parsed here, inside the
    # fail-closed boundary, never by SQL before it.
    readable = True
    payload: Any = None
    try:
        payload = json.loads(row["payload_json"])
    except (ValueError, TypeError):
        readable = False
    payload_project = (
        payload.get("project_key") if isinstance(payload, dict) else None
    )
    if not isinstance(payload_project, str):
        payload_project = None

    def refuse(detail: str) -> SuccessionEdgeMalformed:
        return SuccessionEdgeMalformed(
            f"succession edge {row['event_id']!r} in project {project_key}: {detail}"
        )

    # Does this row PURPORT to be a succession edge at all? Discovery is
    # deliberately wide (it must not filter on any field the decoder
    # validates), so ordinary events that merely mention this issue --
    # review receipts, hold journal entries, and the other
    # ``wake:<project>:<event>`` wake-delivery events, which SHARE that
    # aggregate -- reach here too. A row purports only through an
    # identity that is succession-SPECIFIC and survives single-field
    # corruption: it declares our event type, it carries one of this
    # project's expected epoch authority ids as its event id, or its
    # readable payload carries succession-edge keys. Anything else is not
    # our concern and is skipped -- never refused.
    if not (
        str(row["event_type"]) == SUCCESSION_EVENT
        or str(row["event_id"]) in expected_authorities
        or (
            isinstance(payload, dict)
            and bool(_EDGE_IDENTITY_KEYS & set(payload))
        )
    ):
        return None

    # PROJECT CLASSIFICATION -- inside the decoder, never in SQL. A row
    # is INVISIBLE only when its complete project-bearing identity binds
    # it coherently to one OTHER project: its aggregate names that
    # project, its payload names the same project or is unreadable, and
    # it impersonates neither one of this project's own succession
    # aggregates nor one of this project's own epoch authority ids.
    # Everything else is decoded in full and fails closed.
    coherent_foreign = (
        aggregate_project is not None
        and aggregate_project != project_key
        and (not readable or payload_project in (None, aggregate_project))
        and not (readable and isinstance(payload, dict) and payload_project is None)
        and aggregate_id not in expected_aggregates
        and str(row["event_id"]) not in expected_authorities
    )
    if coherent_foreign:
        return None
    if aggregate_project != project_key or payload_project != project_key:
        raise refuse(
            "split or foreign project identity: the durable row does not "
            "coherently name this project"
        )
    if (
        str(row["event_type"]) != SUCCESSION_EVENT
        or str(row["actor"]) != SUCCESSION_ACTOR
        or str(row["aggregate_type"]) != "wake_delivery"
    ):
        raise refuse("event type, actor or aggregate type is not ours")
    if not readable:
        raise refuse("payload is not readable JSON")
    if not isinstance(payload, dict) or set(payload) != _EDGE_KEYS:
        raise refuse("payload is not an exact succession edge document")
    successor_event = payload["successor_event"]
    predecessor_event = payload["predecessor_event"]
    successor_candidate = payload["successor_candidate"]
    predecessor_candidate = payload["predecessor_candidate"]
    issue_id = payload["issue_id"]
    for name, value in (
        ("successor_event", successor_event),
        ("predecessor_event", predecessor_event),
        ("successor_candidate", successor_candidate),
        ("predecessor_candidate", predecessor_candidate),
        ("issue_id", issue_id),
        ("authority_id", payload["authority_id"]),
        ("replacement", payload["replacement"]),
    ):
        if not isinstance(value, str) or not value:
            raise refuse(f"{name} is not a non-empty string")
    if type(payload["replacement_sequence"]) is not int:
        raise refuse("replacement_sequence is not an integer")
    if aggregate_id != succession_aggregate(project_key, successor_event):
        raise refuse("aggregate does not name this project's successor wake")
    if row["correlation_id"] != successor_event:
        raise refuse("correlation does not name the successor wake")
    # The endpoints must be REAL wakes of this project and issue, with
    # the exact candidates the edge records.
    endpoints = {
        "predecessor": (predecessor_event, predecessor_candidate),
        "successor": (successor_event, successor_candidate),
    }
    for side, (event_id, candidate_sha) in endpoints.items():
        wake = connection.execute(
            "SELECT issue_id,candidate_sha FROM wake_deliveries "
            "WHERE project_key=? AND event_id=?",
            (project_key, event_id),
        ).fetchone()
        if wake is None:
            raise refuse(f"{side} names no wake in this project")
        if str(wake["issue_id"]) != issue_id or str(wake["candidate_sha"]) != (
            candidate_sha
        ):
            raise refuse(f"{side} wake carries a different issue or candidate")
    # The authority is RECOMPUTED from the predecessor's own durable
    # replacement proof, read fresh -- the payload's epoch fields are
    # never trusted for this.
    proof = replacement_proof_in(
        connection,
        project_key=project_key,
        event_id=predecessor_event,
        issue_id=issue_id,
        candidate_sha=predecessor_candidate,
    )
    if proof is None:
        raise refuse("the predecessor proves no durable replacement")
    if (
        payload["replacement"] != proof["replacement"]
        or payload["replacement_sequence"] != proof["replacement_sequence"]
    ):
        raise refuse("recorded replacement epoch is not the predecessor's own")
    authority = succession_authority_id(
        project_key,
        predecessor_event,
        str(proof["replacement"]),
        int(proof["replacement_sequence"]),
    )
    if payload["authority_id"] != authority or str(row["event_id"]) != authority:
        raise refuse("event id or recorded authority is not this epoch's authority")
    return SuccessionEdge(
        project_key=project_key,
        issue_id=issue_id,
        predecessor_event=predecessor_event,
        predecessor_candidate=predecessor_candidate,
        successor_event=successor_event,
        successor_candidate=successor_candidate,
        authority_id=authority,
        payload=dict(payload),
    )


def _like_literal(value: str) -> str:
    """Escape LIKE wildcards so a quoted identifier matches literally."""

    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def validate_issue_edges_in(
    connection: sqlite3.Connection, *, project_key: str, issue_id: str
) -> list[SuccessionEdge]:
    """Every PROVEN succession edge of this project's issue.

    DISCOVERY AND DECODING ARE ONE FAIL-CLOSED BOUNDARY. Candidate
    selection never filters on a field the decoder is responsible for
    validating -- not ``event_type``, not ``actor``, not
    ``aggregate_type``, and not the aggregate's shape -- so a receipt
    whose own identifying field was corrupted still reaches the decoder
    instead of vanishing from the query. Selection uses only
    independently readable durable identities that tie a row to THIS
    project's issue lineage:

    * ``event_id`` is one of the expected epoch authority ids
      ``U = succession_authority_id(project, w, kind, sequence)`` for each
      durably replaced wake ``w`` of this issue;
    * ``aggregate_id`` is one of the expected succession aggregates
      ``A = succession_aggregate(project, w)``;
    * ``correlation_id`` is one of this issue's wake events ``W``;
    * the RAW payload text contains the quoted issue id, or the quoted
      event id of one of this issue's wakes -- plain ``LIKE`` substring
      matching on the stored text, never ``json_extract``, so unreadable
      JSON can raise nothing out of SQL.

    Over-matching is harmless and deliberate: everything selected goes to
    :func:`decode_succession_edge`, which returns invisible for a
    coherent foreign identity and refuses anything else it cannot prove.
    """

    wakes = [
        str(row["event_id"])
        for row in connection.execute(
            "SELECT event_id,candidate_sha FROM wake_deliveries "
            "WHERE project_key=? AND issue_id=? ORDER BY event_id",
            (project_key, issue_id),
        ).fetchall()
    ]
    aggregates = {succession_aggregate(project_key, wake) for wake in wakes}
    authorities: set[str] = set()
    for wake in wakes:
        candidate = connection.execute(
            "SELECT candidate_sha FROM wake_deliveries "
            "WHERE project_key=? AND event_id=?",
            (project_key, wake),
        ).fetchone()
        if candidate is None:  # pragma: no cover - selected above
            continue
        proof = replacement_proof_in(
            connection,
            project_key=project_key,
            event_id=wake,
            issue_id=issue_id,
            candidate_sha=str(candidate["candidate_sha"]),
        )
        if proof is not None:
            authorities.add(
                succession_authority_id(
                    project_key,
                    wake,
                    str(proof["replacement"]),
                    int(proof["replacement_sequence"]),
                )
            )
    clauses: list[str] = []
    parameters: list[Any] = []
    for column, values in (
        ("event_id", sorted(authorities)),
        ("aggregate_id", sorted(aggregates)),
        ("correlation_id", wakes),
    ):
        if values:
            clauses.append(f"{column} IN ({','.join('?' * len(values))})")
            parameters.extend(values)
    for text in [issue_id, *wakes]:
        clauses.append("payload_json LIKE ? ESCAPE '\\'")
        parameters.append(f'%"{_like_literal(text)}"%')
    decoded: list[SuccessionEdge] = []
    for row in connection.execute(
        f"SELECT {_EDGE_COLUMNS} FROM events WHERE {' OR '.join(clauses)} "
        "ORDER BY sequence",
        tuple(parameters),
    ).fetchall():
        edge = decode_succession_edge(
            connection,
            project_key,
            row,
            expected_aggregates=frozenset(aggregates),
            expected_authorities=frozenset(authorities),
        )
        if edge is not None and edge.issue_id == issue_id:
            decoded.append(edge)
    return decoded


def succession_chain_in(
    connection: sqlite3.Connection,
    *,
    project_key: str,
    issue_id: str,
    anchor: str,
) -> list[str]:
    """The ACTIVE succession chain from one anchor, anchor first.

    Membership is exact and durable, never inferred: the anchor is a
    prerequisite a live hold in THIS project currently names
    (:func:`hold_anchors_in`), and every further member is the successor
    of a PROVEN edge (:func:`decode_succession_edge`) from the previous
    member. The walk stops at the first member with no outgoing edge --
    the active **tail**.

    Every same-project row that purports to participate in the issue's
    lineage is validated first (:func:`validate_issue_edges_in`), so a
    forged receipt raises :class:`SuccessionChainMalformed` even when it
    does not sit on the walked path. The walk is bounded by this
    project's own wake count for the issue and likewise refuses a member
    with two outgoing edges, a repeated member, or an over-long path.
    """

    edges = validate_issue_edges_in(
        connection, project_key=project_key, issue_id=issue_id
    )
    outgoing: dict[str, list[SuccessionEdge]] = {}
    for edge in edges:
        outgoing.setdefault(edge.predecessor_event, []).append(edge)
    total = int(
        connection.execute(
            "SELECT count(*) AS wakes FROM wake_deliveries "
            "WHERE project_key=? AND issue_id=?",
            (project_key, issue_id),
        ).fetchone()["wakes"]
    )
    chain = [anchor]
    seen = {anchor}
    while True:
        leaving = outgoing.get(chain[-1], [])
        if not leaving:
            return chain
        if len(leaving) != 1:
            raise SuccessionChainMalformed(
                f"{chain[-1]} has {len(leaving)} outgoing succession edges "
                f"in project {project_key}"
            )
        successor = leaving[0].successor_event
        if successor in seen or len(chain) >= max(total, 1):
            raise SuccessionChainMalformed(
                f"succession chain for {project_key}/{issue_id} is not a simple path"
            )
        chain.append(successor)
        seen.add(successor)


def _edge_naming_successor_in(
    connection: sqlite3.Connection,
    *,
    project_key: str,
    issue_id: str,
    successor_event: str,
) -> SuccessionEdge | None:
    """The single PROVEN edge naming this successor IN THIS PROJECT."""

    named = [
        edge
        for edge in validate_issue_edges_in(
            connection, project_key=project_key, issue_id=issue_id
        )
        if edge.successor_event == successor_event
    ]
    if len(named) != 1:
        return None
    return named[0]


def record_succession_in(
    connection: sqlite3.Connection,
    events: EventStore,
    *,
    project_key: str,
    successor_event: str,
    issue_id: str,
    successor_candidate: str,
) -> SuccessionOutcome:
    """Consume the ACTIVE CHAIN TAIL's successor authority, once.

    Called from inside the ONE transaction that durably registers a fresh
    candidate wake (``CodexMerger.register_wake``'s ``INSERT INTO
    wake_deliveries``), so the edge is produced by the real lifecycle at
    the moment the successor comes into existence.

    The predecessor is never chosen by scanning for a replaced wake with
    the newest receipt, and never from "the issue's oldest row". It is
    the active tail of a chain ANCHORED on a prerequisite that a live
    review hold in this project currently records
    (:func:`hold_anchors_in`), reached by walking project-bound consumed
    edges (:func:`succession_chain_in`). The edge is then journaled under
    that tail's own epoch-keyed :func:`succession_authority_id`. Because
    ``events.event_id`` is UNIQUE, that is a compare-and-set:

    * no live hold in this project names this issue -- there is no chain
      to advance and nothing is journaled (``no_chain_anchor``);
    * the registering wake IS an anchor, or every anchored tail is still
      live and no edge was ever followed -- nothing is journaled
      (``no_replaced_predecessor``);
    * exactly one anchored tail is durably replaced with a free
      authority -- the one edge is journaled (``succession_recorded``);
    * this exact successor already holds an edge -- an idempotent no-op
      returning it (``succession_replayed``);
    * the chain has already advanced and its tail is a live candidate --
      B3 arriving while B2 holds the slot, or the loser of a registration
      race -- nothing at all is journaled, not even a partial event
      (``succession_authority_consumed``);
    * two different anchors both offer a replaced, unconsumed tail --
      nothing is journaled (``succession_anchor_ambiguous``);
    * the recorded edges are not a simple path -- the WHOLE registration
      is refused by raising :class:`SuccessionChainMalformed`.

    An unrelated same-issue wake that never consumed an authority is not
    a chain member, so it can never divert or strand the chain by being
    corrected or withdrawn later; and a wake in another project with a
    colliding id is invisible, because every hop is bound to this
    project's own aggregate and payload ``project_key``.
    """

    anchors = hold_anchors_in(
        connection, project_key=project_key, issue_id=issue_id
    )
    if not anchors:
        return SuccessionOutcome(SUCCESSION_NO_CHAIN_ANCHOR)
    replay = _edge_naming_successor_in(
        connection,
        project_key=project_key,
        issue_id=issue_id,
        successor_event=successor_event,
    )
    if replay is not None:
        return SuccessionOutcome(SUCCESSION_REPLAYED, replay.payload)
    eligible: list[tuple[str, str, dict[str, Any], str]] = []
    advanced = False
    for anchor in anchors:
        chain = succession_chain_in(
            connection,
            project_key=project_key,
            issue_id=issue_id,
            anchor=anchor,
        )
        if successor_event in chain:  # pragma: no cover - replay handled above
            return SuccessionOutcome(SUCCESSION_NO_REPLACED_PREDECESSOR)
        tail = chain[-1]
        advanced = advanced or len(chain) > 1
        tail_row = connection.execute(
            "SELECT candidate_sha FROM wake_deliveries "
            "WHERE project_key=? AND event_id=?",
            (project_key, tail),
        ).fetchone()
        if tail_row is None:
            continue
        tail_candidate = str(tail_row["candidate_sha"])
        proof = replacement_proof_in(
            connection,
            project_key=project_key,
            event_id=tail,
            issue_id=issue_id,
            candidate_sha=tail_candidate,
        )
        if proof is None:
            continue
        authority = succession_authority_id(
            project_key,
            tail,
            str(proof["replacement"]),
            int(proof["replacement_sequence"]),
        )
        if connection.execute(
            "SELECT 1 FROM events WHERE event_id=?", (authority,)
        ).fetchone():
            continue
        if all(tail != known[0] for known in eligible):
            eligible.append((tail, tail_candidate, proof, authority))
    if not eligible:
        # Either nothing anchored is replaced yet, or the chain already
        # advanced and a live candidate holds the tail slot.
        return SuccessionOutcome(
            SUCCESSION_AUTHORITY_CONSUMED
            if advanced
            else SUCCESSION_NO_REPLACED_PREDECESSOR
        )
    if len(eligible) > 1:
        # Two live holds anchor different, independently replaced chains
        # on one issue. Which one this candidate succeeds is genuinely
        # not decidable here, so nothing is journaled.
        return SuccessionOutcome(SUCCESSION_ANCHOR_AMBIGUOUS)
    tail, tail_candidate, proof, authority = eligible[0]
    payload = {
        "project_key": project_key,
        "issue_id": issue_id,
        "predecessor_event": tail,
        "predecessor_candidate": tail_candidate,
        "successor_event": successor_event,
        "successor_candidate": successor_candidate,
        "authority_id": authority,
        **proof,
    }
    if authority_write_hook is not None:
        authority_write_hook(authority)
    try:
        events.append(
            connection,
            EventInput(
                event_type=SUCCESSION_EVENT,
                aggregate_type="wake_delivery",
                aggregate_id=succession_aggregate(project_key, successor_event),
                correlation_id=successor_event,
                actor=SUCCESSION_ACTOR,
                payload=payload,
                event_id=authority,
            ),
        )
    except sqlite3.IntegrityError:
        # Another connection consumed this epoch between the read above
        # and this insert. Exactly one statement failed; nothing partial
        # was written, and this registration simply carries no edge.
        return SuccessionOutcome(SUCCESSION_AUTHORITY_CONSUMED)
    return SuccessionOutcome(SUCCESSION_RECORDED, payload)


def succession_edge_in(
    connection: sqlite3.Connection, *, project_key: str, successor_event: str
) -> dict[str, Any] | None:
    """The single PROVEN edge naming this successor, or ``None``.

    Resolves the successor's own issue from ``wake_deliveries`` and then
    validates that issue's whole edge set through
    :func:`decode_succession_edge`, so a same-project row that merely
    claims to name this successor -- or any other unprovable receipt for
    the issue -- raises :class:`SuccessionEdgeMalformed` instead of being
    trusted.
    """

    wake = connection.execute(
        "SELECT issue_id FROM wake_deliveries WHERE project_key=? AND event_id=?",
        (project_key, successor_event),
    ).fetchone()
    if wake is None:
        return None
    edge = _edge_naming_successor_in(
        connection,
        project_key=project_key,
        issue_id=str(wake["issue_id"]),
        successor_event=successor_event,
    )
    return None if edge is None else edge.payload


@dataclass(frozen=True, slots=True)
class CustodyMeasurement:
    """One point-in-time reading taken BEFORE the write transaction.

    ``lease`` is ``None`` when the held issue has no live worktree lease
    -- there is then no leased checkout to measure and nothing to
    preserve. ``aggregate`` is ``None`` when the project has no
    aggregate pull request.
    """

    lease: dict[str, Any] | None
    aggregate: dict[str, Any] | None


class ReviewHolds:
    def __init__(
        self,
        database: Database,
        *,
        manifest_root: Path,
        repository: str,
        probe: LaneHeadProbe | None = None,
    ):
        self.db = database
        self.events = EventStore(database)
        self.manifest_root = manifest_root
        self.repository = repository
        self._probe = probe

    # ---- exact immutable identity -------------------------------------

    def _sealed(self, row, code: str):
        """Re-prove one wake against its own sealed manifest snapshot.

        The SAME standard ordinary admission applies (Sol correction
        fcc2a4e3 packet 2): the manifest is read with the wake's
        registered CONTENT DIGEST -- the one blocking identity term
        (INFRA-411) -- so any content change is rejected exactly as it
        is at admission; and every admission-relevant field is compared,
        including the wake's own ``status``.
        """

        try:
            snapshot = read_manifest_snapshot(
                Path(row["manifest_path"]),
                root=self.manifest_root,
                expected_digest=row["manifest_digest"],
            )
        except (OSError, ValueError, TypeError) as error:
            raise ReviewHoldRefused(
                code, f"sealed manifest is missing or has drifted: {error}"
            ) from None
        manifest = snapshot.manifest
        if (
            manifest.event_id != row["event_id"]
            or manifest.status != row["status"]
            or manifest.candidate_sha != row["candidate_sha"]
            or manifest.base_sha != row["base_sha"]
            or manifest.branch != row["branch"]
            or row["issue_id"] not in manifest.linear_issues
        ):
            raise ReviewHoldRefused(code, "immutable manifest does not match wake")
        return manifest

    def _identity(self, c, project, event, candidate, thread, generation):
        channel = c.execute(
            "SELECT thread_id,generation,state FROM reviewer_channels "
            "WHERE project_key=?",
            (project,),
        ).fetchone()
        if channel is None or tuple(channel) != (thread, generation, "ready"):
            raise ReviewHoldRefused(
                "reviewer_binding_changed",
                "reviewer binding changed or is not ready",
            )
        row = c.execute(
            "SELECT * FROM wake_deliveries WHERE project_key=? AND event_id=?",
            (project, event),
        ).fetchone()
        if row is None or (
            row["candidate_sha"],
            row["thread_id"],
            row["generation"],
        ) != (candidate, thread, generation):
            raise ReviewHoldRefused(
                "wake_identity_mismatch", "exact wake identity mismatch"
            )
        manifest = self._sealed(row, "held_manifest_mismatch")
        return row, manifest

    @staticmethod
    def _custody(c, project, issue):
        return {
            table: [
                dict(r)
                for r in c.execute(
                    f"SELECT * FROM {table} WHERE project_key=? AND issue_id=? "
                    f"ORDER BY {key}",
                    (project, issue),
                ).fetchall()
            ]
            for table, key in [
                ("work_claims", "claim_id"),
                ("worktree_leases", "lease_id"),
            ]
        }

    @staticmethod
    def _no_settlement(c, project, event):
        for table in ("submitted_verdicts", "reviews", "merge_settlements"):
            if c.execute(
                f"SELECT 1 FROM {table} WHERE project_key=? AND event_id=?",
                (project, event),
            ).fetchone():
                raise ReviewHoldRefused(
                    "already_submitted",
                    "wake already has a submission or settlement",
                )

    @staticmethod
    def _slot_free(c, project, event):
        # Even an expired delivery remains a conflict until its normal
        # owner reaps it; this transition never steals a delivery claim.
        if c.execute(
            "SELECT 1 FROM wake_deliveries WHERE project_key=? AND event_id!=? "
            "AND state IN ('claimed','delivered','admitted')",
            (project, event),
        ).fetchone():
            raise ReviewHoldRefused(
                "reviewer_occupied", "another wake occupies the reviewer"
            )

    def _last(self, c, project, event):
        row = c.execute(
            "SELECT event_type,payload_json FROM events "
            "WHERE aggregate_type='review_hold' "
            "AND aggregate_id=? ORDER BY sequence DESC LIMIT 1",
            (f"{project}:{event}",),
        ).fetchone()
        return (
            None
            if row is None
            else (row["event_type"], json.loads(row["payload_json"]))
        )

    @staticmethod
    def _revision_in(c, project, event) -> int:
        row = c.execute(
            "SELECT count(*) AS entries FROM events "
            "WHERE aggregate_type='review_hold' AND aggregate_id=?",
            (f"{project}:{event}",),
        ).fetchone()
        return int(row["entries"])

    def revision(self, project: str, event: str) -> int:
        """The number of ``review_hold`` journal entries for this hold.

        This is the hold's compare-and-set revision: the Merger reads it,
        passes it back as ``expected_revision``, and a reassessment that
        no longer holds the current revision refuses with zero writes, so
        a concurrent reassessment or resume can never be overwritten.

        Every successful ``hold``/``reassess``/``resume`` already returns
        the revision its OWN transaction committed, inside the same
        result -- this read exists for the Merger's explicit
        ``review-hold-revision`` lookup, and is never used to decorate a
        mutation's result after the fact.
        """

        return int(
            self.db.scalar(
                "SELECT count(*) FROM events "
                "WHERE aggregate_type='review_hold' AND aggregate_id=?",
                (f"{project}:{event}",),
            )
            or 0
        )

    def _journal(self, c, kind, project, event, payload):
        self.events.append(
            c,
            EventInput(
                event_type=kind,
                aggregate_type="review_hold",
                aggregate_id=f"{project}:{event}",
                correlation_id=event,
                payload=payload,
                actor="review_holds",
            ),
        )

    # ---- packet 3: bounded custody measurement -------------------------

    @staticmethod
    def _pinned(row, columns) -> dict[str, Any]:
        return {name: row[name] for name in columns}

    def _live_lease(self, c, project, issue):
        rows = c.execute(
            "SELECT * FROM worktree_leases WHERE project_key=? AND issue_id=? "
            "AND state IN ('active','checkpointed') ORDER BY lease_id",
            (project, issue),
        ).fetchall()
        if not rows:
            return None
        if len(rows) > 1:
            raise ReviewHoldRefused(
                "custody_conflicting_lease",
                "the held issue has more than one live worktree lease; "
                "reconcile the lane before reassessing",
            )
        return rows[0]

    def _aggregate(self, c, project):
        row = c.execute(
            "SELECT * FROM aggregate_pull_requests WHERE project_key=?",
            (project,),
        ).fetchone()
        return None if row is None else self._pinned(row, AGGREGATE_IDENTITY)

    def _measure(self, project: str, issue: str, held_sha: str) -> CustodyMeasurement:
        """Measure the leased checkout and the aggregate ONCE, read-only,
        immediately before the write transaction is opened.

        This is a seam as well as a measurement: a test (and only a test)
        wraps it to interleave a competing writer between the reading and
        the transaction that re-proves it.
        """

        lease_row = self._live_lease(self.db, project, issue)
        aggregate = self._aggregate(self.db, project)
        if lease_row is None:
            return CustodyMeasurement(lease=None, aggregate=aggregate)
        lease = self._pinned(lease_row, LEASE_IDENTITY)
        path = str(lease_row["path"])
        branch = str(lease_row["branch"])
        remote = str(lease_row["remote"])
        repo_path = str(lease_row["repo_path"])
        if (
            canonical_writer_role(lease["writer_role"]) != REVIEWER_WRITER
            or lease["writer_ref"] is None
            or lease["submitted_candidate_sha"] != held_sha
        ):
            raise ReviewHoldRefused(
                "custody_lease_drift",
                "the held candidate's worktree lease is no longer the exact "
                "Sol writer custody recorded for it",
            )
        if lease["cleanup_owner"] is not None:
            raise ReviewHoldRefused(
                "custody_lease_claimed",
                "the held candidate's worktree lease is claimed for cleanup "
                "or a checkpoint",
            )
        probe = self._probe
        if probe is None:
            probe = self._probe = GitLaneHeadProbe()
        try:
            measurement = probe.measure(path, branch, remote, repo_path)
        except WithdrawalRefused as error:
            raise ReviewHoldRefused(
                "custody_probe_failed",
                f"the leased checkout could not be measured: {error.reason_code}",
            ) from None
        if not measurement.tree_clean:
            raise ReviewHoldRefused(
                "custody_tree_dirty",
                "the leased checkout has uncommitted changes",
            )
        if measurement.local_branch != branch:
            raise ReviewHoldRefused(
                "custody_wrong_branch",
                "the leased checkout is not on the lease's recorded branch",
            )
        if measurement.local_head != held_sha:
            raise ReviewHoldRefused(
                "custody_local_head_drift",
                "the leased checkout's HEAD is not the held candidate",
            )
        if measurement.remote_head != held_sha:
            raise ReviewHoldRefused(
                "custody_remote_head_drift",
                "the live remote head is not the held candidate",
            )
        return CustodyMeasurement(lease=lease, aggregate=aggregate)

    def _reprove(self, c, project, issue, measured: CustodyMeasurement):
        """Re-prove the measured custody INSIDE the write transaction."""

        lease_row = self._live_lease(c, project, issue)
        lease = (
            None if lease_row is None else self._pinned(lease_row, LEASE_IDENTITY)
        )
        if lease != measured.lease:
            raise ReviewHoldRefused(
                "custody_lease_drift",
                "the held candidate's worktree lease changed between its "
                "measurement and this transaction",
            )
        aggregate = self._aggregate(c, project)
        if aggregate != measured.aggregate:
            raise ReviewHoldRefused(
                "aggregate_revision_drift",
                "the aggregate pull request's designation, head revision or "
                "publication intent changed between its measurement and this "
                f"transaction; reconcile with {AGGREGATE_RECOVERY}",
            )
        if aggregate is not None and aggregate["intent_state"] != "none":
            raise ReviewHoldRefused(
                "aggregate_publication_pending",
                "the aggregate pull request has a pending publication intent "
                f"({aggregate['intent_state']}); resolve it with "
                f"{AGGREGATE_RECOVERY} before reassessing",
            )

    # ---- packet 1: durable lineage -------------------------------------

    @staticmethod
    def _traversed(c, project, event) -> set[str]:
        """Every wake this hold's own journal has already stood behind."""

        seen: set[str] = set()
        for row in c.execute(
            "SELECT payload_json FROM events WHERE aggregate_type='review_hold' "
            "AND aggregate_id=? ORDER BY sequence",
            (f"{project}:{event}",),
        ).fetchall():
            payload = json.loads(row["payload_json"])
            before = payload.get("before_event")
            if isinstance(before, str):
                seen.add(before)
            prior = payload.get("superseded_prerequisite")
            if isinstance(prior, dict) and isinstance(prior.get("event"), str):
                seen.add(prior["event"])
        return seen

    def _prove_replacement(self, c, prior, payload):
        """Prove the recorded prerequisite is durably REPLACED, with typed
        refusals. Returns the same proof shape :func:`replacement_proof_in`
        produces, so the reassessment and the registration-time edge are
        decided by one predicate, never two."""

        project = payload["project_key"]
        event = payload["before_event"]
        candidate = payload["before_candidate"]
        issue = payload["before_issue"]
        review = c.execute(
            "SELECT review_id,state,reviewed_sha,issue_id FROM reviews "
            "WHERE project_key=? AND event_id=?",
            (project, event),
        ).fetchone()
        if review is not None:
            if (
                str(review["reviewed_sha"]) != candidate
                or str(review["issue_id"]) != issue
            ):
                raise ReviewHoldRefused(
                    "predecessor_review_identity_mismatch",
                    "the prerequisite review does not carry the held "
                    "prerequisite's exact issue and reviewed sha",
                )
            if str(review["state"]) not in REPLACED_REVIEW_STATES:
                raise ReviewHoldRefused(
                    "predecessor_not_replaced",
                    "current prerequisite review is not durably replaced",
                )
            if (
                recorded_review_sequence_in(
                    c,
                    review_id=str(review["review_id"]),
                    event_id=event,
                    issue_id=issue,
                    reviewed_sha=candidate,
                )
                is None
            ):
                raise ReviewHoldRefused(
                    "predecessor_replacement_unjournaled",
                    "the prerequisite review carries no recording receipt on "
                    "its own aggregate naming its exact event, issue and "
                    "reviewed sha",
                )
        else:
            if str(prior["state"]) == "completed":
                raise ReviewHoldRefused(
                    "predecessor_settled",
                    "current prerequisite has already settled",
                )
            if not _terminally_withdrawn_shape(prior):
                raise ReviewHoldRefused(
                    "predecessor_not_replaced",
                    "current prerequisite was never reviewed and is not in the "
                    "strict terminal withdrawn shape; it is still live",
                )
            try:
                prove_withdrawal_receipts(
                    c,
                    project_key=project,
                    issue_id=issue,
                    event_id=event,
                    candidate_sha=candidate,
                )
            except WithdrawalRefused as error:
                raise ReviewHoldRefused(
                    "predecessor_withdrawal_receipt_mismatch",
                    "the prerequisite's correlated withdrawal and "
                    f"writer-transfer receipts do not prove it: {error.reason_code}",
                ) from None
        proof = replacement_proof_in(
            c,
            project_key=project,
            event_id=event,
            issue_id=issue,
            candidate_sha=candidate,
        )
        if proof is None:  # pragma: no cover - the branches above are total
            raise ReviewHoldRefused(
                "predecessor_not_replaced",
                "current prerequisite is not durably replaced",
            )
        return proof

    @staticmethod
    def _bound_successor(c, project, payload, successor, successor_event, proof):
        """Require the durable predecessor -> successor EDGE.

        The edge was journaled by the real lifecycle at the successor's own
        registration (:func:`record_succession_in`), and only because the
        recorded prerequisite was ALREADY durably replaced at that instant.
        Nothing here infers succession; the edge either names exactly this
        hold's prerequisite and this wake, or the reassessment refuses.
        """

        try:
            edge = succession_edge_in(
                c, project_key=project, successor_event=successor_event
            )
        except SuccessionChainMalformed as error:
            # A same-project row purports to be this successor's edge but
            # does not prove it. Nothing is written; the hold journal and
            # its revision are exactly as they were.
            raise ReviewHoldRefused(
                "succession_edge_malformed",
                f"a recorded succession edge is not provable: {error}",
            ) from None
        if edge is None:
            raise ReviewHoldRefused(
                "successor_not_linked",
                "no durable succession edge links the named wake to the "
                "recorded prerequisite: it was not registered as that "
                "replaced candidate's successor",
            )
        if (
            edge.get("project_key"),
            edge.get("issue_id"),
            edge.get("predecessor_event"),
            edge.get("predecessor_candidate"),
            edge.get("successor_event"),
            edge.get("successor_candidate"),
        ) != (
            project,
            payload["before_issue"],
            payload["before_event"],
            payload["before_candidate"],
            successor_event,
            successor["candidate_sha"],
        ):
            raise ReviewHoldRefused(
                "successor_not_linked",
                "the recorded succession edge does not bind this hold's exact "
                "prerequisite to the named wake",
            )
        if (
            edge.get("replacement"),
            edge.get("replacement_review_id"),
            edge.get("replacement_sequence"),
            edge.get("withdrawal_lease_id"),
            edge.get("withdrawal_writer_generation"),
        ) != (
            proof["replacement"],
            proof["replacement_review_id"],
            proof["replacement_sequence"],
            proof["withdrawal_lease_id"],
            proof["withdrawal_writer_generation"],
        ):
            raise ReviewHoldRefused(
                "successor_edge_mismatch",
                "the recorded succession edge names a different replacement "
                "than the one the prerequisite proves now",
            )
        # The edge must be the one that CONSUMED this prerequisite's own
        # authority for this exact replacement epoch -- the id under which
        # it was journaled, which only one successor can ever hold.
        if edge.get("authority_id") != succession_authority_id(
            project,
            payload["before_event"],
            str(proof["replacement"]),
            int(proof["replacement_sequence"]),
        ):
            raise ReviewHoldRefused(
                "successor_edge_mismatch",
                "the recorded succession edge did not consume this "
                "prerequisite's own successor authority for this replacement",
            )
        return edge

    # ---- operations ----------------------------------------------------

    def hold(
        self,
        *,
        project: str,
        event: str,
        candidate: str,
        thread: str,
        generation: int,
        before_event: str,
        verdict_json: str,
        reason: str,
    ):
        if not reason.strip() or before_event == event:
            raise ReviewHoldRefused(
                "hold_binding_required",
                "a distinct prerequisite and reason are required",
            )
        with self.db.transaction() as c:
            row, manifest = self._identity(
                c, project, event, candidate, thread, generation
            )
            document = ReviewVerdict.from_wire(
                verdict_json,
                expected=VerdictBinding(
                    repository=self.repository,
                    branch=manifest.branch,
                    reviewed_sha=candidate,
                ),
            )
            if document.verdict != "approved":
                raise ReviewHoldRefused(
                    "verdict_not_approved",
                    "only an explicit approved verdict can be held",
                )
            approval = document.verdict_json
            last = self._last(c, project, event)
            if last is not None:
                kind, payload = last
                if (
                    kind == "review.hold.created"
                    and row["state"] == "review_held"
                    and payload["before_event"] == before_event
                    and payload["normalized_verdict_json"] == approval
                ):
                    return payload
                raise ReviewHoldRefused(
                    "hold_conflict",
                    "wake already has a different or released hold",
                )
            if row["state"] != "delivered":
                raise ReviewHoldRefused(
                    "wake_not_delivered",
                    "only a delivered, unadmitted wake can be held",
                )
            self._no_settlement(c, project, event)
            self._slot_free(c, project, event)
            prerequisite = c.execute(
                "SELECT * FROM wake_deliveries WHERE project_key=? AND event_id=?",
                (project, before_event),
            ).fetchone()
            if (
                prerequisite is None
                or prerequisite["state"] != "pending"
                or prerequisite["issue_id"] == row["issue_id"]
            ):
                raise ReviewHoldRefused(
                    "prerequisite_not_queued",
                    "prerequisite is not a queued different issue",
                )
            # INFRA-442: "next" is the ONE release order
            # (``transport_state.next_pending_wake_id``), the same read
            # the daemon's own release path uses -- not a restatement of
            # it here. While this said "oldest" and release said "most
            # urgent", a hold behind the wake that genuinely is next was
            # refused and a hold behind a wake the queue would not reach
            # for days was accepted.
            if next_pending_wake_id(c, project) != before_event:
                raise ReviewHoldRefused(
                    "prerequisite_not_next",
                    "prerequisite is not next in the normal queue",
                )
            self._sealed(prerequisite, "prerequisite_identity_mismatch")
            # Sol correction 560de3ca: never create a hold that could
            # never advance. A prerequisite that is ALREADY durably
            # replaced has (or will have) its successor authority
            # consumed by a candidate registered before this hold ever
            # anchored the chain, so no reassessment could ever link to
            # it. The supported recovery is to hold behind that
            # successor instead.
            if (
                replacement_proof_in(
                    c,
                    project_key=project,
                    event_id=before_event,
                    issue_id=str(prerequisite["issue_id"]),
                    candidate_sha=str(prerequisite["candidate_sha"]),
                )
                is not None
            ):
                raise ReviewHoldRefused(
                    "prerequisite_not_holdable",
                    "the named prerequisite is already durably replaced, so "
                    "this hold could never be advanced to its successor; "
                    "hold behind that successor candidate instead",
                )
            payload = {
                "project_key": project,
                "event_id": event,
                "candidate_sha": candidate,
                "thread_id": thread,
                "generation": generation,
                "reason": reason,
                "before_event": before_event,
                "before_candidate": prerequisite["candidate_sha"],
                "before_issue": prerequisite["issue_id"],
                "before_manifest_digest": prerequisite["manifest_digest"],
                "before_base_sha": prerequisite["base_sha"],
                "before_branch": prerequisite["branch"],
                "original_state": row["state"],
                "manifest_digest": row["manifest_digest"],
                "verdict_json": verdict_json,
                "normalized_verdict_json": approval,
                "custody": self._custody(c, project, row["issue_id"]),
                # The revision THIS transaction commits, returned with the
                # mutation result and never re-read after the commit.
                "revision": self._revision_in(c, project, event) + 1,
            }
            c.execute(
                "UPDATE wake_deliveries SET state='review_held',updated_at=? "
                "WHERE project_key=? AND event_id=?",
                (datetime.now(UTC).isoformat(), project, event),
            )
            self._journal(c, "review.hold.created", project, event, payload)
            return payload

    def reassess(
        self,
        *,
        project: str,
        event: str,
        candidate: str,
        thread: str,
        generation: int,
        successor_event: str,
        expected_revision: int,
        reason: str,
    ):
        """Rebind a live hold to the durable forward successor of a
        replaced prerequisite, in one Merger-owned transaction.

        This is an ORDERING decision, never a substantive verdict. It
        records a *pending* successor: nothing here proves the successor
        was reviewed, merged or settled, and nothing here releases the
        hold. ``wake_deliveries.state``, work claims, worktree leases,
        the leased checkout, the aggregate pull request, the original
        approval document and the recorded custody are all left exactly
        as they are; the only write is one ``review.hold.reassessed``
        entry on the existing ``review_hold`` journal.
        """

        if not reason.strip():
            raise ReviewHoldRefused("reason_required", "a reason is required")
        if successor_event == event:
            raise ReviewHoldRefused(
                "self_prerequisite",
                "a held review cannot be its own prerequisite",
            )
        # Packet 3: measure the leased checkout, the lease identity and
        # the aggregate ONCE, read-only, immediately before the write.
        # The measurement is taken only once this call's reviewer binding
        # and wake identity already read as the held ones: an unproven
        # binding is refused by the transaction below with its own
        # canonical typed reason, never by a git probe it should never
        # have reached.
        bound = self.db.execute(
            "SELECT w.issue_id AS issue_id FROM wake_deliveries w "
            "JOIN reviewer_channels c ON c.project_key=w.project_key "
            "WHERE w.project_key=? AND w.event_id=? AND w.candidate_sha=? "
            "AND w.thread_id=? AND w.generation=? AND c.thread_id=? "
            "AND c.generation=? AND c.state='ready'",
            (project, event, candidate, thread, generation, thread, generation),
        ).fetchone()
        measured = (
            CustodyMeasurement(lease=None, aggregate=None)
            if bound is None
            else self._measure(project, str(bound["issue_id"]), candidate)
        )
        with self.db.transaction() as c:
            row, _ = self._identity(c, project, event, candidate, thread, generation)
            last = self._last(c, project, event)
            if last is None:
                raise ReviewHoldRefused("no_recorded_hold", "no recorded review hold")
            kind, payload = last
            if (
                payload["candidate_sha"],
                payload["thread_id"],
                payload["generation"],
            ) != (candidate, thread, generation):
                raise ReviewHoldRefused(
                    "held_identity_changed", "held approval identity changed"
                )
            if kind not in ("review.hold.created", "review.hold.reassessed"):
                raise ReviewHoldRefused(
                    "hold_released", "hold is already released"
                )
            if row["state"] != "review_held":
                raise ReviewHoldRefused("wake_not_held", "wake is no longer held")
            if (
                row["manifest_digest"] != payload["manifest_digest"]
                or self._custody(c, project, row["issue_id"]) != payload["custody"]
            ):
                raise ReviewHoldRefused(
                    "held_custody_changed", "held manifest or work custody changed"
                )
            # Replay: the newest entry already records exactly this
            # successor, so the recorded outcome is returned and no
            # second event is written -- whatever revision the caller
            # still held when it retried.
            if (
                kind == "review.hold.reassessed"
                and payload["before_event"] == successor_event
            ):
                return payload
            current = self._revision_in(c, project, event)
            if expected_revision != current:
                raise ReviewHoldRefused(
                    "stale_revision",
                    f"stale hold revision: expected {expected_revision}, "
                    f"the hold is at {current}",
                )
            # Packet 3: the measured custody and the aggregate's
            # designation/head/intent revisions are re-proven on THIS
            # transaction, before anything is written.
            self._reprove(c, project, str(row["issue_id"]), measured)
            successor = c.execute(
                "SELECT * FROM wake_deliveries WHERE project_key=? AND event_id=?",
                (project, successor_event),
            ).fetchone()
            if successor is None:
                raise ReviewHoldRefused(
                    "successor_unknown", "successor names no wake in this project"
                )
            if successor["issue_id"] != payload["before_issue"]:
                raise ReviewHoldRefused(
                    "successor_wrong_issue",
                    "successor is not in the prerequisite's issue lineage",
                )
            if successor_event == payload["before_event"]:
                raise ReviewHoldRefused(
                    "successor_is_current_prerequisite",
                    "successor is the current prerequisite",
                )
            if successor["candidate_sha"] == payload["before_candidate"]:
                raise ReviewHoldRefused(
                    "successor_same_candidate",
                    "successor carries the current prerequisite candidate",
                )
            # A repeated successor and every cycle are refused from this
            # hold's OWN append-only journal, before the prerequisite's
            # replacement is even considered: naming a wake this hold has
            # already stood behind advances nothing.
            traversed = self._traversed(c, project, event)
            if successor_event in traversed:
                raise ReviewHoldRefused(
                    "successor_already_traversed",
                    "this hold has already stood behind that wake; a repeated "
                    "or cyclic successor advances nothing",
                )
            prior = c.execute(
                "SELECT * FROM wake_deliveries WHERE project_key=? AND event_id=?",
                (project, payload["before_event"]),
            ).fetchone()
            if prior is None:
                raise ReviewHoldRefused(
                    "predecessor_wake_missing",
                    "the recorded prerequisite names no wake in this project",
                )
            if (
                str(prior["candidate_sha"]) != payload["before_candidate"]
                or str(prior["issue_id"]) != payload["before_issue"]
            ):
                raise ReviewHoldRefused(
                    "predecessor_identity_mismatch",
                    "the recorded prerequisite wake no longer carries the "
                    "held prerequisite identity",
                )
            # Packet 2: both ends are re-proven against their sealed
            # immutable manifests -- complete registered file identity and
            # status included -- before the ordering moves.
            self._sealed(prior, "predecessor_manifest_mismatch")
            self._sealed(successor, "successor_manifest_mismatch")
            # Packet 1: the prerequisite must be durably replaced NOW, and
            # the named wake must be bound to it by the durable succession
            # edge journaled at its own registration.
            proof = self._prove_replacement(c, prior, payload)
            edge = self._bound_successor(
                c, project, payload, successor, successor_event, proof
            )
            revised = dict(payload)
            revised.update(
                {
                    "reason": reason,
                    "before_event": successor_event,
                    "before_candidate": successor["candidate_sha"],
                    "before_issue": successor["issue_id"],
                    "before_manifest_digest": successor["manifest_digest"],
                    "before_base_sha": successor["base_sha"],
                    "before_branch": successor["branch"],
                    "superseded_prerequisite": {
                        "event": payload["before_event"],
                        "candidate": payload["before_candidate"],
                        "issue": payload["before_issue"],
                        "review_state": proof["replacement_review_state"],
                        "review_id": proof["replacement_review_id"],
                        "replacement": proof["replacement"],
                        "replacement_sequence": proof["replacement_sequence"],
                        "withdrawal_lease_id": proof["withdrawal_lease_id"],
                        "withdrawal_writer_generation": (
                            proof["withdrawal_writer_generation"]
                        ),
                        "manifest_digest": prior["manifest_digest"],
                        "manifest_inode": prior["manifest_inode"],
                        "status": prior["status"],
                        "base_sha": prior["base_sha"],
                        "branch": prior["branch"],
                    },
                    "successor_identity": {
                        "event": successor_event,
                        "candidate": successor["candidate_sha"],
                        "issue": successor["issue_id"],
                        "manifest_digest": successor["manifest_digest"],
                        "manifest_inode": successor["manifest_inode"],
                        "status": successor["status"],
                        "base_sha": successor["base_sha"],
                        "branch": successor["branch"],
                    },
                    "succession_edge": edge,
                    "reassessed_by": f"{thread}:{generation}",
                    "revision": current + 1,
                }
            )
            self._journal(c, "review.hold.reassessed", project, event, revised)
            return revised

    def resume(
        self, *, project: str, event: str, candidate: str, thread: str, generation: int
    ):
        with self.db.transaction() as c:
            row, _ = self._identity(c, project, event, candidate, thread, generation)
            # The NEWEST journal entry, so a reassessed hold releases
            # only on its revised prerequisite's own merged and settled
            # proof -- the predicate below is unchanged.
            last = self._last(c, project, event)
            if last is None:
                raise ReviewHoldRefused("no_recorded_hold", "no recorded review hold")
            kind, payload = last
            if (
                payload["candidate_sha"],
                payload["thread_id"],
                payload["generation"],
            ) != (candidate, thread, generation):
                raise ReviewHoldRefused(
                    "held_identity_changed", "held approval identity changed"
                )
            if kind == "review.hold.resumed":
                return payload
            if row["state"] != "review_held":
                raise ReviewHoldRefused("wake_not_held", "wake is no longer held")
            if payload["original_state"] != "delivered":
                raise ReviewHoldRefused(
                    "original_state_not_delivered",
                    "held wake must require fresh admission",
                )
            self._no_settlement(c, project, event)
            self._slot_free(c, project, event)
            if (
                row["manifest_digest"] != payload["manifest_digest"]
                or self._custody(c, project, row["issue_id"]) != payload["custody"]
            ):
                raise ReviewHoldRefused(
                    "held_custody_changed", "held manifest or work custody changed"
                )
            settled = c.execute(
                "SELECT 1 FROM wake_deliveries w JOIN reviews r "
                "ON r.project_key=w.project_key AND r.event_id=w.event_id "
                "JOIN merge_settlements s ON s.project_key=w.project_key "
                "AND s.event_id=w.event_id WHERE w.project_key=? AND w.event_id=? "
                "AND w.candidate_sha=? AND w.issue_id=? AND w.state='completed' "
                "AND r.reviewed_sha=w.candidate_sha AND r.state='merged' "
                "AND s.state='settled' AND s.merge_sha=r.merge_sha",
                (
                    project,
                    payload["before_event"],
                    payload["before_candidate"],
                    payload["before_issue"],
                ),
            ).fetchone()
            if settled is None:
                raise ReviewHoldRefused(
                    "prerequisite_not_settled",
                    "exact prerequisite integration has not settled",
                )
            released = {
                **payload,
                # The revision THIS transaction commits.
                "revision": self._revision_in(c, project, event) + 1,
            }
            c.execute(
                "UPDATE wake_deliveries SET state=?,updated_at=? "
                "WHERE project_key=? AND event_id=?",
                (
                    payload["original_state"],
                    datetime.now(UTC).isoformat(),
                    project,
                    event,
                ),
            )
            self._journal(c, "review.hold.resumed", project, event, released)
            return released
