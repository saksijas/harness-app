"""Shared transport-state vocabulary for the delivery-state trio.

INFRA-280 (inventory §8 "Delivery state"): three durable ledgers each run
their own outbox/envelope state machine for a genuinely different
transport --

* ``lead_assignments.state`` -- the internal lead-assignment packet
  publish/ack envelope (``migrations/0039_lead_assignments.sql``).
* ``lead_terminal_wakes.state`` -- the internal terminal-wake outbox
  (``migrations/0023_lead_terminal_wakes.sql``).
* ``wake_deliveries.state`` -- the external candidate-delivery transport
  to the Sol Merger/Reviewer (``migrations/0004_wake_deliveries.sql``).

None of the three tables merge -- each answers a different "has this unit
of work been delivered to its next owner" question and each keeps its own
idempotency keys (see ``docs/infra-280-inventory.md``, "Keep distinct").
What DID exist independently, before this module, was the *vocabulary*:
every reader/writer restated its own literal strings for the same states,
and a handful of call sites additionally re-derived "is this row still
offerable" / "does this row occupy its seat/reviewer" predicates from
those literals rather than from one shared definition. This module is the
single place both live now.

**Compatibility with the DB schema**: only ``lead_assignments.state``
carries a SQL ``CHECK`` constraint today (``migrations/0039_lead_assignments.sql``,
``state IN ('published', 'acknowledged', 'superseded')``) -- the
:class:`LeadAssignmentState` vocabulary below MUST stay exactly equal to
that CHECK's value list; ``tests/test_transport_state.py`` parses the live
``sqlite_master`` schema and asserts the equality directly, so a future
migration that changes the CHECK without updating this enum fails the
suite immediately. ``wake_deliveries.state`` and ``lead_terminal_wakes.state``
were declared as plain ``TEXT NOT NULL`` in their origin migrations
(``0004``, ``0023``) and have never since gained a CHECK -- there is no DB
constraint to compare those two vocabularies against, and adding one is a
schema change outside this vocabulary-only consolidation's scope. The
enums below for those two tables are instead the durable literal sets
this module found actually written by every current writer (see the
docstring on each enum); the same test module documents the absence of a
CHECK for those two tables explicitly, rather than silently assuming one.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from enum import StrEnum
from typing import Any

# ---------------------------------------------------------------------------
# lead_assignments.state -- internal packet-delivery envelope
# ---------------------------------------------------------------------------


class LeadAssignmentState(StrEnum):
    """``lead_assignments.state`` -- CHECK-enforced, three values.

    Lifecycle: ``published`` (issued, not yet consumed) -> ``acknowledged``
    (the bound session consumed it) or -> ``superseded`` directly (a
    fresh dispatch epoch, a takeover rebind, or terminal ownership
    retired it before it was ever acknowledged). ``acknowledged`` can
    also later move to ``superseded`` (:meth:`LeadAssignments.
    supersede_acknowledged_in`, :meth:`LeadAssignments.retire_terminal_in`).
    ``superseded`` is the only state nothing ever leaves.
    """

    PUBLISHED = "published"
    ACKNOWLEDGED = "acknowledged"
    SUPERSEDED = "superseded"


LEAD_ASSIGNMENT_STATES: frozenset[str] = frozenset(
    member.value for member in LeadAssignmentState
)

#: The single state a fresh packet is offered/published in. Shared by
#: every reader that decides whether a ``lead_assignments`` row is still
#: eligible to be routed to its channel or offered to the lead's poll --
#: previously restated independently as the literal ``'published'`` by
#: ``lead_intake.next_offer``/``tick`` and ``channel_hub.publish_pending``.
LEAD_ASSIGNMENT_OFFERABLE_STATE: LeadAssignmentState = LeadAssignmentState.PUBLISHED

#: A row is "live" (not yet retired) in either of these two states; only
#: ``superseded`` frees the ``(issue_id, session_id)`` slot the
#: ``lead_assignments_live`` unique index protects.
LEAD_ASSIGNMENT_LIVE_STATES: frozenset[LeadAssignmentState] = frozenset(
    {LeadAssignmentState.PUBLISHED, LeadAssignmentState.ACKNOWLEDGED}
)

#: Terminal: nothing further ever happens to the row.
LEAD_ASSIGNMENT_TERMINAL_STATES: frozenset[LeadAssignmentState] = frozenset(
    {LeadAssignmentState.SUPERSEDED}
)


def lead_assignment_is_offerable(state: str) -> bool:
    """True iff a ``lead_assignments`` row in ``state`` may still be
    routed to its channel or handed out by the lead's next-offer poll."""

    return state == LEAD_ASSIGNMENT_OFFERABLE_STATE


