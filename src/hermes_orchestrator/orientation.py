"""INFRA-284: one compact agent/CLI orientation read.

September 14 consolidated scope, "Sequencing": a compact orientation
read model ships first, on top of the storage and services that
already exist -- no new tables, no new readiness model, and no second
lifecycle writer. :func:`orientation` is a thin, read-only aggregation
over exactly the readers ``work-context`` (INFRA-245/252/327/330/340)
and the scheduler already expose:

* :func:`hermes_orchestrator.work_context.work_context` supplies
  identity, the live assignments, pending corrections, the durable
  ``intent`` block (directive revision and provenance), and every
  section this module can optionally surface as ``evidence``.
* :func:`hermes_orchestrator.scheduler.graph_snapshot` supplies the
  durable work graph's ``as_of`` and, for each of this seat's own
  assignments, the SAME ``parked_reason`` ``work_context`` already
  computes for its own ``ready_backlog``/``graph_parked`` keys (via
  :func:`hermes_orchestrator.scheduler.selected_issue_ids` /
  :func:`hermes_orchestrator.scheduler._issue_parked_reason`) -- never
  a second notion of graph eligibility.
* ``events.sequence`` (read directly, exactly as
  ``graph_lifecycle.tick`` reads its own repair watermark) is the
  durable change cursor; :class:`hermes_orchestrator.events.EventStore`
  supplies the ``since_cursor`` delta read.
* :class:`hermes_orchestrator.control_operations.ControlOperations`
  supplies this session's published control operations (reported here
  as id + kind only, and narrowed to the authenticated cell).

Three properties this module owes its callers (Sol correction
cfa06077):

* **Authenticated.** ``cell_id`` is REQUIRED and is the caller's
  already-authenticated seat identity -- resolved, for the CLI, by the
  same ``cli._resolve_authenticated_seat`` boundary ``work-context``
  uses (cwd/cmux surface -> ``lead_children.bound_seat_at``, plus the
  live provisional handoff permit path). Possession of a session id is
  never authority here; the authenticated cell is carried into
  ``work_context()`` and into every supplementary read, so cross-seat
  access and duplicate-session ambiguity fail closed.
* **One snapshot.** Every dependency read runs inside a single
  :meth:`hermes_orchestrator.db.Database.read_snapshot` -- one
  DEFERRED, writer-lock-free committed cut. The body, graph facts,
  delta, and both cursor fields therefore always describe the same
  cut, and ``since_cursor < sequence <= cursor`` holds for every
  returned delta entry.
* **Fail closed toward re-reading.** Delta relevance resolves each
  event's durable scope (see :func:`_relevant_to_seat`); an event whose
  scope cannot be resolved is reported as relevant rather than dropped,
  because a dropped event is lost the moment the caller advances its
  stored cursor.

This module is deliberately NOT a lifecycle authority: it records no
state, supersedes nothing, and never decides dispatch, admission, or
readiness on its own -- every fact it reports is read straight through
an existing reader and (per :data:`Orientation`) explicitly labeled
``unknown`` rather than guessed at when that reader could not be
consulted (an unreadable graph, a missing channel registration, a
stale continuation already on record). Its only original behavior is
compaction: picking a shared ``revision``/``cursor``, narrowing
``evidence`` to explicitly requested keys, and -- only when the
serialized FINAL body would exceed ``budget_tokens`` -- dropping whole
sections in a fixed, documented order (see :func:`orientation`).
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventRecord, EventStore
from hermes_orchestrator.execution_occupancy import SlotLimitResolver
from hermes_orchestrator.work_context import work_context

#: Fixed budget-overflow drop order (INFRA-284): evidence first (it is
#: never included unless explicitly requested, so dropping it first
#: costs a caller nothing it did not ask for), then per-assignment
#: eligibility detail (the compact ``selected_node_ids`` list stays),
#: then work detail beyond bare ids (per-assignment
#: state/branch/lease/candidate-sha and the pending-operations list;
#: assignment ids and every pending correction id are never dropped).
#: ``directive``, ``revision``/``cursor``, and ``unknowns`` are never
#: in this list -- they are never dropped at any budget.
_DROP_ORDER = ("evidence", "eligibility_detail", "work_detail")

#: The durable scope fields an event payload may carry. Every one of
#: them names a relationship this read model is already scoped by.
_SCOPE_KEYS = ("project_key", "cell_id", "session_id", "issue_id")


class SessionUnbound(LookupError):
    """``session_id`` is not bound to the supplied managed ``cell_id``
    (``work_context`` returned ``None``) -- there is no orientation to
    report."""


@dataclass(frozen=True, slots=True)
class _SeatScope:
    """The authenticated seat's own durable identity, as resolved from
    its ``work_context`` body -- the only thing a delta event is ever
    compared against."""

    project_key: str
    cell_id: str
    session_id: str
    canonical_session_id: str
    issue_ids: frozenset[str]

    @property
    def direct_ids(self) -> frozenset[str]:
        return frozenset(
            {
                self.project_key,
                self.cell_id,
                self.session_id,
                self.canonical_session_id,
            }
        ) | self.issue_ids

    def matches(self, scope: dict[str, str]) -> bool:
        if scope.get("project_key") == self.project_key:
            return True
        if scope.get("cell_id") == self.cell_id:
            return True
        session = scope.get("session_id")
        if session is not None and session in {
            self.session_id,
            self.canonical_session_id,
        }:
            return True
        issue = scope.get("issue_id")
        return issue is not None and issue in self.issue_ids


@dataclass(frozen=True, slots=True)
class Orientation:
    """The compact orientation body for one seat's session.

    ``directive``/``identity``/``work``/``eligibility``/``evidence``/
    ``unknowns``/``omissions`` are ``None`` ONLY in the ``since_cursor``
    "nothing changed AND the seat is proven healthy" case
    (:meth:`as_dict` then reports just ``revision``, ``cursor``, and
    ``delta`` -- the minimal header an unchanged healthy seat needs, no
    model turn required to re-read the rest). Otherwise every one of
    those keys is always present, even when empty (an empty
    ``unknowns`` list is itself the fact that nothing was unreadable).
    """

    revision: dict[str, Any]
    cursor: int
    directive: dict[str, Any] | None
    identity: dict[str, Any] | None
    work: dict[str, Any] | None
    eligibility: dict[str, Any] | None
    evidence: dict[str, Any] | None
    unknowns: list[dict[str, Any]] | None
    omissions: list[str] | None
    delta: dict[str, Any] | None

    def as_dict(self) -> dict[str, Any]:
        body: dict[str, Any] = {"revision": self.revision, "cursor": self.cursor}
        if self.delta is not None:
            body["delta"] = self.delta
            if self.directive is None:
                # The minimal unchanged-and-healthy header (see above).
                return body
        if self.directive is not None:
            body["directive"] = self.directive
        if self.identity is not None:
            body["identity"] = self.identity
        if self.work is not None:
            body["work"] = self.work
        if self.eligibility is not None:
            body["eligibility"] = self.eligibility
        if self.evidence is not None:
            body["evidence"] = self.evidence
        if self.unknowns is not None:
            body["unknowns"] = self.unknowns
        if self.omissions is not None:
            body["omissions"] = self.omissions
        return body


def _estimate_tokens(value: dict[str, Any]) -> int:
    """INFRA-284's documented estimator: ``len(json) / 4``."""

    return len(json.dumps(value, default=str)) // 4


