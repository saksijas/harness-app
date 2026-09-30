"""INFRA-419: a dispatched seat packet wakes its Reviewer seat.

A seat packet (``seat_packets``, migration ``0128``) always carries a
durable ``HARNESS_PACKET_READY`` channel event. A MANAGED review-lane
seat is launched by the same ``CmuxLeadSeater`` as a Builder seat, so it
attaches the harness-control channel and registers with the hub (the
registration is keyed on the cmux binding, never on a ``project_cells``
row): ``ChannelHub.publish_pending`` pushes the event and THAT push is
the wake. What a Reviewer session lacks is the lead path's stalled-push
fallback -- the hub's typed fallback is gated by ``_bound_cell`` (an
active ``project_cells`` row) -- and any visibility of a packet nobody
fetched.

:class:`SeatPacketWakes` is that fallback, and nothing more:

* **Derived from durable state** every daemon tick: every ``seat_packets``
  row still ``published`` whose wake was not sent. One read covers every
  dispatch site in every process, a replay and a daemon restart.
* **Never types into a pane whose prompt state is unproven.** The daemon
  launches, dispatches and wakes in ONE maintenance tick, and the
  envelope's trailing Enter would confirm a startup dialog (channel
  trust, folder trust, login). So the tick types only under the lead
  fallback's own preconditions (``channel_hub.py``
  ``fallback_stalled_channel_events``): the packet's channel event is
  ``published`` with ``published_at`` at least ``settle_seconds`` old
  (the seat's channel registered, so startup is past, and the push had
  its chance), AND :func:`~hermes_orchestrator.lead_wakes.seat_is_idle`
  proves a Stop newer than every turn start (the packet's own event
  excluded, exactly as the hub excludes its candidate). Otherwise it
  types nothing and writes nothing.
* **The existing route**: ``ManualIntakeSignal.send`` types the closed
  grammar envelope ``HARNESS_PACKET_READY <packet id>``. No new
  transport, no new table.
* **Terminal means typed.** A wake is settled only by the route's own
  ``lead_intake_deliveries`` row (written BEFORE the pane write, so a
  crash never types twice, and an operator's own signal counts) or by
  the ``seat_packet.wake_sent`` event (:func:`wake_outcome_event_id`).
  The route refuses BEFORE any write, so a refusal -- no binding yet, a
  dead surface, a cmux blip -- is retried on the next tick; only the
  FIRST refusal is journaled, once, under
  :func:`wake_refused_event_id`, for the listing.
* **Best effort**: never raises; nothing reads these events to decide a
  dispatch, a fetch, an admission or a settlement.

The deliberate command ``intake-signal --kind packet`` is NOT under the
tick's guard: as ``ManualIntakeSignal``'s docstring says, the human (or
agent) invocation IS the exclusive-buffer ownership assertion. So it is
the listing's clearing action for a bound seat ONLY in the states where
running it is actually safe (see ``_UNSAFE_TO_SIGNAL``): a clearing
action an agent may follow must never be the keystroke the guard above
exists to withhold. In the two states where the pane's prompt is
unproven the listing names the pull path and the wait instead.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from collections.abc import Callable, Collection
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from hermes_orchestrator.codex_ponytail_guard import REVIEW_LANE_ROLE
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.lead_intake import (
    PACKET_READY,
    IntakeRefused,
    channel_event_fallback_bound_seconds,
)
from hermes_orchestrator.lead_wakes import (
    SEAT_PACKET_WAKE_SENT_EVENT,
    seat_is_idle,
)

#: One spelling only: ``seat_is_idle`` reads this marker as turn-start
#: evidence, so the predicate's own module defines it.
WAKE_SENT_EVENT = SEAT_PACKET_WAKE_SENT_EVENT
WAKE_NOT_SENT_EVENT = "seat_packet.wake_not_sent"

#: Typed reasons the route refused. ``detail`` (when present) is the
#: route's own fixed refusal sentence or an exception TYPE name -- never
#: packet content, a path or command output.
NO_SURFACE_BINDING = "no_surface_binding"
OTHER_SESSION = "surface_bound_to_other_session"
SIGNAL_REFUSED = "signal_refused"
CMUX_ERROR = "cmux_error"
CMUX_NOT_CONFIGURED = "cmux_not_configured"

#: Waiting states: computed from durable state, never written.
CHANNEL_NOT_CONNECTED = "channel_not_connected"
CHANNEL_PUSH_SETTLING = "channel_push_settling"
SEAT_NOT_PROVEN_IDLE = "seat_not_proven_idle"

#: The lane a managed Reviewer seat's surface binding carries.
_REVIEW_LANE_ROLE = REVIEW_LANE_ROLE


def settle_seconds() -> float:
    """How long a pushed channel event gets before the typed fallback.

    NOT a second number: this is
    :func:`hermes_orchestrator.lead_intake.channel_event_fallback_bound_seconds`,
    i.e. ``channel_hub.CHANNEL_EVENT_FALLBACK_SECONDS`` itself, the bound
    ``ChannelHub.fallback_stalled_channel_events`` selects its own stalled
    set with. It is resolved per call, never captured in a default
    argument, so the hub is imported lazily (see that accessor's
    docstring) and the pure read behind ``--list-pending`` does not drag
    the hub in at module load.
    """

    return channel_event_fallback_bound_seconds()

_PACKET_SELECT = (
    "SELECT p.packet_id, p.packet_type, p.project_key, p.seat_id, "
    "p.session_id, p.created_at, c.event_id AS channel_event_id, "
    "c.state AS channel_state, c.published_at AS channel_published_at, "
    "(SELECT 1 FROM events AS s "
    " WHERE s.event_id = 'seat-packet-wake:' || p.packet_id "
    " AND s.event_type = 'seat_packet.wake_sent') AS sent, "
    "(SELECT 1 FROM lead_intake_deliveries AS d "
    " WHERE d.kind = 'HARNESS_PACKET_READY' AND d.packet_id = p.packet_id "
    " AND d.session_id = p.session_id "
    " AND d.state IN ('announced', 'delivered')) AS signalled "
    "FROM seat_packets AS p LEFT JOIN channel_events AS c "
    "ON c.kind = 'HARNESS_PACKET_READY' AND c.packet_id = p.packet_id "
    "AND c.session_id = p.session_id "
    "WHERE p.state = 'published' "
)


def wake_outcome_event_id(packet_id: str) -> str:
    """The ONE ``seat_packet.wake_sent`` event of a packet."""

    return f"seat-packet-wake:{packet_id}"


def wake_refused_event_id(packet_id: str) -> str:
    """The packet's FIRST refusal, journaled once. Never terminal."""

    return f"seat-packet-wake-refused:{packet_id}"


