"""A seat's product decision request (INFRA-604).

A Builder that reaches a product question it may not answer itself
(1ALL-3697: "which of two checkout flows ships?") used to park the issue
by hand: an "Operator decision needed" Linear comment and a silent
stop. Nothing recorded the hold, the graph kept the issue dispatchable,
and the Coordinator learned of it only if someone read Linear.

:func:`request_product_decision` is the one operation behind the seat
command ``decision request``. It extends what exists and adds no table
and no wake mechanism:

* the decision is an ordinary ``operator_decisions`` row, category
  :data:`~hermes_orchestrator.operator_decisions.PRODUCT_DECISION_CATEGORY`,
  deduplicated by the existing pending ``request_key`` index (project,
  issue, category, question);
* the park is derived: while that row is pending the dispatch gate
  (``GATING_PENDING_DECISION_SQL``) refuses the issue and
  ``project_work_graph.build_graph`` parks its node ``awaiting decision
  <id>``, so resolving the row unparks it with no second write;
* the Coordinator wake is the existing ``coordinator_action`` lead wake
  (``LeadTerminalWakes.commit_coordinator_action_in``), delivered by the
  daemon's existing ``LeadWakeDelivery`` drain;
* the Linear comment is an outbox row in ``external_effects`` (adapter
  ``linear``, operation ``decision_comment``) drained by the existing
  :class:`~hermes_orchestrator.task_linear_sync.TaskLinearSync`.

Review contract (docs/review-contract.md):

* **Entry point.** ``hermes-orchestrator decision request`` (cli.py).
* **State change.** ONE transaction: the decision row, the wake row,
  the ``operator_decision.raised`` and ``decision_request.requested``
  events, and the comment outbox row, journaled with its own fresh
  ``uuid.uuid4()`` comment id (Linear's documented ``CommentCreateInput.id``
  format; the same precedent ``task_edits.create_linear_issue`` follows
  for an issue create). The comment and the wake's delivery are
  follow-on effects of that commit: the command drains the comment
  inline, and the daemon tick drains both again. A crash after the
  commit and before the comment leaves the outbox row ``pending``; the
  next drain posts it under the row's stable id (stored in the effect's
  ``request_json``, never recomputed), and a retry after Linear accepted
  it is refused and adopted, so the comment is posted exactly once.
* **Identity.** The issue's live ``lead_assignments`` lane must name
  the requesting session (``--session``); any other session is refused
  (``decision_request_not_owner``) with zero writes.
* **Replay.** The same request (same issue and question) while pending
  converges on the same decision: no second row, wake, event or outbox
  row, hence no second comment id. A replay that finds the comment's
  outbox row ``failed`` re-queues that same row to ``pending`` (a
  compare-and-set on its identity) so the caller's inline drain retries
  the post; this is the supported retry for a failed Linear comment.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from hermes_orchestrator.coordinator_actions import _profile_alias
from hermes_orchestrator.db import Database
from hermes_orchestrator.decision_inbox import raised_event
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.lead_wakes import LeadTerminalWakes
from hermes_orchestrator.operator_decisions import (
    PRODUCT_DECISION_CATEGORY,
    URGENCY_NORMAL,
    DecisionOption,
    DecisionRefused,
    DecisionRequest,
    OperatorDecision,
    OperatorDecisions,
)
from hermes_orchestrator.task_edits import LINEAR_DECISION_COMMENT

#: Open product decisions older than this are flagged ``overdue`` in
#: ``status`` and the Coordinator inbox.
OVERDUE_MINUTES = 30

#: The heading every rendered comment starts with; the reconcile flags a
#: Linear comment carrying it that names no recorded decision.
COMMENT_HEADING = "Operator decision needed"


class DecisionRequestRefused(RuntimeError):
    """A refused ``decision request``: nothing was written."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class DecisionRequestResult:
    decision: OperatorDecision
    created: bool
    wake_id: str | None
    effect_id: str
    #: Critique 2: a replay (``created`` is ``False``) found the comment
    #: outbox row ``failed`` and re-queued it to ``pending`` so the
    #: caller's inline drain attempts the post again.
    requeued: bool = False


def comment_effect_id(decision_id: str) -> str:
    return f"linear-decision:{decision_id}:comment"


def comment_target(decision_id: str) -> str:
    return f"decision:{decision_id}"