def lead_assignment_is_terminal(state: str) -> bool:
    """True iff nothing further will ever happen to this row."""

    return state in LEAD_ASSIGNMENT_TERMINAL_STATES


# ---------------------------------------------------------------------------
# lead_terminal_wakes.state -- internal terminal-wake outbox
# ---------------------------------------------------------------------------


class LeadTerminalWakeState(StrEnum):
    """``lead_terminal_wakes.state`` -- no DB CHECK; these are the exact
    literals every current writer uses (``lead_wakes.py``,
    ``lead_intake.py``, ``channel_hub.py``, ``intent_revision.py``).

    Lifecycle: ``pending`` (committed, not yet delivered) ->
    ``signaled`` (a ``require_ack`` transport reached a proven consumer,
    but the consumer's own ack has not landed -- NOT delivery) ->
    ``delivered`` (the sole terminal acceptance signal, reachable from
    either ``pending`` or ``signaled``); or ``pending`` -> ``superseded``
    directly (the wake's packet was consumed through another path, or an
    ``AUTOMATIC`` continuation's intent stamp no longer matches --
    ``intent_revision.admit_continuation``).
    """

    PENDING = "pending"
    SIGNALED = "signaled"
    DELIVERED = "delivered"
    SUPERSEDED = "superseded"


LEAD_TERMINAL_WAKE_STATES: frozenset[str] = frozenset(
    member.value for member in LeadTerminalWakeState
)

#: The single state a fresh wake is offered/published in -- previously
#: restated independently as the literal ``'pending'`` by
#: ``lead_intake.next_offer``/``tick`` and ``channel_hub.publish_pending``.
LEAD_TERMINAL_WAKE_OFFERABLE_STATE: LeadTerminalWakeState = (
    LeadTerminalWakeState.PENDING
)

#: ``lead_wakes``' "pending set": a row in either of these two states is
#: still outstanding -- not yet accepted by its consumer. This is the
#: predicate :meth:`LeadTerminalWakes.replay_undelivered` and
#: :meth:`LeadTerminalWakes.mark_delivered` each re-derived independently
#: as the inline tuple ``("pending", "signaled")``.
LEAD_TERMINAL_WAKE_UNDELIVERED_STATES: frozenset[LeadTerminalWakeState] = frozenset(
    {LeadTerminalWakeState.PENDING, LeadTerminalWakeState.SIGNALED}
)

#: Terminal: nothing further ever happens to the row.
LEAD_TERMINAL_WAKE_TERMINAL_STATES: frozenset[LeadTerminalWakeState] = frozenset(
    {LeadTerminalWakeState.DELIVERED, LeadTerminalWakeState.SUPERSEDED}
)


def lead_terminal_wake_is_offerable(state: str) -> bool:
    """True iff a ``lead_terminal_wakes`` row in ``state`` may still be
    routed to its channel or handed out by the lead's next-offer poll."""

    return state == LEAD_TERMINAL_WAKE_OFFERABLE_STATE


def lead_terminal_wake_is_undelivered(state: str) -> bool:
    """True iff the wake has not yet been accepted by its consumer."""

    return state in LEAD_TERMINAL_WAKE_UNDELIVERED_STATES


def lead_terminal_wake_is_terminal(state: str) -> bool:
    """True iff nothing further will ever happen to this row."""

    return state in LEAD_TERMINAL_WAKE_TERMINAL_STATES


# ---------------------------------------------------------------------------
# wake_deliveries.state -- external candidate-delivery transport
# ---------------------------------------------------------------------------