def _submitted_candidate_sha(
    database: Database, *, project_key: str, issue_id: str
) -> str | None:
    """The newest worktree lease's ``submitted_candidate_sha`` for
    ``issue_id`` -- the exact read
    :func:`hermes_orchestrator.intent_revision.stale_continuations`
    already performs per issue, reused verbatim rather than
    re-derived. ``project_key`` comes from the AUTHENTICATED cell's own
    work context, never from a caller-supplied session id."""

    row = database.execute(
        "SELECT submitted_candidate_sha FROM worktree_leases "
        "WHERE project_key = ? AND issue_id = ? "
        "ORDER BY acquired_at DESC, rowid DESC LIMIT 1",
        (project_key, issue_id),
    ).fetchone()
    if row is None or row["submitted_candidate_sha"] is None:
        return None
    return str(row["submitted_candidate_sha"])


def _row_scope(
    connection: Database | sqlite3.Connection,
    sql: str,
    parameters: tuple[Any, ...],
) -> dict[str, str]:
    """One durable scope lookup: the named columns of at most one row,
    as a scope dict. A missing row (or a missing table, on a fixture
    database that predates it) resolves nothing."""

    try:
        row = connection.execute(sql, parameters).fetchone()
    except sqlite3.Error:
        return {}
    if row is None:
        return {}
    scope: dict[str, str] = {}
    for key in _SCOPE_KEYS:
        try:
            value = row[key]
        except (IndexError, KeyError):
            continue
        if isinstance(value, str) and value:
            scope[key] = value
    return scope