def wake_claim_id(packet_id: str) -> str:
    """This wake's STABLE delivery-claim identity (INFRA-419 correction
    267a7c2e P1).

    ``ManualIntakeSignal.send`` takes the route's crash-safe claimed
    path only when it is given a ``claim_id`` that a replaying caller
    passes back unchanged (INFRA-370 correction f53b8ff7 P4): the
    delivery row moves to ``attempted`` and a ``lead_intake.
    nudge_claimed`` event records the claim BEFORE the pane write, a
    definitive transport failure releases the row's own send-lock
    without pretending anything was typed, and the next replay of the
    SAME claim resolves the attempt against the pane itself
    (``_resolve_pending_claim``: the envelope's exact text read back
    off the bound surface is the only authoritative acceptance
    evidence). One wake per durable packet id, so the id derived from
    that packet id is the exactly-once claim -- the same shape
    ``response_watchdog._settle_nudge_attempt`` already passes.

    Without it ``send`` takes the one-shot path, which writes the row
    ``announced`` before the pane write: one transient cmux fault then
    left a durable row claiming the envelope was announced when
    nothing was ever typed, and no tick could ever retry it.
    """

    return f"seat-packet-wake:{packet_id}"


def fetch_command(session_id: str, packet_id: str) -> str:
    return (
        f"hermes-orchestrator packet-fetch --session {session_id} --packet {packet_id}"
    )