class WakeDeliveryState(StrEnum):
    """``wake_deliveries.state`` -- no DB CHECK; these are the exact
    literals every current writer uses across ``codex_merger.py``,
    ``merger_turns.py``, ``candidate_withdrawal.py``, ``cli.py``,
    ``completed_turn_stall.py``, ``legacy_wake_requeue.py``, and
    ``review_holds.py``.

    Lifecycle: ``pending`` (queued, not yet claimed) -> ``claimed`` (a
    bounded-lease delivery claim; an expired claim is reaped back to
    ``pending`` by ``_requeue_expired_claims``, never treated as free
    until it is) -> ``delivered`` (typed into the reviewer thread,
    verdict unsettled) -> ``admitted`` (the durable admission-proof
    layer, INFRA-301) -> ``completed`` (a verdict settled). A delivered
    or admitted wake can also move to ``rejected`` (an explicit
    withdrawal, ``candidate_withdrawal._terminalize_wake``),
    ``stalled`` (a completed-turn stall reconciliation gave up waiting,
    ``completed_turn_stall``/``merger_turns``), or ``review_held``
    (an explicit reviewer hold pinning one approved wake ahead of an
    unsettled prerequisite, ``review_holds.hold`` -- released back to
    its ``original_state`` by ``review_holds.resume``). ``completed``
    and ``stalled`` rows can be revived back to ``pending`` under a
    fresh event for the same candidate (an administrative re-open, or a
    fresh boundary to reconcile).
    A ``claimed`` wake whose candidate pull-request publication is
    durably refused moves to ``publication_refused`` (INFRA-381), a
    terminal state that never holds the reviewer and is retired by
    descendant supersession.

    Distinct from this durable column: ``CodexMerger.register_wake``'s
    in-memory ``WakeRegistration.state`` return value additionally
    reports ``"conflict"``, ``"system_held"``, ``"project_paused"``,
    ``"graph_blocked"``, ``"queued"`` and, as of INFRA-380 correction
    9f9842ef, :data:`WAKE_REGISTRATION_RECOVERY_CLAIM_LIVE` and
    :data:`WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS` -- none of these
    seven is ever written to ``wake_deliveries.state``; they describe
    *why* the row was left at its current durable state (still
    ``pending``) without a claim, not a value the column itself ever
    takes.
    """

    PENDING = "pending"
    CLAIMED = "claimed"
    DELIVERED = "delivered"
    ADMITTED = "admitted"
    COMPLETED = "completed"
    DEFERRED = "deferred"
    REJECTED = "rejected"
    STALLED = "stalled"
    REVIEW_HELD = "review_held"
    #: INFRA-381: a claimed wake whose candidate pull-request publication
    #: was durably refused (``CodexMerger.record_wake_publication_refused``);
    #: terminal for that exact wake, never holds the reviewer, retired by a
    #: proven descendant's supersession.
    PUBLICATION_REFUSED = "publication_refused"


WAKE_DELIVERY_STATES: frozenset[str] = frozenset(
    member.value for member in WakeDeliveryState
)

#: INFRA-380 correction 9f9842ef packet 1: ``CodexMerger.register_wake``'s
#: typed RETRY outcome when the live reviewer channel's exact
#: ``(project, thread_id, generation)`` currently carries a live,
#: unexpired owner-snapshot recovery claim
#: (``merger.channel_recovery_attempting``, written by
#: ``MergerSession._begin_owner_snapshot_attempt`` immediately before its
#: one external desktop-refresh action). The wake's durable row stays
#: exactly ``pending`` with no claim token and ZERO further writes; the
#: ordinary release path retries once that exact claim is resolved by
#: its owner or ages past the claim TTL. Never written to the column.
WAKE_REGISTRATION_RECOVERY_CLAIM_LIVE = "recovery_claim_live"

#: INFRA-380 correction 9f9842ef packet 2: ``CodexMerger.register_wake``'s
#: typed BLOCKED outcome for a later candidate whose project's OLDEST
#: ``pending`` wake -- a different wake, the channel's head of queue --
#: most recently journaled the durable
#: :data:`WAKE_ADMISSION_IDENTITY_AMBIGUOUS` admission reason: a possibly
#: live input the reviewer may already be running. The successor keeps
#: its durable ``pending`` row unclaimed (one deduplicated
#: ``wake.predecessor_ambiguous`` diagnostic is journaled per
#: successor/predecessor pair); neither wake is resent or discarded. The
#: fence lifts only when the predecessor's own durable admission outcome
#: changes -- a fresh admission through the ordinary owner-only path, or
#: a terminal settlement of the predecessor -- after which the queue
#: resumes in order. Never written to the column.
WAKE_REGISTRATION_PREDECESSOR_AMBIGUOUS = "predecessor_ambiguous"