def render_decision_comment(decision: OperatorDecision) -> str:
    """The Linear comment text, rendered from the decision record only."""

    lines = [
        f"**{COMMENT_HEADING}** (decision `{decision.decision_id}`)",
        "",
        f"**Question:** {decision.question}",
    ]
    if decision.facts:
        lines += ["", "**Facts:**"] + [f"- {fact}" for fact in decision.facts]
    lines += ["", "**Options:**"] + [
        f"- **{option.label}**: {option.tradeoffs}" for option in decision.options
    ]
    lines += [
        "",
        f"**Recommendation:** {decision.recommendation}",
        f"**While waiting:** {decision.delay_impact}",
        "",
        f"Recorded {decision.recorded_at}; the issue is parked until the "
        "Coordinator answers with `apply_operator_decision "
        f"{decision.decision_id}`.",
    ]
    return "\n".join(lines)


def _parse_option(text: str) -> DecisionOption:
    label, separator, tradeoffs = text.partition(":")
    label = label.strip()
    tradeoffs = tradeoffs.strip() if separator else ""
    if not label:
        raise DecisionRequestRefused(
            "decision_request_invalid", f"option {text!r} has no label"
        )
    return DecisionOption(label=label, tradeoffs=tradeoffs or label)


def request_product_decision(
    database: Database,
    *,
    decisions: OperatorDecisions,
    wakes: LeadTerminalWakes,
    events: EventStore,
    issue_id: str,
    lane: tuple[str, str, str],
    session_id: str,
    question: str,
    options: Sequence[str],
    recommendation: str,
    facts: Sequence[str] = (),
    delay_impact: str | None = None,
    urgency: int = URGENCY_NORMAL,
) -> DecisionRequestResult:
    """Record, park, queue the comment and wake the Coordinator, in one
    transaction. ``lane`` is the issue's live ``(cell_id, session_id,
    project_key)`` binding; ``session_id`` is the requesting seat's."""

    cell_id, lane_session, project_key = lane
    if session_id != lane_session:
        raise DecisionRequestRefused(
            "decision_request_not_owner",
            f"issue {issue_id} is owned by another session; nothing recorded",
        )
    try:
        UUID(lane_session)
    except ValueError as error:
        raise DecisionRequestRefused(
            "decision_request_no_lane",
            f"issue {issue_id}'s lane has no addressable session",
        ) from error
    if len(options) < 2:
        raise DecisionRequestRefused(
            "decision_request_invalid", "a product decision needs two or more options"
        )
    request = DecisionRequest(
        issue_id=issue_id,
        project_key=project_key,
        cell_id=cell_id,
        session_id=lane_session,
        requesting_role="builder",
        question=question,
        authority_reason="a product decision exceeds seat authority",
        facts=tuple(fact for fact in facts if fact.strip()),
        options=tuple(_parse_option(option) for option in options),
        recommendation=recommendation,
        delay_impact=delay_impact or f"{issue_id} stays parked until answered",
        paused_scope=issue_id,
        urgency=urgency,
        category=PRODUCT_DECISION_CATEGORY,
    )

    def attempt() -> DecisionRequestResult:
        with database.transaction() as connection:
            return _request_in(connection, request, decisions, wakes, events)

    try:
        try:
            result = attempt()
        except sqlite3.IntegrityError:
            # A concurrent duplicate won the pending index; the retry's
            # own dedup read converges on it.
            result = attempt()
    except DecisionRefused as error:
        raise DecisionRequestRefused("decision_request_invalid", str(error)) from error
    if result.wake_id is not None:
        wakes.signal_committed(wakes.get(result.wake_id))
    return result


