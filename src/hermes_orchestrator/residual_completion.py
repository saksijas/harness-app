"""Residual work inventory and disposition resolver (INFRA-274).

Gating ``queue.py``'s ``complete`` on "did the Implementer say so" lets an
issue project Done while a review still needs corrections, a delegated
packet is still reserved, a managed child is still running, a work
claim is still open, a lead assignment is still live, a roadmap work
node still references the issue, or a lead handoff for one of its
cells is still outstanding. This module is a thin PURE pair, mirroring
``lane_intent.py``'s split: :func:`observe_residuals` only ever reads
durable rows through :meth:`Database.execute`, never
:meth:`Database.transaction`, and :func:`resolve_residual_disposition`
is a pure function of an already-observed inventory plus an optional
operator disposition.

This is NOT a second completion state machine. It never closes a
claim, supersedes an assignment, or writes anything else -- later
slices wire :func:`observe_residuals` and
:func:`resolve_residual_disposition` into ``reviews.py``'s
``_project_after_merge`` and ``queue.py``'s ``complete`` themselves.

Durable sources read by :func:`observe_residuals` (never live-measured
here), and the terminal-state vocabulary confirmed for each by reading
its owning module and migration (never guessed):

    reviews            -- ``reviews.py`` has no single exported
                           terminal-state constant for "does this row
                           still block completion" (its own
                           ``_LIVE_STATES`` at reviews.py:99 answers a
                           different question -- which row currently
                           owns the issue's review slot, and counts
                           ``merged`` as still "live" for that purpose).
                           Reading every ``_transition(record, ...)``
                           call site confirms the full vocabulary is
                           ``approved``, ``corrections_required``,
                           ``merged``, ``blocked``,
                           ``reconciliation_required``, ``superseded``
                           (reviews.py:1349), ``qa_rejected``
                           (reviews.py:3326-3328), and ``stale``
                           (reviews.py:2645-2650, introduced after the
                           migration 0008 comment was written and not
                           listed there). Of those, ``merged``,
                           ``superseded``, ``qa_rejected``, and
                           ``stale`` are each a dead end for THAT row
                           (a merged review is the desired outcome, not
                           a residual; the other three are superseded
                           or invalidated rows that will never be
                           read again by ``current_review()``, which
                           excludes them from ``_LIVE_STATES`` too) --
                           see ``_REVIEW_TERMINAL_STATES`` below.
    subagent_packets   -- migration 0045: ``state`` CHECK is
                           ``planned``, ``reserved``, ``returned``,
                           ``failed``, ``rejected``, ``accepted``.
                           Keyed directly to the issue by its own
                           ``issue_id`` column (no session/cell
                           indirection needed).
    lead_children      -- migration 0043: ``state`` CHECK is
                           ``started``, ``completed``. Keyed only by
                           ``session_id`` (no ``issue_id`` or
                           ``packet_id`` column -- see
                           ``lead_children.py``'s own docstring around
                           ``ActiveChild``), so a started row can NEVER
                           be attributed to an issue by session
                           membership alone: every issue whose live
                           assignment names the SAME lead session would
                           otherwise inherit every OTHER issue's
                           current children too, which is exactly how
                           one live child of a shared lead session
                           blocked completion for every old issue ever
                           assigned to that session (INFRA-322, repair
                           item 3). A same-issue NONTERMINAL packet on
                           the shared session is not enough either (Sol
                           correction 508046b3, packet C02): scoping by
                           "this issue has SOME nonterminal packet on a
                           session this child happens to sit in" still
                           attributes every OTHER issue's own bound
                           child to this issue whenever two issues'
                           packets are reserved through the same lead
                           session.

                           Sol correction 8e5d1413: ``ActiveChild.
                           child_id`` is NOT the same identity as
                           ``subagent_packets.tool_use_id``.
                           ``child_id`` is the SubagentStart/SubagentStop
                           hook's lifecycle agent id; ``tool_use_id`` is
                           the PreToolUse invocation id that reserved a
                           packet. They are different namespaces from
                           different hook events, and the producer never
                           claims otherwise -- an independent
                           migrated-database probe seeding the real
                           namespace shape (a reserved packet's
                           ``tool_use_id`` and a started child's
                           ``child_id`` as the genuinely distinct values
                           they are) returns no child for either the
                           inventory or the finalizer under the old
                           "``tool_use_id`` equals ``child_id``" rule.
                           The only evidenced mapping between the two is
                           migration 0097's ``lead_child_invocations``
                           table (``session_id``, ``child_id``,
                           ``tool_use_id``, ``source``, ``bound_at``),
                           captured from the lead transcript's Agent
                           launch results and task notifications by the
                           child-start/stop hooks and the children
                           accounting sweep
                           (``LeadChildTracker.bind_invocations``,
                           ``child_evidence.scan_invocation_bindings``).
                           A child with exactly one distinct
                           ``tool_use_id`` row in its session, claimed
                           by no other child in that session, is BOUND
                           to that ``tool_use_id``; a child with more
                           than one distinct ``tool_use_id`` row, or
                           whose ``tool_use_id`` is also claimed by
                           another child in the same session, is
                           AMBIGUOUS over its candidate ``tool_use_id``
                           values; a child with no row at all is
                           UNBOUND. A started ``lead_children`` row is a
                           residual of THIS issue only when it is BOUND
                           to a ``tool_use_id`` such that the PAIR
                           (``session_id``, ``tool_use_id``) equals a
                           nonterminal ``subagent_packets`` row's own
                           (``session_id``, ``tool_use_id``) (state in
                           ``_PACKET_NONTERMINAL_STATES``) for THIS SAME
                           issue carries (blocking, state ``started``),
                           or AMBIGUOUS with one of its candidate
                           ``tool_use_id`` values pairing with the same
                           session to match such a packet (blocking,
                           state ``ambiguous`` -- failing CLOSED for
                           this issue rather than guessing which packet
                           the child really belongs to), AND the
                           child's own session is one of the issue's
                           currently live assignment sessions (see
                           ``lead_assignments`` below; that scoping is
                           kept in addition) or a session one of those
                           assignments was rebound from on a seat
                           rotation (INFRA-281). Matching is on
                           the (session, invocation) PAIR, never the
                           invocation id alone (Sol correction
                           6fab3b62): a packet's ``tool_use_id`` reused
                           in another session never matches a child
                           bound in that other session, since
                           ``lead_child_invocations.session_id`` is
                           always the same session as the started
                           child's own ``lead_children.session_id``.
                           This is exact, evidenced per-child
                           attribution through the invocation table,
                           never session-level or existential ("this
                           issue has A packet somewhere on this
                           session") inference, and never a
                           ``child_id``/``tool_use_id`` equality guess.
                           An UNBOUND started child, or one bound (or
                           ambiguously bound) only to tool-use ids that
                           belong to no nonterminal packet of this
                           issue, is not observed as a residual for ANY
                           issue -- not even a non-blocking one -- and
                           it never suppresses the packet residual
                           itself, which blocks (or not) purely by its
                           own state regardless of whether its child can
                           be attributed.
    work_claims        -- migration 0062: ``state`` CHECK is
                           ``active``, ``closed``. Keyed directly to
                           the issue by its own ``issue_id`` column --
                           this is the cell OWNERSHIP ledger the
                           migration's own comment describes.
    lead_assignments   -- migration 0039: ``state`` CHECK is
                           ``published``, ``acknowledged``,
                           ``superseded``. Keyed directly to the issue
                           by its own ``issue_id`` column.
    work_nodes         -- migration 0070: ``state`` CHECK is
                           ``planned``, ``running``, ``blocked``,
                           ``done``, ``cancelled``. Keyed to the issue
                           by its own ``issue_id`` column; terminal set
                           ``("done", "cancelled")`` confirmed against
                           ``project_work_graph.py``'s own
                           ``_TERMINAL_STATES`` (project_work_graph.py:87),
                           landed by the sibling INFRA-274 packet
                           extending that module -- read here, never
                           written.
    handoffs           -- migration 0002 (plus 0051's additive
                           ``replacement_profile_alias``): the
                           ``state`` column carries NO CHECK
                           constraint, and reading every write site
                           (``handoffs.py``'s ``submit`` inserts
                           ``'submitted'``; its ``acknowledge`` is the
                           only place that ever writes a different
                           value, ``'acknowledged'``; ``lead_rotation.py``'s
                           ``_RESUMABLE_HANDOFF_STATES`` at
                           lead_rotation.py:65 confirms those are the
                           only two values any code ever produces) --
                           NO terminal value is ever written anywhere.
                           ``_REVIEW_TERMINAL_STATES``-style filtering
                           is therefore impossible for this table by
                           state alone: every handoff row this module
                           can see is, by the schema's own letter,
                           nonterminal. See the CAVEAT below.
                           ``handoffs`` also carries no ``issue_id`` or
                           ``session_id`` column, only ``cell_id`` --
                           scoped here through the issue's currently
                           OPEN ``work_claims`` cell ids (migration
                           0062's own doc comment: "work_claims is cell
                           OWNERSHIP ... which cell is doing
                           development, harness, or review work on
                           which issue").

HANDOFF RULE: ``handoffs.state`` never reaches a terminal value in this
codebase (only ``submitted`` and ``acknowledged`` are ever written), and
every real consumer (``lead_rotation.py``'s ``_newest_handoff_id``,
``cli.py``'s ``_pending_rotation_work``) reads only the NEWEST row per
cell. This module does the same: for each cell the issue currently
holds an active work claim on, only the newest handoff row is
observed, and it blocks completion only while it is still
``submitted`` (published but not yet consumed by a replacement). An
``acknowledged`` newest handoff is a consumed rotation and is reported
with ``blocking=False``; older rows are never reported. A stale,
already-consumed handoff therefore never blocks an issue.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from hermes_orchestrator.db import Database

ResidualKind = Literal[
    "review", "packet", "child", "claim", "assignment", "work_node", "handoff"
]

#: reviews.py's full observed ``state`` vocabulary (every ``_transition``
#: call site -- see the module docstring above) minus the four dead-end
#: values a row never leaves: the successful outcome (``merged``) and
#: the three ways a row is superseded or invalidated without ever being
#: read again (``superseded``, ``qa_rejected``, ``stale``).
_REVIEW_TERMINAL_STATES = ("merged", "superseded", "qa_rejected", "stale")

#: migration 0045's ``subagent_packets.state`` CHECK, minus the three
#: settled terminal values (``failed``, ``rejected``, ``accepted``): a
#: terminal packet is never a residual at all, so it is not even
#: observed below.
_PACKET_NONTERMINAL_STATES = ("planned", "reserved", "returned")

#: migration 0039's live (non-``superseded``) ``lead_assignments.state``
#: values.
_ASSIGNMENT_LIVE_STATES = ("published", "acknowledged")

#: migration 0070's ``work_nodes.state`` values that are not
#: ``project_work_graph.py``'s own ``_TERMINAL_STATES``
#: (project_work_graph.py:87 -- ``("done", "cancelled")``).
_WORK_NODE_NONTERMINAL_STATES = ("planned", "running", "blocked")


@dataclass(frozen=True, slots=True)
class NonterminalResidual:
    """One durable row that has not reached a terminal state for the
    issue -- read verbatim, never re-derived from git or Linear.

    Reviewer correction (revision fingerprint): ``revision`` is a
    sha256 digest over exactly this row's behavior-bearing durable
    fields (never the whole row, and never anything measured live) --
    see :func:`_revision_digest` and each ``_observe_*`` function
    below for the per-kind field list. Two observations of the SAME
    identity carrying the SAME ``revision`` are the same durable
    content; a changed ``revision`` under an unchanged identity means
    the underlying row materially changed since it was last observed,
    which :mod:`residual_dispositions` and :mod:`completion_barrier`
    use to invalidate a disposition's frozen coverage (INFRA-274,
    second reviewer correction, packet 2).
    """

    kind: ResidualKind
    identity: str
    state: str
    blocking: bool
    revision: str


@dataclass(frozen=True, slots=True)
class ResidualInventory:
    """The complete, point-in-time set of nonterminal rows for one
    issue, sorted deterministically by ``(kind, identity)``."""

    project_key: str
    issue_id: str
    residuals: tuple[NonterminalResidual, ...]
    observed_at: str

    @property
    def blocking(self) -> tuple[NonterminalResidual, ...]:
        return tuple(residual for residual in self.residuals if residual.blocking)

    @property
    def is_clear(self) -> bool:
        return len(self.blocking) == 0


def _revision_digest(fields: Mapping[str, object]) -> str:
    """A stable sha256 digest over one row's behavior-bearing fields.

    Reviewer correction (revision fingerprint): canonical JSON (sorted
    keys, no incidental whitespace) so field order never perturbs the
    digest; every value is already a plain JSON-safe type (``str``,
    ``int``, or ``None``) by the time a caller builds ``fields``.
    """

    text = json.dumps(fields, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def observe_residuals(
    database: Database | sqlite3.Connection,
    *,
    project_key: str,
    issue_id: str,
    now: Callable[[], datetime] | None = None,
) -> ResidualInventory:
    """Read every durable row that still blocks -- or, for a stale
    unbound packet, does not block -- this issue's completion.

    Only ``.execute()`` is ever called on ``database`` -- never
    :meth:`Database.transaction` -- so this function cannot write
    anything even if it tried. Accepts either a
    :class:`~hermes_orchestrator.db.Database` or an already-open
    ``sqlite3.Connection`` (both expose ``.execute``), the same dual
    acceptance :func:`~hermes_orchestrator.project_work_graph.
    issue_execution_active` and :meth:`~hermes_orchestrator.
    residual_dispositions.ResidualDispositionStore.latest_applied`
    offer, so a caller already holding an open transaction (INFRA-274's
    completion barrier) can observe residuals on that SAME connection.
    """

    moment = now() if now is not None else datetime.now(UTC)

    residuals: list[NonterminalResidual] = []
    residuals.extend(_observe_reviews(database, issue_id))
    residuals.extend(_observe_packets(database, issue_id))

    assignment_residuals, assignment_sessions = _observe_assignments(
        database, issue_id
    )
    residuals.extend(assignment_residuals)
    residuals.extend(_observe_children(database, issue_id, assignment_sessions))

    claim_residuals, claim_cells = _observe_claims(database, issue_id)
    residuals.extend(claim_residuals)
    residuals.extend(_observe_handoffs(database, claim_cells))

    residuals.extend(
        _observe_work_nodes(database, project_key=project_key, issue_id=issue_id)
    )

    residuals.sort(key=lambda residual: (residual.kind, residual.identity))
    return ResidualInventory(
        project_key=project_key,
        issue_id=issue_id,
        residuals=tuple(residuals),
        observed_at=moment.isoformat(),
    )


def _observe_reviews(
    database: Database, issue_id: str
) -> list[NonterminalResidual]:
    placeholders = ",".join("?" for _ in _REVIEW_TERMINAL_STATES)
    rows = database.execute(
        f"SELECT review_id, state, reviewed_sha, updated_at FROM reviews "
        f"WHERE issue_id = ? AND state NOT IN ({placeholders})",
        (issue_id, *_REVIEW_TERMINAL_STATES),
    ).fetchall()
    residuals = []
    for row in rows:
        state = str(row["state"])
        residuals.append(
            NonterminalResidual(
                kind="review",
                identity=str(row["review_id"]),
                state=state,
                blocking=True,
                revision=_revision_digest(
                    {
                        "state": state,
                        "reviewed_sha": str(row["reviewed_sha"]),
                        "updated_at": str(row["updated_at"]),
                    }
                ),
            )
        )
    return residuals


def _observe_packets(
    database: Database, issue_id: str
) -> list[NonterminalResidual]:
    placeholders = ",".join("?" for _ in _PACKET_NONTERMINAL_STATES)
    rows = database.execute(
        f"SELECT packet_id, state, allowed_files_json, model_tier, effort, "
        f"tool_use_id, session_id FROM subagent_packets WHERE issue_id = ? "
        f"AND state IN ({placeholders})",
        (issue_id, *_PACKET_NONTERMINAL_STATES),
    ).fetchall()
    residuals = []
    for row in rows:
        state = str(row["state"])
        residuals.append(
            NonterminalResidual(
                kind="packet",
                identity=str(row["packet_id"]),
                state=state,
                # Rule 8: a stale historical ``planned`` packet was
                # never bound to a spawned subagent and never will be
                # -- only a currently ``reserved`` (or already
                # ``returned``, awaiting acceptance) packet is bound
                # work that must finish first.
                blocking=state != "planned",
                revision=_revision_digest(
                    {
                        "state": state,
                        "allowed_files_json": str(row["allowed_files_json"]),
                        "model_tier": str(row["model_tier"]),
                        "effort": str(row["effort"]),
                        "tool_use_id": (
                            None
                            if row["tool_use_id"] is None
                            else str(row["tool_use_id"])
                        ),
                        "session_id": str(row["session_id"]),
                    }
                ),
            )
        )
    return residuals


def _observe_assignments(
    database: Database, issue_id: str
) -> tuple[list[NonterminalResidual], tuple[str, ...]]:
    """Live assignment residuals, plus the distinct session ids they
    name -- the issue's "active assignment sessions" ``lead_children``
    (which has no ``issue_id`` column of its own) is scoped by.

    INFRA-281: the session set also includes every session a live
    assignment was rebound FROM (``assignment.rebound``'s
    ``from_session_id``, written by ``LeadAssignments.rebind_cell_in``
    in the rotation's own transfer transaction). A rotation moves the
    assignment to the successor, but a child the retired predecessor
    started stays keyed to the predecessor's session; without this it
    drops out of the inventory while it is still running. The child
    must still pair with a nonterminal packet of THIS issue in its own
    session (``_observe_children``), so widening the session set never
    attributes another issue's child.
    """

    placeholders = ",".join("?" for _ in _ASSIGNMENT_LIVE_STATES)
    rows = database.execute(
        f"SELECT assignment_id, state, session_id, instruction_id, cell_id "
        f"FROM lead_assignments WHERE issue_id = ? AND state IN ({placeholders})",
        (issue_id, *_ASSIGNMENT_LIVE_STATES),
    ).fetchall()
    residuals = [
        NonterminalResidual(
            kind="assignment",
            identity=str(row["assignment_id"]),
            state=str(row["state"]),
            blocking=True,
            revision=_revision_digest(
                {
                    "state": str(row["state"]),
                    "instruction_id": str(row["instruction_id"]),
                    "cell_id": str(row["cell_id"]),
                    "session_id": str(row["session_id"]),
                }
            ),
        )
        for row in rows
    ]
    sessions = {str(row["session_id"]) for row in rows}
    sessions.update(
        _rebound_from_sessions(database, [str(row["assignment_id"]) for row in rows])
    )
    return residuals, tuple(sorted(sessions))


def _rebound_from_sessions(
    database: Database, assignment_ids: list[str]
) -> set[str]:
    """Every session the given assignments were rebound from on a seat
    transfer (INFRA-281). Each hop is its own ``assignment.rebound``
    event, so a chain of rotations yields every predecessor."""

    if not assignment_ids:
        return set()
    placeholders = ",".join("?" for _ in assignment_ids)
    rows = database.execute(
        "SELECT json_extract(payload_json, '$.from_session_id') AS from_session "
        "FROM events WHERE aggregate_type = 'lead_assignment' "
        f"AND aggregate_id IN ({placeholders}) "
        "AND event_type = 'assignment.rebound'",
        tuple(assignment_ids),
    ).fetchall()
    return {str(row["from_session"]) for row in rows if row["from_session"]}


def _child_invocation_binding(
    database: Database, session_id: str, child_id: str
) -> tuple[str, frozenset[str]]:
    """Resolve one child's lifecycle-to-invocation mapping from
    migration 0097's ``lead_child_invocations`` -- the only evidenced
    join between ``lead_children.child_id`` (the hook lifecycle agent
    id) and ``subagent_packets.tool_use_id`` (the reserving invocation
    id); see the module docstring's ``lead_children`` entry (Sol
    correction 8e5d1413) for why these are different namespaces that
    are never compared directly.

    Returns ``("bound", {tool_use_id})`` when exactly one distinct
    ``tool_use_id`` row exists for this ``(session_id, child_id)`` AND
    no other ``child_id`` in the same session claims that same
    ``tool_use_id``; ``("ambiguous", candidates)`` when this child has
    more than one distinct ``tool_use_id`` row, or its single row's
    ``tool_use_id`` is also claimed by another child in the session
    (``candidates`` is every ``tool_use_id`` this child's own rows
    name); or ``("unbound", frozenset())`` when no row exists at all.
    """

    rows = database.execute(
        "SELECT DISTINCT tool_use_id FROM lead_child_invocations "
        "WHERE session_id = ? AND child_id = ?",
        (session_id, child_id),
    ).fetchall()
    candidates = frozenset(str(row["tool_use_id"]) for row in rows)
    if not candidates:
        return "unbound", frozenset()
    if len(candidates) > 1:
        return "ambiguous", candidates
    (only_candidate,) = tuple(candidates)
    shared = database.execute(
        "SELECT 1 FROM lead_child_invocations WHERE session_id = ? "
        "AND tool_use_id = ? AND child_id != ? LIMIT 1",
        (session_id, only_candidate, child_id),
    ).fetchone()
    if shared is not None:
        return "ambiguous", candidates
    return "bound", candidates


def _observe_children(
    database: Database, issue_id: str, session_ids: tuple[str, ...]
) -> list[NonterminalResidual]:
    """A started ``lead_children`` row is a residual of ``issue_id``
    only through an EVIDENCED ``lead_child_invocations`` binding (Sol
    correction 8e5d1413) to a ``tool_use_id`` such that the PAIR
    (``session_id``, ``tool_use_id``) equals a nonterminal
    ``subagent_packets`` row's own (``session_id``, ``tool_use_id``)
    for this SAME ``issue_id`` (Sol correction 6fab3b62 -- matching the
    invocation id alone, discarding which session it was reserved and
    bound under, lets a ``tool_use_id`` reused in another session
    misattribute that OTHER session's child to this issue), AND the
    child's own session is one of ``session_ids`` (the issue's live
    assignment sessions plus the sessions they were rebound from on a
    seat rotation -- see :func:`_observe_assignments`).
    ``lead_children.child_id`` (the hook lifecycle agent id) is NEVER
    compared directly to ``subagent_packets.tool_use_id`` (the
    reserving invocation id) -- see :func:`_child_invocation_binding`
    and the module docstring's ``lead_children`` entry for why those
    are different namespaces and for the BOUND/AMBIGUOUS/UNBOUND
    vocabulary.

    A BOUND child attributed to this issue reports ``state="started"``;
    an AMBIGUOUS child whose candidate ``tool_use_id`` values include
    one whose (session, tool_use_id) pair names one of this issue's
    nonterminal packets reports ``state="ambiguous"`` -- failing CLOSED
    (still blocking) rather than guessing which packet the child truly
    belongs to. An UNBOUND child, or one whose only candidate(s) pair
    with no nonterminal packet of this issue, is never a residual of
    this issue -- not even a non-blocking one -- regardless of whether
    some OTHER packet (this issue's or another issue's) sits on the
    same session; the packet residual itself is entirely unaffected by
    whether its child can be attributed (see ``_observe_packets``).
    """

    if not session_ids:
        return []
    session_placeholders = ",".join("?" for _ in session_ids)
    packet_placeholders = ",".join("?" for _ in _PACKET_NONTERMINAL_STATES)
    packet_rows = database.execute(
        "SELECT session_id, tool_use_id FROM subagent_packets "
        f"WHERE issue_id = ? AND state IN ({packet_placeholders}) "
        "AND tool_use_id IS NOT NULL",
        (issue_id, *_PACKET_NONTERMINAL_STATES),
    ).fetchall()
    issue_invocations = frozenset(
        (str(row["session_id"]), str(row["tool_use_id"])) for row in packet_rows
    )
    if not issue_invocations:
        return []
    child_rows = database.execute(
        "SELECT child_id, session_id, started_at FROM lead_children "
        f"WHERE session_id IN ({session_placeholders}) AND state = 'started'",
        session_ids,
    ).fetchall()
    residuals: list[NonterminalResidual] = []
    for row in child_rows:
        child_id = str(row["child_id"])
        child_session_id = str(row["session_id"])
        started_at = str(row["started_at"])
        status, candidates = _child_invocation_binding(
            database, child_session_id, child_id
        )
        if status == "unbound":
            continue
        if status == "bound":
            (tool_use_id,) = tuple(candidates)
            if (child_session_id, tool_use_id) not in issue_invocations:
                continue
            state = "started"
        else:
            candidate_pairs = frozenset(
                (child_session_id, candidate) for candidate in candidates
            )
            if not candidate_pairs & issue_invocations:
                continue
            state = "ambiguous"
        residuals.append(
            NonterminalResidual(
                kind="child",
                identity=child_id,
                state=state,
                blocking=True,
                revision=_revision_digest(
                    {
                        "state": state,
                        "child_id": child_id,
                        "started_at": started_at,
                    }
                ),
            )
        )
    return residuals


def _observe_claims(
    database: Database, issue_id: str
) -> tuple[list[NonterminalResidual], tuple[str, ...]]:
    """Active claim residuals, plus the distinct cell ids they name --
    the issue's currently owned cells ``handoffs`` (which has no
    ``issue_id`` column of its own) is scoped by."""

    rows = database.execute(
        "SELECT claim_id, state, cell_id, role, opened_at FROM work_claims "
        "WHERE issue_id = ? AND state = 'active'",
        (issue_id,),
    ).fetchall()
    residuals = [
        NonterminalResidual(
            kind="claim",
            identity=str(row["claim_id"]),
            state=str(row["state"]),
            blocking=True,
            revision=_revision_digest(
                {
                    "state": str(row["state"]),
                    "role": str(row["role"]),
                    "cell_id": str(row["cell_id"]),
                    "opened_at": str(row["opened_at"]),
                }
            ),
        )
        for row in rows
    ]
    cells = tuple(sorted({str(row["cell_id"]) for row in rows}))
    return residuals, cells


def _observe_handoffs(
    database: Database, cell_ids: tuple[str, ...]
) -> list[NonterminalResidual]:
    if not cell_ids:
        return []
    residuals: list[NonterminalResidual] = []
    for cell_id in cell_ids:
        # Newest row per cell, exactly as every real consumer of this
        # table reads it (see the module docstring's HANDOFF RULE).
        row = database.execute(
            "SELECT handoff_id, state, updated_at FROM handoffs WHERE cell_id = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (cell_id,),
        ).fetchone()
        if row is None:
            continue
        state = str(row["state"])
        residuals.append(
            NonterminalResidual(
                kind="handoff",
                identity=str(row["handoff_id"]),
                state=state,
                blocking=state == "submitted",
                revision=_revision_digest(
                    {"state": state, "updated_at": str(row["updated_at"])}
                ),
            )
        )
    return residuals


def _observe_work_nodes(
    database: Database, *, project_key: str, issue_id: str
) -> list[NonterminalResidual]:
    """Every nonterminal work node of this issue EXCEPT the one its own
    Done write settles.

    INFRA-408: ``queue.py``'s Done branch completes the roadmap node
    bound to ``issue:<issue_id>`` in the SAME transaction as the
    ``admitted_issues`` update (``graph_lifecycle.
    complete_bound_node_in``). Reporting that node here as a blocking
    residual made the issue's completion its own prerequisite: the
    barrier held the issue at ``review``, the node stayed ``planned``,
    and only a human running ``completion-dispose --disposition
    obsolete`` could break the cycle -- the recurring gap that stranded
    1ALL-3434, 3340, 3042, 2986 and 3027 on 2026-09-20, each one
    holding a development-lane slot while it waited.

    So exactly that node is skipped, and nothing else is:
    ``graph_lifecycle.node_settled_by_issue_completion_in`` names it
    only when the issue's Done write genuinely settles it. A node with
    a ``verification_receipt`` policy, a ``review_merged`` policy still
    short of its proof, or no binding to this issue at all is
    outstanding work after the issue completes and still blocks.

    This is the narrowing ``tests/test_task_completion_successors.py``'s
    own module docstring already describes as INFRA-349's ("a bound
    roadmap node whose OWN completion policy will settle automatically
    the instant its issue reaches done -- ``manual`` always,
    ``review_merged`` once its named review is proven merged -- is no
    longer reported as a blocking residual at all, since no operator
    decision is needed for it any more"). It was written down and never
    landed here; INFRA-408 is the live outage that found the drift.
    """

    from hermes_orchestrator.graph_lifecycle import (
        node_settled_by_issue_completion_in,
    )

    settled_by_completion = node_settled_by_issue_completion_in(
        database, project_key=project_key, issue_id=issue_id
    )
    placeholders = ",".join("?" for _ in _WORK_NODE_NONTERMINAL_STATES)
    rows = database.execute(
        f"SELECT node_id, state, title, deliverable, optional, authorized, "
        f"owner_role, claims_json, parked_reason, updated_at FROM work_nodes "
        f"WHERE issue_id = ? AND state IN ({placeholders})",
        (issue_id, *_WORK_NODE_NONTERMINAL_STATES),
    ).fetchall()
    residuals = []
    for row in rows:
        if settled_by_completion is not None and (
            str(row["node_id"]) == settled_by_completion
        ):
            continue
        state = str(row["state"])
        residuals.append(
            NonterminalResidual(
                kind="work_node",
                identity=str(row["node_id"]),
                state=state,
                blocking=True,
                revision=_revision_digest(
                    {
                        "state": state,
                        "title": str(row["title"]),
                        "deliverable": (
                            None
                            if row["deliverable"] is None
                            else str(row["deliverable"])
                        ),
                        "optional": int(row["optional"]),
                        "authorized": int(row["authorized"]),
                        "owner_role": (
                            None
                            if row["owner_role"] is None
                            else str(row["owner_role"])
                        ),
                        "claims": str(row["claims_json"]),
                        "parked_reason": (
                            None
                            if row["parked_reason"] is None
                            else str(row["parked_reason"])
                        ),
                        "updated_at": str(row["updated_at"]),
                    }
                ),
            )
        )
    return residuals


# --- resolution --------------------------------------------------------

DispositionKind = Literal["same_scope", "new_scope", "obsolete"]


@dataclass(frozen=True, slots=True)
class ResidualDecision:
    """An operator's (or an already-accepted-scope's) disposition of
    every blocking residual an inventory reported, taken as one
    decision over the whole inventory -- never per-residual."""

    kind: DispositionKind
    decided_by: str
    evidence: Mapping[str, object]
    follow_up_issue_id: str | None = None


ResolutionResult = Literal[
    "done", "same_scope", "new_scope", "obsolete", "scope_required"
]

#: Fixed reason vocabulary -- a caller branches on these constants,
#: never on a free-form message.
NO_RESIDUALS = "no_residuals"
UNDISPOSITIONED_RESIDUALS = "undispositioned_residuals"
FOLLOW_UP_REQUIRED = "follow_up_required"
EVIDENCE_REQUIRED = "evidence_required"
DECIDER_REQUIRED = "decider_required"
DISPOSITION_ACCEPTED = "disposition_accepted"


@dataclass(frozen=True, slots=True)
class ResidualResolution:
    """The resolver's verdict for one inventory against an optional
    decision: what completion outcome follows, and why."""

    result: ResolutionResult
    reason: str
    inventory: ResidualInventory
    decision: ResidualDecision | None


def resolve_residual_disposition(
    inventory: ResidualInventory, decision: ResidualDecision | None
) -> ResidualResolution:
    """Pure resolution of ``decision`` against an already-observed
    ``inventory``. Never touches the database, never mutates anything,
    and never infers scope from branch names, commits, or planned
    rows -- only ``inventory`` and ``decision`` are ever consulted.
    """

    if inventory.is_clear:
        return ResidualResolution(
            result="done",
            reason=NO_RESIDUALS,
            inventory=inventory,
            decision=decision,
        )
    if decision is None:
        return ResidualResolution(
            result="scope_required",
            reason=UNDISPOSITIONED_RESIDUALS,
            inventory=inventory,
            decision=None,
        )
    if not decision.decided_by.strip():
        return ResidualResolution(
            result="scope_required",
            reason=DECIDER_REQUIRED,
            inventory=inventory,
            decision=decision,
        )
    if decision.kind == "same_scope":
        return ResidualResolution(
            result="same_scope",
            reason=DISPOSITION_ACCEPTED,
            inventory=inventory,
            decision=decision,
        )
    if decision.kind == "new_scope":
        if not decision.follow_up_issue_id:
            return ResidualResolution(
                result="scope_required",
                reason=FOLLOW_UP_REQUIRED,
                inventory=inventory,
                decision=decision,
            )
        return ResidualResolution(
            result="new_scope",
            reason=DISPOSITION_ACCEPTED,
            inventory=inventory,
            decision=decision,
        )
    # decision.kind == "obsolete"
    if not decision.evidence:
        return ResidualResolution(
            result="scope_required",
            reason=EVIDENCE_REQUIRED,
            inventory=inventory,
            decision=decision,
        )
    return ResidualResolution(
        result="obsolete",
        reason=DISPOSITION_ACCEPTED,
        inventory=inventory,
        decision=decision,
    )