#: The literal value of ``codex_queue.ADMISSION_IDENTITY_AMBIGUOUS``
#: (INFRA-380 packet 5), the ``wake_admission.retry_pending`` reason a
#: PERSISTENT exact-turn/identity ambiguity is journaled under. Defined
#: here (the leaf vocabulary module) so ``codex_merger`` -- which
#: ``codex_queue`` imports, never the reverse -- can consult the same
#: literal for the predecessor fence above without an import cycle.
WAKE_ADMISSION_IDENTITY_AMBIGUOUS = "admission_identity_ambiguous"

#: INFRA-380 correction 04a86433: the ``wake_admission.*`` event types
#: that durably CLEAR a previously-latched
#: :data:`WAKE_ADMISSION_IDENTITY_AMBIGUOUS` ``retry_pending`` marker for
#: one wake -- a transition durably COUPLED to the authoritative
#: pending-or-claimed -> delivered admission row compare-and-set, never
#: a merely preliminary proof observation. INFRA-380 correction
#: 61c21e31: the prior enumeration (``reconciled``, ``admitted``,
#: ``committed``, ``pending_reconciled``) let a proof journaled BEFORE
#: the authoritative CAS clear the fence even when that CAS then missed
#: -- a reconciled/admitted proof observed, followed by a lost
#: ``record_wake_delivery_success`` compare-and-set (the claim lapsing,
#: the channel moving, or a competing writer), left the row durably
#: ``pending``/unclaimed again with no committed admission at all, yet
#: the latch had already been cleared. A reproduction through the real
#: ``CodexQueueDelivery.deliver``/``CodexMerger.register_wake`` path
#: confirmed a successor then won a claim past the still-possibly-live
#: predecessor. Every candidate below was checked against its writer
#: for whether the event append is INSIDE the same ``BEGIN IMMEDIATE``
#: transaction as the row's terminal CAS (so a raised ``_WakeCasMiss``
#: rolls both back together) before being admitted here:
#:
#: * ``wake_admission.committed`` -- ``CodexMerger.
#:   record_wake_delivery_success`` (codex_merger.py ~4797-4823) and
#:   ``CodexMerger.record_pending_wake_admission`` (codex_merger.py
#:   ~4986-5012) each append this event to the SAME ``connection``
#:   used for the row's ``-> 'delivered'`` ``UPDATE ... WHERE
#:   state = 'claimed'/'pending' ...`` inside one ``with self._database.
#:   transaction()`` block, strictly AFTER checking ``rowcount == 1``
#:   on that UPDATE. A ``_WakeCasMiss`` raised anywhere in the block
#:   (including a failed ``rowcount`` check) propagates out of the
#:   ``with`` before the event is appended and rolls the whole
#:   transaction back, so this event's durability and the row's
#:   admission transition are the SAME fact. This is the sole member.
#:
#: Excluded, with the writer evidence for each:
#:
#: * ``wake_admission.reconciled`` -- ``codex_queue._deliver_owner_only``
#:   (codex_queue.py ~1437-1464) appends this through ``self._emit`` --
#:   its own independent, already-committed write -- BEFORE calling
#:   ``_commit_admission``, which only THEN attempts the authoritative
#:   CAS (codex_queue.py ~3237-3258). A proof can be reconciled and
#:   journaled here and the CAS can still miss (``redelivery_required``)
#:   immediately after -- exactly the correction's reproduction.
#: * ``wake_admission.admitted`` -- the same ``_emit``-before-
#:   ``_commit_admission`` shape for a fresh-start proof (step 6 of
#:   ``_deliver_owner_only``): a positive proof observation, not a
#:   commit.
#: * ``wake_admission.pending_reconciled`` -- ``PendingWakeAdmissions.
#:   reconcile`` appends this in its OWN separate ``with self._database.
#:   transaction()`` block AFTER ``record_pending_wake_admission`` (whose
#:   own transaction already appended ``committed``) has returned. It is
#:   optional audit trim, never durably coupled to the row transition
#:   itself: ``test_a_crash_before_the_separate_marker_keeps_identical_
#:   replay`` (tests/test_pending_wake_admission.py) proves the row's
#:   committed state survives even when this marker never lands. Since
#:   ``committed`` always precedes or accompanies it, omitting it from
#:   this set changes nothing observable and removes a decoupled
#:   candidate.
#:
#: Every other ``wake_admission.*`` event -- ``queued``, ``requested``,
#: ``dispatched``, ``stale_turn_recovered``, ``receipt_cleared``,
#: ``publication_refused`` (a distinct terminal outcome that also takes
#: the row out of ``state='pending'`` entirely, so it is moot for the
#: predecessor scan -- ``_ambiguous_predecessor`` only ever selects a
#: head row still ``state = 'pending'`` in the first place) and every
#: ``retry_pending`` reason including the transient ``owner_unreadable``/
#: ``admission_uncertain`` observations -- is NOT a resolution and must
#: never clear the latch.
WAKE_ADMISSION_AMBIGUITY_CLEARING_EVENTS: frozenset[str] = frozenset(
    {
        "wake_admission.committed",
    }
)