def signal_command(seat_id: str, session_id: str, packet_id: str) -> str:
    return (
        f"hermes-orchestrator intake-signal --cell {seat_id} "
        f"--session {session_id} --packet {packet_id} --kind packet"
    )


def managed_seat_cell(connection: Any, session_id: str) -> Any:
    """The managed seat this session is, or ``None``: the seat a packet
    was dispatched to, else the Reviewer seat whose active review-lane
    lead binding it holds.

    The ONE extra exact case the lead hooks need beyond
    ``lead_children._bound_cell``: the session that holds the ACTIVE
    lead surface binding of the very seat a ``seat_packets`` row names.
    A hand-launched session -- no binding, no packet -- stays inert, and
    so does any session that merely shares a project.

    Shaped exactly like ``_bound_cell``'s row (``cell_id``,
    ``project_key``) so a hook can use either interchangeably; the seat
    id IS the cell id the surface binding and the packet both key on.

    INFRA-579 (Coordinator evidence 26 Sep: packet 71872b8e sat
    ``published`` for 15+ min beside an idle fresh Reviewer): the
    session that holds the ACTIVE ``review``-lane lead binding is the
    managed Reviewer seat BEFORE any packet names it too. Keyed on the
    packet alone, a fresh Reviewer's first turns -- the ones it runs
    before its first packet is dispatched -- journaled neither their
    prompt nor their Stop, so once the packet arrived the typed wake's
    idle proof had no Stop to stand on and waited for a turn that
    nothing would ever start. A session with no active lead binding
    (packet-named or review-lane) stays inert; an adopted hand-run
    Reviewer that holds such a binding is journaled like a launched one.
    """

    dispatched = connection.execute(
        "SELECT p.seat_id AS cell_id, p.project_key AS project_key "
        "FROM seat_packets AS p JOIN cmux_surface_bindings AS b "
        "ON b.cell_id = p.seat_id AND b.session_id = p.session_id "
        "WHERE p.session_id = ? AND b.role = 'lead' "
        "AND b.state = 'active' "
        "ORDER BY p.rowid DESC LIMIT 1",
        (session_id,),
    ).fetchone()
    if dispatched is not None:
        return dispatched
    return connection.execute(
        "SELECT cell_id, project_key FROM cmux_surface_bindings "
        "WHERE session_id = ? AND role = 'lead' AND state = 'active' "
        "AND lane_role = ? AND cell_id IS NOT NULL "
        "AND project_key IS NOT NULL "
        "ORDER BY rowid DESC LIMIT 1",
        (session_id, _REVIEW_LANE_ROLE),
    ).fetchone()


def journals_stops(connection: Any, session_id: str) -> bool:
    """Is ``session_id`` a managed seat (:func:`managed_seat_cell`)?

    The Stop hook journals ``lead_turn.stopped`` for a managed lead
    (``_bound_cell``); a Reviewer session has no ``project_cells`` row,
    so without this one more exact case its idleness could never be
    proven and the fallback could never type. One predicate, one query:
    this is :func:`managed_seat_cell` asked as a question.
    """

    return managed_seat_cell(connection, session_id) is not None


def _push_state(
    row: sqlite3.Row, *, now: datetime, settle: float
) -> str | None:
    """The hub's own selection test for ONE packet's channel event.

    ``None`` when the push is stalled by
    ``ChannelHub.fallback_stalled_channel_events``'s exact rule --
    ``state = 'published' AND published_at IS NOT NULL AND published_at
    <= now - <the shared bound>`` -- else the waiting state that names
    why not.
    """

    published_at = row["channel_published_at"]
    if row["channel_state"] != "published" or not published_at:
        return CHANNEL_NOT_CONNECTED
    try:
        settled = datetime.fromisoformat(str(published_at)) <= now - timedelta(
            seconds=settle
        )
    except (TypeError, ValueError):
        return CHANNEL_NOT_CONNECTED
    return None if settled else CHANNEL_PUSH_SETTLING