def _request_in(
    connection: sqlite3.Connection,
    request: DecisionRequest,
    decisions: OperatorDecisions,
    wakes: LeadTerminalWakes,
    events: EventStore,
) -> DecisionRequestResult:
    decision, created = decisions.raise_request_in(connection, request)
    effect_id = comment_effect_id(decision.decision_id)
    if not created:
        # Critique 2: the supported retry for a failed Linear comment is
        # replaying the same `decision request` -- a compare-and-set on
        # this exact row's identity (effect_id + still-`failed`), never a
        # blind UPDATE. A pending or completed row is left untouched.
        requeued = (
            connection.execute(
                "UPDATE external_effects SET state = 'pending', updated_at = ? "
                "WHERE effect_id = ? AND adapter = 'linear' AND operation = ? "
                "AND state = 'failed'",
                (
                    datetime.now(UTC).isoformat(),
                    effect_id,
                    LINEAR_DECISION_COMMENT,
                ),
            ).rowcount
            == 1
        )
        return DecisionRequestResult(decision, False, None, effect_id, requeued)
    wake, _inserted = wakes.commit_coordinator_action_in(
        connection,
        events=events,
        project_key=request.project_key,
        issue_id=request.issue_id,
        cell_id=request.cell_id,
        session_id=UUID(request.session_id),
        profile_alias=_profile_alias(connection, request.cell_id),
        decision_id=decision.decision_id,
        reason=(
            f"builder on {request.issue_id} awaits a product decision "
            f"{decision.decision_id}: {request.question}"
        ),
    )
    stamp = decision.recorded_at
    connection.execute(
        "INSERT INTO external_effects(effect_id, adapter, operation, target, "
        "request_json, state, created_at, updated_at) "
        "VALUES (?, 'linear', ?, ?, ?, 'pending', ?, ?) "
        "ON CONFLICT(effect_id) DO NOTHING",
        (
            effect_id,
            LINEAR_DECISION_COMMENT,
            comment_target(decision.decision_id),
            _json(
                {
                    "issue_id": request.issue_id,
                    "decision_id": decision.decision_id,
                    # Critique 1: Linear documents `CommentCreateInput.id`
                    # as a v4 id (the same precedent
                    # `task_edits.create_linear_issue` follows for
                    # `IssueCreateInput.id`), fixed here in the journaled
                    # request so every retry of THIS effect -- including
                    # a requeue above -- sends the same id.
                    "comment_uuid": str(uuid.uuid4()),
                    "body": render_decision_comment(decision),
                }
            ),
            stamp,
            stamp,
        ),
    )
    events.append(connection, raised_event(decision))
    events.append(
        connection,
        EventInput(
            event_type="decision_request.requested",
            aggregate_type="operator_decision",
            aggregate_id=decision.decision_id,
            correlation_id=decision.request_key,
            payload={
                "project_key": request.project_key,
                "issue_id": request.issue_id,
                "notification_wake_id": wake.wake_id,
                "comment_effect_id": effect_id,
            },
        ),
    )
    return DecisionRequestResult(decision, True, wake.wake_id, effect_id)


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def open_product_decisions(
    reader: Database | sqlite3.Connection,
    *,
    now: datetime | None = None,
    project_key: str | None = None,
) -> list[dict[str, Any]]:
    """Pending product decisions, oldest first, with their age and an
    ``overdue`` flag past :data:`OVERDUE_MINUTES`. A pure read."""

    moment = now or datetime.now(UTC)
    sql = (
        "SELECT decision_id, project_key, issue_id, question, recorded_at "
        "FROM operator_decisions WHERE status = 'pending' AND category = ?"
    )
    args: list[Any] = [PRODUCT_DECISION_CATEGORY]
    if project_key is not None:
        sql += " AND project_key = ?"
        args.append(project_key)
    rows = reader.execute(sql + " ORDER BY recorded_at, rowid", args).fetchall()
    items: list[dict[str, Any]] = []
    for row in rows:
        try:
            recorded = datetime.fromisoformat(str(row["recorded_at"]))
            if recorded.tzinfo is None:
                recorded = recorded.replace(tzinfo=UTC)
            age = max(0, int((moment - recorded).total_seconds() // 60))
        except ValueError:
            age = None
        items.append(
            {
                "decision_id": str(row["decision_id"]),
                "project_key": str(row["project_key"]),
                "issue_id": str(row["issue_id"]),
                "question": row["question"],
                "recorded_at": str(row["recorded_at"]),
                "age_minutes": age,
                "overdue": age is None or age > OVERDUE_MINUTES,
            }
        )
    return items


def unrecorded_decision_comments(
    reader: Database | sqlite3.Connection,
    *,
    issue_id: str,
    comments: Sequence[Any],
) -> list[Any]:
    """The comments on ``issue_id`` headed :data:`COMMENT_HEADING` that
    name no ``operator_decisions`` row recorded for the issue: a hold
    posted by hand, which nothing parks or wakes. A pure read."""

    decision_ids = [
        str(row["decision_id"])
        for row in reader.execute(
            "SELECT decision_id FROM operator_decisions WHERE issue_id = ?",
            (issue_id,),
        ).fetchall()
    ]
    heading = COMMENT_HEADING.lower()
    return [
        comment
        for comment in comments
        if heading in comment.body.lower()
        and not any(decision_id in comment.body for decision_id in decision_ids)
    ]