def admission_identity_ambiguity_latched(
    events: Iterable[tuple[str, str | None]],
) -> bool:
    """True iff the durable :data:`WAKE_ADMISSION_IDENTITY_AMBIGUOUS`
    ``retry_pending`` marker is still latched after scanning ``events``
    -- ``(event_type, reason)`` pairs for one wake's ``wake_admission.*``
    journal, in ASCENDING sequence order (``reason`` is only meaningful
    for ``wake_admission.retry_pending`` rows; pass ``None`` for every
    other event type).

    INFRA-380 correction 04a86433: the original implementation looked
    only at the single most recently journaled row, so an ordinary
    transient retry observed AFTER an unresolved
    ``admission_identity_ambiguous`` marker (``owner_unreadable``,
    ``admission_uncertain``, or any other ``retry_pending`` reason)
    silently cleared the fence -- a durable identity ambiguity must
    latch until a NAMED positive resolution or terminal settlement
    (:data:`WAKE_ADMISSION_AMBIGUITY_CLEARING_EVENTS`) is journaled, not
    merely because time (and other, unrelated retries) passed. Walking
    forward and only ever flipping the latch on the ambiguous marker
    (True) or a clearing event (False) -- skipping every other event
    entirely -- gives exactly that: latched once marked, and it stays
    latched through any number of intervening transient retries until a
    supported resolution actually clears it.
    """

    latched = False
    for event_type, reason in events:
        if event_type == "wake_admission.retry_pending":
            if reason == WAKE_ADMISSION_IDENTITY_AMBIGUOUS:
                latched = True
            # every other retry_pending reason is transient noise
            continue
        if event_type in WAKE_ADMISSION_AMBIGUITY_CLEARING_EVENTS:
            latched = False
    return latched


#: codex_merger's ``_reviewer_is_held`` state list: a ``delivered`` or
#: ``admitted`` row holds the reviewer unconditionally.
WAKE_DELIVERY_HOLDS_REVIEWER_UNCONDITIONALLY: frozenset[WakeDeliveryState] = frozenset(
    {WakeDeliveryState.DELIVERED, WakeDeliveryState.ADMITTED}
)

#: A ``claimed`` row holds the reviewer only while its lease has not
#: expired -- checked separately against ``claim_expires_at``, since that
#: is a column comparison, not a state literal.
WAKE_DELIVERY_HOLDS_REVIEWER_IF_UNEXPIRED: frozenset[WakeDeliveryState] = frozenset(
    {WakeDeliveryState.CLAIMED}
)