def stalled_by_session(
    rows: Collection[sqlite3.Row],
    *,
    now: datetime,
    settle: float,
) -> dict[str, set[str]]:
    """The per-session stalled set, collected BEFORE any idle check.

    INFRA-419 correction 267a7c2e P2, the shape
    ``ChannelHub.fallback_stalled_channel_events`` already proved
    (INFRA-245): two unfetched packets of the SAME seat must not prove
    each other busy. Each candidate's idle check excludes the WHOLE
    stalled set of its session, not merely its own row -- otherwise the
    two published channel events stand as each other's turn-start
    evidence and NEITHER packet is ever woken. Every OTHER published
    channel event of the session is untouched and still fails the seat
    closed, and ``seat_is_idle`` re-proves each exclusion at query time
    (a row that has since been acked drops out of the exclusion and its
    ``acked_at`` counts like any other).

    INFRA-419 correction c04c2b90 P2: STALLED is the hub's word, and it
    carries the hub's age cutoff. ``fallback_stalled_channel_events``
    selects into its stalled set only ``published_at <= now - <bound>``
    (``channel_hub`` SELECT, INFRA-238 Part 2); a YOUNGER push is not
    stalled, so it stays in ``seat_is_idle``'s turn-start MAX and the
    seat reads busy. Dropping every sibling regardless of age was a
    THIRD definition of idleness: seat A's envelope went into the pane
    10 s after the hub delivered sibling B's push, i.e. straight into
    the turn B may just have started -- the exact keystroke-into-a-
    running-turn class this step exists to avoid, and the one this
    candidate's own ``channel_push_settling`` already withholds for a
    packet's OWN push. ``settle`` is that shared bound
    (:func:`settle_seconds`), never a local number.
    """

    stalled: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        event_id = row["channel_event_id"]
        if not event_id:
            continue
        if _push_state(row, now=now, settle=settle) is not None:
            continue
        stalled[str(row["session_id"])].add(str(event_id))
    return stalled


def _waiting_reason(
    database: Database,
    row: sqlite3.Row,
    *,
    now: datetime,
    settle: float,
    stalled_event_ids: Collection[str] = (),
) -> str | None:
    """Why the automatic tick may not type yet; ``None`` when it may.

    The packet's OWN push is tested with :func:`_push_state`, the same
    predicate ``stalled_by_session`` admits a SIBLING's push by, so a
    packet can never be excluded from an idle proof by a rule its own
    ``channel_push_settling`` state would have refused.
    """

    waiting = _push_state(row, now=now, settle=settle)
    if waiting is not None:
        return waiting
    event_ids = set(stalled_event_ids)
    if row["channel_event_id"]:
        event_ids.add(str(row["channel_event_id"]))
    if not seat_is_idle(
        database,
        str(row["session_id"]),
        exclude_channel_event_ids=event_ids,
    ):
        return SEAT_NOT_PROVEN_IDLE
    return None


class _Signal(Protocol):
    async def send(
        self,
        *,
        kind: str,
        packet_id: str,
        cell_id: str,
        session_id: str,
        claim_id: str | None = None,
    ) -> str: ...


class _Bindings(Protocol):
    def active_lead(self, cell_id: str) -> Any: ...


@dataclass(frozen=True, slots=True)
class SeatPacketWakeOutcome:
    packet_id: str
    project_key: str
    woken: bool
    reason: str | None = None


