"""The global Hermes operator-decision inbox.

INFRA-224: a resolution must durably record the operator's answer, wake
the exact waiting lane exactly once, and let the caller resume from the
named next action -- all without inventing a second mutation surface
alongside the two primitives that already own this state:

* :class:`hermes_orchestrator.operator_decisions.OperatorDecisions` owns
  the decision row itself -- authority-owned refusal, request_key
  dedup, and the single-shot compare-and-swap resolution.
* :class:`hermes_orchestrator.lead_wakes.LeadTerminalWakes` owns the
  exactly-once terminal wake outbox for one project/cell/session/turn
  identity.

:class:`DecisionInbox` composes them: a resolved decision's
``(project_key, cell_id, session_id)`` is the waiting lane, and
``turn_key=f"decision:{decision_id}"`` with ``kind="decision_resolved"``
is the turn identity a resolution wakes -- so a decision can never wake
its lane twice, and a duplicate ``resolve()`` call is refused upstream
by :meth:`OperatorDecisions.resolve` before any wake is attempted.

INFRA-563 correction e8be1591 packet 1: resolution wakes are bounded.
A response-watchdog decision never wakes (the watchdog consumes its own
answer through ``ResponseWatchdog.rearm_after_decision`` and the
dispatch gate reads the decision's status, not a wake), and the rest are
COALESCED per ``(project_key, cell_id, session_id)``: each resolved
decision still owns its own ``decision:<id>`` row (so the unique index
stays the exactly-once authority and :meth:`DecisionInbox.reconcile`
still sees every decision as woken), but committing one CAS-supersedes
every older still-``pending`` resolution wake of the same seat and folds
its decisions into the new row's reason -- the seat ever holds at most
one undelivered resolution summary. No table is added; this is the
lead-wake ``turn_key``/supersede shape ``commit_slot_refill`` already
uses.

Decision wakes are rebuilt on :meth:`DecisionInbox.reconcile` directly
from already-resolved ``operator_decisions`` rows, never from a
journaled evidence event the way
:class:`hermes_orchestrator.lead_wakes.LeadWakeReconciler` rebuilds a
terminal-turn wake: a resolved row already IS the durable proof a wake
is owed.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.lead_wakes import (
    LeadTerminalWakes,
    TerminalWake,
    TerminalWakeInput,
)
from hermes_orchestrator.operator_decisions import (
    LANELESS_DECISION_CATEGORIES,
    RESPONSE_WATCHDOG_DECISION_CATEGORIES,
    ROTATION_ABANDON_REQUIRED_CATEGORY,
    DecisionRequest,
    OperatorDecision,
    OperatorDecisions,
)

#: Terminal statuses a resolved decision may carry -- the only ones
#: `reconcile()` treats as "a wake is owed" for.
_RESOLVED_STATUSES = ("approved", "rejected")

_URGENCY_WORDS = {0: "critical", 1: "high", 2: "normal", 3: "low"}

_SUMMARY_QUESTION_LIMIT = 80

#: Correction e8be1591 packet 1(a): resolving one of these commits no
#: lead wake at all. Laneless notices have no lane; a response-watchdog
#: decision is consumed by the watchdog itself
#: (``ResponseWatchdog.rearm_after_decision``) and the dispatch gate
#: reads the decision's status, so a lead wake would only be noise --
#: the "pr2 builder spam" the operator reported (692 live
#: ``decision_resolved`` wakes for watchdog decisions).
_WAKELESS_DECISION_CATEGORIES = (
    LANELESS_DECISION_CATEGORIES | RESPONSE_WATCHDOG_DECISION_CATEGORIES
)

#: Correction e8be1591 packet 1(b): the event journaled for each older
#: resolution wake a newer one coalesced (its state -> ``superseded``).
COALESCED_EVENT = "lead_wake.coalesced"

#: The reason prefix of a coalesced resolution wake; the bracketed list
#: is the machine-readable set of decision ids it carries, oldest first.
_COALESCED_PREFIX = re.compile(r"^(\d+) decisions resolved \[([0-9a-fA-F,-]*)\]: ")

#: Critique M1/N2: a coalesced reason carries every answer IN FULL (the
#: lead has no command to read a resolved decision back); only the whole
#: summary is bounded. Past this many characters the OLDEST whole entries
#: are dropped and named by id -- an individual answer is never cut.
_COALESCED_REASON_LIMIT = 8192

#: Correction e677d58a packet 4: a ``rotation_abandon_required``
#: request's ``request_key`` is always ``"{category}:{handoff_id}"``
#: (see ``LeadRotation._abandon_required_key``) -- the one durable place
#: the exact handoff an Approve answer must abandon is recorded.
_ROTATION_ABANDON_KEY_PREFIX = f"{ROTATION_ABANDON_REQUIRED_CATEGORY}:"


def _rotation_abandon_handoff_id(request_key: str | None) -> str | None:
    if not request_key or not request_key.startswith(_ROTATION_ABANDON_KEY_PREFIX):
        return None
    handoff_id = request_key[len(_ROTATION_ABANDON_KEY_PREFIX) :]
    return handoff_id or None


def raised_event(decision: OperatorDecision) -> EventInput:
    """The ONE shape of the ``operator_decision.raised`` journal entry.

    Non-secret coordinates only: nothing of the question, the facts or
    the options is journaled. Shared with
    ``identity_notice.notice_duplicate_identities``, which appends it on
    its OWN transaction (correction 3875c832 packet 2: the raise and its
    journal entry are one durable effect there), so a raised notice is
    journaled exactly like every other raised decision.
    """

    return EventInput(
        event_type="operator_decision.raised",
        aggregate_type="operator_decision",
        aggregate_id=decision.decision_id,
        correlation_id=decision.request_key,
        payload={
            "project_key": decision.project_key,
            "issue_id": decision.issue_id,
            "cell_id": decision.cell_id,
            "session_id": decision.session_id,
            "category": decision.category,
            "urgency": decision.urgency,
        },
    )


@dataclass(frozen=True, slots=True)
class ResolutionResult:
    """The outcome of resolving one operator decision."""

    decision: OperatorDecision
    wake_id: str | None
    woke: bool
    next: OperatorDecision | None


class DecisionInbox:
    """Raise, list, and resolve operator decisions across every project."""

    def __init__(
        self,
        database: Database,
        *,
        decisions: OperatorDecisions,
        wakes: LeadTerminalWakes,
        events: EventStore | None = None,
        now: Callable[[], datetime] | None = None,
        continue_merger_event: Callable[[str, str], None] | None = None,
        abandon_rotation: Callable[[str, str], None] | None = None,
    ) -> None:
        self._database = database
        self._decisions = decisions
        self._wakes = wakes
        self._events = events
        self._now = now or (lambda: datetime.now(UTC))
        # INFRA-339 packet 1 (Sol correction 03f54358): the Merger-role
        # continuation this resolution hands the exact released work
        # back to, EXACTLY once -- see :meth:`resolve`'s docstring.
        # ``None`` (the default) keeps every existing caller and test
        # byte-compatible: the resolved decision no longer names the
        # event as pending (the CAS below already made that durable),
        # but nothing proactively nudges the ordinary release pass;
        # production wires the real one in ``merge_flow.py``.
        self._continue_merger_event = continue_merger_event
        # Correction e677d58a packet 4: the ``rotation_abandon_required``
        # notice's Approve option -- see :meth:`resolve`'s docstring.
        # ``None`` keeps every existing caller/test byte-compatible;
        # production wires the exact ``LeadRotation.abandon`` the
        # ``rotate-lead --abandon`` command itself runs, in ``cli.py``.
        self._abandon_rotation = abandon_rotation

    def raise_request(
        self, request: DecisionRequest
    ) -> tuple[OperatorDecision, bool]:
        """Raise one authority-worthy request into the global inbox.

        Agent-owned-category refusal and request_key dedup are both
        enforced by :meth:`OperatorDecisions.raise_request`; this only
        journals the raise when it actually created a new row.
        """

        decision, created = self._decisions.raise_request(request)
        if created and self._events is not None:
            with self._database.transaction() as connection:
                self._events.append(connection, raised_event(decision))
        return decision, created

    def list(self, project_key: str | None = None) -> list[OperatorDecision]:
        """Pending requests across every project, or one project.

        Ordered urgency ascending then oldest first -- the order an
        operator should work them in.
        """

        return self._decisions.inbox(project_key)

    def next(self, project_key: str | None = None) -> OperatorDecision | None:
        """The single highest-priority pending request, if any."""

        return self._decisions.next_pending(project_key)

    def count(self, project_key: str | None = None) -> int:
        """How many requests are presently pending."""

        return self._decisions.pending_count(project_key)

    def summary(self, decision: OperatorDecision) -> str:
        """One concise dashboard/chat line: issue, urgency, question."""

        urgency_word = _URGENCY_WORDS.get(decision.urgency, "normal")
        question = " ".join((decision.question or "").split())
        if len(question) > _SUMMARY_QUESTION_LIMIT:
            question = question[: _SUMMARY_QUESTION_LIMIT - 1].rstrip() + "…"
        return f"[{decision.issue_id}] ({urgency_word}) {question}"

    def resolve(
        self,
        decision_id: str,
        *,
        status: str,
        answer: str,
        source_message: str,
        next_action: str | None = None,
    ) -> ResolutionResult:
        """Resolve one decision, wake its exact lane once, and advance.

        Delegates the actual compare-and-swap to
        :meth:`OperatorDecisions.resolve`: a second call for the same
        decision id refuses there, before any wake is attempted, so no
        second wake is ever committed for one decision.

        INFRA-339 packet 1: for category ``"coordinator_action"`` the
        two requesting roles resume differently. A Builder request's
        ``(project_key, cell_id, session_id)`` IS its own dispatch
        lane, so the ordinary ``decision_resolved`` wake below is
        exactly right -- it both lifts ``pending_for_issue`` (so
        dispatch stops refusing ``awaiting_operator_decision``) and
        nudges that lane's live pane, if any, to resume once from
        ``next_action``. A Merger request's lane is the project's
        development cell/session used purely as CONTEXT (see
        :func:`~hermes_orchestrator.coordinator_actions.
        request_merger_coordinator_action`'s docstring) -- waking it
        would misdirect an unrelated development-lead turn -- so this
        commits a ``coordinator_action.resolved`` journal entry
        instead and otherwise touches no wake.

        INFRA-339 packet 1 (Sol correction 03f54358): the blocked turn
        named by ``work_ref`` (the exact wake/turn ``event_id``) is no
        longer left to some unbounded future sweep -- the CAS above
        (:meth:`OperatorDecisions.resolve`) is itself the exact-once
        gate: it raises :class:`~hermes_orchestrator.operator_decisions.
        DecisionRefused` for a duplicate resolve, an unknown decision
        id, or any decision no longer ``'pending'``, so control only
        ever reaches the ``continue_merger_event`` call below once, for
        the ONE decision that genuinely transitioned pending ->
        resolved. That callback, when wired, hands the release straight
        to the existing single continuation owner (production wires
        the Merger's own ordinary release pass -- ``MergerTurnService.
        recover_outstanding`` -- via ``merge_flow.
        merger_event_continuation``) for the EXACT ``(project_key,
        event_id)`` this decision named; a stale decision whose event
        already completed by some other path finds nothing left to
        release there and does nothing, and a foreign/duplicate
        resolution never reaches this line at all. This is best-effort
        -- any failure inside is swallowed, since the resolution itself
        is already durable either way, and the pre-existing sweep
        (recovery boundaries, maintenance ticks) remains the fallback
        that eventually reaches the same exact event if this proactive
        nudge is unwired or fails.

        Correction e677d58a packet 4: for category
        ``rotation_abandon_required`` (laneless -- see
        :data:`~hermes_orchestrator.operator_decisions.
        LANELESS_DECISION_CATEGORIES`), an ``"approved"`` answer is the
        operator's Approve on ``LeadRotation._raise_abandon_required``'s
        one option ("Approve: run `rotate-lead --cell ... --abandon
        --handoff ...`"). The exact handoff it names is recorded
        nowhere but ``request_key`` (``"rotation_abandon_required:
        <handoff_id>"``, see ``LeadRotation._abandon_required_key``),
        so this decodes it and calls the injected ``abandon_rotation``
        callback with ``(cell_id, handoff_id)`` -- production wires it
        to the SAME ``LeadRotation.abandon`` the ``rotate-lead
        --abandon`` command runs (``cli.py``). Best-effort, exactly like
        ``continue_merger_event`` above: the resolution itself is
        already durable either way, ``LeadRotation.abandon`` withdraws
        this very decision on success (so a resolved-and-then-abandoned
        row is never mistaken for still pending), and an operator who
        finds the notice still unactioned can always run the named
        command by hand. A ``"rejected"`` answer runs nothing -- the
        rotation stays held, exactly as today.
        """

        resolved = self._decisions.resolve(
            decision_id,
            status=status,
            answer=answer,
            source_message=source_message,
            next_action=next_action,
        )
        if resolved.category == "coordinator_action" and (
            resolved.requesting_role == "merger"
        ):
            self._journal_coordinator_action_resolved(resolved)
            if self._continue_merger_event is not None and resolved.paused_scope:
                with suppress(Exception):
                    self._continue_merger_event(
                        resolved.project_key, resolved.paused_scope
                    )
            return ResolutionResult(
                decision=resolved,
                wake_id=None,
                woke=False,
                next=self.next(),
            )
        if resolved.category == ROTATION_ABANDON_REQUIRED_CATEGORY:
            handoff_id = _rotation_abandon_handoff_id(resolved.request_key)
            if (
                resolved.status == "approved"
                and self._abandon_rotation is not None
                and handoff_id is not None
            ):
                with suppress(Exception):
                    self._abandon_rotation(resolved.cell_id, handoff_id)
            return ResolutionResult(
                decision=resolved,
                wake_id=None,
                woke=False,
                next=self.next(),
            )
        if resolved.category in _WAKELESS_DECISION_CATEGORIES:
            # INFRA-406 S3: a daemon-raised notice about the runtime's
            # own credential stores. Nobody is waiting on it, and its
            # cell/session name the maintenance tick rather than a live
            # turn, so there is no lane to wake -- resolving it is the
            # whole effect. INFRA-563 (e8be1591 packet 1a): the same for
            # a response-watchdog decision, which the watchdog consumes
            # itself.
            return ResolutionResult(
                decision=resolved, wake_id=None, woke=False, next=self.next()
            )
        wake, woke = self._commit_resolution_wake(resolved)
        return ResolutionResult(
            decision=resolved,
            wake_id=wake.wake_id,
            woke=woke,
            next=self.next(),
        )

    def _journal_coordinator_action_resolved(self, decision: OperatorDecision) -> None:
        """The Merger-role continuation's ONLY durable side effect here:
        an audit trail entry. Never touches the blocked turn/wake named
        by ``decision.paused_scope`` (the ``work_ref``) -- see
        :meth:`resolve`'s docstring for why that is deliberately left
        alone for the ordinary release pass.
        """

        if self._events is None:
            return
        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="coordinator_action.resolved",
                    aggregate_type="operator_decision",
                    aggregate_id=decision.decision_id,
                    correlation_id=decision.request_key,
                    payload={
                        "project_key": decision.project_key,
                        "issue_id": decision.issue_id,
                        "requesting_role": decision.requesting_role,
                        "status": decision.status,
                        "work_ref": decision.paused_scope,
                    },
                ),
            )

    def reconcile(self, project_key: str | None = None) -> int:
        """Re-commit any missing ``decision_resolved`` wake; idempotent.

        A resolved decision whose wake row already exists costs
        nothing here and commits nothing again -- both the pre-check
        and the underlying unique index make this safe to call as
        often as a repair sweep likes. Returns how many wakes this
        call actually committed.
        """

        placeholders = ",".join("?" for _ in _RESOLVED_STATUSES)
        if project_key is None:
            rows = self._database.execute(
                f"SELECT decision_id FROM operator_decisions "
                f"WHERE status IN ({placeholders}) "
                "ORDER BY recorded_at ASC, rowid ASC",
                _RESOLVED_STATUSES,
            ).fetchall()
        else:
            rows = self._database.execute(
                f"SELECT decision_id FROM operator_decisions "
                f"WHERE status IN ({placeholders}) AND project_key = ? "
                "ORDER BY recorded_at ASC, rowid ASC",
                (*_RESOLVED_STATUSES, project_key),
            ).fetchall()
        committed = 0
        for row in rows:
            decision = self._decisions.get(str(row["decision_id"]))
            # INFRA-339 packet 1: a resolved Merger-role
            # coordinator_action never had a decision_resolved wake
            # committed for it in the first place (see ``resolve``'s
            # docstring) -- there is nothing here to rebuild, and
            # committing one now would wake the wrong lane.
            if decision.category == "coordinator_action" and (
                decision.requesting_role == "merger"
            ):
                continue
            # INFRA-406 S3: same reason -- a laneless notice never had a
            # wake, and there is no lane to give one to. INFRA-563
            # (e8be1591 packet 1a): nor does a watchdog decision, incl.
            # every row the watchdog's own sweep withdrew.
            if decision.category in _WAKELESS_DECISION_CATEGORIES:
                continue
            _, woke = self._commit_resolution_wake(decision)
            if woke:
                committed += 1
        return committed

    def _commit_resolution_wake(
        self, decision: OperatorDecision
    ) -> tuple[TerminalWake, bool]:
        """Commit (or return) the one wake owed for a resolved decision.

        Correction e8be1591 packet 1(b): the new row carries every
        decision of the older still-``pending`` resolution wakes of the
        same ``(project_key, cell_id, session_id)`` in its reason, and
        those older rows are then CAS-superseded (one
        :data:`COALESCED_EVENT` each), so the seat holds one undelivered
        summary. Only ``pending`` rows fold: a ``signaled`` one already
        reached the pane. The new row is committed BEFORE any older one
        is superseded, so a refused commit (a decommissioned project)
        loses nothing; an older row that got signaled in between keeps
        its own delivery (its CAS misses), which only repeats a line.
        """

        already = self._existing_wake(decision)
        if already is not None:
            return already, False
        older = self._pending_resolution_wakes(decision)
        carried: list[str] = []
        for row in older:
            for decision_id in _carried_decision_ids(row):
                if decision_id in carried or decision_id == decision.decision_id:
                    continue
                # Critique S3: a pending wake left over for a wakeless
                # (watchdog/laneless) decision -- committed before packet
                # 1(a) -- is still superseded below, but nothing of it is
                # carried: it never owed the lead a line.
                if self._is_wakeless(decision_id):
                    continue
                carried.append(decision_id)
        wake = self._wakes.commit(
            TerminalWakeInput(
                project_key=decision.project_key,
                issue_id=decision.issue_id,
                cell_id=decision.cell_id,
                session_id=UUID(str(decision.session_id)),
                profile_alias=self._profile_alias(decision.cell_id),
                turn_key=f"decision:{decision.decision_id}",
                kind="decision_resolved",
                reason=self._resolution_reason(decision, carried),
            )
        )
        if older:
            self._supersede_coalesced(older, into=wake)
        return wake, True

    def _is_wakeless(self, decision_id: str) -> bool:
        try:
            carried = self._decisions.get(decision_id)
        except KeyError:
            return False
        return carried.category in _WAKELESS_DECISION_CATEGORIES

    def _resolution_reason(
        self, decision: OperatorDecision, carried: list[str]
    ) -> str:
        if not carried:
            return _resolution_line(decision)
        decisions: list[OperatorDecision] = []
        for decision_id in carried:
            with suppress(KeyError):
                decisions.append(self._decisions.get(decision_id))
        decisions.append(decision)
        return _coalesced_reason(decisions)

    def _pending_resolution_wakes(
        self, decision: OperatorDecision
    ) -> list[TerminalWake]:
        rows = self._database.execute(
            "SELECT wake_id FROM lead_terminal_wakes AS w WHERE project_key = ? "
            "AND cell_id = ? AND session_id = ? AND kind = 'decision_resolved' "
            "AND state = 'pending' AND turn_key != ? "
            f"AND {_unseen_wake_sql('w.wake_id')} "
            "ORDER BY created_at ASC, rowid ASC",
            (
                decision.project_key,
                decision.cell_id,
                str(decision.session_id),
                f"decision:{decision.decision_id}",
            ),
        ).fetchall()
        return [self._wakes.get(str(row["wake_id"])) for row in rows]

    def _supersede_coalesced(
        self, older: list[TerminalWake], *, into: TerminalWake
    ) -> None:
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            for row in older:
                cursor = connection.execute(
                    "UPDATE lead_terminal_wakes SET state = 'superseded' "
                    "WHERE wake_id = ? AND state = 'pending' "
                    f"AND {_unseen_wake_sql('lead_terminal_wakes.wake_id')}",
                    (row.wake_id,),
                )
                if cursor.rowcount != 1 or self._events is None:
                    continue
                self._events.append(
                    connection,
                    EventInput(
                        event_type=COALESCED_EVENT,
                        # One aggregate per lead_terminal_wakes row (N1).
                        aggregate_type="lead_wake",
                        aggregate_id=row.wake_id,
                        correlation_id=row.turn_key,
                        payload={
                            "project_key": row.project_key,
                            "cell_id": row.cell_id,
                            "session_id": row.session_id,
                            "kind": row.kind,
                            "turn_key": row.turn_key,
                            "coalesced_into": into.wake_id,
                            "at": stamp,
                        },
                    ),
                )

    def _existing_wake(self, decision: OperatorDecision) -> TerminalWake | None:
        row = self._database.execute(
            "SELECT wake_id FROM lead_terminal_wakes WHERE project_key = ? "
            "AND cell_id = ? AND session_id = ? AND turn_key = ? AND kind = ?",
            (
                decision.project_key,
                decision.cell_id,
                str(decision.session_id),
                f"decision:{decision.decision_id}",
                "decision_resolved",
            ),
        ).fetchone()
        return None if row is None else self._wakes.get(str(row["wake_id"]))

    def _profile_alias(self, cell_id: str) -> str:
        row = self._database.execute(
            "SELECT profile_alias FROM project_cells WHERE cell_id = ?",
            (cell_id,),
        ).fetchone()
        if row is None or row["profile_alias"] is None:
            return ""
        return str(row["profile_alias"])


def _coalesced_reason(decisions: list[OperatorDecision]) -> str:
    """``N decisions resolved [ids]: line; line`` with every answer in
    full (critique M1). Past :data:`_COALESCED_REASON_LIMIT` the oldest
    whole lines are dropped -- never the newest, never part of one -- and
    named: ``K earlier resolutions: see decision ids a,b``. The bracketed
    id list always names every carried decision, so a later fold still
    carries the dropped ones by id."""

    ids = ",".join(item.decision_id for item in decisions)
    head = f"{len(decisions)} decisions resolved [{ids}]: "
    lines = [_resolution_line(item) for item in decisions]
    dropped: list[str] = []

    def render() -> str:
        note = (
            f"{len(dropped)} earlier resolutions: see decision ids "
            f"{','.join(dropped)}; "
            if dropped
            else ""
        )
        return head + note + "; ".join(lines)

    while len(lines) > 1 and len(render()) > _COALESCED_REASON_LIMIT:
        lines.pop(0)
        dropped.append(decisions[len(dropped)].decision_id)
    return render()


def _unseen_wake_sql(wake_id: str) -> str:
    """Critique S1: ``pending`` is not "unseen". A resolution wake that
    lead intake has already claimed/offered/delivered to the pane
    (``lead_intake_deliveries``, ``packet_id = wake_id``) or the channel
    hub has published (``channel_events``) is never folded -- its lead
    may already be reading it. ``wake_id`` is the SQL column expression."""

    return (
        "NOT EXISTS (SELECT 1 FROM lead_intake_deliveries AS d "
        f"WHERE d.kind = 'HERMES_WORK_READY' AND d.packet_id = {wake_id} "
        "AND d.state != 'superseded') "
        "AND NOT EXISTS (SELECT 1 FROM channel_events AS c "
        f"WHERE c.kind = 'HERMES_WORK_READY' AND c.packet_id = {wake_id} "
        "AND c.state IN ('published', 'acked'))"
    )


def _resolution_line(decision: OperatorDecision) -> str:
    """One decision's resolution sentence -- the whole reason of an
    uncoalesced wake, byte-identical to the pre-INFRA-563 shape. The
    answer is never cut (critique M1)."""

    answer = decision.answer or ""
    next_action = decision.next_action or "resume"
    return (
        f"decision {decision.decision_id} resolved {decision.status}: "
        f"{answer} (next: {next_action})"
    )


def _carried_decision_ids(wake: TerminalWake) -> list[str]:
    """The decision ids a pending resolution wake carries, oldest first:
    the ones its coalesced reason lists, else its own turn key's."""

    match = _COALESCED_PREFIX.match(wake.reason)
    if match is not None:
        return [item for item in match.group(2).split(",") if item]
    return [wake.turn_key.removeprefix("decision:")]