def _payload_scope(record: EventRecord) -> dict[str, str]:
    """The durable scope fields the writer recorded in the event itself."""

    payload = record.payload if isinstance(record.payload, dict) else {}
    scope: dict[str, str] = {}
    for key in _SCOPE_KEYS:
        value = payload.get(key)
        if isinstance(value, str) and value:
            scope[key] = value
    return scope


def _durable_scope(
    connection: Database | sqlite3.Connection, record: EventRecord
) -> dict[str, str]:
    """Resolve one event's scope from the durable row its aggregate id
    names -- the relationship the writer actually committed, never a
    guess from the id's shape."""

    aggregate_type = record.aggregate_type
    aggregate_id = record.aggregate_id
    if aggregate_type == "lead_correction":
        return _row_scope(
            connection,
            "SELECT project_key, issue_id FROM lead_corrections "
            "WHERE correction_id = ?",
            (aggregate_id,),
        )
    if aggregate_type == "control_operation":
        return _row_scope(
            connection,
            "SELECT project_key, cell_id, session_id FROM control_operations "
            "WHERE operation_id = ?",
            (aggregate_id,),
        )
    if aggregate_type == "lead_assignment":
        return _row_scope(
            connection,
            "SELECT project_key, issue_id, cell_id, session_id "
            "FROM lead_assignments WHERE assignment_id = ?",
            (aggregate_id,),
        )
    if aggregate_type == "work_node":
        return _row_scope(
            connection,
            "SELECT project_key, issue_id FROM work_nodes WHERE node_id = ?",
            (aggregate_id,),
        )
    if aggregate_type == "work_edge":
        # Sol correction 819f87ec (packet 2, Important): a work-edge
        # event's ``aggregate_id`` now carries its exact ``kind`` as a
        # ``#<kind>`` suffix on the ``to_node`` half (e.g.
        # ``packet:p->issue:I#parent``) -- migration 0109 made ``kind``
        # part of ``work_edges``'s own identity, so a 'parent' and a
        # 'prerequisite' fact at the IDENTICAL endpoint pair are two
        # independent rows; resolving scope without ``kind`` could
        # alias one sibling's event onto the other's (now-differently-
        # owned, in the cross-project case) row, or simply match
        # whichever of the two SQLite returned first. A historical
        # event recorded before this correction has no ``#<kind>``
        # suffix at all -- ``partition`` leaves ``kind`` empty for it --
        # and falls back to the old, kind-agnostic lookup so replay of
        # pre-existing events keeps resolving exactly as before.
        from_node, _, remainder = aggregate_id.partition("->")
        if not remainder:
            return {}
        to_node, has_kind, kind = remainder.partition("#")
        if has_kind:
            return _row_scope(
                connection,
                "SELECT project_key FROM work_edges "
                "WHERE from_node = ? AND to_node = ? AND kind = ?",
                (from_node, to_node, kind),
            )
        return _row_scope(
            connection,
            "SELECT project_key FROM work_edges "
            "WHERE from_node = ? AND to_node = ?",
            (from_node, to_node),
        )
    if aggregate_type == "worktree_lease":
        return _row_scope(
            connection,
            "SELECT project_key, issue_id FROM worktree_leases "
            "WHERE lease_id = ?",
            (aggregate_id,),
        )
    if aggregate_type == "subagent_packet":
        return _row_scope(
            connection,
            "SELECT project_key, issue_id, cell_id, session_id "
            "FROM subagent_packets WHERE packet_id = ?",
            (aggregate_id,),
        )
    if aggregate_type == "issue":
        scope = {"issue_id": aggregate_id}
        scope.update(
            _row_scope(
                connection,
                "SELECT project_key FROM admitted_issues WHERE issue_id = ?",
                (aggregate_id,),
            )
        )
        return scope
    if aggregate_type == "project":
        return {"project_key": aggregate_id}
    if aggregate_type == "project_cell":
        scope = {"cell_id": aggregate_id}
        scope.update(
            _row_scope(
                connection,
                "SELECT project_key, session_id FROM project_cells "
                "WHERE cell_id = ?",
                (aggregate_id,),
            )
        )
        return scope
    if aggregate_type in {"lead_session", "session", "merger_session"}:
        return {"session_id": aggregate_id}
    return {}