class SeatPacketWakes:
    """The guarded typed fallback for unfetched seat packets. Never raises."""

    def __init__(
        self,
        *,
        database: Database,
        bindings: _Bindings | None,
        signal: _Signal | None,
        events: EventStore | None = None,
        now: Callable[[], datetime] | None = None,
        settle: float | None = None,
    ) -> None:
        self._database = database
        self._bindings = bindings
        self._signal = signal
        self._events = events or EventStore(database)
        self._now = now or (lambda: datetime.now(UTC))
        #: ``None`` means the shared bound, resolved per tick -- so the
        #: hub's constant is never frozen into a default argument at
        #: import time (:func:`settle_seconds`).
        self._settle = settle

    async def tick(self) -> tuple[SeatPacketWakeOutcome, ...]:
        outcomes: list[SeatPacketWakeOutcome] = []
        try:
            rows = self._database.execute(
                _PACKET_SELECT + "ORDER BY p.created_at ASC, p.rowid ASC"
            ).fetchall()
        except sqlite3.Error:
            return ()
        moment = self._now()
        settle = self._settle if self._settle is not None else settle_seconds()
        # One ``now`` and one bound for the whole tick: the stalled set
        # and every idle proof it feeds must agree on the cutoff.
        stalled = stalled_by_session(rows, now=moment, settle=settle)
        # INFRA-419 correction 267a7c2e P2: at most ONE typed wake per
        # session per tick, the same arbitration
        # ``fallback_stalled_channel_events`` makes with its own
        # ``signalled_sessions`` set. Typing the envelope is what hands
        # the packet to a foreground turn, so a second candidate of the
        # SAME seat cannot legitimately be typed in THIS tick: skip it
        # outright rather than run the idle proof again only to have it
        # (correctly) refuse. The next tick re-evaluates it against the
        # fresh durable state -- where the first wake's own ``wake_sent``
        # and ``announced`` delivery row are now turn-start evidence in
        # ``seat_is_idle`` -- and types it once the turn boundary
        # genuinely advances. A refusal types nothing and so never joins
        # the set.
        woken_sessions: set[str] = set()
        for row in rows:
            if row["sent"] or row["signalled"]:
                continue  # terminal: the envelope was typed
            session_id = str(row["session_id"])
            if session_id in woken_sessions:
                continue
            with suppress(Exception):
                outcome = await self._wake(
                    row, stalled[session_id], now=moment, settle=settle
                )
                outcomes.append(outcome)
                if outcome.woken:
                    woken_sessions.add(session_id)
        return tuple(outcomes)

    async def _wake(
        self,
        row: sqlite3.Row,
        stalled_event_ids: Collection[str] = (),
        *,
        now: datetime | None = None,
        settle: float | None = None,
    ) -> SeatPacketWakeOutcome:
        packet_id, project_key = str(row["packet_id"]), str(row["project_key"])
        if self._signal is None or self._bindings is None:
            reason: str | None = CMUX_NOT_CONFIGURED
            detail: str | None = None
        else:
            waiting = _waiting_reason(
                self._database,
                row,
                now=now or self._now(),
                settle=(
                    settle
                    if settle is not None
                    else self._settle
                    if self._settle is not None
                    else settle_seconds()
                ),
                stalled_event_ids=stalled_event_ids,
            )
            if waiting is not None:
                # Unproven prompt state: type nothing, write nothing.
                return SeatPacketWakeOutcome(packet_id, project_key, False, waiting)
            reason, detail = await self._attempt(
                packet_id, str(row["seat_id"]), str(row["session_id"])
            )
        self._record(row, reason, detail)
        return SeatPacketWakeOutcome(packet_id, project_key, reason is None, reason)

    def _record(
        self, row: sqlite3.Row, reason: str | None, detail: str | None
    ) -> None:
        packet_id = str(row["packet_id"])
        event_id = (
            wake_outcome_event_id(packet_id)
            if reason is None
            else wake_refused_event_id(packet_id)
        )
        payload = {
            "packet_id": packet_id,
            "project_key": str(row["project_key"]),
            "seat_id": str(row["seat_id"]),
            "session_id": str(row["session_id"]),
        }
        if reason is not None:
            payload["reason"] = reason
        if detail is not None:
            payload["detail"] = detail
        with self._database.transaction() as connection:
            # ``events.event_id`` is UNIQUE: a racing tick's record, or
            # this packet's earlier first refusal, stands.
            if (
                connection.execute(
                    "SELECT 1 FROM events WHERE event_id = ?", (event_id,)
                ).fetchone()
                is None
            ):
                self._events.append(
                    connection,
                    EventInput(
                        event_type=(
                            WAKE_SENT_EVENT if reason is None else WAKE_NOT_SENT_EVENT
                        ),
                        aggregate_type="seat_packet",
                        aggregate_id=packet_id,
                        payload=payload,
                        event_id=event_id,
                        occurred_at=self._now().isoformat(),
                    ),
                )

    async def _attempt(
        self, packet_id: str, seat_id: str, session_id: str
    ) -> tuple[str | None, str | None]:
        """``(None, None)`` when the envelope was typed, else the typed
        reason the route refused -- before any write, so retryable."""

        assert self._signal is not None and self._bindings is not None
        try:
            binding = self._bindings.active_lead(seat_id)
            if binding is None:
                return NO_SURFACE_BINDING, None
            if str(binding.session_id) != session_id:
                return OTHER_SESSION, None
            await self._signal.send(
                kind=PACKET_READY,
                packet_id=packet_id,
                cell_id=seat_id,
                session_id=session_id,
                claim_id=wake_claim_id(packet_id),
            )
        except IntakeRefused as refusal:
            return SIGNAL_REFUSED, str(refusal)
        except Exception as error:
            # The claimed route already released its own send-lock and
            # left the row on the UNPROVEN ``attempted`` state, which is
            # NOT terminal here: the next tick replays this exact claim
            # and ``_resolve_pending_claim`` reads the pane back before
            # it types, so the envelope lands exactly once.
            return CMUX_ERROR, type(error).__name__
        return None, None


