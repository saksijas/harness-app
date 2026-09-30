"""INFRA-320: reconcile a complete, terminal Reviewer transcript against a
stale managed-owner activity snapshot before an unbound pending wake is
redelivered.

Production shape this repairs: a Sol Reviewer task's turn ends terminally
(``completed``, ``failed`` or ``interrupted``) without ever producing a
``submit-review``. The durable transcript is complete and proves the
named turn is over and nothing newer, queued, submitted, or delivered
owns the Reviewer -- but the managed owner snapshot's own coarse
``runtime_status`` field still reads ``"active"``. Strict retry paths
that consult that live snapshot (``codex_queue`` admission, ``retry``)
keep returning ``task_active`` forever: no provider notification can
ever arrive to correct a status that was never wrong about a CURRENT
turn, only stale about a turn that has already ended. The project-wide
next pending wake stays queued and unbound.

:class:`TerminalTurnReconcile` is the single, narrow, owner-scoped
transition for exactly that shape. Given the EXACT identity a caller
asserts -- the Reviewer thread ("task"), generation, and terminal turn
id, which together also name the current reviewer-channel identity -- it:

1. re-proves, with zero writes, that the durable ``reviewer_channels``
   row names exactly this thread/generation and is ``ready`` (never a
   channel mid-replacement or otherwise ambiguous), that no
   ``submitted_verdicts`` row already resolves this exact
   thread/generation, and that no ``wake_deliveries`` row is currently
   ``delivered``/``admitted`` against this exact thread/generation --
   any of those already owns the Reviewer, so reconciling underneath it
   would double-deliver rather than repair anything;
2. reads the exact preserved task through the MANAGED Desktop-owner
   adapter's transcript surface: the transcript must be complete at its
   newer edge and its queue listing must be explicitly readable (a
   partial scan is uncertainty, never proof), the named turn must be
   present with a status in ``{"completed", "failed", "interrupted"}``
   (anything else is a genuinely active or ambiguous task, never
   stale), no turn started after the named one may exist (the Reviewer
   has moved on for real), and the queue must carry no queued request
   text (real, unconsumed input also owns the Reviewer);
3. in one immediate compare-and-set transaction -- re-running every
   durable predicate above against the channel, verdict and wake tables
   as they are NOW -- appends the first-class, owner-scoped
   ``reviewer.terminal_turn_superseded`` marker naming the identity:
   this is the ONLY effect that ever supersedes the stale activity, and
   it never mutates provider state or any existing row directly;
4. redelivers ONLY the project-wide NEXT ``pending`` wake in release
   order (``transport_state.next_pending_wake_id``: priority, then
   ``created_at``, project-wide, not issue-scoped) through the supplied
   ordinary delivery adapter -- the same one-candidate-at-a-time claim
   compare-and-set every other delivery path in this codebase uses, so
   this never creates a duplicate input, Candidate, wake, Review, task,
   generation, or lease, and never touches any Sol-owned Candidate;
5. records a ``wake.terminal_turn_reconciled`` receipt naming the
   outcome.

Replay is idempotent: a call with the same ``(project_key, event_id)``
and the SAME expected identity returns the recorded receipt again with
zero further writes and without reading the owner or redelivering a
second time. The same ``event_id`` replayed under a DIFFERENT expected
identity refuses (``REPLAY_MISMATCH``) rather than silently reinterpreting
an already-settled receipt. Partial or ambiguous evidence, and any
concurrent drift caught by the compare-and-set, refuse before effects.
Nothing here synthesizes a Sol verdict, replaces or archives Sol, or
modifies/withdraws any existing Candidate.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.transport_state import next_pending_wake_id

#: Appended exactly once, inside the compare-and-set transaction, the
#: instant the stale activity is superseded for this identity.
SUPERSEDE_MARKER_EVENT = "reviewer.terminal_turn_superseded"
#: The durable, replay-answering receipt of one reconcile call's outcome.
RECEIPT_MARKER_EVENT = "wake.terminal_turn_reconciled"
#: Sol c5b2c717 C02: a fenced, request-keyed intent naming the EXACT
#: target wake (if any) this request committed to, appended in the SAME
#: transaction as ``SUPERSEDE_MARKER_EVENT`` -- BEFORE any delivery
#: effect exists. Durable custody of "which wake this request owns",
#: so a crash at any point afterward replays by adopting this same
#: target rather than re-selecting or re-proving from scratch.
INTENT_MARKER_EVENT = "wake.terminal_turn_reconcile_intent"

_ENDED_TURN_STATUSES = frozenset({"completed", "failed", "interrupted"})
_OWNING_WAKE_STATES = frozenset({"delivered", "admitted"})
#: Sol e65233b3 C02a: how many cooperative, zero-delay yields an adopter
#: waits, IN THIS CALL, for the intent's creator to finish before
#: consulting the durable staleness horizon below. Purely a same-process
#: courtesy so a genuine in-process race resolves within a handful of
#: iterations without ever needing to consult wall-clock time at all;
#: it is NOT the takeover bound -- see ``_INTENT_STALE_SECONDS``.
_ADOPT_POLL_ITERATIONS = 1000
#: Sol e65233b3 C02a gap 2: the durable, cross-process takeover bound.
#: An adopter may only take an intent's delivery over for itself once
#: the intent's OWN recorded instant is at least this old -- generously
#: above any bounded delivery call, so a merely SLOW (not crashed)
#: creator is never raced past. Before this horizon passes, an adopter
#: whose short cooperative wait above found no receipt returns a
#: resumable, non-terminal ``"in_progress"`` result instead: a later
#: call replays and either observes the creator's own receipt or, once
#: this horizon has since passed, takes over.
_INTENT_STALE_SECONDS = 60.0

RedeliverCallable = Callable[[str, Any], Awaitable[Any]]


class ReconcileRefused(RuntimeError):
    """One predicate failed; no write was made. Reason codes:
    ``IDENTITY_MISMATCH``, ``CHANNEL_NOT_READY``, ``VERDICT_EXISTS``,
    ``WAKE_OWNS_REVIEWER``, ``NO_OWNER_ADAPTER``, ``SCAN_UNCERTAIN``,
    ``PARTIAL_SCAN``, ``TURN_NOT_FOUND``, ``TURN_NOT_TERMINAL``,
    ``NEWER_TURN``, ``QUEUED_INPUT``, ``CAS_DRIFT``,
    ``REPLAY_MISMATCH`` (the same ``event_id`` replayed under a different
    expected identity than the one already settled), and
    ``COMPLETION_UNPROVEN`` (Sol faaeae92 C02c: the intent's target wake
    is ``completed``, but its immutable binding and settled-verdict
    evidence do not prove this exact request's own delivery actually
    concluded review -- a terminal state alone is never trusted)."""

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class ReconcileExpectation:
    """The exact identity a caller asserts. ``thread_id``/``generation``
    are both the Reviewer task binding and the current reviewer-channel
    identity this transition is scoped to."""

    thread_id: str
    generation: int
    turn_id: str


@dataclass(frozen=True, slots=True)
class ReconcileOutcome:
    """``kind`` is ``"reconciled_and_redelivered"`` (the stale activity
    was superseded and a pending wake was handed to the delivery
    adapter), ``"reconciled_no_pending"`` (superseded, but no pending
    wake currently exists project-wide), ``"already_reconciled"`` (a
    recorded receipt is returned again with zero writes), or
    ``"in_progress"`` (Sol e65233b3 C02a: this call adopted an intent
    whose creator had not yet finished and was not yet provably
    abandoned -- NO receipt was written, so a later call replays and
    either observes the creator's own receipt or, once the intent is
    provably stale, takes the delivery over itself; never a terminal,
    replay-worthy result). ``delivered`` is the delivery adapter's own
    outcome for the redelivered wake -- ``False`` whenever nothing was
    redelivered at all, including every ``in_progress`` result."""

    kind: str
    event_id: str
    turn_id: str
    superseded: bool
    redelivered: bool
    delivered: bool
    redeliver_reason: str
    target_event_id: str | None


def _default_now() -> datetime:
    return datetime.now(UTC)


def _aggregate_id(project_key: str, event_id: str) -> str:
    return f"terminal_turn_reconcile:{project_key}:{event_id}"


def _reviewer_aggregate_id(project_key: str, thread_id: str, generation: int) -> str:
    return f"reviewer:{project_key}:{thread_id}:{generation}"


def superseded_terminal_turn(
    database: Database, project_key: str, thread_id: str, generation: int
) -> str | None:
    """A pure, read-only lookup of the most recent
    ``reviewer.terminal_turn_superseded`` marker for this EXACT
    ``(project_key, thread_id, generation)`` identity, if any -- the
    durable proof :class:`TerminalTurnReconcile` itself appends. Returns
    the superseded turn's id, or ``None`` when no such marker exists for
    this exact identity.

    Consulted by ``CodexQueueDelivery``'s owner-eligibility step (INFRA-320
    gap closure) so a stale ``task_active`` reading of an already-proven
    terminal turn does not block the ordinary delivery adapter forever.
    This helper only ever answers "was this exact turn proven superseded
    for this exact thread/generation" -- it is never, on its own, proof
    that starting a fresh turn is safe right now. Every other predicate
    (the named turn's LIVE status, the absence of any OTHER in-progress or
    newer turn, the absence of queued input) must still be re-verified by
    the caller against the CURRENT transcript on every call; nothing here
    reads or interprets a transcript at all.
    """

    row = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? "
        "AND aggregate_id = ? ORDER BY sequence DESC LIMIT 1",
        (
            SUPERSEDE_MARKER_EVENT,
            _reviewer_aggregate_id(project_key, thread_id, generation),
        ),
    ).fetchone()
    if row is None:
        return None
    payload = json.loads(row["payload_json"])
    turn_id = payload.get("turn_id")
    return str(turn_id) if turn_id else None


class TerminalTurnReconcile:
    """Supersede one exact stale Reviewer activity snapshot from complete
    terminal-transcript proof, then redeliver the next pending wake in
    release order."""

    def __init__(
        self,
        database: Database,
        events: EventStore,
        *,
        owner: Any,
        redeliver: RedeliverCallable,
        now: Callable[[], datetime] | None = None,
        ids: Callable[[], str] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._owner = owner
        self._redeliver = redeliver
        self._now = now or _default_now
        self._ids = ids or (lambda: uuid.uuid4().hex)

    async def reconcile(
        self,
        *,
        project_key: str,
        event_id: str,
        expected: ReconcileExpectation,
    ) -> ReconcileOutcome:
        """Run the transition described in the module docstring.

        Sol c5b2c717 C02 / Sol e65233b3 C02a: a durable, fenced,
        request-keyed INTENT (naming the exact target wake, alongside the
        supersession marker) is committed in the SAME transaction, before
        any delivery ever runs -- modeled on how ``completed_turn_stall.
        py`` records a continuation id and re-proves custody before
        consuming it. Whether the intent already existed (found here,
        before the owner is ever read) OR appears only inside the write
        transaction (a genuinely concurrent request that reached it
        first) is checked INSIDE that one transaction, atomically: AT
        MOST one caller ever creates it, and every other caller adopts
        the SAME one rather than writing a second (C02a). Only the
        creator proceeds directly to deliver and finalize; every adopter
        instead waits, cooperatively, for the creator's receipt, and
        takes over the delivery itself only if that receipt never
        appears (the creator crashed or was never running at all -- the
        ordinary crash-replay shape)."""

        prior = self._prior_receipt(project_key, event_id, expected)
        if prior is not None:
            return prior

        # Optimistic proof phase, OUTSIDE any lock: skipped when an intent
        # already visibly exists (this call will only ever adopt it), and
        # safe to repeat/discard for a genuine race -- it makes zero
        # durable writes.
        if self._read_intent(self._database, project_key, event_id) is None:
            self._guard_predicates(self._database, project_key, expected)
            reader = getattr(self._owner, "thread_transcript", None)
            if not callable(reader):
                raise ReconcileRefused(
                    "NO_OWNER_ADAPTER",
                    "no managed Desktop-owner adapter with a transcript "
                    "surface is wired",
                )
            try:
                transcript = await reader(expected.thread_id)
            except Exception as error:  # reraised below as a typed refusal
                raise ReconcileRefused(
                    "SCAN_UNCERTAIN", f"the owner transcript read failed: {error}"
                ) from error
            self._prove_transcript(expected, transcript)

        # Compare-and-set: re-check for an existing intent, and create one
        # ONLY when none exists yet, INSIDE one transaction with no
        # internal await -- the durable fence that makes "at most one
        # creator" true even across separate processes (C02a), since
        # SQLite's own transaction serialization is what orders two
        # genuinely concurrent writers here, not anything in-process.
        created_here = False
        with self._database.transaction() as connection:
            existing = self._read_intent(connection, project_key, event_id)
            if existing is not None:
                intent = existing
            else:
                self._guard_predicates(connection, project_key, expected, cas=True)
                self._events.append(
                    connection,
                    EventInput(
                        event_type=SUPERSEDE_MARKER_EVENT,
                        aggregate_type="reviewer_channel",
                        aggregate_id=_reviewer_aggregate_id(
                            project_key, expected.thread_id, expected.generation
                        ),
                        correlation_id=event_id,
                        actor="terminal_turn_reconcile",
                        payload={
                            "project_key": project_key,
                            "event_id": event_id,
                            "thread_id": expected.thread_id,
                            "generation": expected.generation,
                            "turn_id": expected.turn_id,
                            "superseded_at": self._now().isoformat(),
                        },
                    ),
                )
                target_event_id = self._select_next_pending_id(
                    connection, project_key
                )
                intent = {
                    "project_key": project_key,
                    "event_id": event_id,
                    "thread_id": expected.thread_id,
                    "generation": expected.generation,
                    "turn_id": expected.turn_id,
                    "target_event_id": target_event_id,
                    # Sol e65233b3 C02a gap 2: the durable takeover clock.
                    "recorded_at": self._now().isoformat(),
                }
                self._events.append(
                    connection,
                    EventInput(
                        event_type=INTENT_MARKER_EVENT,
                        aggregate_type="wake_reconcile",
                        aggregate_id=_aggregate_id(project_key, event_id),
                        correlation_id=event_id,
                        actor="terminal_turn_reconcile",
                        payload=dict(intent),
                    ),
                )
                created_here = True

        if (
            intent.get("thread_id") != expected.thread_id
            or intent.get("generation") != expected.generation
            or intent.get("turn_id") != expected.turn_id
        ):
            raise ReconcileRefused(
                "REPLAY_MISMATCH",
                "this event_id already has a recorded intent under a "
                "different expected identity",
            )

        if created_here:
            return await self._finish(
                project_key, event_id, expected, intent.get("target_event_id")
            )
        return await self._adopt_and_finish(project_key, event_id, expected, intent)

    async def _adopt_and_finish(
        self,
        project_key: str,
        event_id: str,
        expected: ReconcileExpectation,
        intent: dict[str, Any],
    ) -> ReconcileOutcome:
        """This call did NOT create the intent -- either a prior crashed
        attempt (ordinary replay) or a genuinely concurrent creator
        (C02a). Re-check for channel drift, then cooperatively wait for
        the creator's receipt; take the delivery over ONLY once the
        intent is provably stale (Sol e65233b3 C02a gap 2) -- a merely
        SLOW creator, still well inside the staleness horizon, is never
        raced past. Short of that horizon, this returns a resumable,
        non-terminal ``"in_progress"`` result with no receipt written,
        so a later call replays this same decision rather than a second
        continuation starting while the creator may still be
        delivering."""

        channel = self._database.execute(
            "SELECT thread_id, generation, state FROM reviewer_channels "
            "WHERE project_key = ?",
            (project_key,),
        ).fetchone()
        if (
            channel is None
            or str(channel["thread_id"]) != expected.thread_id
            or int(channel["generation"]) != expected.generation
            or str(channel["state"]) != "ready"
        ):
            raise ReconcileRefused(
                "CAS_DRIFT",
                "the reviewer channel drifted since this intent was "
                "recorded",
            )
        for _ in range(_ADOPT_POLL_ITERATIONS):
            prior = self._prior_receipt(project_key, event_id, expected)
            if prior is not None:
                return prior
            await asyncio.sleep(0)
        # The short, same-process courtesy wait is exhausted with no
        # receipt. Whether to take over now turns on the intent's OWN
        # durable age, never on iteration count alone (C02a gap 2):
        if not self._intent_is_stale(intent):
            return ReconcileOutcome(
                kind="in_progress",
                event_id=event_id,
                turn_id=expected.turn_id,
                superseded=True,
                redelivered=False,
                delivered=False,
                redeliver_reason="creator_in_progress",
                target_event_id=intent.get("target_event_id"),
            )
        # The intent is provably stale: the creator crashed before
        # finishing (ordinary replay), or was never running concurrently
        # at all -- take over its exact target ourselves.
        return await self._finish(
            project_key, event_id, expected, intent.get("target_event_id")
        )

    def _intent_is_stale(self, intent: dict[str, Any]) -> bool:
        """True when the intent's OWN recorded instant is at least
        ``_INTENT_STALE_SECONDS`` old, or its timestamp is missing or
        unparseable (an intent recorded before this field existed, or
        any other evidence gap) -- treated as stale rather than a
        permanent hang, since there is nothing safer to wait on."""

        recorded_at = intent.get("recorded_at")
        if not isinstance(recorded_at, str):
            return True
        try:
            recorded = datetime.fromisoformat(recorded_at)
        except ValueError:
            return True
        age = (self._now() - recorded).total_seconds()
        return age >= _INTENT_STALE_SECONDS

    async def _finish(
        self,
        project_key: str,
        event_id: str,
        expected: ReconcileExpectation,
        target_event_id: str | None,
    ) -> ReconcileOutcome:
        """Deliver the intent's own target, if any -- recognizing a
        target already in a delivered/admitted state bound to this exact
        identity as this transition's OWN prior effect, never a foreign
        owner and never a resend -- then journal the replay-answering
        receipt.

        Sol e65233b3 C02b: ``delivered`` is derived from the target row's
        OWN actual, freshly re-read state after the delivery adapter
        returns -- never from the adapter's return value alone, which a
        misbehaving or stale-viewed adapter could misreport. When a
        delivery was attempted but the row does not show it bound here
        (queue ordering or current ownership made the exact target
        ineligible right now), NO receipt is written at all: the intent
        stays open so a later call retries the SAME exact target rather
        than the outcome freezing into a false, permanent non-delivery."""

        redelivered = False
        delivered = False
        reason = "no_pending_wake"
        if target_event_id is not None:
            row = self._database.execute(
                "SELECT * FROM wake_deliveries WHERE project_key = ? "
                "AND event_id = ?",
                (project_key, target_event_id),
            ).fetchone()
            if row is None:
                raise ReconcileRefused(
                    "CAS_DRIFT",
                    "the intent's target wake no longer exists",
                )
            state = str(row["state"])
            if state == "pending":
                result = await self._redeliver(project_key, row)
                redelivered = True
                candidate_reason = getattr(result, "reason", None)
                # Revalidate from the row's OWN actual, freshly re-read
                # state -- never trust the adapter's return value alone.
                row = self._database.execute(
                    "SELECT * FROM wake_deliveries WHERE project_key = ? "
                    "AND event_id = ?",
                    (project_key, target_event_id),
                ).fetchone()
                state = str(row["state"]) if row is not None else "missing"
                if (
                    row is not None
                    and state in _OWNING_WAKE_STATES
                    and row["thread_id"] == expected.thread_id
                    and row["generation"] == expected.generation
                ):
                    delivered = True
                    reason = "delivered"
                else:
                    delivered = False
                    reason = (
                        candidate_reason
                        if isinstance(candidate_reason, str) and candidate_reason
                        else "queued"
                    )
            elif (
                state in _OWNING_WAKE_STATES
                and row["thread_id"] == expected.thread_id
                and row["generation"] == expected.generation
            ):
                # This request's OWN prior effect (a crash before the
                # receipt was written): never a foreign owner, never a
                # resend (C02).
                redelivered = True
                delivered = True
                reason = "delivered"
            elif state == "completed":
                # Sol faaeae92 C02c: a crash after successful delivery,
                # with downstream review settling to completion before
                # replay, is ORDINARY forward progress -- never bare
                # terminal-state trust. Proof requires BOTH the row's own
                # immutable binding to this exact thread/generation AND a
                # settled verdict for this exact event under that same
                # identity; anything short of that is uncertainty, never
                # success and never CAS_DRIFT (it is not conflicting
                # ownership -- see legacy_wake_requeue.py /
                # completed_turn_stall.py for the same exact-identity
                # dispatch/admission and settled-verdict reading this
                # mirrors).
                delivered = self._completion_is_proven(
                    project_key, target_event_id, expected, row
                )
                if not delivered:
                    raise ReconcileRefused(
                        "COMPLETION_UNPROVEN",
                        "the completed target wake carries no settled "
                        "verdict binding it to this exact thread/generation",
                    )
                redelivered = False
                reason = "completed_with_settled_verdict"
            else:
                raise ReconcileRefused(
                    "CAS_DRIFT",
                    f"the intent's target wake drifted to state {state!r}",
                )

        outcome = ReconcileOutcome(
            kind=(
                "reconciled_and_redelivered"
                if target_event_id is not None
                else "reconciled_no_pending"
            ),
            event_id=event_id,
            turn_id=expected.turn_id,
            superseded=True,
            redelivered=redelivered,
            delivered=delivered,
            redeliver_reason=reason,
            target_event_id=target_event_id,
        )
        # An attempted-but-ineligible delivery finalizes NOTHING (C02b):
        # only a genuine success, or a confirmed absence of any pending
        # wake at all, is a conclusive result worth a durable receipt.
        if target_event_id is None or delivered:
            outcome = self._record_receipt(project_key, event_id, expected, outcome)
        return outcome

    def _completion_is_proven(
        self,
        project_key: str,
        target_event_id: str,
        expected: ReconcileExpectation,
        row: Any,
    ) -> bool:
        """True only when the completed target's IMMUTABLE evidence
        proves it was this exact request's own delivery, actually
        reviewed to conclusion (Sol faaeae92 C02c): the row's own
        binding (the current ``thread_id``/``generation``, falling back
        to the receipt-time ``dispatch_thread_id``/``dispatch_generation``
        when the current binding was never set) equals the expected
        exact identity, AND a ``submitted_verdicts`` row for this EXACT
        ``event_id`` -- never any other event or candidate -- is
        ``state = 'settled'`` under that same thread/generation. Either
        condition failing is uncertainty, never success."""

        bound_thread = (
            row["thread_id"]
            if row["thread_id"] is not None
            else row["dispatch_thread_id"]
        )
        bound_generation = (
            row["generation"]
            if row["generation"] is not None
            else row["dispatch_generation"]
        )
        if (
            bound_thread != expected.thread_id
            or bound_generation != expected.generation
        ):
            return False
        verdict = self._database.execute(
            "SELECT 1 FROM submitted_verdicts WHERE event_id = ? "
            "AND project_key = ? AND reviewed_thread_id = ? "
            "AND reviewed_generation = ? AND state = 'settled' LIMIT 1",
            (target_event_id, project_key, expected.thread_id, expected.generation),
        ).fetchone()
        return verdict is not None

    def _record_receipt(
        self,
        project_key: str,
        event_id: str,
        expected: ReconcileExpectation,
        outcome: ReconcileOutcome,
    ) -> ReconcileOutcome:
        """First-writer-wins (Sol e65233b3 C02a gap 1): a second finisher
        -- a slow-but-not-crashed creator racing an adopter that has
        since proven the intent stale, or any other overlap -- must
        converge on the FIRST receipt rather than each appending its
        own. Re-checks for an existing receipt on the SAME connection,
        with no intervening ``await``, immediately before the append --
        the identical ``BEGIN IMMEDIATE`` fence used for the intent
        itself. Returns the receipt that is now durably recorded, which
        is this caller's OWN outcome only when it actually won."""

        with self._database.transaction() as connection:
            existing = self._read_receipt(connection, project_key, event_id)
            if existing is not None:
                return self._outcome_from_receipt(event_id, expected, existing)
            self._events.append(
                connection,
                EventInput(
                    event_type=RECEIPT_MARKER_EVENT,
                    aggregate_type="wake_reconcile",
                    aggregate_id=_aggregate_id(project_key, event_id),
                    correlation_id=event_id,
                    actor="terminal_turn_reconcile",
                    payload={
                        "project_key": project_key,
                        "event_id": event_id,
                        "thread_id": expected.thread_id,
                        "generation": expected.generation,
                        "turn_id": expected.turn_id,
                        "kind": outcome.kind,
                        "redelivered": outcome.redelivered,
                        "delivered": outcome.delivered,
                        "redeliver_reason": outcome.redeliver_reason,
                        "target_event_id": outcome.target_event_id,
                    },
                ),
            )
        return outcome

    # -- proof -----------------------------------------------------------

    def _guard_predicates(
        self,
        connection: Any,
        project_key: str,
        expected: ReconcileExpectation,
        *,
        cas: bool = False,
    ) -> None:
        """Re-run every durable, zero-effect predicate against the channel,
        verdict and wake tables as they are right now. ``cas=True`` marks
        the re-check made INSIDE the write transaction, so any predicate
        failing there means the world drifted since the earlier read
        outside a lock -- a race, not a plain refusal -- and is reported
        as ``CAS_DRIFT`` rather than the specific pre-check code."""

        def refuse(code: str, detail: str) -> None:
            raise ReconcileRefused("CAS_DRIFT" if cas else code, detail)

        channel = connection.execute(
            "SELECT thread_id, generation, state FROM reviewer_channels "
            "WHERE project_key = ?",
            (project_key,),
        ).fetchone()
        if (
            channel is None
            or str(channel["thread_id"]) != expected.thread_id
            or int(channel["generation"]) != expected.generation
        ):
            refuse(
                "IDENTITY_MISMATCH",
                "the durable reviewer-channel identity does not name this "
                "exact thread/generation",
            )
            return
        if str(channel["state"]) != "ready":
            refuse(
                "CHANNEL_NOT_READY",
                f"the reviewer channel is '{channel['state']}', not 'ready'",
            )
            return

        # Sol c5b2c717 C01: scoped to UNRESOLVED ownership -- a historical
        # ``settled`` verdict is resolved history and must never
        # permanently disable a persistent Reviewer generation; only a
        # ``submitted`` (unsettled) verdict is a current owner.
        verdict = connection.execute(
            "SELECT 1 FROM submitted_verdicts WHERE project_key = ? "
            "AND reviewed_thread_id = ? AND reviewed_generation = ? "
            "AND state = 'submitted' LIMIT 1",
            (project_key, expected.thread_id, expected.generation),
        ).fetchone()
        if verdict is not None:
            refuse(
                "VERDICT_EXISTS",
                "an unresolved verdict is already submitted for this "
                "exact thread/generation",
            )
            return

        placeholders = ", ".join("?" for _ in _OWNING_WAKE_STATES)
        owning = connection.execute(
            "SELECT 1 FROM wake_deliveries WHERE project_key = ? "
            f"AND thread_id = ? AND generation = ? AND state IN ({placeholders}) "
            "LIMIT 1",
            (
                project_key,
                expected.thread_id,
                expected.generation,
                *_OWNING_WAKE_STATES,
            ),
        ).fetchone()
        if owning is not None:
            refuse(
                "WAKE_OWNS_REVIEWER",
                "a delivered/admitted wake already owns this exact "
                "thread/generation",
            )
            return

    def _prove_transcript(
        self, expected: ReconcileExpectation, transcript: Any
    ) -> None:
        # Sol c5b2c717 C03: this direct reader must apply the same
        # foreign-snapshot boundary ``codex_queue._read_owner_transcript``
        # already enforces -- a missing or foreign transcript identity is
        # never proof for THIS exact Reviewer task.
        transcript_thread_id = getattr(transcript, "thread_id", None)
        if not transcript_thread_id or str(transcript_thread_id) != expected.thread_id:
            raise ReconcileRefused(
                "SCAN_UNCERTAIN",
                "the owner transcript is missing its thread identity or "
                "is for a foreign thread",
            )
        if not bool(getattr(transcript, "newest_loaded", False)) or not bool(
            getattr(transcript, "queue_verifiable", False)
        ):
            raise ReconcileRefused(
                "PARTIAL_SCAN",
                "the owner transcript's newer edge or queue listing could "
                "not be read authoritatively",
            )
        if getattr(transcript, "queued_texts", ()):
            raise ReconcileRefused(
                "QUEUED_INPUT",
                "a real request is still queued on the task",
            )

        turns = list(getattr(transcript, "turns", ()))
        named = next(
            (turn for turn in turns if str(turn.turn_id) == expected.turn_id), None
        )
        if named is None:
            raise ReconcileRefused(
                "TURN_NOT_FOUND",
                f"turn {expected.turn_id!r} is not present on this thread",
            )
        named_thread_id = getattr(named, "thread_id", None)
        if not named_thread_id or str(named_thread_id) != expected.thread_id:
            raise ReconcileRefused(
                "SCAN_UNCERTAIN",
                f"turn {expected.turn_id!r}'s own task identity is missing "
                "or foreign to the requested thread",
            )
        if str(named.status) not in _ENDED_TURN_STATUSES:
            raise ReconcileRefused(
                "TURN_NOT_TERMINAL",
                f"turn {expected.turn_id!r} has status {named.status!r}, "
                "not completed/failed/interrupted",
            )

        named_started = named.started_at
        for turn in turns:
            if str(turn.turn_id) == expected.turn_id:
                continue
            if str(turn.status) not in _ENDED_TURN_STATUSES:
                raise ReconcileRefused(
                    "NEWER_TURN",
                    f"turn {turn.turn_id!r} is not ended and is not the "
                    "named turn",
                )
            other_started = turn.started_at
            if (
                named_started is not None
                and other_started is not None
                and other_started > named_started
            ):
                raise ReconcileRefused(
                    "NEWER_TURN",
                    f"turn {turn.turn_id!r} started after the named turn",
                )

    # -- selection ---------------------------------------------------------

    def _select_next_pending_id(self, executor: Any, project_key: str) -> str | None:
        """The project-wide NEXT ``pending`` wake's ``event_id`` in
        release order, read through ``executor`` (either the plain
        database or an open transaction's connection) -- never a full
        row, so the CAS transaction that calls this commits the intent
        naming only the identity, re-reading the live row fresh at
        delivery time (C02).

        INFRA-442: "next" is
        :func:`hermes_orchestrator.transport_state.next_pending_wake_id`
        -- the ONE definition of release order, shared with
        ``CodexMerger.next_releasable_candidate``, its identity-ambiguity
        fence and ``review_holds``' ``prerequisite_not_next`` guard. A
        takeover that restated the order as "oldest" was a second live
        release path handing the reviewer to a different candidate than
        the ordinary one would.

        INFRA-442, deliberately: the tiebreak for two pending wakes with
        an IDENTICAL ``created_at`` moves from this module's own
        ``event_id ASC`` to the shared definition's ``wake.rowid ASC``.
        That is registration order -- which is what first-in-first-out
        means here -- instead of the lexicographic accident of an event
        id, and a takeover agreeing with ordinary release on every tie
        is the whole point of one definition. Nothing else about the
        takeover's selection changes."""

        return next_pending_wake_id(executor, project_key)

    # -- replay --------------------------------------------------------

    def _read_intent(
        self, executor: Any, project_key: str, event_id: str
    ) -> dict[str, Any] | None:
        """Read the durable intent for this exact request key, through
        ``executor`` (either the plain database or an open transaction's
        connection) -- so the SAME check can run once, optimistically,
        outside any lock, and again INSIDE the write transaction where it
        is the actual compare-and-set fence (C02a)."""

        row = executor.execute(
            "SELECT payload_json FROM events WHERE event_type = ? "
            "AND aggregate_id = ? ORDER BY sequence DESC LIMIT 1",
            (INTENT_MARKER_EVENT, _aggregate_id(project_key, event_id)),
        ).fetchone()
        if row is None:
            return None
        return dict(json.loads(row["payload_json"]))

    def _read_receipt(
        self, executor: Any, project_key: str, event_id: str
    ) -> dict[str, Any] | None:
        """Read the durable receipt for this exact request key, through
        ``executor`` (either the plain database or an open transaction's
        connection) -- so the SAME check can run once, optimistically,
        outside any lock, and again INSIDE the write transaction where
        it is the actual first-writer-wins fence (C02a gap 1)."""

        row = executor.execute(
            "SELECT payload_json FROM events WHERE event_type = ? "
            "AND aggregate_id = ? ORDER BY sequence DESC LIMIT 1",
            (RECEIPT_MARKER_EVENT, _aggregate_id(project_key, event_id)),
        ).fetchone()
        if row is None:
            return None
        return dict(json.loads(row["payload_json"]))

    def _outcome_from_receipt(
        self,
        event_id: str,
        expected: ReconcileExpectation,
        payload: dict[str, Any],
    ) -> ReconcileOutcome:
        if (
            payload.get("thread_id") != expected.thread_id
            or payload.get("generation") != expected.generation
            or payload.get("turn_id") != expected.turn_id
        ):
            raise ReconcileRefused(
                "REPLAY_MISMATCH",
                "this event_id already has a recorded receipt under a "
                "different expected identity",
            )
        return ReconcileOutcome(
            kind=str(payload["kind"]),
            event_id=event_id,
            turn_id=expected.turn_id,
            superseded=True,
            redelivered=bool(payload["redelivered"]),
            delivered=bool(payload["delivered"]),
            redeliver_reason=str(payload["redeliver_reason"]),
            target_event_id=payload.get("target_event_id"),
        )

    def _prior_receipt(
        self, project_key: str, event_id: str, expected: ReconcileExpectation
    ) -> ReconcileOutcome | None:
        payload = self._read_receipt(self._database, project_key, event_id)
        if payload is None:
            return None
        return self._outcome_from_receipt(event_id, expected, payload)