def _relevant_to_seat(
    connection: Database | sqlite3.Connection,
    record: EventRecord,
    scope: _SeatScope,
) -> bool:
    """Whether ``record`` can change any section of ``scope``'s seat.

    Sol correction cfa06077 packet 3: the previous heuristic asked only
    whether ``record.aggregate_id`` was literally this seat's project,
    cell, session, or one of its issue ids. Authoritative writes that
    change returned sections are keyed by other ids entirely --
    ``correction_id`` (pending corrections), ``operation_id`` (pending
    operations), ``assignment_id`` (assignments and eligibility), work
    node/edge ids (eligibility), ``lease_id`` (``submitted_candidate_sha``)
    -- so those transitions read as ``changed: false`` and were lost the
    moment the caller advanced its stored cursor.

    Resolution order, cheapest first:

    1. the aggregate id IS one of this seat's own durable ids;
    2. the durable scope fields the writer recorded in the event payload;
    3. the durable row the aggregate id names
       (:func:`_durable_scope`).

    An event whose scope cannot be resolved at all is treated as
    RELEVANT: re-reading a body that did not change costs one read,
    while dropping an event that did change loses it permanently.
    """

    if record.aggregate_id in scope.direct_ids:
        return True
    resolved = _payload_scope(record)
    if not resolved:
        resolved = _durable_scope(connection, record)
    if not resolved:
        return True  # unresolvable scope -> fail closed toward re-reading
    return scope.matches(resolved)


#: ``--evidence`` key -> extractor over the ``work_context()`` body.
#: Every value is pulled straight from an existing work-context
#: section; never re-derived.
_EVIDENCE_SOURCES: dict[str, Any] = {
    "dispatch": lambda context: context.get("dispatch"),
    "handoff": lambda context: context.get("handoff"),
    "packets": lambda context: {
        "released_packets": context.get("released_packets"),
        "active_packets": context.get("active_packets"),
    },
    "terminal_outcomes": lambda context: context.get("terminal_outcomes"),
    "channel": lambda context: context.get("channel"),
    "system": lambda context: context.get("system"),
    "ready_backlog": lambda context: context.get("ready_backlog"),
}


def orientation(
    database: Database,
    *,
    session_id: str,
    cell_id: str,
    now: datetime,
    budget_tokens: int = 1500,
    since_cursor: int | None = None,
    evidence: tuple[str, ...] = (),
    slot_limits: SlotLimitResolver,
) -> Orientation:
    """The compact orientation read for ``session_id``'s bound seat.

    ``cell_id`` is REQUIRED and is the caller's already-authenticated
    seat identity (Sol correction cfa06077 packet 1). It is carried
    verbatim into ``work_context()`` and used for every supplementary
    read, so a session that (illegitimately) maps to more than one
    active cell can never leak another cell's context, and possession
    of a valid session id alone is never authority. The CLI resolves it
    through ``cli._resolve_authenticated_seat`` -- the same
    cwd/cmux-surface boundary (plus live provisional handoff permit)
    ``work-context`` itself uses.

    Read-only: opens no write transaction and mutates nothing. Every
    dependency read runs inside ONE
    :meth:`hermes_orchestrator.db.Database.read_snapshot`, so the body,
    graph facts, delta and both cursor fields describe the same
    committed cut. Raises :class:`SessionUnbound` when ``session_id``
    is not bound to ``cell_id``.
    """

    with database.read_snapshot():
        return _orientation_in_snapshot(
            database,
            session_id=session_id,
            cell_id=cell_id,
            now=now,
            budget_tokens=budget_tokens,
            since_cursor=since_cursor,
            evidence=evidence,
            slot_limits=slot_limits,
        )