def unfetched_packets(
    database: Database, project_key: str, *, now: datetime | None = None
) -> list[dict[str, Any]]:
    """A pure read: every still-``published`` seat packet of the project,
    whether its seat was woken, and the action that clears it."""

    moment = now or datetime.now(UTC)
    rows = database.execute(
        _PACKET_SELECT + "AND p.project_key = ? "
        "ORDER BY p.created_at ASC, p.rowid ASC",
        (project_key,),
    ).fetchall()
    settle = settle_seconds()
    stalled = stalled_by_session(rows, now=moment, settle=settle)
    listing: list[dict[str, Any]] = []
    for row in rows:
        packet_id, session_id = str(row["packet_id"]), str(row["session_id"])
        seat_id = str(row["seat_id"])
        refused = database.execute(
            "SELECT json_extract(payload_json, '$.reason') AS reason, "
            "json_extract(payload_json, '$.detail') AS detail "
            "FROM events WHERE event_id = ?",
            (wake_refused_event_id(packet_id),),
        ).fetchone()
        bound = (
            database.execute(
                "SELECT 1 FROM cmux_surface_bindings WHERE role = 'lead' "
                "AND cell_id = ? AND session_id = ? AND state = 'active'",
                (seat_id, session_id),
            ).fetchone()
            is not None
        )
        # INFRA-419 correction 267a7c2e P1: "woken" is the ROW STATE
        # and nothing else. The claimed route only reaches ``announced``
        # after ``deliver_intake_envelope`` returned, so an ``announced``
        # or ``delivered`` row (``signalled``) -- or this step's own
        # ``wake_sent`` -- is positive proof the envelope was typed,
        # whoever typed it. An ``attempted`` row is proof of INTENT only
        # and never counts; the earlier guess from the FIRST refusal's
        # reason was what let the listing read "woken" after a send that
        # raised, and read "not woken" after a deliberate signal had
        # since cleared the packet.
        woken = bool(row["sent"] or row["signalled"])
        reason: str | None
        detail: str | None = None
        if woken:
            reason = None
        else:
            # A waiting state is DERIVED live, so it always describes
            # the state the listing is being read in; the recorded
            # refusal is shown only when the tick is otherwise ready to
            # send again, where it really is the outstanding blocker.
            reason = _waiting_reason(
                database,
                row,
                now=moment,
                settle=settle,
                stalled_event_ids=stalled[str(row["session_id"])],
            )
            if reason is None and refused is not None:
                reason, detail = refused["reason"], refused["detail"]
        if woken:
            wake, clearing = "woken", None
        elif reason is None:
            wake = "wake pending"
            clearing = "the next daemon tick sends it; start or resume the daemon"
        else:
            wake = f"seat not woken: {reason}"
            clearing = _clearing(
                project_key, seat_id, session_id, packet_id, bound, reason
            )
        try:
            age: int | None = int(
                (
                    moment - datetime.fromisoformat(str(row["created_at"]))
                ).total_seconds()
            )
        except (TypeError, ValueError):
            age = None
        listing.append(
            {
                "packet_id": packet_id,
                "packet_type": str(row["packet_type"]),
                "seat_id": seat_id,
                "session_id": session_id,
                "age_seconds": age,
                "woken": woken,
                "wake": wake,
                "reason": reason,
                "detail": detail,
                "pane_bound": bound,
                "clearing": clearing,
            }
        )
    return listing