#: ``_other_custody_exists``'s broader "custody" set: any claim (live,
#: expired, or undated) plus ``delivered``/``admitted`` -- deliberately
#: wider than :data:`WAKE_DELIVERY_HOLDS_REVIEWER_UNCONDITIONALLY` union
#: :data:`WAKE_DELIVERY_HOLDS_REVIEWER_IF_UNEXPIRED`: a bounded exact-row
#: repair must never settle another row's claim even if that claim has
#: technically lapsed.
WAKE_DELIVERY_CUSTODY_STATES: frozenset[WakeDeliveryState] = frozenset(
    {WakeDeliveryState.CLAIMED, WakeDeliveryState.DELIVERED, WakeDeliveryState.ADMITTED}
)

#: Settled: a verdict is no longer pending admission or delivery. (A
#: ``completed``/``stalled`` row can still be revived to ``pending`` by a
#: fresh event for the same candidate -- "settled" here means "not
#: actively occupying the reviewer right now", not "immutable".)
WAKE_DELIVERY_SETTLED_STATES: frozenset[WakeDeliveryState] = frozenset(
    {
        WakeDeliveryState.COMPLETED,
        WakeDeliveryState.DEFERRED,
        WakeDeliveryState.REJECTED,
        WakeDeliveryState.STALLED,
    }
)


def wake_delivery_holds_reviewer(
    state: str, *, claim_expires_at: str | None, stamp: str
) -> bool:
    """True iff a ``wake_deliveries`` row in ``state`` currently occupies
    the primary Sol Merger reviewer -- the exact predicate
    ``codex_merger._reviewer_is_held`` computes in SQL, restated here in
    pure Python so it can be driven directly in tests against real rows
    without duplicating the boolean logic a third time.

    ``claim_expires_at``/``stamp`` are ISO-8601 strings compared
    lexicographically, exactly like the SQL ``claim_expires_at > ?``
    comparison it mirrors.
    """

    if state in WAKE_DELIVERY_HOLDS_REVIEWER_UNCONDITIONALLY:
        return True
    if state in WAKE_DELIVERY_HOLDS_REVIEWER_IF_UNEXPIRED:
        return claim_expires_at is not None and claim_expires_at > stamp
    return False


# ---------------------------------------------------------------------------
# wake_deliveries release order -- which pending wake is NEXT
# ---------------------------------------------------------------------------

#: INFRA-442: the ONE definition of the candidate release order. Four
#: live paths have to agree on which pending wake is "next", and before
#: this they each restated the ordering in their own SQL:
#:
#: * ``codex_merger.CodexMerger.next_releasable_candidate`` -- the
#:   selection itself (what the daemon delivers).
#: * ``codex_merger._ambiguous_predecessor`` -- the identity-ambiguity
#:   claim fence (INFRA-380 correction 9f9842ef packet 2). It is live
#:   ONLY because the wake it names is the wake release hands back next:
#:   that wake's own retry is what clears the latch. Both halves read
#:   :func:`latched_ambiguous_pending_wake_id`, which is why a latched
#:   wake is the head of this order no matter what any priority says.
#: * ``review_holds`` -- the ``prerequisite_not_next`` guard on the
#:   ``review-hold`` operator command.
#: * ``terminal_turn_reconcile`` -- the wake a terminal-turn takeover
#:   redelivers.
#:
#: Order is PRIORITY first, then age: ``admitted_issues.priority``
#: (``1`` most urgent, already set by ``queue-add --priority`` and
#: already mutable through ``QueueService.reprioritize``), then
#: ``created_at``, then ``rowid`` -- so equal priorities keep the
#: first-in-first-out order the queue has always had.
WAKE_RELEASE_ORDER_JOIN = (
    "LEFT JOIN admitted_issues AS admitted ON admitted.issue_id = wake.issue_id"
)

#: The ordering terms themselves, written against the ``wake`` /
#: ``admitted`` aliases of :data:`WAKE_RELEASE_ORDER_JOIN`.
#:
#: * ``LEFT JOIN``, not an inner join -- a wake whose issue has no
#:   ``admitted_issues`` row must still be releasable, never dropped.
#:   The join key is that table's own ``PRIMARY KEY``, which is global
#:   (an issue id belongs to exactly one project), so a wake matches at
#:   most one admitted row and no project-scope term is needed.
#: * ``(admitted.priority IS NULL) ASC`` -- the explicit "no priority
#:   sorts LAST" term; SQLite's own collation sorts ``NULL`` first and
#:   would otherwise hand the reviewer to the unadmitted wake.
#: * ``admitted.priority ASC`` -- the urgency lane.
#: * ``wake.created_at ASC``, ``wake.rowid ASC`` -- age, then
#:   registration order, inside one lane.
WAKE_RELEASE_ORDER_BY = (
    "ORDER BY (admitted.priority IS NULL) ASC, admitted.priority ASC, "
    "wake.created_at ASC, wake.rowid ASC"
)