def _orientation_in_snapshot(
    database: Database,
    *,
    session_id: str,
    cell_id: str,
    now: datetime,
    budget_tokens: int,
    since_cursor: int | None,
    evidence: tuple[str, ...],
    slot_limits: SlotLimitResolver,
) -> Orientation:
    """:func:`orientation`'s body, with the one read snapshot already
    pinned by the caller. Every statement below therefore sees the same
    committed cut."""

    context = work_context(
        database,
        session_id,
        cell_id=cell_id,
        slot_limits=slot_limits,
    )
    if context is None:
        raise SessionUnbound(
            f"session {session_id} is not bound to managed cell {cell_id}"
        )

    project_key = str(context["project_key"])
    authenticated_cell_id = str(context["cell_id"])
    assignments = context["assignments"]
    intent = context["intent"]

    cursor = int(
        database.execute("SELECT COALESCE(MAX(sequence), 0) FROM events").fetchone()[
            0
        ]
    )

    # INFRA-284: the durable graph snapshot's ``as_of`` and, for each of
    # THIS seat's own assignments, the same ``parked_reason`` authority
    # ``work_context``'s own ``ready_backlog``/``graph_parked`` keys
    # already use -- a graph read failure is never fatal here either;
    # it is surfaced as an explicit ``unknowns`` entry instead. Its own
    # SAVEPOINT composes inside the enclosing read snapshot.
    graph_as_of: str | None = None
    graph_error: str | None = None
    selected_node_ids: list[str] = []
    parked_reason_by_issue: dict[str, str | None] = {}
    try:
        from hermes_orchestrator.scheduler import (
            _issue_parked_reason,
            graph_snapshot,
            selected_issue_ids,
        )

        graph, selection = graph_snapshot(
            database,
            project_key,
            now=now,
            # INFRA-358 correction 362ca8b2 P2: the orientation read
            # reports the SAME authoritative configured limit the seat's
            # dispatch owner enforces.
            slot_limit=slot_limits(project_key),
        )
        graph_as_of = graph.as_of
        selected_node_ids = list(selection.selected)
        selected_ids = selected_issue_ids(graph, selection)
        nodes_by_id = {node.node_id: node for node in graph.nodes}
        for assignment in assignments:
            issue_id = str(assignment["issue_id"])
            node = nodes_by_id.get(f"issue:{issue_id}")
            if issue_id in selected_ids:
                parked_reason_by_issue[issue_id] = None
            elif node is not None and node.state == "running":
                # An assignment already in development is not a dispatch
                # candidate at all -- the graph records no parked reason
                # for a running node, so name the running execution
                # rather than the generic "not selected" fallback.
                # INFRA-604: a running node parked on a pending product
                # decision says so ("awaiting decision <id>").
                parked_reason_by_issue[issue_id] = (
                    node.parked_reason or "execution is running"
                )
            else:
                parked_reason_by_issue[issue_id] = _issue_parked_reason(
                    graph, issue_id
                )
    except Exception as exc:  # surfaced as an `unknowns` entry, never fatal
        graph_error = str(exc)

    revision = {
        "cursor": cursor,
        "graph_as_of": graph_as_of,
        "seat_revision": intent["seat_revision"],
    }

    # INFRA-284: `since_cursor` delta, scoped to THIS seat by the
    # durable relevance resolver -- never a payload body, per the
    # September 14 scope. Bounded to the snapshot cursor as an explicit
    # invariant: `since_cursor < sequence <= cursor` for every entry.
    delta: dict[str, Any] | None = None
    if since_cursor is not None:
        seat_scope = _SeatScope(
            project_key=project_key,
            cell_id=authenticated_cell_id,
            session_id=str(context["session_id"]),
            canonical_session_id=str(context["canonical_session_id"]),
            issue_ids=frozenset(
                str(assignment["issue_id"]) for assignment in assignments
            ),
        )
        records = [
            record
            # Bound the delta to the snapshot cursor. ``list_after``
            # already guarantees the lower bound; the upper bound can
            # only ever bite if a future caller reads the cursor and the
            # events outside one snapshot, which is exactly the defect
            # this filter and the assertion below exist to refuse.
            for record in EventStore(database).list_after(since_cursor)
            if record.sequence <= cursor
            and _relevant_to_seat(database, record, seat_scope)
        ]
        for record in records:
            if not since_cursor < record.sequence <= cursor:
                raise RuntimeError(
                    f"orientation delta invariant violated: event "
                    f"{record.sequence} is outside "
                    f"({since_cursor}, {cursor}]"
                )
        events: list[dict[str, Any]] = [
            {
                "event_type": record.event_type,
                "aggregate_type": record.aggregate_type,
                "aggregate_id": record.aggregate_id,
                "sequence": record.sequence,
                "occurred_at": record.occurred_at,
            }
            for record in records
        ]
        delta = {"changed": bool(events), "events": events}

    # INFRA-327: reuse work-context's own directive/provenance fields
    # verbatim -- never reinterpreted.
    directive = {
        "seat_revision": intent["seat_revision"],
        "latest_human_input": intent["latest_human_input"],
        "pause": intent["pause"],
        "project_paused": intent["project_paused"],
        "continuation_fenced": intent["continuation_fenced"],
    }

    identity = {
        "session_id": context["session_id"],
        "canonical_session_id": context["canonical_session_id"],
        "cell_id": authenticated_cell_id,
        "project_key": project_key,
        "profile_alias": context["profile_alias"],
        "roles": context.get("roles"),
    }

    # Narrowed to the AUTHENTICATED cell as well as the session: a
    # session id that maps to more than one active cell can never
    # surface another cell's published operations here.
    pending_operations = [
        {"id": operation.operation_id, "kind": operation.kind}
        for operation in ControlOperations(
            database, events=EventStore(database)
        ).pending_for_session(session_id)
        if operation.cell_id == authenticated_cell_id
    ]
    pending_corrections = {
        "count": len(context["pending_corrections"]),
        "ids": [
            str(correction["correction_id"])
            for correction in context["pending_corrections"]
        ],
    }
    full_work = {
        "assignments": [
            {
                "issue_id": str(assignment["issue_id"]),
                "state": str(assignment["state"]),
                "branch": (
                    assignment["worktree"]["branch"]
                    if assignment["worktree"]
                    else None
                ),
                "lease_state": (
                    assignment["worktree"]["lease_state"]
                    if assignment["worktree"]
                    else None
                ),
                "submitted_candidate_sha": _submitted_candidate_sha(
                    database,
                    project_key=project_key,
                    issue_id=str(assignment["issue_id"]),
                ),
            }
            for assignment in assignments
        ],
        "pending_corrections": pending_corrections,
        "pending_operations": pending_operations,
    }
    trimmed_work = {
        "assignment_issue_ids": [
            str(assignment["issue_id"]) for assignment in assignments
        ],
        "pending_corrections": pending_corrections,
    }

    full_eligibility = {
        "selected_node_ids": selected_node_ids,
        "assignments": [
            {
                "issue_id": str(assignment["issue_id"]),
                "parked_reason": parked_reason_by_issue.get(
                    str(assignment["issue_id"])
                ),
            }
            for assignment in assignments
        ],
    }
    trimmed_eligibility = {"selected_node_ids": selected_node_ids}

    # Sol correction cfa06077 packet 4: unknowns and health are derived
    # BEFORE the collapse decision below -- a graph read failure, an
    # inactive/never-registered channel, or a recorded stale
    # continuation must never be collapsed into the same minimal header
    # a healthy unchanged seat gets.
    requested_evidence: dict[str, Any] = {}
    unknowns: list[dict[str, Any]] = []
    for key in dict.fromkeys(evidence):  # de-duplicate, keep first order
        source = _EVIDENCE_SOURCES.get(key)
        if source is None:
            requested_evidence[key] = None
            unknowns.append({"kind": "evidence_key_unrecognized", "key": key})
        else:
            requested_evidence[key] = source(context)

    if graph_error is not None:
        unknowns.append({"kind": "graph_error", "detail": graph_error})
    registration = context["channel"]["registration"]
    if not registration["active"]:
        unknowns.append(
            {"kind": "channel_registration", "detail": registration["reason"]}
        )
    for stale in intent.get("stale_continuations") or []:
        unknowns.append(
            {
                "kind": "stale_continuation",
                "event_id": stale.get("event_id"),
                "reason": stale.get("reason"),
            }
        )

    healthy = (
        not unknowns
        and graph_error is None
        and directive["pause"] is None
        and not directive["project_paused"]
        and not directive["continuation_fenced"]
    )
    if delta is not None and not delta["changed"] and healthy:
        return Orientation(
            revision=revision,
            cursor=cursor,
            directive=None,
            identity=None,
            work=None,
            eligibility=None,
            evidence=None,
            unknowns=None,
            omissions=None,
            delta=delta,
        )

    # INFRA-284: budget enforcement -- drop whole sections in the fixed
    # order documented on `_DROP_ORDER`, recording each one dropped.
    # `directive`, `revision`/`cursor`, and `unknowns` are never in this
    # loop; `work`'s trimmed form still carries every assignment id and
    # every pending correction id.
    #
    # Sol correction cfa06077 packet 5: every fit check serializes the
    # PROSPECTIVE FINAL shape -- the exact `as_dict()` the caller
    # receives, including `delta` and the omissions list accumulated so
    # far -- and is re-checked after each drop, so a body that only fits
    # before its own disclosure is added is never mistaken for a fit.
    work_section: dict[str, Any] = full_work
    eligibility_section: dict[str, Any] = full_eligibility
    evidence_section: dict[str, Any] | None = requested_evidence or None
    omissions: list[str] = []

    def _prospective() -> dict[str, Any]:
        return Orientation(
            revision=revision,
            cursor=cursor,
            directive=directive,
            identity=identity,
            work=work_section,
            eligibility=eligibility_section,
            evidence=evidence_section,
            unknowns=unknowns,
            omissions=omissions,
            delta=delta,
        ).as_dict()

    for section in _DROP_ORDER:
        if _estimate_tokens(_prospective()) <= budget_tokens:
            break
        if section == "evidence":
            if evidence_section is not None:
                evidence_section = None
                omissions.append("evidence")
        elif section == "eligibility_detail":
            if eligibility_section is not trimmed_eligibility:
                eligibility_section = trimmed_eligibility
                omissions.append("eligibility_detail")
        elif section == "work_detail" and work_section is not trimmed_work:
            work_section = trimmed_work
            omissions.append("work_detail")

    return Orientation(
        revision=revision,
        cursor=cursor,
        directive=directive,
        identity=identity,
        work=work_section,
        eligibility=eligibility_section,
        evidence=evidence_section,
        unknowns=unknowns,
        omissions=omissions,
        delta=delta,
    )


def render_orientation_text(result: Orientation) -> str:
    """A short human-readable summary -- the CLI's non-``--json`` view."""

    body = result.as_dict()
    if "directive" not in body:
        return f"orientation: unchanged (cursor={body['cursor']})"
    seat_revision = body["revision"].get("seat_revision")
    lines = [f"cursor={body['cursor']} seat_revision={seat_revision}"]
    directive = body.get("directive") or {}
    if directive.get("pause"):
        lines.append(f"paused: {directive['pause'].get('reason')}")
    if directive.get("continuation_fenced"):
        lines.append("continuation fenced")
    work = body.get("work") or {}
    assignment_count = len(
        work.get("assignments") or work.get("assignment_issue_ids") or []
    )
    lines.append(f"assignments={assignment_count}")
    corrections = work.get("pending_corrections") or {}
    lines.append(f"pending_corrections={corrections.get('count', 0)}")
    unknowns = body.get("unknowns") or []
    if unknowns:
        lines.append(f"unknowns={len(unknowns)}")
    omissions = body.get("omissions") or []
    if omissions:
        lines.append(f"omissions={','.join(omissions)}")
    return "\n".join(lines)
