"""Durable operator decisions as enforceable orchestration state.

INFRA-190: an architectural choice awaiting the operator is not a
transcript nuance — it is durable state. While a decision is pending
for an issue, implementation dispatch and candidate publication are
blocked. Resolution requires an explicit, nonempty, schema-valid
application command naming the exact pending decision id; a blank
message, hook firing, transcript replay, system event, or model
assertion mutates nothing (the observed false-approval inference is a
regression test). A recorded receipt imports idempotently with its
exact SHA-256 bound.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from hermes_orchestrator.db import Database

_STATUSES = ("approved", "rejected")

_REQUIRED_RECEIPT_FIELDS = (
    "decision_id",
    "issue_id",
    "project_key",
    "cell_id",
    "session_id",
    "actor",
    "choice",
    "status",
    "recorded_at",
    "source_message",
)

#: Urgency scale for the global operator-decision inbox. Lower sorts
#: first: a critical question is worked before a normal one even if it
#: was raised later.
URGENCY_CRITICAL = 0
URGENCY_HIGH = 1
URGENCY_NORMAL = 2
URGENCY_LOW = 3

#: INFRA-224: routine, reversible implementation choices an agent must
#: make on its own -- these can never enter the operator inbox. Their
#: presence on a DecisionRequest.category always refuses raise_request
#: with zero mutation, regardless of how the request is otherwise
#: shaped.
AGENT_OWNED_CATEGORIES = frozenset(
    {
        "lead_vs_child_routing",
        "retry_or_resume",
        "focused_test_selection",
        "small_fix",
        "branch_alignment",
    }
)


#: INFRA-402: decision categories that are INFORMATIONAL ONLY -- a
#: pending row of one of these never makes dispatch, activation,
#: targeting or the runnable ranking refuse. The response watchdog's
#: ``uncertain`` outcome is the one member: it is raised against a
#: lead that merely has not acknowledged a delivery yet (a Claude lead
#: only reads wakes when its turn ends, so a long turn with children
#: looks like silence), and holding that lead's issue on it stalled
#: real work (2026-09-20). The decision still appears in the inbox and
#: still re-arms the watchdog when resolved; it just gates nothing.
#: INFRA-421 adds ``lead_binding_lost``: a lead whose pane binding could
#: not be re-proven is still running; the question (relaunch it?) must
#: never hold that lead's own work while it waits.
#: INFRA-406 S3 adds ``credential_identity_duplicate``: the passive
#: notice that two aliases' stores resolve to one account
#: (``identity_notice.py``). Sharing a subscription across lanes is
#: permitted, so it is a notice, never a refusal, and it must never
#: hold dispatch, candidate submit or a launch.
#: INFRA-456 adds ``credential_identity_changed``: the passive notice
#: that one alias's stored login changed account with no deliberate
#: login behind it (``stored_login_drift.py``) -- a notice, never a gate.
#: Correction 1b6bfb08 packet 5 adds ``stray_report``: the daily
#: stray-inventory notice (``stray_report.py``) -- it names no real
#: issue (``issue_id`` is a fixed ``"stray-report"`` coordinate), and
#: report-only can never hold dispatch, candidate submit or a launch.
#: INFRA-579 adds ``rotation_abandon_required``: the notice that a lead
#: rotation spent its bounded replacement relaunch and now holds the
#: rotation queue head until the operator runs ``rotate-lead --abandon``.
#: Its ``issue_id`` is the fixed ``"lead-rotation:<project>"`` coordinate,
#: and the rotation itself is the hold, so the notice never gates.
#: Every other category gates exactly as before.
ROTATION_ABANDON_REQUIRED_CATEGORY = "rotation_abandon_required"
#: INFRA-613 adds ``activation_ambiguous``: the notice that a merge's
#: runtime activation settled ``ambiguous`` (``activation_notice.py``).
#: Its ``issue_id`` is the fixed ``"activate:<merge_sha>"`` coordinate;
#: it is informational (the operator re-attempts), so it never gates.
ACTIVATION_AMBIGUOUS_CATEGORY = "activation_ambiguous"

NON_GATING_DECISION_CATEGORIES = frozenset(
    {
        "response_watchdog_uncertain",
        "lead_binding_lost",
        "credential_identity_duplicate",
        "credential_identity_changed",
        "stray_report",
        ROTATION_ABANDON_REQUIRED_CATEGORY,
        ACTIVATION_AMBIGUOUS_CATEGORY,
    }
)

#: INFRA-563: every category the response watchdog raises. Each such
#: decision is bound to one seat (cell + session), one best-effort
#: issue and one condition (``response_watchdog.condition_request_key``)
#: and is consumed ONLY by ``ResponseWatchdog.rearm_after_decision``,
#: which refuses once the delivery is acknowledged or the seat moved.
#: When its condition clears (every message it held is acknowledged,
#: the session is replaced or ended, or the issue is terminal) the
#: watchdog's own tick withdraws it through :meth:`OperatorDecisions.
#: withdraw_request_in` -- the one harness self-answer -- because no
#: operator answer could still do anything useful. Gating members are
#: included on purpose: a moot gating row would otherwise hold its
#: issue forever.
RESPONSE_WATCHDOG_DECISION_CATEGORIES = frozenset(
    {
        "response_watchdog_uncertain",
        "response_watchdog_login_expired",
        "response_watchdog_destination_refused",
        "response_watchdog_identity_unverified",
    }
)

#: INFRA-563 (critique M1/N1/S5): the watchdog categories that are about
#: the SEAT (cell + session), not about a piece of work -- a logged-out
#: seat, a refused switch destination, an unverified account identity.
#: The ``issue_id`` such a row carries is only the seat's newest
#: assignment (``ResponseWatchdog._best_effort_issue_id``), so it is not
#: part of the condition key, the issue being terminal never settles it,
#: and ``explain``/``board`` show it on the seat line, never as a blocker
#: of that issue.
SEAT_SCOPED_WATCHDOG_DECISION_CATEGORIES = frozenset(
    {
        "response_watchdog_login_expired",
        "response_watchdog_destination_refused",
        "response_watchdog_identity_unverified",
    }
)

#: The categories the harness may withdraw itself through
#: :meth:`OperatorDecisions.withdraw_request_in` (the watchdog's
#: condition-checked sweep): the informational ones, plus the response
#: watchdog's own self-settling ones above. The public
#: :meth:`OperatorDecisions.withdraw_request` stays on
#: :data:`NON_GATING_DECISION_CATEGORIES` (correction e8be1591 packet 4).
HARNESS_WITHDRAWABLE_CATEGORIES = (
    NON_GATING_DECISION_CATEGORIES | RESPONSE_WATCHDOG_DECISION_CATEGORIES
)

#: INFRA-406 S3: categories the DAEMON raises about the runtime's own
#: state rather than about a piece of work. They carry no waiting lane
#: -- their ``cell_id``/``session_id`` name the maintenance tick, not a
#: live turn -- so resolving one wakes nothing, exactly as a Merger
#: coordinator action's resolution wakes nothing (INFRA-339). Correction
#: 1b6bfb08 packet 5 adds ``stray_report`` for the same reason, and
#: INFRA-579 ``rotation_abandon_required``: its answer is the operator
#: running ``rotate-lead --abandon`` (which withdraws it), never a turn.
#: INFRA-592 adds ``lost_work_suspected``: startup reconciliation raises
#: it (no lane behind it), and unlike the others it GATES its issue -- it
#: is the per-issue hold for a vanished checkout, cleared by
#: ``worktree-restore``.
LANELESS_DECISION_CATEGORIES = frozenset(
    {
        "credential_identity_duplicate",
        "credential_identity_changed",
        "stray_report",
        ROTATION_ABANDON_REQUIRED_CATEGORY,
        "lost_work_suspected",
        ACTIVATION_AMBIGUOUS_CATEGORY,
    }
)

#: INFRA-604: a seat's product question (``decision request``). It gates
#: like any other category, and while pending it parks the issue's graph
#: node ``awaiting decision <id>`` (``project_work_graph.build_graph``).
PRODUCT_DECISION_CATEGORY = "product_decision"

#: The ONE SQL predicate every work gate uses to ask "is this
#: ``operator_decisions`` row a pending decision that holds work?".
#: A NULL category (rows older than migration 0061, imported receipts)
#: gates, exactly as before. The literal set is code-owned, never
#: caller input, so it is inlined rather than bound.
GATING_PENDING_DECISION_SQL = (
    "status = 'pending' AND (category IS NULL OR category NOT IN ("
    + ", ".join(f"'{name}'" for name in sorted(NON_GATING_DECISION_CATEGORIES))
    + "))"
)


def issue_has_gating_pending_decision(
    connection: sqlite3.Connection | Database, issue_id: str
) -> bool:
    """Whether ``issue_id`` is held by a pending operator decision.

    A pure read, safe on any open connection (including a gate's own
    in-progress transaction) or a plain :class:`Database`. Pending
    decisions in :data:`NON_GATING_DECISION_CATEGORIES` never count.
    """

    row = connection.execute(
        "SELECT 1 FROM operator_decisions WHERE issue_id = ? AND "
        + GATING_PENDING_DECISION_SQL
        + " LIMIT 1",
        (issue_id,),
    ).fetchone()
    return row is not None


class DecisionRefused(RuntimeError):
    """The command may not resolve any decision; nothing changed.

    ``code`` (INFRA-604) is the registered refusal code when the refusal
    has one (``refusals.code_of`` reads it); ``None`` otherwise."""

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class DecisionOption:
    """One choice offered to the operator, with its tradeoffs."""

    label: str
    tradeoffs: str


@dataclass(frozen=True, slots=True)
class DecisionRequest:
    """An agent's request for an operator's authority-worthy decision.

    Carries the full context an operator needs to decide without
    reopening a session: the question, why it exceeds agent authority,
    the facts and options on the table, a recommendation, and what is
    paused while the operator decides.
    """

    issue_id: str
    project_key: str
    cell_id: str
    session_id: str
    requesting_role: str
    question: str
    authority_reason: str
    facts: tuple[str, ...]
    options: tuple[DecisionOption, ...]
    recommendation: str
    delay_impact: str
    paused_scope: str
    urgency: int = URGENCY_NORMAL
    category: str = "authority"
    request_key: str | None = None

    def derive_request_key(self) -> str:
        """A deterministic dedup key for this request.

        Two raises for the same project, issue, and category that ask
        the same question (modulo whitespace and case) collide on
        this key, so raise_request treats the second as the same
        outstanding request rather than a new one.
        """

        normalized_question = " ".join(self.question.split()).lower()
        digest_input = "\x1f".join(
            (self.project_key, self.issue_id, self.category, normalized_question)
        )
        return hashlib.sha256(digest_input.encode("utf-8")).hexdigest()

    def effective_request_key(self) -> str:
        """The request_key to dedup on: explicit if given, else derived."""

        return self.request_key or self.derive_request_key()


@dataclass(frozen=True, slots=True)
class OperatorDecision:
    decision_id: str
    issue_id: str
    project_key: str
    cell_id: str
    session_id: str
    actor: str
    choice: str
    status: str
    receipt_sha256: str | None
    source_message: str | None
    recorded_at: str
    applied_at: str | None
    question: str | None = None
    authority_reason: str | None = None
    requesting_role: str | None = None
    facts: tuple[str, ...] = field(default_factory=tuple)
    options: tuple[DecisionOption, ...] = field(default_factory=tuple)
    recommendation: str | None = None
    delay_impact: str | None = None
    paused_scope: str | None = None
    urgency: int = URGENCY_NORMAL
    request_key: str | None = None
    category: str | None = None
    answer: str | None = None
    next_action: str | None = None


class OperatorDecisions:
    """Append-only decision records with one enforced transition."""

    def __init__(
        self,
        database: Database,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._now = now or (lambda: datetime.now(UTC))

    def record_pending(
        self,
        *,
        decision_id: str,
        issue_id: str,
        project_key: str,
        cell_id: str,
        session_id: str,
        choice: str,
    ) -> OperatorDecision:
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            connection.execute(
                "INSERT INTO operator_decisions("
                "decision_id, issue_id, project_key, cell_id, "
                "session_id, actor, choice, status, recorded_at"
                ") VALUES (?, ?, ?, ?, ?, 'operator', ?, 'pending', ?)",
                (
                    decision_id,
                    issue_id,
                    project_key,
                    cell_id,
                    session_id,
                    choice,
                    stamp,
                ),
            )
        return self.get(decision_id)

    def apply(
        self,
        *,
        decision_id: str,
        status: str,
        source_message: str,
        actor: str = "operator",
    ) -> OperatorDecision:
        """Resolve one exact pending decision, or refuse untouched.

        The command must be affirmatively formed: a real decision id,
        an explicit approved/rejected status, a nonempty operator
        message, and the operator actor. Anything less — notably the
        blank inbound event observed live — refuses with zero
        mutation.
        """

        _require_operator(actor)
        return self._resolve_pending(
            decision_id=decision_id,
            status=status,
            source_message=source_message,
            actor=actor,
        )

    def resolve(
        self,
        decision_id: str,
        *,
        status: str,
        answer: str,
        source_message: str,
        next_action: str | None = None,
        actor: str = "operator",
    ) -> OperatorDecision:
        """Resolve one exact pending inbox request, recording the answer.

        Reuses apply()'s compare-and-swap discipline unchanged --
        pending only, exactly once, operator actor only, fail-closed
        on any blank -- and additionally stores the operator's answer
        and next action in the same UPDATE.
        """

        _require_operator(actor)
        if not str(answer).strip():
            raise DecisionRefused("a blank answer can never resolve a decision")
        return self._resolve_pending(
            decision_id=decision_id,
            status=status,
            source_message=source_message,
            actor=actor,
            answer=answer,
            next_action=next_action,
        )

    def resolve_in(
        self,
        connection: sqlite3.Connection,
        decision_id: str,
        *,
        status: str,
        answer: str,
        source_message: str,
        next_action: str | None = None,
        actor: str = "operator",
    ) -> None:
        """:meth:`resolve` on the CALLER's open transaction -- the same
        validation and the same pending-only compare-and-swap, so the
        resolution commits or rolls back together with the durable
        change that made it true (INFRA-393: an operator's
        ``reviewer-seat bind|rotate`` that cures the ``seat_unbound``
        blocker a Merger coordinator action was filed for). Raises
        :class:`DecisionRefused` with zero writes exactly as
        :meth:`resolve` does; the caller re-reads the row after its
        commit when it needs it.

        INFRA-563 (critique S1): ``actor`` may also be ``"harness"`` for
        a cure the harness itself proved (an automatic binding renewal);
        the row's ``actor`` is then stamped ``harness`` so no reader
        mistakes it for the operator's word. :meth:`apply` and
        :meth:`resolve` stay operator-only.
        """

        if not str(answer).strip():
            raise DecisionRefused("a blank answer can never resolve a decision")
        self._resolve_pending_in(
            connection,
            decision_id=decision_id,
            status=status,
            source_message=source_message,
            actor=actor,
            answer=answer,
            next_action=next_action,
        )

    def _resolve_pending(
        self,
        *,
        decision_id: str,
        status: str,
        source_message: str,
        actor: str,
        answer: str | None = None,
        next_action: str | None = None,
    ) -> OperatorDecision:
        with self._database.transaction() as connection:
            self._resolve_pending_in(
                connection,
                decision_id=decision_id,
                status=status,
                source_message=source_message,
                actor=actor,
                answer=answer,
                next_action=next_action,
            )
        return self.get(decision_id)

    def _resolve_pending_in(
        self,
        connection: sqlite3.Connection,
        *,
        decision_id: str,
        status: str,
        source_message: str,
        actor: str,
        answer: str | None = None,
        next_action: str | None = None,
    ) -> None:
        if not str(decision_id).strip():
            raise DecisionRefused(
                "a decision command requires the exact pending decision id"
            )
        if status not in _STATUSES:
            raise DecisionRefused(
                "a decision command must state approved or rejected explicitly"
            )
        if not str(source_message).strip():
            raise DecisionRefused("a blank message can never resolve a decision")
        if actor not in ("operator", "harness"):
            raise DecisionRefused("only the operator may resolve an operator decision")
        stamp = self._now().isoformat()
        cursor = connection.execute(
            "UPDATE operator_decisions SET status = ?, "
            "source_message = ?, applied_at = ?, answer = ?, next_action = ?, "
            "actor = CASE WHEN ? = 'harness' THEN 'harness' ELSE actor END "
            "WHERE decision_id = ? AND status = 'pending'",
            (status, source_message, stamp, answer, next_action, actor, decision_id),
        )
        if cursor.rowcount != 1:
            raise DecisionRefused(
                "no pending decision carries this id; nothing changed",
                code="decision_not_pending",
            )

    def raise_request_in(
        self, connection: sqlite3.Connection, request: DecisionRequest
    ) -> tuple[OperatorDecision, bool]:
        """The full body of :meth:`raise_request`, on an already-open
        connection.

        INFRA-339: callers that must record this request atomically
        with other durable effects in the SAME transaction (e.g.
        ``coordinator_actions.request_coordinator_action_in``, which
        also commits a notification wake and journals a requested
        event alongside this row) use this directly instead of
        nesting a second ``BEGIN IMMEDIATE`` through
        :meth:`raise_request`'s own wrapper. Raises
        ``sqlite3.IntegrityError`` on a concurrent duplicate insert
        racing on the partial unique index -- :meth:`raise_request`
        (and any other caller invoking this on its own transaction)
        is responsible for retrying after that transaction rolls back;
        this method itself never catches it, since it does not own
        the transaction's rollback here.
        """

        if request.category in AGENT_OWNED_CATEGORIES:
            raise DecisionRefused(
                f"{request.category} is an agent-owned routine choice; "
                "it may not enter the operator inbox"
            )
        required = {
            "question": request.question,
            "authority_reason": request.authority_reason,
            "requesting_role": request.requesting_role,
            "recommendation": request.recommendation,
            "delay_impact": request.delay_impact,
            "paused_scope": request.paused_scope,
        }
        missing = [name for name, value in required.items() if not str(value).strip()]
        if missing:
            raise DecisionRefused(
                "an operator decision request requires: " + ", ".join(missing)
            )
        if not request.options:
            raise DecisionRefused(
                "an operator decision request requires at least one option"
            )

        request_key = request.effective_request_key()
        existing = self._pending_by_request_key(request_key)
        if existing is not None:
            return existing, False

        decision_id = str(uuid.uuid4())
        stamp = self._now().isoformat()
        facts_json = json.dumps(list(request.facts))
        options_json = _options_json(request.options)
        connection.execute(
            "INSERT INTO operator_decisions("
            "decision_id, issue_id, project_key, cell_id, session_id, "
            "actor, choice, status, recorded_at, question, "
            "authority_reason, requesting_role, facts_json, "
            "options_json, recommendation, delay_impact, paused_scope, "
            "urgency, request_key, category"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, "
            "?, ?, ?, ?, ?, ?, ?)",
            (
                decision_id,
                request.issue_id,
                request.project_key,
                request.cell_id,
                request.session_id,
                request.requesting_role,
                request.recommendation,
                stamp,
                request.question,
                request.authority_reason,
                request.requesting_role,
                facts_json,
                options_json,
                request.recommendation,
                request.delay_impact,
                request.paused_scope,
                request.urgency,
                request_key,
                request.category,
            ),
        )
        return self.get(decision_id), True

    def refresh_pending_request_in(
        self,
        connection: sqlite3.Connection,
        *,
        decision_id: str,
        facts: tuple[str, ...],
        options: tuple[DecisionOption, ...],
    ) -> bool:
        """INFRA-563 (critique S4): rewrite the ``facts`` and ``options``
        of one still-PENDING request on the caller's transaction, so a
        request that :meth:`raise_request_in` deduplicated several
        raises onto describes everything its answer will apply to.

        The only columns touched are ``facts_json`` and
        ``options_json``; the question, key, category and status are
        never changed. Compare-and-set on ``status = 'pending'``:
        returns ``False`` with zero writes when the row already left
        pending (an answered request is never rewritten). Refuses a
        request with no options, like :meth:`raise_request_in`.
        """

        if not options:
            raise DecisionRefused(
                "an operator decision request requires at least one option"
            )
        cursor = connection.execute(
            "UPDATE operator_decisions SET facts_json = ?, options_json = ? "
            "WHERE decision_id = ? AND status = 'pending'",
            (json.dumps(list(facts)), _options_json(options), decision_id),
        )
        return cursor.rowcount == 1

    def raise_request(self, request: DecisionRequest) -> tuple[OperatorDecision, bool]:
        """Raise an operator-authority request into the global inbox.

        Refuses with zero mutation when the category is agent-owned
        (a routine reversible implementation choice must never reach
        the operator) or when any required field is blank. Dedupes by
        request_key: a pending row already carrying the same key is
        returned unchanged with ``created=False`` instead of a second
        row being inserted -- including under a concurrent duplicate
        insert racing on the partial unique index. A thin wrapper
        around :meth:`raise_request_in`, opening its own transaction.
        """

        request_key = request.effective_request_key()
        try:
            with self._database.transaction() as connection:
                return self.raise_request_in(connection, request)
        except sqlite3.IntegrityError:
            existing = self._pending_by_request_key(request_key)
            if existing is not None:
                return existing, False
            raise

    def inbox(self, project_key: str | None = None) -> list[OperatorDecision]:
        """Pending requests across all projects, or one project.

        Ordered urgency ascending, then oldest first -- the order an
        operator should work them in.
        """

        if project_key is None:
            rows = self._database.execute(
                "SELECT * FROM operator_decisions WHERE status = 'pending' "
                "ORDER BY urgency ASC, recorded_at ASC, rowid ASC"
            ).fetchall()
        else:
            rows = self._database.execute(
                "SELECT * FROM operator_decisions "
                "WHERE status = 'pending' AND project_key = ? "
                "ORDER BY urgency ASC, recorded_at ASC, rowid ASC",
                (project_key,),
            ).fetchall()
        return [_row_to_decision(row) for row in rows]

    def next_pending(self, project_key: str | None = None) -> OperatorDecision | None:
        """The single highest-priority pending request, if any."""

        inbox = self.inbox(project_key)
        return inbox[0] if inbox else None

    def pending_count(self, project_key: str | None = None) -> int:
        """How many requests are presently pending."""

        if project_key is None:
            value = self._database.scalar(
                "SELECT COUNT(*) FROM operator_decisions WHERE status = 'pending'"
            )
        else:
            value = self._database.scalar(
                "SELECT COUNT(*) FROM operator_decisions "
                "WHERE status = 'pending' AND project_key = ?",
                (project_key,),
            )
        return int(value)  # type: ignore[arg-type]

    def withdraw_request(
        self, *, request_key: str, category: str, answer: str
    ) -> OperatorDecision | None:
        """Withdraw one pending NON-GATING request the harness raised
        and has since proven moot. ``None`` when nothing is pending
        under this key.

        INFRA-421 correction a3492c1f (packet 3c): the
        ``lead_binding_lost`` question stayed ``pending`` forever after
        the heal rebound the lead -- its own facts told the operator to
        reject it, a chore the harness can prove is unnecessary. This
        is the ONE way the harness may answer itself and it is
        deliberately narrow: the exact request key, pending only, a
        category in :data:`NON_GATING_DECISION_CATEGORIES` only (an
        authority question is NEVER self-answered; INFRA-563 correction
        e8be1591 packet 4: the response watchdog's own gating categories
        are admitted by :meth:`withdraw_request_in` alone, which only the
        condition-checked sweep calls -- never by this public entry
        point), recorded as
        ``rejected`` -- the answer the request already recommended --
        with actor ``harness`` and the reason as its answer, so no
        reader can mistake it for the operator's own word.
        """

        _validate_withdrawal(
            category, answer, allowed=NON_GATING_DECISION_CATEGORIES
        )
        pending = self._pending_by_request_key(request_key)
        if pending is None:
            return None
        with self._database.transaction() as connection:
            self.withdraw_request_in(
                connection,
                decision_id=pending.decision_id,
                category=category,
                answer=answer,
            )
        return self.get(pending.decision_id)

    def withdraw_request_in(
        self,
        connection: sqlite3.Connection,
        *,
        decision_id: str,
        category: str,
        answer: str,
    ) -> bool:
        """:meth:`withdraw_request` on the CALLER's open transaction, by
        exact decision id (INFRA-563: the response watchdog's
        auto-resolve sweep withdraws a moot decision atomically with its
        ``operator_decision.auto_resolved`` receipt).

        The same narrow shape: a category in
        :data:`HARNESS_WITHDRAWABLE_CATEGORIES` only, a nonblank answer,
        and one compare-and-set ``pending -> rejected`` stamped actor
        ``harness``. Returns ``True`` when this call moved the row and
        ``False`` when it was no longer pending (a competing resolve --
        the operator's or another sweep's -- landed first; zero writes).
        Raises :class:`DecisionRefused` with zero writes on a refused
        category or a blank answer.
        """

        _validate_withdrawal(
            category, answer, allowed=HARNESS_WITHDRAWABLE_CATEGORIES
        )
        stamp = self._now().isoformat()
        cursor = connection.execute(
            "UPDATE operator_decisions SET status = 'rejected', "
            "actor = 'harness', source_message = ?, answer = ?, "
            "applied_at = ? WHERE decision_id = ? AND status = 'pending' "
            "AND category = ?",
            (answer, answer, stamp, decision_id, category),
        )
        return cursor.rowcount == 1

    def _pending_by_request_key(self, request_key: str) -> OperatorDecision | None:
        row = self._database.execute(
            "SELECT * FROM operator_decisions "
            "WHERE request_key = ? AND status = 'pending'",
            (request_key,),
        ).fetchone()
        return None if row is None else _row_to_decision(row)

    def pending_by_request_key(self, request_key: str) -> OperatorDecision | None:
        """The pending decision under ``request_key``, if any.

        INFRA-592: startup reconciliation needs to find a hold it may
        have raised on an earlier, less certain pass so it can resolve
        it once the checkout is proven fine again -- the same lookup
        :meth:`raise_request` and :meth:`withdraw_request` already use
        internally, exposed here for that read-then-resolve-in-the-same-
        transaction sequence.
        """

        return self._pending_by_request_key(request_key)

    def import_receipt(self, receipt: dict, *, receipt_sha256: str) -> OperatorDecision:
        """Import one recorded operator receipt, idempotently.

        The receipt must carry every identity field, a nonempty
        operator source message, and an explicit approved/rejected
        status. A receipt already imported with the same SHA-256 is a
        no-op returning the existing row; a conflicting existing row
        refuses.
        """

        missing = [
            field
            for field in _REQUIRED_RECEIPT_FIELDS
            if not str(receipt.get(field, "")).strip()
        ]
        if missing:
            raise DecisionRefused(
                "the receipt is missing required fields: " + ", ".join(missing)
            )
        if receipt["actor"] != "operator":
            raise DecisionRefused("only an operator receipt may be imported")
        if receipt["status"] not in _STATUSES:
            raise DecisionRefused("the receipt must record approved or rejected")
        decision_id = str(receipt["decision_id"])
        existing = self._find(decision_id)
        if existing is not None:
            if existing.receipt_sha256 == receipt_sha256:
                return existing
            raise DecisionRefused("a different record already carries this decision id")
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            connection.execute(
                "INSERT INTO operator_decisions("
                "decision_id, issue_id, project_key, cell_id, "
                "session_id, actor, choice, status, receipt_sha256, "
                "source_message, recorded_at, applied_at"
                ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    decision_id,
                    str(receipt["issue_id"]),
                    str(receipt["project_key"]),
                    str(receipt["cell_id"]),
                    str(receipt["session_id"]),
                    "operator",
                    str(receipt["choice"]),
                    str(receipt["status"]),
                    receipt_sha256,
                    str(receipt["source_message"]),
                    str(receipt["recorded_at"]),
                    stamp,
                ),
            )
        return self.get(decision_id)

    def pending_for_issue(self, issue_id: str) -> tuple[OperatorDecision, ...]:
        rows = self._database.execute(
            "SELECT * FROM operator_decisions "
            "WHERE issue_id = ? AND status = 'pending' "
            "ORDER BY recorded_at ASC, rowid ASC",
            (issue_id,),
        ).fetchall()
        return tuple(_row_to_decision(row) for row in rows)

    def gating_pending_for_issue(self, issue_id: str) -> tuple[OperatorDecision, ...]:
        """The pending decisions that HOLD work on ``issue_id``.

        INFRA-402: every gate that asks "is this issue held by the
        operator?" (dispatch, candidate publication, the idle-boundary
        refill, the dashboard's hold label) reads this, built on the one
        shared :data:`GATING_PENDING_DECISION_SQL`. Informational rows
        stay visible through :meth:`pending_for_issue` and the inbox.
        """

        rows = self._database.execute(
            "SELECT * FROM operator_decisions WHERE issue_id = ? AND "
            + GATING_PENDING_DECISION_SQL
            + " ORDER BY recorded_at ASC, rowid ASC",
            (issue_id,),
        ).fetchall()
        return tuple(_row_to_decision(row) for row in rows)

    def get(self, decision_id: str) -> OperatorDecision:
        decision = self._find(decision_id)
        if decision is None:
            raise KeyError(decision_id)
        return decision

    def _find(self, decision_id: str) -> OperatorDecision | None:
        row = self._database.execute(
            "SELECT * FROM operator_decisions WHERE decision_id = ?",
            (decision_id,),
        ).fetchone()
        return None if row is None else _row_to_decision(row)


def _options_json(options: tuple[DecisionOption, ...]) -> str:
    return json.dumps(
        [{"label": option.label, "tradeoffs": option.tradeoffs} for option in options]
    )


def _require_operator(actor: str) -> None:
    if actor != "operator":
        raise DecisionRefused("only the operator may resolve an operator decision")


def _validate_withdrawal(
    category: str, answer: str, *, allowed: frozenset[str]
) -> None:
    if category not in allowed:
        raise DecisionRefused(
            "only a non-gating request may be withdrawn by the harness"
            if allowed is NON_GATING_DECISION_CATEGORIES
            else "only a non-gating or self-settling watchdog request may "
            "be withdrawn by the harness"
        )
    if not str(answer).strip():
        raise DecisionRefused("a blank answer can never resolve a decision")


def _row_to_decision(row: object) -> OperatorDecision:
    def text(key: str) -> str:
        return str(row[key])  # type: ignore[index]

    def optional(key: str) -> str | None:
        value = row[key]  # type: ignore[index]
        return None if value is None else str(value)

    def json_list(key: str) -> list[object]:
        raw = row[key]  # type: ignore[index]
        return [] if not raw else json.loads(raw)

    facts = tuple(str(item) for item in json_list("facts_json"))
    options = tuple(
        DecisionOption(label=str(item["label"]), tradeoffs=str(item["tradeoffs"]))
        for item in json_list("options_json")
    )
    urgency_value = row["urgency"]  # type: ignore[index]
    urgency = URGENCY_NORMAL if urgency_value is None else int(urgency_value)

    return OperatorDecision(
        decision_id=text("decision_id"),
        issue_id=text("issue_id"),
        project_key=text("project_key"),
        cell_id=text("cell_id"),
        session_id=text("session_id"),
        actor=text("actor"),
        choice=text("choice"),
        status=text("status"),
        receipt_sha256=optional("receipt_sha256"),
        source_message=optional("source_message"),
        recorded_at=text("recorded_at"),
        applied_at=optional("applied_at"),
        question=optional("question"),
        authority_reason=optional("authority_reason"),
        requesting_role=optional("requesting_role"),
        facts=facts,
        options=options,
        recommendation=optional("recommendation"),
        delay_impact=optional("delay_impact"),
        paused_scope=optional("paused_scope"),
        urgency=urgency,
        request_key=optional("request_key"),
        category=optional("category"),
        answer=optional("answer"),
        next_action=optional("next_action"),
    )