#: INFRA-419 correction 267a7c2e P3: the two waiting states in which
#: the deliberate ``intake-signal`` is NOT safe to run, so the listing
#: must never name it there. ``intake-signal`` is unguarded by design --
#: the invocation IS the exclusive-buffer ownership assertion -- and it
#: types the envelope plus a trailing newline unconditionally:
#:
#: * ``channel_not_connected``: the seat's channel never took the push,
#:   which is exactly this module's evidence that startup is NOT past.
#:   A channel-trust, folder-trust or login dialog may be on the pane,
#:   and the trailing Enter would CONFIRM it. This is the C1 Critical
#:   the guard exists for; advertising the keystroke as this state's
#:   clearing action handed an agent the forbidden keypress.
#: * ``seat_not_proven_idle``: no Stop is newer than the seat's last
#:   turn start, so the pane is mid-turn and the envelope would land in
#:   a running turn.
#:
#: Both states clear themselves -- the push lands, the turn ends -- and
#: both are already recoverable through the pull path, which needs no
#: pane at all. Every OTHER listed reason is reached only AFTER the
#: channel published and the seat proved idle (a route refusal) or
#: needs no pane guard, so the signal stays offered there.
_UNSAFE_TO_SIGNAL = (CHANNEL_NOT_CONNECTED, SEAT_NOT_PROVEN_IDLE)


def _clearing(
    project_key: str,
    seat_id: str,
    session_id: str,
    packet_id: str,
    bound: bool,
    reason: str,
) -> str:
    start_lane = (
        f"`hermes-orchestrator start-lane --project {project_key} --lane review` "
        "only relaunches a DEAD MANAGED seat (it answers seat_alive for a live "
        "managed one) and must not be run beside a live hand-launched Reviewer"
    )
    if bound and reason not in _UNSAFE_TO_SIGNAL:
        return (
            f"run `{signal_command(seat_id, session_id, packet_id)}` when the "
            "seat's pane sits at an empty prompt (the deliberate signal is the "
            "ownership assertion; it types the wake once); the daemon also "
            f"retries every tick. {start_lane}"
        )
    if bound and reason == CHANNEL_NOT_CONNECTED:
        return (
            "the seat's channel has not taken the push, so startup is not "
            "proven past and a trust or login dialog may be on the pane: "
            "nothing may be typed into it. WAIT -- the daemon wakes the seat "
            "itself once the push lands -- or, without touching the pane at "
            "all, the Reviewer session runs "
            f"`{fetch_command(session_id, packet_id)}`. {start_lane}"
        )
    if bound:
        return (
            "the seat has no Stop newer than its last turn start, so its pane "
            "is mid-turn and nothing may be typed into it. WAIT -- the daemon "
            "wakes the seat itself on the tick after its next Stop -- or, "
            "without touching the pane at all, the Reviewer session runs "
            f"`{fetch_command(session_id, packet_id)}`. {start_lane}"
        )
    return (
        "no managed pane is bound to this seat (a hand-launched Reviewer has "
        "no binding and no channel), so nothing can signal it: the Reviewer "
        f"session itself runs `{fetch_command(session_id, packet_id)}`. "
        f"{start_lane}"
    )
