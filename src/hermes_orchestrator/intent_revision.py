"""INFRA-327: the CURRENT user intent as a durable revision with provenance.

INFRA-213 gave directives freshness and supersession at the assignment
boundary: a ``lead_assignments`` row is one *epoch*, a corrected
instruction publishes a fresh epoch and CAS-supersedes the old one, and
an acknowledged epoch is consumed. What it did not do is carry that
revision through the AUTOMATIC continuations Hermes itself generates --
the daemon's ``work_ready`` replenish wake, the Stop-hook idle
dispatcher, the ``children.completed`` / ``children.refill`` receipts
that reactivate a lead whose turn ended with background children, and
the operator ``continue_work`` nudge. Each of those was committed with
no memory of WHICH intent it was continuing, so a continuation queued
under an older instruction could still be offered after a human
correction, a pause, or a restart had changed the controlling
objective. The September 13 shape: an older running goal persisted
after a user correction, compaction/continuation occurred, and the
obsolete task tried to resume.

This module makes intent a first-class, DERIVED fact -- computed from
the existing durable records, never a second objective store:

* :func:`issue_intent` -- one issue's current intent for one seat: the
  admitted issue's durable ``instruction_id`` and state, the live
  (non-superseded) ``lead_assignments`` epoch for ``(issue, session)``
  with its instruction body and :data:`Provenance`, whether the project
  is paused (``project_pauses``), and the pending ``lead_corrections``
  against the issue. Its ``revision`` is a sha256 over exactly those
  inputs (:data:`INTENT_SCHEMA_VERSION`-prefixed, canonical JSON).
* :func:`seat_intent` -- every live assignment the seat carries,
  combined into one seat-wide revision (:func:`combined_revision`).
* :func:`work_ready_revision` -- the revision a ``work_ready`` wake for
  a runnable SET of issues is stamped with.
* :func:`admit_continuation` -- the ONE admission predicate every
  continuation delivery path runs (the Stop-hook fallback poll's claim
  transaction and the channel hub's publish transaction): a stamped
  continuation whose revision no longer matches is ``stale`` and
  superseded (a ``children.*`` receipt is re-minted under the current
  revision so a lead never loses the fact that children finished); any
  continuation for a paused project is ``held``; everything else is
  delivered. Unstamped (pre-0098) rows are delivered unchanged.
* :func:`stale_continuations` -- the orientation projection of what was
  superseded, with the ORIGINAL identities of in-flight and completed
  effects (children, assignment, submitted candidate) reported as they
  are -- cancellation stops future automatic work; it never pretends a
  completed effect was undone, and uncertain effects stay uncertain.

Provenance is deliberately narrow. Only a human-authored or a
deterministically generated INSTRUCTION contributes to a revision; a
handoff document, a child report, a control-operation result, or any
copied tool/document content is ``agent_report`` context and can never
acquire user authority by being read (see
:func:`classify_instruction_provenance` and the revision inputs in
:func:`issue_intent`).
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.system_winddown import system_hold

INTENT_SCHEMA_VERSION = 1

Provenance = Literal["human", "generated", "agent_report", "coordinator", "unknown"]
HUMAN: Provenance = "human"
GENERATED: Provenance = "generated"
AGENT_REPORT: Provenance = "agent_report"
#: INFRA-348: the label ``assignment_supersede`` writes on a successor
#: brief the delegated coordinator published against the issue's graph
#: binding revision -- authored text, but never a human directive, so it
#: never counts as an authenticated human origin for revision purposes.
#: INFRA-399: the column is a RECORDED LABEL any library caller may
#: pass (``issue_targeting._targeting_provenance`` accepts it), not
#: proof of origin. VERIFIED coordinator origin is only the establishing
#: ``assignment.superseded_with_correction`` event with
#: ``origin_kind == "coordinator"`` and the matching revision and brief
#: sha. No consumer may grant authority on this column alone.
COORDINATOR: Provenance = "coordinator"
UNKNOWN: Provenance = "unknown"

#: The instruction-body prefix ``target_contract.automatic_dispatch_
#: instruction`` composes; a legacy (NULL-provenance) row whose body
#: starts with it was generated, never human-authored.
AUTOMATIC_INSTRUCTION_PREFIX = "Automatic dispatch of "

#: ``admitted_issues`` states under which no automatic continuation may
#: restart work: terminal (``done``, ``cancelled``) and on-hold
#: (``paused``, ``blocked``). Mirrors ``project_driver.TERMINAL_ISSUE_
#: STATES`` plus ``work_context._NON_LIVE_ISSUE_STATES`` without
#: importing either (both import wide).
NON_CONTINUABLE_ISSUE_STATES = frozenset({"done", "cancelled", "paused", "blocked"})

#: Intake envelope kinds (string-identical to ``lead_intake`` /
#: ``lead_assignments`` / ``control_operations``; repeated here so this
#: module imports none of them and can be imported by all of them).
WORK_READY = "HERMES_WORK_READY"
ASSIGNMENT_READY = "HERMES_ASSIGNMENT_READY"
CONTROL_READY = "HERMES_CONTROL_READY"
CORRECTION_READY = "HERMES_CORRECTION_READY"

#: The control-operation kinds that ARE automatic continuations of a
#: seat's own work (``lead_children.LeadChildTracker``). Every other
#: kind is a receipt or an instruction and is never admission-gated.
CONTINUATION_CONTROL_KINDS = frozenset({"children.completed", "children.refill"})

STALE_SUPERSEDED_EVENT = "continuation.stale_superseded"
HELD_PAUSED_EVENT = "continuation.held_paused"
HELD_UNRECONCILED_EVENT = "continuation.held_unreconciled"
#: INFRA-330: a durable system wind-down/off holds WORK_READY,
#: ASSIGNMENT_READY and children.* continuations exactly like a project
#: pause does (see :func:`_held_system`) -- CORRECTION_READY and every
#: non-continuation control kind (verdicts, receipts) still deliver, so
#: the operator can read them while the system is off.
HELD_SYSTEM_EVENT = "continuation.held_system"
#: The control-operation kind ``native_intent`` records for a human prompt
#: awaiting reconciliation (see :func:`unreconciled_inputs`).
LEAD_INPUT_RECEIVED_KIND = "lead_input.received"
#: INFRA-467: the ``lead_terminal_wakes.kind`` values (``lead_wakes.
#: WAKE_KINDS``) the unreconciled-input fence does NOT hold.
#:
#: The PROPERTY the set encodes, which is what any addition must be
#: argued against: a kind belongs here **iff the wake carries no
#: authority to start work and names no work**. Each member is a
#: durable record being carried to the lane that must read it --
#:
#: * ``decision_resolved`` -- an operator resolved an
#:   ``operator_decisions`` row (``decision_inbox``);
#: * ``coordinator_action`` -- a lane raised a blocker beyond its own
#:   authority (``coordinator_actions``). NOTE: this one is minted by
#:   AUTOMATED refusal paths (a Merger delivery blocker, a structurally
#:   rejected ``candidate submit``, a stray PR), not by an operator
#:   typing, so "a human recorded it" is NOT part of the property and
#:   must not be relied on;
#: * ``operator_instruction`` -- INFRA-250: an authenticated operator
#:   instruction durably recorded for this exact session
#:   (``remote.orchestrator_instructions``). Its wake carries the
#:   sentinel issue id ``instruction:<op8>`` precisely because a
#:   project-level instruction names no Linear issue.
#:
#: None of the three is derived from a turn boundary the way
#: ``completed`` / ``provider_capped`` / ``blocked`` /
#: ``handoff_required`` are, and none names work to start the way
#: ``work_ready`` does.
#:
#: This is deliberately an ADMITTED set rather than the inverse
#: ("fence ``work_ready`` only"): ``ASSIGNMENT_READY`` -- the packet
#: that IS the authority to work an issue -- and every ``children.*``
#: continuation must stay fenced, and inverting the test would admit
#: them. ``handoff_required`` is excluded because it IS a turn-boundary
#: signal about the seat's own work.
#:
#: ``channel_hub._issue_id`` reads the SAME set: these wakes ride the
#: shared ``HERMES_WORK_READY`` envelope, so the lane issue id on their
#: row must be kept off the wire or the pane renders them as work
#: instructions. See :func:`admit_continuation`.
DECISION_RECORD_WAKE_KINDS = frozenset(
    {"decision_resolved", "coordinator_action", "operator_instruction"}
)

AdmissionOutcome = Literal["deliver", "held", "stale"]


class _ControlRecorder(Protocol):
    """The slice of ``ControlOperations`` :func:`admit_continuation`
    needs to re-mint a stale ``children.*`` receipt under the current
    revision (structural, so this module never imports it)."""

    def record_in(
        self,
        connection: sqlite3.Connection,
        *,
        kind: str,
        project_key: str,
        cell_id: str,
        session_id: str,
        result: Mapping[str, object],
        reason: str | None = None,
        dedup_key: str | None = None,
        permanent: bool = False,
    ) -> Any: ...


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _canonical(payload: Mapping[str, object]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def _digest(payload: Mapping[str, object]) -> str:
    return hashlib.sha256(
        f"intent:v{INTENT_SCHEMA_VERSION}:{_canonical(payload)}".encode()
    ).hexdigest()


def classify_instruction_provenance(
    recorded: str | None, body: str | None
) -> Provenance:
    """The provenance of one assignment's instruction.

    A durably recorded ``lead_assignments.instruction_provenance``
    (``human`` / ``generated`` / ``agent_report`` / an explicit
    ``unknown``) always wins. For a legacy NULL, the body is classified
    on read CONSERVATIVELY: the deterministic automatic-dispatch body is
    ``generated``; everything else -- including non-empty operator-looking
    text -- is ``unknown``. Text shape or non-emptiness never yields
    ``human`` (Sol correction 07bc9554 C04): ``human`` is recorded only
    by an authenticated origin boundary (a corrected instruction bound
    to an approved ``operator_decisions`` row, an authenticated
    ``operator.instruction``), never derived from content, because
    ``target-issue`` is also an agent lead action and copied
    report/tool text must never acquire user authority.
    ``agent_report`` is never the provenance of an assignment -- it names
    handoff documents, child reports and copied content, which this
    module keeps OUT of every revision.
    """

    if recorded in (HUMAN, GENERATED, AGENT_REPORT, COORDINATOR, UNKNOWN):
        return recorded  # type: ignore[return-value]
    if body is None or not body.strip():
        return UNKNOWN
    if body.startswith(AUTOMATIC_INSTRUCTION_PREFIX):
        return GENERATED
    return UNKNOWN


#: INFRA-327 (correction 07bc9554 C05): the journal kinds the native
#: hook boundary (``native_intent``) records for a bound lead session.
#: A human prompt submitted in the seat's own pane is the authenticated
#: human-input boundary; its newest event is an input of every seat-
#: scoped revision, so a continuation committed BEFORE the human spoke
#: is stale afterwards. Duplicated here as strings so this module
#: imports nothing above ``events``.
HUMAN_INPUT_EVENT = "lead_prompt.submitted"
COMPACTED_EVENT = "context.compacted"

#: INFRA-345: duplicated here (see ``HUMAN_INPUT_EVENT`` above) so this
#: module keeps importing nothing above ``events``. ``native_intent``'s
#: ``reconcile_child_notifications`` (and, more rarely, hook-time
#: classification) appends this event type naming, in its payload's
#: ``reclassified_from.event_id``, the exact ``lead_prompt.submitted``
#: row it has just proven generated. A child-notification row with no
#: ``reclassified_from`` (the ordinary hook-time-trusted path) excludes
#: nothing.
CHILD_NOTIFICATION_EVENT = "lead_prompt.child_notification"


def _current_human_input_rows(connection: Any, session_id: str) -> list[Any]:
    """The shared CURRENT-human projection :func:`latest_human_input` and
    :func:`human_origins` both read: every ``lead_prompt.submitted`` row
    for ``session_id``, EXCEPT one whose exact ``event_id`` is durably
    named by a later ``lead_prompt.child_notification`` row's
    ``reclassified_from.event_id`` for the same session (INFRA-345) --
    proof that this specific occurrence was reclassified as generated.

    The exclusion is occurrence-keyed (matched on ``event_id``), never
    text-keyed: a genuine human input that happens to share
    ``prompt_sha256`` with a reclassified generated occurrence is a
    DIFFERENT row with a different ``event_id`` and stays current.
    Event history is never mutated or deleted -- the original
    ``lead_prompt.submitted`` row is left exactly as it was appended;
    only this read-time projection stops treating it as the seat's
    current human input.

    Ordered oldest first by ``sequence`` (matches the ``events`` table's
    own append order for one aggregate)."""

    return connection.execute(
        "SELECT event_id, sequence, occurred_at, payload_json FROM events "
        "WHERE event_type = ? AND aggregate_id = ? "
        "AND event_id NOT IN ("
        "  SELECT json_extract(payload_json, '$.reclassified_from.event_id') "
        "  FROM events WHERE event_type = ? AND aggregate_id = ? "
        "  AND json_extract(payload_json, '$.reclassified_from.event_id') IS NOT NULL"
        ") "
        "ORDER BY sequence ASC",
        (HUMAN_INPUT_EVENT, session_id, CHILD_NOTIFICATION_EVENT, session_id),
    ).fetchall()


def latest_human_input(connection: Any, session_id: str) -> dict[str, object] | None:
    """The newest authenticated human prompt recorded for ``session_id``
    (never its text -- only identity, time and digest), or ``None``.

    Reads the shared :func:`_current_human_input_rows` projection, so a
    ``lead_prompt.submitted`` row later durably reclassified as a child
    notification (INFRA-345) is skipped -- the newest row still counted
    genuine is returned instead."""

    rows = _current_human_input_rows(connection, session_id)
    if not rows:
        return None
    row = rows[-1]
    try:
        payload = json.loads(str(row["payload_json"]))
    except ValueError:
        payload = {}
    digest = payload.get("prompt_sha256") if isinstance(payload, dict) else None
    return {
        "event_id": str(row["event_id"]),
        "sequence": int(row["sequence"]),
        "occurred_at": str(row["occurred_at"]),
        "digest": None if digest is None else str(digest),
    }


def unreconciled_inputs(connection: Any, session_id: str) -> tuple[str, ...]:
    """The published ``lead_input.received`` control operations for
    ``session_id`` -- native human prompts the lead has not yet
    reconciled against the current directive (correction 86cf9b6c C05).
    While any exists, every automatic continuation of that seat is
    HELD: an unresolved human correction is never made deliverable by
    re-stamping an old receipt. INFRA-597: a prompt the receiving
    session's own turn ran is settled at that turn's Stop
    (``native_intent.settle_seen_inputs``) and that Stop composes
    nothing; what stays here is input no turn ran (e.g. carried by a
    rotation), until ``reconcile_input`` or a newer settle supersedes it."""

    rows = connection.execute(
        "SELECT operation_id FROM control_operations WHERE kind = ? "
        "AND session_id = ? AND state = 'published' "
        "ORDER BY created_at ASC, rowid ASC",
        (LEAD_INPUT_RECEIVED_KIND, session_id),
    ).fetchall()
    return tuple(str(row["operation_id"]) for row in rows)


@dataclass(frozen=True, slots=True)
class HumanOrigin:
    """One authenticated human origin a seat has received: a native prompt
    (``lead_prompt.submitted`` event) or an approved ``operator_decisions``
    row for the same project/cell/session. ``at`` is the ISO timestamp the
    origin became authoritative (the prompt's ``occurred_at``, the
    decision's ``applied_at``); ``sequence`` orders native prompts that
    share a timestamp. Both streams are compared on ONE axis so the
    latest human correction is controlling regardless of which path it
    arrived through (Sol correction dac20966)."""

    kind: Literal["native", "decision"]
    identity: str
    at: str
    sequence: int = 0

    def key(self) -> tuple[str, int]:
        return (self.at, self.sequence)

    def as_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "identity": self.identity,
            "at": self.at,
            "sequence": self.sequence,
        }


def human_origins(
    connection: Any, *, project_key: str, cell_id: str, session_id: str
) -> tuple[HumanOrigin, ...]:
    """Every authenticated human origin for the seat, oldest first.

    Native prompts are read through the shared
    :func:`_current_human_input_rows` projection, so a
    ``lead_prompt.submitted`` row durably reclassified as a child
    notification (INFRA-345) is omitted -- it never controls
    ``newer_human_origins`` decisions."""

    origins: list[HumanOrigin] = []
    for row in _current_human_input_rows(connection, session_id):
        origins.append(
            HumanOrigin(
                "native", str(row["event_id"]), str(row["occurred_at"]),
                int(row["sequence"]),
            )
        )
    for row in connection.execute(
        "SELECT decision_id, applied_at FROM operator_decisions "
        "WHERE project_key = ? AND cell_id = ? AND session_id = ? "
        "AND status = 'approved' AND applied_at IS NOT NULL",
        (project_key, cell_id, session_id),
    ).fetchall():
        origins.append(
            HumanOrigin("decision", str(row["decision_id"]), str(row["applied_at"]))
        )
    return tuple(sorted(origins, key=HumanOrigin.key))


def latest_human_origin(
    connection: Any, *, project_key: str, cell_id: str, session_id: str
) -> HumanOrigin | None:
    origins = human_origins(
        connection, project_key=project_key, cell_id=cell_id, session_id=session_id
    )
    return origins[-1] if origins else None


def newer_human_origins(
    connection: Any,
    *,
    project_key: str,
    cell_id: str,
    session_id: str,
    than: HumanOrigin,
) -> tuple[HumanOrigin, ...]:
    """Every human origin strictly newer than ``than`` on the shared axis
    (native or decision alike). Empty means ``than`` is the controlling
    human revision for the seat."""

    return tuple(
        origin
        for origin in human_origins(
            connection, project_key=project_key, cell_id=cell_id, session_id=session_id
        )
        if origin.key() > than.key() and origin.identity != than.identity
    )


def directive_origin(connection: Any, assignment_id: str) -> HumanOrigin | None:
    """The human origin that established ``assignment_id`` as the current
    directive -- read from the ``assignment.superseded_with_correction``
    journal entry whose successor it is -- or ``None`` for a generated or
    unknown-provenance epoch."""

    row = connection.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'assignment.superseded_with_correction' "
        "AND json_extract(payload_json, '$.successor_assignment_id') = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (assignment_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(str(row["payload_json"]))
    except ValueError:
        return None
    native_id = payload.get("native_input_event_id")
    if native_id:
        event = connection.execute(
            "SELECT occurred_at, sequence FROM events WHERE event_id = ?",
            (str(native_id),),
        ).fetchone()
        if event is not None:
            return HumanOrigin(
                "native", str(native_id), str(event["occurred_at"]),
                int(event["sequence"]),
            )
    decision_id = payload.get("operator_decision_id")
    if decision_id:
        decision = connection.execute(
            "SELECT applied_at FROM operator_decisions WHERE decision_id = ?",
            (str(decision_id),),
        ).fetchone()
        if decision is not None and decision["applied_at"] is not None:
            return HumanOrigin(
                "decision", str(decision_id), str(decision["applied_at"])
            )
    return None


def latest_compaction(connection: Any, session_id: str) -> dict[str, object] | None:
    """The newest native compaction/resume boundary recorded for
    ``session_id`` by the SessionStart hook, or ``None``."""

    row = connection.execute(
        "SELECT event_id, occurred_at, payload_json FROM events "
        "WHERE event_type = ? AND aggregate_id = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (COMPACTED_EVENT, session_id),
    ).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(str(row["payload_json"]))
    except ValueError:
        payload = {}
    return {
        "event_id": str(row["event_id"]),
        "occurred_at": str(row["occurred_at"]),
        "source": payload.get("source") if isinstance(payload, dict) else None,
    }


def project_is_paused(connection: sqlite3.Connection, project_key: str) -> bool:
    """Whether ``project_key`` currently holds a durable operator pause
    (a ``project_pauses`` row exists iff paused; survives restart)."""

    return (
        connection.execute(
            "SELECT 1 FROM project_pauses WHERE project_key = ?", (project_key,)
        ).fetchone()
        is not None
    )


def _pause_reason(connection: sqlite3.Connection, project_key: str) -> str | None:
    row = connection.execute(
        "SELECT reason FROM project_pauses WHERE project_key = ?", (project_key,)
    ).fetchone()
    return None if row is None else str(row["reason"])


@dataclass(frozen=True, slots=True)
class IssueIntent:
    """One issue's current intent for one seat, and its revision."""

    project_key: str
    issue_id: str
    issue_state: str
    instruction_id: str
    assignment_id: str | None
    assignment_instruction_id: str | None
    instruction_body: str | None
    provenance: Provenance
    project_paused: bool
    pause_reason: str | None
    pending_corrections: tuple[str, ...]
    revision: str

    @property
    def continuable(self) -> bool:
        """False when no automatic continuation may restart this issue:
        the project is paused or the issue is terminal/on hold."""

        return (
            not self.project_paused
            and self.issue_state not in NON_CONTINUABLE_ISSUE_STATES
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "project_key": self.project_key,
            "issue_id": self.issue_id,
            "issue_state": self.issue_state,
            "instruction_id": self.instruction_id,
            "assignment_id": self.assignment_id,
            "assignment_instruction_id": self.assignment_instruction_id,
            "instruction_body": self.instruction_body,
            "provenance": self.provenance,
            "project_paused": self.project_paused,
            "pause_reason": self.pause_reason,
            "pending_corrections": list(self.pending_corrections),
            "continuable": self.continuable,
            "revision": self.revision,
        }


def issue_intent(
    connection: sqlite3.Connection,
    *,
    project_key: str,
    issue_id: str,
    session_id: str | None,
) -> IssueIntent | None:
    """The current intent for ``issue_id`` as seen by ``session_id``.

    ``None`` when the issue is not admitted to ``project_key``. With
    ``session_id`` given, the live epoch is the single non-superseded
    ``lead_assignments`` row for ``(issue, session)``; with ``None``
    (an issue not yet assigned -- a ``work_ready`` target), there is no
    epoch and the revision covers the admitted instruction alone.

    Revision inputs, and ONLY these: issue id, admitted ``instruction_
    id`` and ``state``; the live epoch's ``assignment_id``,
    ``instruction_id``, ``instruction_body`` and provenance; whether the
    project is paused; the ordered pending correction ids for the
    issue. A handoff document, a child report, a control-operation
    result or a wake reason never participates, so none of them can
    move the revision.
    """

    issue = connection.execute(
        "SELECT instruction_id, state FROM admitted_issues "
        "WHERE issue_id = ? AND project_key = ?",
        (issue_id, project_key),
    ).fetchone()
    if issue is None:
        return None
    assignment = None
    if session_id is not None:
        assignment = connection.execute(
            "SELECT assignment_id, instruction_id, instruction_body, "
            "instruction_provenance FROM lead_assignments "
            "WHERE issue_id = ? AND session_id = ? AND project_key = ? "
            "AND state != 'superseded' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (issue_id, session_id, project_key),
        ).fetchone()
    corrections = tuple(
        str(row["correction_id"])
        for row in connection.execute(
            "SELECT correction_id FROM lead_corrections "
            "WHERE project_key = ? AND issue_id = ? AND state = 'pending' "
            "ORDER BY created_at ASC, rowid ASC",
            (project_key, issue_id),
        ).fetchall()
    )
    paused = project_is_paused(connection, project_key)
    body = None if assignment is None else assignment["instruction_body"]
    provenance = (
        UNKNOWN
        if assignment is None
        else classify_instruction_provenance(
            assignment["instruction_provenance"],
            None if body is None else str(body),
        )
    )
    inputs: dict[str, object] = {
        "project_key": project_key,
        "issue_id": issue_id,
        "issue_state": str(issue["state"]),
        "instruction_id": str(issue["instruction_id"]),
        "assignment_id": None
        if assignment is None
        else str(assignment["assignment_id"]),
        "assignment_instruction_id": (
            None if assignment is None else str(assignment["instruction_id"])
        ),
        "instruction_body": None if body is None else str(body),
        "provenance": provenance,
        "project_paused": paused,
        "pending_corrections": list(corrections),
    }
    return IssueIntent(
        project_key=project_key,
        issue_id=issue_id,
        issue_state=str(issue["state"]),
        instruction_id=str(issue["instruction_id"]),
        assignment_id=None if assignment is None else str(assignment["assignment_id"]),
        assignment_instruction_id=(
            None if assignment is None else str(assignment["instruction_id"])
        ),
        instruction_body=None if body is None else str(body),
        provenance=provenance,
        project_paused=paused,
        pause_reason=_pause_reason(connection, project_key) if paused else None,
        pending_corrections=corrections,
        revision=_digest(inputs),
    )


def combined_revision(revisions: Iterable[str]) -> str:
    """One revision over an ORDERED set of per-issue revisions (sorted,
    so the same set always combines identically)."""

    return _digest({"revisions": sorted(revisions)})


@dataclass(frozen=True, slots=True)
class SeatIntent:
    """Every live assignment a seat carries, combined into one revision."""

    project_key: str
    cell_id: str
    session_id: str
    project_paused: bool
    pause_reason: str | None
    issues: tuple[IssueIntent, ...]
    revision: str
    latest_human_input: dict[str, object] | None = None

    @property
    def continuable_issues(self) -> tuple[IssueIntent, ...]:
        return tuple(issue for issue in self.issues if issue.continuable)

    def as_dict(self) -> dict[str, object]:
        return {
            "project_key": self.project_key,
            "cell_id": self.cell_id,
            "session_id": self.session_id,
            "project_paused": self.project_paused,
            "pause_reason": self.pause_reason,
            "issues": [issue.as_dict() for issue in self.issues],
            "continuable_issue_ids": [i.issue_id for i in self.continuable_issues],
            "revision": self.revision,
            "latest_human_input": self.latest_human_input,
        }


def seat_intent(
    connection: sqlite3.Connection,
    *,
    project_key: str,
    cell_id: str,
    session_id: str,
) -> SeatIntent:
    """The seat-wide intent: one :class:`IssueIntent` per live
    (non-superseded) assignment bound to exactly this cell and session,
    combined. A seat with no live assignment still has a revision (the
    pause state alone), so a ``children.*`` receipt for it is stampable."""

    rows = connection.execute(
        "SELECT DISTINCT issue_id FROM lead_assignments "
        "WHERE cell_id = ? AND session_id = ? AND project_key = ? "
        "AND state != 'superseded' ORDER BY issue_id ASC",
        (cell_id, session_id, project_key),
    ).fetchall()
    issues: list[IssueIntent] = []
    for row in rows:
        intent = issue_intent(
            connection,
            project_key=project_key,
            issue_id=str(row["issue_id"]),
            session_id=session_id,
        )
        if intent is not None:
            issues.append(intent)
    paused = project_is_paused(connection, project_key)
    human_input = latest_human_input(connection, session_id)
    revision = _digest(
        {
            "seat": [cell_id, session_id],
            "project_paused": paused,
            "revisions": sorted(issue.revision for issue in issues),
            # The newest authenticated human prompt in this seat's pane
            # (identity only): a continuation committed before the human
            # spoke is stale afterwards. Agent reports never appear here.
            "human_input": None if human_input is None else human_input["event_id"],
        }
    )
    return SeatIntent(
        project_key=project_key,
        cell_id=cell_id,
        session_id=session_id,
        project_paused=paused,
        pause_reason=_pause_reason(connection, project_key) if paused else None,
        issues=tuple(issues),
        revision=revision,
        latest_human_input=human_input,
    )


def work_ready_revision(
    connection: sqlite3.Connection,
    *,
    project_key: str,
    session_id: str,
    issue_ids: Iterable[str],
) -> str:
    """The ONE canonical revision a ``work_ready`` wake naming ``issue_ids``
    is stamped with AND admitted against (Sol correction 07bc9554 C01:
    ``continue_work`` and ``commit_work_ready`` both stamp with this
    function, and ``admit_continuation`` recomputes exactly this): the
    combined per-issue revisions (an unadmitted id contributes a fixed
    ``missing:<id>`` marker so it still moves the revision) plus the
    seat's newest authenticated human input (C05)."""

    revisions: list[str] = []
    for issue_id in issue_ids:
        intent = issue_intent(
            connection,
            project_key=project_key,
            issue_id=issue_id,
            session_id=session_id,
        )
        revisions.append(f"missing:{issue_id}" if intent is None else intent.revision)
    human_input = latest_human_input(connection, session_id)
    return _digest(
        {
            "revisions": sorted(revisions),
            "human_input": None if human_input is None else human_input["event_id"],
        }
    )


def work_ready_issue_ids(turn_key: str, issue_id: str) -> tuple[str, ...]:
    """The runnable set a ``work_ready`` wake covers: ``lead_wakes.commit_
    work_ready`` writes ``work-ready:<A>,<B>,...`` (INFRA-327: followed by
    ``#<revision prefix>`` so a re-commit under a NEW revision is a new
    turn identity, not a dedup hit on a superseded wake); any other turn
    key (``continue-work:...``, a legacy shape) covers its ``issue_id``
    column alone."""

    prefix = "work-ready:"
    if turn_key.startswith(prefix):
        body = turn_key[len(prefix) :].split("#", 1)[0]
        ids = tuple(part for part in body.split(",") if part)
        if ids:
            return ids
    return (issue_id,)


def work_ready_graph_eligibility(
    connection: sqlite3.Connection,
    *,
    project_key: str,
    issue_ids: Iterable[str],
    now: datetime,
    slot_limit: int,
) -> tuple[tuple[str, ...], str]:
    """Narrow a queue-rank runnable set to graph-selected issues, plus
    the matching graph-eligibility fingerprint, from ONE graph snapshot
    (INFRA-340).

    The September finding: ``project_driver.replenishment_targets``
    ranks purely by queue state (``queued`` + ``dependency_ready``, not
    leased) -- it has no notion of the SAME graph dispatch authority
    every fresh-activation owner in ``cells.py`` re-proves before
    turning a queued issue into a live lead
    (``cells._graph_selected_issue``, itself
    :func:`hermes_orchestrator.scheduler.graph_snapshot` /
    ``selected_issue_ids``). 339 was queue-rank runnable while the
    graph parked it (resource-blocked by 338) -- yet the terminal wake
    called it runnable anyway, every 10-20 minutes, for hours. This
    function is ``lead_wakes.commit_work_ready``'s single point of
    contact with that same graph authority: callers pass their queue-
    rank candidates and get back only the ones the graph ALSO selects,
    in their given order.

    ``fingerprint`` is a digest of the selected subset plus, for every
    OTHER candidate the graph currently parks, its own ``parked_
    reason`` -- purely a function of durable rows (``build_graph`` is a
    pure read), so it is byte-identical across a restart that changes
    nothing, and it changes the moment the graph's verdict for this
    candidate set changes (a release, a new park). ``commit_work_ready``
    folds it into the wake's ``turn_key`` so a replay against an
    unchanged graph dedups on the existing turn-identity unique index
    -- no new row, no channel event -- while a release (or a fresh
    park) mints exactly one new turn identity.

    Imported lazily: :mod:`hermes_orchestrator.scheduler` imports
    ``cells``, which imports ``lead_wakes``, which imports this module
    -- a module-level import here would be circular.
    """

    from hermes_orchestrator.scheduler import graph_snapshot, selected_issue_ids

    candidates = tuple(issue_ids)
    graph, selection = graph_snapshot(
        connection,
        project_key,
        now=now,
        # INFRA-358 correction 362ca8b2 P2: the wake's graph narrowing
        # uses the SAME authoritative configured limit its own headroom
        # and the dispatch commit guard use.
        slot_limit=slot_limit,
    )
    graph_selected = selected_issue_ids(graph, selection)
    parked_reason_by_issue: dict[str, str] = {}
    for node in graph.nodes:
        target = node.execution_node or node.node_id
        if target.startswith("issue:") and node.parked_reason:
            parked_reason_by_issue[target[6:]] = node.parked_reason

    eligible: list[str] = []
    selected: list[str] = []
    parked: dict[str, str] = {}
    for issue_id in candidates:
        if issue_id in graph_selected:
            eligible.append(issue_id)
            selected.append(issue_id)
        else:
            parked[issue_id] = parked_reason_by_issue.get(
                issue_id, "issue is not in the current graph dispatch selection"
            )
    fingerprint = _digest({"selected": sorted(selected), "parked": parked})
    return tuple(eligible), fingerprint


@dataclass(frozen=True, slots=True)
class ContinuationAdmission:
    """What :func:`admit_continuation` decided for one packet."""

    outcome: AdmissionOutcome
    reason: str
    stamped: str | None = None
    current: str | None = None
    refreshed_operation_id: str | None = None
    detail: dict[str, object] = field(default_factory=dict)

    @property
    def deliverable(self) -> bool:
        return self.outcome == "deliver"

    def as_dict(self) -> dict[str, object]:
        return {
            "outcome": self.outcome,
            "reason": self.reason,
            "stamped": self.stamped,
            "current": self.current,
            "refreshed_operation_id": self.refreshed_operation_id,
            "detail": dict(self.detail),
        }


_DELIVER = ContinuationAdmission(outcome="deliver", reason="not a gated continuation")


def admit_continuation(
    connection: sqlite3.Connection,
    *,
    events: EventStore,
    kind: str,
    packet_id: str,
    project_key: str,
    cell_id: str,
    session_id: str,
    control: _ControlRecorder | None = None,
    now: datetime | None = None,
) -> ContinuationAdmission:
    """Decide, inside the CALLER's delivery transaction, whether one
    intake packet may be offered/published right now.

    Runs on the same connection the caller claims/publishes with, so the
    decision and the delivery write are atomic against a concurrent
    correction, pause, or supersession (each of those is itself a write
    that must wait for this transaction).

    * ``CORRECTION_READY`` and every non-continuation control kind:
      ``deliver`` -- a correction is the human input that MOVES the
      revision; receipts (``review.settled``, ``merge.activated``,
      ``operator.instruction``, maintenance) are facts, never
      continuations.
    * Project paused (``project_pauses`` row): ``held`` for
      ``WORK_READY``, ``ASSIGNMENT_READY`` and ``children.*`` -- nothing
      is written; the packet stays pending and is re-evaluated on the
      next pass after ``resume``. Journals :data:`HELD_PAUSED_EVENT`
      at most once per packet.
    * System held (INFRA-330, :func:`system_winddown.system_hold`):
      checked BEFORE the project-pause check above for the identical
      three kinds -- ``held`` with the exact system-hold reason,
      journaling :data:`HELD_SYSTEM_EVENT` at most once per packet.
      ``CORRECTION_READY`` and every non-continuation control kind
      still deliver: the operator must be able to read verdicts and
      receipts while the system is off.
    * Native human input awaiting reconciliation
      (:func:`unreconciled_inputs`): ``held`` for ``ASSIGNMENT_READY``,
      ``children.*`` and every ``WORK_READY`` wake -- except, INFRA-467,
      the two :data:`DECISION_RECORD_WAKE_KINDS`. Those two continue
      nothing: each only carries an ``operator_decisions`` record to the
      lane that must read it, and delivering them is the only thing that
      can give an IDLE seat the turn in which to run ``reconcile_input``
      and lift the fence at all.
    * ``WORK_READY``: an unstamped wake delivers. A stamped wake whose
      :func:`work_ready_revision` over its runnable set differs from
      the stamp, or any of whose issues is no longer continuable, is
      CAS-superseded (``state='superseded'``), journals
      :data:`STALE_SUPERSEDED_EVENT`, and returns ``stale``. The
      daemon's ``commit_work_ready`` re-commits a fresh, correctly
      stamped wake at its next pass if the set is still runnable.
    * ``CONTROL_READY`` with a ``children.*`` kind: an unstamped receipt
      delivers. A stamped receipt whose ``result_json["intent_revision"]``
      differs from the current :func:`seat_intent` revision is CAS-
      superseded and -- when ``control`` is given -- RE-MINTED under the
      current revision (same kind/result, ``refreshed_from`` naming the
      superseded id, dedup key suffixed with the current revision) so
      the lead still learns its children finished, under the intent it
      is actually bound to now. Returns ``stale`` naming the refreshed
      operation.
    * ``ASSIGNMENT_READY`` (not paused): ``deliver`` -- the epoch IS the
      revision; supersession of epochs is INFRA-213's own CAS.
    """

    stamp = (now or _utc_now()).isoformat()
    paused = project_is_paused(connection, project_key)
    # INFRA-330: read once, same as ``paused`` above -- ``None`` when
    # execution is allowed. CORRECTION_READY and every non-continuation
    # control kind are checked below WITHOUT consulting this, so the
    # operator can still read verdicts and receipts while the system is
    # held.
    system_held = system_hold(connection)
    if kind == CORRECTION_READY:
        return _DELIVER
    if kind == ASSIGNMENT_READY:
        packet = connection.execute(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (packet_id,),
        ).fetchone()
        if packet is None or str(packet["state"]) != "published":
            return _terminal_source(
                kind, packet_id, None if packet is None else str(packet["state"])
            )
        if system_held is not None:
            return _held_system(
                connection,
                events,
                kind,
                packet_id,
                project_key,
                cell_id,
                session_id,
                system_held,
            )
        if paused:
            return _held(
                connection, events, kind, packet_id, project_key, cell_id, session_id
            )
        pending_inputs = unreconciled_inputs(connection, session_id)
        if pending_inputs:
            # Correction 393f72d5 C05-A: an assignment packet is ordinary
            # continuation too -- a freshly composed automatic idle
            # dispatch or an older published epoch must not reach the
            # seat while a newer human input is unreconciled. The
            # verified successor the lead publishes THROUGH the
            # correction path is delivered as soon as ``reconcile_input``
            # settles the input, so reconciliation never deadlocks on
            # its own successor.
            return _held_unreconciled(
                connection, events, kind, packet_id, project_key, cell_id,
                session_id, pending_inputs,
            )
        return _DELIVER
    if kind == WORK_READY:
        wake = connection.execute(
            "SELECT issue_id, turn_key, intent_revision, state, "
            "kind AS wake_kind FROM lead_terminal_wakes WHERE wake_id = ?",
            (packet_id,),
        ).fetchone()
        if wake is None or str(wake["state"]) != "pending":
            # Correction 86cf9b6c C02: a missing or already terminal
            # source (superseded, delivered, signaled) is NEVER an
            # admission no-op. Nothing is written -- there is nothing
            # left to supersede -- but the caller must refuse transport
            # and reconcile its own channel event.
            return _terminal_source(
                kind, packet_id, None if wake is None else str(wake["state"])
            )
        if system_held is not None:
            return _held_system(
                connection,
                events,
                kind,
                packet_id,
                project_key,
                cell_id,
                session_id,
                system_held,
            )
        if paused:
            return _held(
                connection, events, kind, packet_id, project_key, cell_id, session_id
            )
        pending_inputs = unreconciled_inputs(connection, session_id)
        # INFRA-467: the fence holds every wake that continues this
        # seat's own work, or names work for it to start -- never a wake
        # that merely carries a durable record to the lane that must
        # read it (``DECISION_RECORD_WAKE_KINDS`` above states the
        # property, and is the only thing an addition may be argued
        # against).
        #
        # Live evidence (cell fcf9f909, agent-orchestration). One native
        # prompt recorded 2026-09-22T06:04:07Z stayed ``published`` for
        # nine hours; the SIX ``coordinator_action``/``decision_resolved``
        # wakes minted for that session in between were each held here,
        # one ``continuation.held_unreconciled`` row apiece. Thirteen
        # seconds after the operation was reconciled at 15:07:43Z the
        # same ``publish_pending`` pass minted all six channel events.
        # (Six more sat on the cell's PREVIOUS session behind a fence of
        # its own -- the fence is per session, so a rotation leaves the
        # old session's wakes held forever.)
        #
        # What the fence cost was the seat's NOTIFICATION, not its
        # safety, and nobody outside the seat could see that it had:
        # ``continuation_fenced`` is readable only from inside the
        # fenced seat (``work_context``/``orientation``, both keyed on
        # the calling session), and ``dashboard_sources``'
        # ``_CONTROL_OPERATION_ATTENTION_KINDS`` does not list
        # ``lead_input.received``, so no operator surface flags a fenced
        # seat to anyone else. The clearing command was never
        # unreachable -- ``reconcile_input`` takes a caller-supplied
        # ``session_id`` and the Coordinator's own prompt documents the
        # payload, and the live seat ran it eleven times on OTHER
        # operations during the same nine hours. Nobody could tell this
        # one was owed.
        #
        # Delivering these costs the fence nothing, because a
        # decision-record wake carries no work-start authority.
        # ASSIGNMENT_READY -- the packet that IS the authority to work
        # an issue, and the "freshly composed automatic idle dispatch"
        # correction 393f72d5 C05-A names -- is still held above;
        # ``work_ready`` (including INFRA-313 slot-refill directives) is
        # still held here; composing an automatic dispatch still refuses
        # while an input is unreconciled (``cli._dispatch_idle_lead``);
        # INFRA-489: ``LeadTerminalWakes.commit_slot_refill`` takes the
        # SAME early refusal -- a ``work_ready`` wake minted while this
        # fence is up can never be admitted until something else gives
        # the seat a turn, so it never commits one; the next sweep mints
        # a fresh, immediately-deliverable directive once the fence
        # lifts; and ``channel_hub._issue_id`` keeps these wakes' lane issue id
        # OFF the wire, so the pane cannot render one in the
        # ``Work <ISSUE-ID> <packet>`` shape the lead's contract answers
        # with ``target-issue``. What the seat gains is the turn in
        # which to reconcile.
        if pending_inputs and str(wake["wake_kind"]) not in DECISION_RECORD_WAKE_KINDS:
            return _held_unreconciled(
                connection, events, kind, packet_id, project_key, cell_id,
                session_id, pending_inputs,
            )
        stamped = wake["intent_revision"]
        if stamped is None:
            return ContinuationAdmission(outcome="deliver", reason="unstamped wake")
        issue_ids = work_ready_issue_ids(str(wake["turn_key"]), str(wake["issue_id"]))
        current = work_ready_revision(
            connection,
            project_key=project_key,
            session_id=session_id,
            issue_ids=issue_ids,
        )
        not_continuable = [
            issue_id
            for issue_id in issue_ids
            if (
                intent := issue_intent(
                    connection,
                    project_key=project_key,
                    issue_id=issue_id,
                    session_id=session_id,
                )
            )
            is None
            or not intent.continuable
        ]
        if str(stamped) == current and not not_continuable:
            return ContinuationAdmission(
                outcome="deliver",
                reason="current",
                stamped=str(stamped),
                current=current,
            )
        cursor = connection.execute(
            "UPDATE lead_terminal_wakes SET state = 'superseded' "
            "WHERE wake_id = ? AND state = 'pending'",
            (packet_id,),
        )
        if cursor.rowcount != 1:
            return _DELIVER
        reason = (
            "issues no longer continuable: " + ", ".join(not_continuable)
            if not_continuable
            else "intent revision changed since the wake was committed"
        )
        events.append(
            connection,
            EventInput(
                event_type=STALE_SUPERSEDED_EVENT,
                aggregate_type="lead_terminal_wake",
                aggregate_id=packet_id,
                payload={
                    "kind": kind,
                    "project_key": project_key,
                    "cell_id": cell_id,
                    "session_id": session_id,
                    "issue_ids": list(issue_ids),
                    "stamped_revision": str(stamped),
                    "current_revision": current,
                    "reason": reason,
                    "at": stamp,
                },
            ),
        )
        return ContinuationAdmission(
            outcome="stale",
            reason=reason,
            stamped=str(stamped),
            current=current,
            detail={"issue_ids": list(issue_ids)},
        )
    if kind == CONTROL_READY:
        operation = connection.execute(
            "SELECT kind, dedup_key, result_json, state, reason "
            "FROM control_operations WHERE operation_id = ?",
            (packet_id,),
        ).fetchone()
        if operation is None:
            return _terminal_source(kind, packet_id, None)
        if str(operation["kind"]) not in CONTINUATION_CONTROL_KINDS:
            if str(operation["state"]) != "published":
                return _terminal_source(kind, packet_id, str(operation["state"]))
            return _DELIVER
        if str(operation["state"]) != "published":
            # Correction 86cf9b6c C02: an acknowledged or superseded
            # receipt is terminal -- never deliver it again.
            return _terminal_source(kind, packet_id, str(operation["state"]))
        if system_held is not None:
            return _held_system(
                connection,
                events,
                kind,
                packet_id,
                project_key,
                cell_id,
                session_id,
                system_held,
            )
        if paused:
            return _held(
                connection, events, kind, packet_id, project_key, cell_id, session_id
            )
        pending_inputs = unreconciled_inputs(connection, session_id)
        if pending_inputs:
            # Correction 86cf9b6c C05: a native human prompt the lead
            # has not reconciled fences the seat's automatic
            # continuations -- no supersede, no re-mint, no delivery --
            # until ``reconcile_input`` records what the human's input
            # meant for the current directive.
            return _held_unreconciled(
                connection, events, kind, packet_id, project_key, cell_id,
                session_id, pending_inputs,
            )
        try:
            result = json.loads(str(operation["result_json"]))
        except ValueError:
            result = {}
        if not isinstance(result, dict):
            result = {}
        stamped = result.get("intent_revision")
        seat = seat_intent(
            connection, project_key=project_key, cell_id=cell_id, session_id=session_id
        )
        current = seat.revision
        # Sol correction 07bc9554 C03: the child completion FACT (the
        # ``lead_children`` rows, the receipt's own result) is retained
        # unconditionally; the AUTHORITY to reactivate the lead requires
        # at least one continuable assignment on the seat. A seat whose
        # every assignment is cancelled/terminal/on hold gets no
        # deliverable receipt -- stamped or not -- and no re-mint: the
        # receipt is superseded with the non-continuable issues named,
        # and ``stale_continuations`` keeps reporting the child
        # identities. A mixed seat (one runnable, one cancelled issue)
        # still delivers: the lead re-orients through work-context, which
        # marks the cancelled issue non-continuable.
        blocked_issues = [
            issue.issue_id for issue in seat.issues if not issue.continuable
        ]
        if seat.issues and not seat.continuable_issues:
            cursor = connection.execute(
                "UPDATE control_operations SET state = 'superseded', "
                "updated_at = ? WHERE operation_id = ? AND state = 'published'",
                (stamp, packet_id),
            )
            if cursor.rowcount != 1:
                return _DELIVER
            reason = "seat has no continuable intent: " + ", ".join(blocked_issues)
            events.append(
                connection,
                EventInput(
                    event_type=STALE_SUPERSEDED_EVENT,
                    aggregate_type="control_operation",
                    aggregate_id=packet_id,
                    payload={
                        "kind": str(operation["kind"]),
                        "project_key": project_key,
                        "cell_id": cell_id,
                        "session_id": session_id,
                        "issue_ids": blocked_issues,
                        "stamped_revision": None if stamped is None else str(stamped),
                        "current_revision": current,
                        "refreshed_operation_id": None,
                        "reason": reason,
                        "at": stamp,
                    },
                ),
            )
            return ContinuationAdmission(
                outcome="stale",
                reason=reason,
                stamped=None if stamped is None else str(stamped),
                current=current,
                detail={"issue_ids": blocked_issues},
            )
        if stamped is None:
            return ContinuationAdmission(outcome="deliver", reason="unstamped receipt")
        if str(stamped) == current:
            return ContinuationAdmission(
                outcome="deliver",
                reason="current",
                stamped=str(stamped),
                current=current,
            )
        # INFRA-340: coalesce EVERY published children.* receipt on this
        # seat that is ALSO stale against `current` into ONE fresh
        # `children.completed` summary, instead of reminting each stale
        # row individually -- the September 07:20:10 case: seven older
        # children.completed receipts refreshed one at a time after held
        # inputs cleared produced eight ready notifications for what was
        # really one current fact.
        return _supersede_stale_children_receipts(
            connection,
            events=events,
            control=control,
            project_key=project_key,
            cell_id=cell_id,
            session_id=session_id,
            current=current,
            stamp=stamp,
            triggering_operation_id=packet_id,
            triggering_stamped=str(stamped),
        )
    return _DELIVER


def _child_state_partition(
    connection: sqlite3.Connection, session_id: str
) -> tuple[list[str], list[str]]:
    """One mutually exclusive current-state partition of ``session_id``'s
    ``lead_children`` rows: ``(outstanding_ids, completed_ids)``, both
    sorted, distinct child ids, never overlapping.

    Correction d1dc74cc (Merger packet P8): a row is one EXECUTION
    (migration 0113), so a resumed child carries several rows across
    its history -- a completed execution 1 alongside a started
    execution 2 is ordinary, not two facts about the child. A child
    with ANY ``reserved`` or ``started`` execution is OUTSTANDING;
    only a child with NONE is completed. The two prior call sites
    computed ``DISTINCT`` outstanding and completed child ids
    INDEPENDENTLY and concatenated them, so a resumed child (started
    again after an earlier completion) appeared in both lists at once.
    This is the ONE partition both callers now share, so their counts
    can never again disagree.
    """

    outstanding_ids = sorted(
        str(row["child_id"])
        for row in connection.execute(
            "SELECT DISTINCT child_id FROM lead_children WHERE session_id = ? "
            "AND state IN ('reserved', 'started')",
            (session_id,),
        ).fetchall()
    )
    outstanding_set = set(outstanding_ids)
    completed_ids = sorted(
        str(row["child_id"])
        for row in connection.execute(
            "SELECT DISTINCT child_id FROM lead_children WHERE session_id = ? "
            "AND state = 'completed'",
            (session_id,),
        ).fetchall()
        if str(row["child_id"]) not in outstanding_set
    )
    return outstanding_ids, completed_ids


def _supersede_stale_children_receipts(
    connection: sqlite3.Connection,
    *,
    events: EventStore,
    control: _ControlRecorder | None,
    project_key: str,
    cell_id: str,
    session_id: str,
    current: str,
    stamp: str,
    triggering_operation_id: str,
    triggering_stamped: str,
) -> ContinuationAdmission:
    """INFRA-340: the ``CONTROL_READY`` stale path for ``children.*`` --
    every ``published`` ``children.completed`` / ``children.refill``
    receipt on this exact seat whose OWN stamped revision no longer
    matches ``current`` is superseded TOGETHER, in this same
    transaction, and exactly ONE fresh ``children.completed`` SUMMARY
    receipt is minted for the lot (``completed_children``,
    ``outstanding_children``, every known ``child_ids``, and
    ``refreshed_from`` naming every superseded operation id) -- never
    one reminted receipt per stale row.

    The caller has already proven ``triggering_operation_id`` is
    ``published`` and stale (``triggering_stamped != current``); this
    widens the supersession to every SIBLING stale receipt on the same
    seat found right now, so a sweep that calls :func:`admit_
    continuation` once per pending receipt -- the September 07:20:10
    burst: seven historical ``children.completed`` receipts reminted
    individually into eight ready notifications -- collapses to one
    summary the first time through. A sibling call this same sweep
    finds its own row already ``superseded`` here and returns the
    ordinary terminal ``stale`` outcome with no further write, so
    replaying the refresh (or a second sweep over the identical durable
    state) publishes nothing new.

    Historical audit is unchanged: each superseded row still journals
    its own :data:`STALE_SUPERSEDED_EVENT`, naming the ONE summary
    operation (when minted) as its ``refreshed_operation_id`` -- the
    fact that receipt existed and was superseded is never erased, only
    no longer re-announced as its own ready notification.
    """

    rows = connection.execute(
        "SELECT operation_id, kind, result_json FROM control_operations "
        "WHERE project_key = ? AND cell_id = ? AND session_id = ? "
        "AND state = 'published' AND kind IN (?, ?) "
        "ORDER BY created_at ASC, operation_id ASC",
        (project_key, cell_id, session_id, *sorted(CONTINUATION_CONTROL_KINDS)),
    ).fetchall()

    stale: list[tuple[str, str, str]] = []  # (operation_id, kind, stamped)
    for row in rows:
        operation_id = str(row["operation_id"])
        try:
            row_result = json.loads(str(row["result_json"]))
        except ValueError:
            row_result = {}
        if not isinstance(row_result, dict):
            row_result = {}
        row_stamped = row_result.get("intent_revision")
        if row_stamped is not None and str(row_stamped) != current:
            stale.append((operation_id, str(row["kind"]), str(row_stamped)))

    if not any(
        operation_id == triggering_operation_id for operation_id, _, _ in stale
    ):
        # Lost the race: something else already moved the triggering
        # row out of 'published' (or it is no longer stale) between the
        # caller's own read and this one. Never supersede or mint
        # blind -- there is nothing left this call can prove it owns.
        return _DELIVER

    superseded_ids: list[str] = []
    for operation_id, _kind, _stamped in stale:
        cursor = connection.execute(
            "UPDATE control_operations SET state = 'superseded', "
            "updated_at = ? WHERE operation_id = ? AND state = 'published'",
            (stamp, operation_id),
        )
        if cursor.rowcount == 1:
            superseded_ids.append(operation_id)
    if not superseded_ids:
        return _DELIVER
    superseded_ids.sort()

    # Correction d1dc74cc (Merger packet P8): ONE mutually exclusive
    # partition, shared with :func:`stale_continuations` -- a resumed
    # child (a completed execution 1 alongside a started execution 2)
    # is outstanding, never counted as completed too.
    outstanding_ids, completed_ids = _child_state_partition(
        connection, session_id
    )

    refreshed_id: str | None = None
    if control is not None:
        summary = control.record_in(
            connection,
            kind="children.completed",
            project_key=project_key,
            cell_id=cell_id,
            session_id=session_id,
            result={
                "completed_children": len(completed_ids),
                "outstanding_children": len(outstanding_ids),
                "child_ids": sorted(completed_ids + outstanding_ids),
                "intent_revision": current,
                "refreshed_from": superseded_ids,
            },
            reason="children.completed: coalesced summary (INFRA-340)",
            dedup_key=f"children.completed:summary:{session_id}:{current[:16]}",
        )
        refreshed_id = None if summary is None else str(summary.operation_id)

    reason = (
        "seat intent revision changed since the receipt was recorded"
        if len(superseded_ids) == 1
        else (
            "seat intent revision changed since the receipt was recorded; "
            f"coalesced {len(superseded_ids)} stale children.* receipts "
            "into one current summary"
        )
    )
    for operation_id, op_kind, op_stamped in stale:
        if operation_id not in superseded_ids:
            continue
        events.append(
            connection,
            EventInput(
                event_type=STALE_SUPERSEDED_EVENT,
                aggregate_type="control_operation",
                aggregate_id=operation_id,
                payload={
                    "kind": op_kind,
                    "project_key": project_key,
                    "cell_id": cell_id,
                    "session_id": session_id,
                    "stamped_revision": op_stamped,
                    "current_revision": current,
                    "refreshed_operation_id": refreshed_id,
                    "reason": reason,
                    "at": stamp,
                },
            ),
        )
    return ContinuationAdmission(
        outcome="stale",
        reason=reason,
        stamped=triggering_stamped,
        current=current,
        refreshed_operation_id=refreshed_id,
        detail={"superseded_operation_ids": superseded_ids},
    )


def _terminal_source(
    kind: str, packet_id: str, state: str | None
) -> ContinuationAdmission:
    """A source packet that is missing or already terminal: refuse
    transport with no writes (nothing is left to supersede). The caller
    reconciles its own channel event / delivery row."""

    return ContinuationAdmission(
        outcome="stale",
        reason=(
            "source packet missing"
            if state is None
            else f"source packet already {state}"
        ),
        detail={"kind": kind, "packet_id": packet_id, "source_state": state},
    )


def _held_unreconciled(
    connection: sqlite3.Connection,
    events: EventStore,
    kind: str,
    packet_id: str,
    project_key: str,
    cell_id: str,
    session_id: str,
    inputs: tuple[str, ...],
) -> ContinuationAdmission:
    reason = "native human input awaiting reconciliation: " + ", ".join(inputs)
    already = connection.execute(
        "SELECT 1 FROM events WHERE event_type = ? AND aggregate_id = ? LIMIT 1",
        (HELD_UNRECONCILED_EVENT, packet_id),
    ).fetchone()
    if already is None:
        events.append(
            connection,
            EventInput(
                event_type=HELD_UNRECONCILED_EVENT,
                aggregate_type="intake_packet",
                aggregate_id=packet_id,
                payload={
                    "kind": kind,
                    "project_key": project_key,
                    "cell_id": cell_id,
                    "session_id": session_id,
                    "unreconciled_inputs": list(inputs),
                },
            ),
        )
    return ContinuationAdmission(
        outcome="held",
        reason=reason,
        detail={"kind": kind, "unreconciled_inputs": list(inputs)},
    )


def _held(
    connection: sqlite3.Connection,
    events: EventStore,
    kind: str,
    packet_id: str,
    project_key: str,
    cell_id: str,
    session_id: str,
) -> ContinuationAdmission:
    reason = _pause_reason(connection, project_key) or "project paused"
    already = connection.execute(
        "SELECT 1 FROM events WHERE event_type = ? AND aggregate_id = ? LIMIT 1",
        (HELD_PAUSED_EVENT, packet_id),
    ).fetchone()
    if already is None:
        events.append(
            connection,
            EventInput(
                event_type=HELD_PAUSED_EVENT,
                aggregate_type="intake_packet",
                aggregate_id=packet_id,
                payload={
                    "kind": kind,
                    "project_key": project_key,
                    "cell_id": cell_id,
                    "session_id": session_id,
                    "pause_reason": reason,
                },
            ),
        )
    return ContinuationAdmission(
        outcome="held", reason=f"project paused: {reason}", detail={"kind": kind}
    )


def _held_system(
    connection: sqlite3.Connection,
    events: EventStore,
    kind: str,
    packet_id: str,
    project_key: str,
    cell_id: str,
    session_id: str,
    hold_reason: str,
) -> ContinuationAdmission:
    """INFRA-330: a durable system wind-down/off holds this continuation
    -- same shape as :func:`_held`, journaled at most once per packet
    under :data:`HELD_SYSTEM_EVENT` rather than :data:`HELD_PAUSED_EVENT`
    so an operator (or a reconciliation pass) can tell the two hold
    causes apart."""

    already = connection.execute(
        "SELECT 1 FROM events WHERE event_type = ? AND aggregate_id = ? LIMIT 1",
        (HELD_SYSTEM_EVENT, packet_id),
    ).fetchone()
    if already is None:
        events.append(
            connection,
            EventInput(
                event_type=HELD_SYSTEM_EVENT,
                aggregate_type="intake_packet",
                aggregate_id=packet_id,
                payload={
                    "kind": kind,
                    "project_key": project_key,
                    "cell_id": cell_id,
                    "session_id": session_id,
                    "system_hold": hold_reason,
                },
            ),
        )
    return ContinuationAdmission(
        outcome="held", reason=hold_reason, detail={"kind": kind}
    )


def stale_continuations(
    connection: sqlite3.Connection,
    *,
    project_key: str,
    cell_id: str,
    session_id: str,
    limit: int = 20,
) -> list[dict[str, object]]:
    """The orientation projection of continuations this seat will NOT
    resume, each with the ORIGINAL identities of the effects it covered.

    Reads the :data:`STALE_SUPERSEDED_EVENT` journal for this exact
    seat (newest first, at most ``limit``) and, per entry, reports the
    effects as they durably are right now: the seat's ``lead_children``
    rows by state (started = in flight, completed = done; neither is
    ever rewritten here), the live assignment id per issue, and any
    submitted candidate SHA on the issue's worktree lease. Nothing is
    mutated: a superseded continuation stops FUTURE automatic work;
    completed effects stay completed and in-flight effects stay listed
    as in flight until their own evidence settles them.
    """

    rows = connection.execute(
        "SELECT event_id, occurred_at, aggregate_type, aggregate_id, payload_json "
        "FROM events WHERE event_type = ? "
        "ORDER BY sequence DESC LIMIT ?",
        (STALE_SUPERSEDED_EVENT, max(limit * 4, limit)),
    ).fetchall()
    # Correction d1dc74cc (Merger packet P8): the SAME mutually
    # exclusive partition ``_supersede_stale_children_receipts`` uses --
    # a child with any ``reserved``/``started`` execution is in flight,
    # whatever its earlier executions say; only a child with none is
    # completed. Never independently computed here again, so the two
    # projections can never disagree.
    started, completed = _child_state_partition(connection, session_id)
    out: list[dict[str, object]] = []
    for row in rows:
        try:
            payload = json.loads(str(row["payload_json"]))
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        if (
            payload.get("project_key") != project_key
            or payload.get("cell_id") != cell_id
            or payload.get("session_id") != session_id
        ):
            continue
        issue_ids = [str(value) for value in payload.get("issue_ids") or []]
        issues: list[dict[str, object]] = []
        for issue_id in issue_ids:
            intent = issue_intent(
                connection,
                project_key=project_key,
                issue_id=issue_id,
                session_id=session_id,
            )
            lease = connection.execute(
                "SELECT submitted_candidate_sha FROM worktree_leases "
                "WHERE project_key = ? AND issue_id = ? "
                "ORDER BY acquired_at DESC, rowid DESC LIMIT 1",
                (project_key, issue_id),
            ).fetchone()
            issues.append(
                {
                    "issue_id": issue_id,
                    "issue_state": None if intent is None else intent.issue_state,
                    "assignment_id": None if intent is None else intent.assignment_id,
                    "current_revision": None if intent is None else intent.revision,
                    "submitted_candidate_sha": (
                        None
                        if lease is None or lease["submitted_candidate_sha"] is None
                        else str(lease["submitted_candidate_sha"])
                    ),
                }
            )
        out.append(
            {
                "event_id": str(row["event_id"]),
                "occurred_at": str(row["occurred_at"]),
                "packet_kind": str(row["aggregate_type"]),
                "packet_id": str(row["aggregate_id"]),
                "kind": payload.get("kind"),
                "reason": payload.get("reason"),
                "stamped_revision": payload.get("stamped_revision"),
                "current_revision": payload.get("current_revision"),
                "refreshed_operation_id": payload.get("refreshed_operation_id"),
                "issues": issues,
                "effects": {
                    "children_in_flight": list(started),
                    "children_completed": list(completed),
                    "undone": [],
                },
            }
        )
        if len(out) >= limit:
            break
    return out