def _retry_pending_reason(event_type: str, payload_json: Any) -> str | None:
    """The ``reason`` of one ``wake_admission.retry_pending`` journal
    row, or ``None`` for every other event type and for a payload that
    is not readable JSON with a string ``reason`` -- the shape
    :func:`admission_identity_ambiguity_latched` scans."""

    if event_type != "wake_admission.retry_pending":
        return None
    try:
        payload = json.loads(payload_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    reason = payload.get("reason")
    return reason if isinstance(reason, str) else None


def latched_ambiguous_pending_wake_id(
    executor: Any,
    project_key: str,
    *,
    skip_event_ids: Iterable[str] = (),
) -> str | None:
    """The first of :func:`latched_ambiguous_pending_wake_ids`: the
    ``event_id`` of the FIRST ``pending`` wake of ``project_key``
    -- in release order (:data:`WAKE_RELEASE_ORDER_BY`) -- whose
    ``wake_admission.*`` journal is still LATCHED on the durable
    ``retry_pending``/:data:`WAKE_ADMISSION_IDENTITY_AMBIGUOUS` reason,
    or ``None`` when no pending wake carries an unresolved latch.

    INFRA-442 correction: this is the head of the release order, ahead
    of priority and age, and it is the ONE definition both halves of
    the identity-ambiguity fence read.

    A latched wake may hold a LIVE reviewer input under a retained
    receipt (INFRA-380 correction 9f9842ef packet 2), so no other wake
    may be claimed past it, and the only supported resolution is that
    wake's OWN retry. Those two facts have to name the same wake. The
    fence used to inspect whatever wake happened to be next by
    ordinary order:

    * while that order was age, the pair held by accident -- a latch is
      only ever journaled on the wake being delivered, and age is
      immutable, so a latched wake stayed next until its own retry
      cleared it;
    * under priority-first ordering it does NOT hold. ``admitted_
      issues.priority`` is mutable (``QueueService.reprioritize``, the
      operator lever), so raising any other issue displaced the latched
      wake from the head and silenced the fence for EVERY wake -- a
      claim delivered on top of a possibly live input;
    * and fencing on "any latched wake" without also releasing it first
      is the opposite hole: the latched wake fences every candidate
      while never being selected itself, which is a permanent queue
      deadlock with no clearing command.

    Selecting the latched wake first closes both: it is fenced against
    (it is named for every other wake) AND it is reachable (release
    hands it back, its own retry runs, and a
    :data:`WAKE_ADMISSION_AMBIGUITY_CLEARING_EVENTS` outcome unlatches
    it -- after which the queue resumes in priority order).

    The journal join is the ``events`` aggregate
    ``wake:<project_key>:<event_id>``, restricted to ``wake_admission.*``
    rows, read on the caller's own ``executor`` -- so a caller deciding
    inside its transaction reads the rows it is about to write.
    """

    latched = latched_ambiguous_pending_wake_ids(
        executor, project_key, skip_event_ids=skip_event_ids
    )
    return latched[0] if latched else None


def latched_ambiguous_pending_wake_ids(
    executor: Any,
    project_key: str,
    *,
    skip_event_ids: Iterable[str] = (),
) -> tuple[str, ...]:
    """Every ``pending`` wake of ``project_key`` outside
    ``skip_event_ids`` whose ``wake_admission.*`` journal is still
    latched identity-ambiguous, in release order
    (:data:`WAKE_RELEASE_ORDER_BY`). Pure read on ``executor``; see
    :func:`latched_ambiguous_pending_wake_id` for why a latch leads the
    release order."""

    skips = tuple(skip_event_ids)
    clause = ""
    if skips:
        clause = f" AND wake.event_id NOT IN ({', '.join('?' * len(skips))})"
    rows = executor.execute(
        "SELECT wake.event_id AS event_id, journal.event_type AS event_type, "
        "journal.payload_json AS payload_json FROM wake_deliveries AS wake "
        "JOIN events AS journal ON journal.aggregate_type = 'wake_delivery' "
        "AND journal.aggregate_id = 'wake:' || wake.project_key || ':' "
        "|| wake.event_id AND journal.event_type LIKE 'wake_admission.%' "
        f"{WAKE_RELEASE_ORDER_JOIN} "
        "WHERE wake.project_key = ? AND wake.state = 'pending'"
        f"{clause} {WAKE_RELEASE_ORDER_BY}, journal.sequence ASC",
        (project_key, *skips),
    ).fetchall()
    journals: dict[str, list[tuple[str, str | None]]] = {}
    order: list[str] = []
    for row in rows:
        event_id = str(row["event_id"])
        event_type = str(row["event_type"])
        if event_id not in journals:
            journals[event_id] = []
            order.append(event_id)
        journals[event_id].append(
            (event_type, _retry_pending_reason(event_type, row["payload_json"]))
        )
    return tuple(
        event_id
        for event_id in order
        if admission_identity_ambiguity_latched(journals[event_id])
    )


def next_pending_wake_id(
    executor: Any,
    project_key: str,
    *,
    skip_event_ids: Iterable[str] = (),
) -> str | None:
    """The ``event_id`` of ``project_key``'s NEXT pending wake in
    release order (:data:`WAKE_RELEASE_ORDER_BY`), or ``None`` when the
    project has no pending wake left outside ``skip_event_ids``.

    ``executor`` is anything with SQLite's ``execute`` returning
    ``sqlite3.Row`` -- a :class:`~hermes_orchestrator.db.Database` or an
    open transaction's connection, so a caller that must decide inside
    its own transaction reads the same rows it is about to write.

    ``skip_event_ids`` is INFRA-404's per-pass walk list: wakes this
    same release pass already tried and found waiting for the one open
    pull-request slot. It is never durable and never excludes a wake
    from a later pass.

    A wake whose admission is durably identity-AMBIGUOUS comes first,
    ahead of priority and age (:func:`latched_ambiguous_pending_wake_id`
    -- it is the wake nothing may be claimed past, and its own retry is
    the only thing that clears it). Otherwise: priority, then age.
    """

    skips = tuple(skip_event_ids)
    latched = latched_ambiguous_pending_wake_id(
        executor, project_key, skip_event_ids=skips
    )
    if latched is not None:
        return latched
    clause = ""
    if skips:
        clause = f" AND wake.event_id NOT IN ({', '.join('?' * len(skips))})"
    row = executor.execute(
        "SELECT wake.event_id FROM wake_deliveries AS wake "
        f"{WAKE_RELEASE_ORDER_JOIN} "
        "WHERE wake.project_key = ? AND wake.state = 'pending'"
        f"{clause} {WAKE_RELEASE_ORDER_BY} LIMIT 1",
        (project_key, *skips),
    ).fetchone()
    return None if row is None else str(row["event_id"])


def pending_wake_ids_in_release_order(
    executor: Any, project_key: str
) -> tuple[str, ...]:
    """Every ``pending`` wake of ``project_key``, in the ONE release
    order :func:`next_pending_wake_id` hands out one at a time: the
    latched identity-ambiguous wakes first
    (:func:`latched_ambiguous_pending_wake_ids`), then priority, then
    age (:data:`WAKE_RELEASE_ORDER_BY`). Calling
    ``next_pending_wake_id`` with a growing skip list yields exactly
    this sequence. Pure read on ``executor``."""

    latched = latched_ambiguous_pending_wake_ids(executor, project_key)
    rows = executor.execute(
        "SELECT wake.event_id FROM wake_deliveries AS wake "
        f"{WAKE_RELEASE_ORDER_JOIN} "
        "WHERE wake.project_key = ? AND wake.state = 'pending' "
        f"{WAKE_RELEASE_ORDER_BY}",
        (project_key,),
    ).fetchall()
    first = frozenset(latched)
    return (
        *latched,
        *(str(row["event_id"]) for row in rows if str(row["event_id"]) not in first),
    )
