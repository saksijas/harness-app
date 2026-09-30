"""INFRA-245: one compact, supported read of a managed lead's work context.

A managed Fable lead session must never query the Harness SQLite tables
or its implementation source by hand to learn what it is bound to, what
it has been assigned, or how much capacity its project's development
lane has left. :func:`work_context` is the ONE read-only aggregate that
answers all of that from durable state, in the exact shape the
``work-context`` CLI subcommand prints. It never writes.

INFRA-252: each reported assignment's ``"instruction"`` is the
operator's human-readable text (``lead_assignments.instruction_body``)
when the row carries one, falling back to the opaque
``"instruction_id"`` for a historical row published before that
column existed; ``"instruction_id"`` is always reported alongside it.

INFRA-327: this read also labels WHO controls each piece of context it
reports, so a lead can tell an instruction it must follow apart from
material it should only read. Provenance is deliberately narrow (Sol
correction 07bc9554 C04): ``"human"`` is recorded ONLY through an
authenticated origin boundary -- a corrected instruction bound to an
approved ``operator_decisions`` row (``assignment-supersede
--operator-decision``), or a native ``UserPromptSubmit`` typed into
the seat's own pane (``native_intent.record_prompt_submitted``) -- and
a generated goal prompt (the deterministic automatic-dispatch body the
idle dispatcher composes) is ``"generated"``; NEITHER is ever derived
from instruction text or shape (see
:func:`~hermes_orchestrator.intent_revision.
classify_instruction_provenance`: a legacy, unclassified body -- even
operator-looking text -- reads ``"unknown"``, never ``"human"``). An
agent report -- the acknowledged ``handoff`` document and every
``terminal_outcomes`` receipt, neither of which any lead ever
authored -- is always reported as ``"agent_report"`` and never
participates in a revision. Each assignment carries its own
``"provenance"`` and full ``"intent"`` (:meth:`~hermes_orchestrator.
intent_revision.IssueIntent.as_dict`); a top-level ``"intent"`` key
reports the seat-wide revision, the durable project pause (if any),
the still-continuable issue ids, the newest authenticated human prompt
and native compaction boundary for this seat
(:func:`~hermes_orchestrator.intent_revision.latest_human_input` /
:func:`~hermes_orchestrator.intent_revision.latest_compaction`), and
any continuation this seat's own automatic wakes were superseded
against (:func:`~hermes_orchestrator.intent_revision.
stale_continuations`).

INFRA-327 (Sol correction 86cf9b6c C05): ``"intent"`` also reports
``"unreconciled_inputs"`` -- every native prompt typed into this
seat's own pane that has not yet been reconciled against the current
directive (:func:`~hermes_orchestrator.intent_revision.
unreconciled_inputs`) -- and ``"continuation_fenced"``, true whenever
that list is non-empty or the project is paused. An unreconciled
native prompt FENCES every automatic continuation of this seat (the
Stop-hook idle dispatcher, ``children.*`` receipts, the daemon's
``work_ready`` replenish wake) until it is settled -- so a human
correction typed into the pane is never silently outrun by a
continuation stamped under the older intent. INFRA-597: the harness
settles a prompt at the Stop of the turn of its receiving session that
ran it (``seen_by_turn``), and that same Stop composes and launches
nothing; only input no turn ran (e.g. carried by a rotation) stays
listed here until the lead's ``reconcile_input`` or a newer settle
(``superseded``) retires it.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from hermes_orchestrator.cells import admission_priority_ceiling
from hermes_orchestrator.channel_hub import channel_registration_status
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.execution_occupancy import active_workers
from hermes_orchestrator.handoff_permits import (
    HandoffExecutionPermit,
    live_permit_for_replacement,
)
from hermes_orchestrator.intent_revision import (
    AGENT_REPORT,
    LEAD_INPUT_RECEIVED_KIND,
    classify_instruction_provenance,
    issue_intent,
    latest_compaction,
    latest_human_input,
    seat_intent,
    stale_continuations,
)
from hermes_orchestrator.lead_outbox import (
    LIVE_REWORK_PACKET_STATES,
    REWORK_GROUP_CHECKOUT_MISSING,
    REWORK_GROUP_REFUSED_EVENT,
    group_rework_packet_id,
    rework_packet_id,
    rework_packet_refusal_in,
    rework_packet_rows_in,
)
from hermes_orchestrator.project_driver import (
    TERMINAL_ISSUE_STATES,
    replenishment_targets,
)
from hermes_orchestrator.project_work_graph import issue_dependency_readiness
from hermes_orchestrator.role_bindings import RoleBindingsConfig
from hermes_orchestrator.subagent_packets import MAX_ACTIVE_CHILDREN
from hermes_orchestrator.system_winddown import current_system_state

#: Live (non-superseded) assignment states worth reporting to the lead:
#: a ``published`` assignment is a pending offer, an ``acknowledged``
#: one is the lead's current work. ``superseded`` rows are history.
_LIVE_ASSIGNMENT_STATES = ("published", "acknowledged")

#: Issue states an assignment must never be reported against even
#: though they are not terminal: the issue is not currently live
#: development work, so surfacing its assignment would offer a lead
#: work that is on hold or explicitly stopped.
_NON_LIVE_ISSUE_STATES = (IssueState.PAUSED.value, IssueState.BLOCKED.value)

#: INFRA-252: the two terminal-outcome control-operation kinds a
#: durable ``review.settled``/``merge.activated`` receipt can carry to
#: an implementer session -- see ``control_operations.py``.
_TERMINAL_OUTCOME_KINDS = ("review.settled", "merge.activated")


def _system_summary(database: Database) -> dict[str, Any]:
    """INFRA-330: the compact ``"system"`` summary every work-context
    read carries -- durable intent/phase, the one predicate every
    automatic start/restart path consults, and the human-readable
    reason, so a bound lead can tell it is held before it ever waits
    on anything automatic."""

    state = current_system_state(database)
    return {
        "intent": state.intent,
        "phase": state.phase,
        "execution_allowed": state.execution_allowed,
        "reason": state.reason,
    }


def _bound_cell(
    database: Database, session_id: str, cell_id: str | None
) -> sqlite3.Row | None:
    """The ONE active managed cell this session is bound to, if any.

    INFRA-245 (Sol correction afc6b69d): ``project_cells`` does not
    make ``session_id`` unique -- a reproduced second active cell
    sharing a session must never be reselected by session alone, or a
    seat authenticated to one cell could receive another project's
    context. When ``cell_id`` is supplied (the authenticated seat's
    own cell identity, carried through from ``bound_seat_at``), it is
    an exact predicate alongside the session id. When it is not
    supplied (a library caller with no authenticated cell), a session
    that maps to more than one active cell resolves to nothing rather
    than picking the newest -- fail closed instead of guessing.
    """

    if cell_id is not None:
        return database.execute(
            "SELECT cell_id, project_key, profile_alias FROM project_cells "
            "WHERE cell_id = ? AND session_id = ? AND state = 'active'",
            (cell_id, session_id),
        ).fetchone()
    rows = database.execute(
        "SELECT cell_id, project_key, profile_alias FROM project_cells "
        "WHERE session_id = ? AND state = 'active'",
        (session_id,),
    ).fetchall()
    if len(rows) != 1:
        return None
    return rows[0]


def _worktree_for(
    database: Database, project_key: str, issue_id: str
) -> dict[str, Any] | None:
    row = database.execute(
        "SELECT path, branch, state FROM worktree_leases "
        "WHERE project_key = ? AND issue_id = ? AND state != 'reclaimed' "
        "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
        (project_key, issue_id),
    ).fetchone()
    if row is None:
        return None
    return {
        "path": str(row["path"]),
        "branch": str(row["branch"]),
        "lease_state": str(row["state"]),
    }


def _acknowledged_handoff_for(
    database: Database, cell_id: str, session_id: str
) -> dict[str, Any] | None:
    """INFRA-302: the durable, ACKNOWLEDGED handoff this exact session
    is the replacement for on ``cell_id``, or ``None``.

    This is the replacement's continuation context AFTER the transfer
    that made it the cell's durable owner -- distinct from (and not
    gated on) ``"provisional_authority"`` above, which only ever
    reports a live PRE-transfer permit. A visible takeover's fresh TUI
    has no first-turn delivery of its own; this is what lets it read
    the same handoff document the incumbent submitted, once it is the
    durable owner, without an operator relay. Newest first when more
    than one acknowledged handoff has ever named this exact session
    (should not happen for a live cell, but never guessed away).
    """

    row = database.execute(
        "SELECT handoff_id, document_json, markdown, restated_next_action, "
        "state, created_at, updated_at FROM handoffs "
        "WHERE cell_id = ? AND replacement_session_id = ? "
        "AND state = 'acknowledged' "
        "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
        (cell_id, session_id),
    ).fetchone()
    if row is None:
        return None
    return {
        "handoff_id": str(row["handoff_id"]),
        "state": str(row["state"]),
        "document": json.loads(str(row["document_json"])),
        "markdown": str(row["markdown"]),
        "restated_next_action": (
            None
            if row["restated_next_action"] is None
            else str(row["restated_next_action"])
        ),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        # INFRA-327: a handoff is a report from the incumbent, never a
        # user instruction -- it can never acquire user authority by
        # being read, and it never participates in an intent revision.
        "provenance": AGENT_REPORT,
    }


def _rework_packet_view(
    database: Database,
    graph: Any | None,
    selection: Any | None,
    *,
    project_key: str,
    correction_id: str,
    issue_id: str,
) -> tuple[dict[str, Any] | None, str | None]:
    """INFRA-313: ``(rework_packet, rework_refusal)`` for one pending
    correction.

    ``rework_packet`` is the correction's ``rework:<correction_id>``
    packet (``lead_outbox.rework_packet_id``) as the ledger holds it
    plus how the SAME graph snapshot ``dispatch`` reports derives it --
    ``graph_state``/``parked_reason``/``dispatch_eligible``/``selected``
    -- so a lead reads the identical park (``child slots exhausted
    (n/limit)``) or selection the dispatcher acts on; ``None`` when the
    delivery planned no packet, in which case ``rework_refusal`` is the
    typed reason it still cannot be (``lead_outbox.
    rework_packet_refusal_in``, the same pure predicate the delivery
    checks) or ``None`` when the preconditions now hold.
    """

    views = _rework_packet_views(
        database, graph, selection, correction_id=correction_id
    )
    if not views:
        refusal = rework_packet_refusal_in(
            database, project_key=project_key, issue_id=issue_id
        )
        return None, (None if refusal is None else refusal[0])
    # INFRA-384 S2: a multi-group correction has one packet per group;
    # the one reported is its first still-live group packet.
    return next((view for view in views if view["live"]), views[0]), None


def _group_refusals(
    database: Database, *, correction_id: str
) -> list[dict[str, Any]]:
    """INFRA-384: every CI failure group of ``correction_id`` that owes
    an isolated rework packet the settlement tick has not planned.

    The owed groups are the correction's own group packets (a
    multi-group correction: two or more packets, each naming its
    ``group_key``) plus any group a ``lead_correction.rework_group_refused``
    event names (a late or regrouped group); a group with a
    ``rework:<id>:<key>`` packet in any state is not owed. Each carries
    the code and detail (its cause and clearing command) of its latest
    journaled refusal, or ``rework_group_checkout_missing`` when none was
    journaled yet."""

    keys: list[str] = []
    row = database.execute(
        "SELECT packets_json FROM lead_corrections WHERE correction_id = ?",
        (correction_id,),
    ).fetchone()
    try:
        packets = json.loads(str(row["packets_json"])) if row is not None else []
    except ValueError:
        packets = []
    if (
        isinstance(packets, list)
        and len(packets) >= 2
        and all(isinstance(item, dict) and item.get("group_key") for item in packets)
    ):
        keys.extend(str(item["group_key"]) for item in packets)
    latest: dict[str, str] = {}
    details: dict[str, str] = {}
    for event in database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? "
        "AND aggregate_type = 'lead_correction' AND aggregate_id = ? "
        "ORDER BY rowid ASC",
        (REWORK_GROUP_REFUSED_EVENT, correction_id),
    ).fetchall():
        try:
            payload = json.loads(str(event["payload_json"]))
        except ValueError:
            continue
        key = str(payload.get("group_key") or "")
        if not key:
            continue
        if key not in keys:
            keys.append(key)
        latest[key] = str(payload.get("code") or REWORK_GROUP_CHECKOUT_MISSING)
        details[key] = str(payload.get("detail") or "")
    base = rework_packet_id(correction_id)
    present = {
        str(item["packet_id"])[len(base) + 1 :]
        for item in rework_packet_rows_in(database, correction_id)
        if str(item["packet_id"]) != base
    }
    return [
        {
            "group_key": key,
            "packet_id": group_rework_packet_id(correction_id, key),
            "code": latest.get(key, REWORK_GROUP_CHECKOUT_MISSING),
            # What caused it and the command that clears it.
            "detail": details.get(key, ""),
        }
        for key in keys
        if key not in present
    ]


def _rework_packet_views(
    database: Database,
    graph: Any | None,
    selection: Any | None,
    *,
    correction_id: str,
) -> list[dict[str, Any]]:
    """Every rework packet of one correction, as :func:`_rework_packet_view`
    reports it (INFRA-384 S2: one per CI failure group)."""

    views: list[dict[str, Any]] = []
    for row in rework_packet_rows_in(database, correction_id):
        views.append(
            _one_rework_packet_view(str(row["packet_id"]), row, graph, selection)
        )
    return views


def _one_rework_packet_view(
    packet_id: str, row: Any, graph: Any | None, selection: Any | None
) -> dict[str, Any]:
    view: dict[str, Any] = {
        "packet_id": packet_id,
        "state": str(row["state"]),
        "worktree": None if row["worktree"] is None else str(row["worktree"]),
        "live": str(row["state"]) in LIVE_REWORK_PACKET_STATES,
        "graph_state": None,
        "parked_reason": None,
        "dispatch_eligible": False,
        "selected": False,
    }
    if graph is not None:
        node_id = f"packet:{packet_id}"
        for node in graph.nodes:
            if node.node_id == node_id:
                view["graph_state"] = node.state
                view["parked_reason"] = node.parked_reason
                view["dispatch_eligible"] = bool(node.dispatch_eligible)
                view["selected"] = (
                    selection is not None and node_id in selection.selected
                )
                break
    return view


def _planned_packets(database: Database, cell_id: str) -> list[sqlite3.Row]:
    return database.execute(
        "SELECT packet_id, issue_id, project_key FROM subagent_packets "
        "WHERE cell_id = ? AND state = 'planned' "
        "ORDER BY created_at ASC, rowid ASC",
        (cell_id,),
    ).fetchall()


def _packet_dependency_ids(
    database: Database, packet_id: str, project_key: str
) -> list[str]:
    """INFRA-280 (Sol correction 3039b114): ``packet_id``'s
    prerequisites, read from the durable ``work_edges`` representation
    (``to_node='packet:<packet_id>'``) rather than the legacy
    ``depends_on_json`` column -- a new packet's column carries no live
    dependency data any more (see ``SubagentPackets.create``). A packet
    dependency is identified by its endpoints (both
    ``packet:``-prefixed) and project ownership, NOT by ``kind`` --
    edges use the same ``kind='prerequisite'`` every other prerequisite
    edge does, so there is only one durable prerequisite meaning."""

    rows = database.execute(
        "SELECT from_node FROM work_edges "
        "WHERE to_node = ? AND from_node LIKE 'packet:%' "
        "AND project_key = ? ORDER BY from_node ASC",
        (f"packet:{packet_id}", project_key),
    ).fetchall()
    prefix = "packet:"
    return [
        str(row["from_node"])[len(prefix) :]
        if str(row["from_node"]).startswith(prefix)
        else str(row["from_node"])
        for row in rows
    ]


def _released_packets(
    database: Database, planned_rows: list[sqlite3.Row]
) -> list[dict[str, Any]]:
    """Planned packets in ``planned_rows`` every one of whose
    dependencies is ``accepted`` -- i.e. dependency-released and free
    to reserve. A packet with an empty ``depends_on`` is deliberately
    excluded: it was never gated on a dependency release, so it is not
    what this key reports (its own readiness is a child-slot question,
    not a dependency one)."""

    released: list[dict[str, Any]] = []
    for row in planned_rows:
        depends_on = _packet_dependency_ids(
            database, str(row["packet_id"]), str(row["project_key"])
        )
        if not depends_on:
            continue
        placeholders = ", ".join("?" for _ in depends_on)
        dependency_rows = database.execute(
            "SELECT packet_id, state FROM subagent_packets "
            f"WHERE packet_id IN ({placeholders})",
            tuple(depends_on),
        ).fetchall()
        dependency_states = {
            str(dependency["packet_id"]): str(dependency["state"])
            for dependency in dependency_rows
        }
        if len(dependency_states) == len(depends_on) and all(
            dependency_states.get(dependency_id) == "accepted"
            for dependency_id in depends_on
        ):
            released.append(
                {
                    "packet_id": str(row["packet_id"]),
                    "issue_id": str(row["issue_id"]),
                    "depends_on": list(depends_on),
                }
            )
    return released


def work_context(
    database: Database,
    session_id: str,
    *,
    cell_id: str | None = None,
    slot_limits: Callable[[str], int],
    roles: RoleBindingsConfig | None = None,
    freshness_minutes: int | None = None,
    pressure_hold: Callable[[], str | None] | None = None,
) -> dict[str, Any] | None:
    """The calling lead's own compact work context, or ``None`` if unbound.

    Read-only: opens no transaction and mutates nothing. Every value
    comes from the session's own bound cell and that cell's project —
    never another project's or another session's rows.

    ``cell_id``, when supplied, is the authenticated seat's own cell
    identity (from ``bound_seat_at``) and is used verbatim to select
    the active ``project_cells`` row -- session id alone never decides
    which cell is reported. Without it (a library caller with no
    authenticated cell), a session bound to more than one active cell
    fails closed (``None``) rather than reselecting the newest one.

    ``slot_limits`` (INFRA-358 correction 362ca8b2 P2) is REQUIRED: the
    caller's resolver for the ONE authoritative effective Builder slot
    limit, called with the project this session's bound cell actually
    names (in production
    ``lambda project_key: execution_occupancy.configured_slot_limit(
    settings, project_key)``). It is the same cap reported by
    ``work_slices.cap``/``available`` (INFRA-359: a per-EXECUTION
    worker count, ``execution_occupancy.active_workers``) AND by
    ``workstreams.admission_headroom`` (a SEPARATE, purely lifecycle
    axis -- the same cap minus the count of non-terminal admitted
    issues, never workers; see ``workstreams`` below) -- and the same
    integer the graph snapshot, the ready backlog and every dispatch
    commit guard use, so ``work_slices`` can never advertise headroom
    the next reservation would refuse. There is no optional
    ``max_slices`` argument any more and no internal fallback to the
    contract bound; the one place a default six survives is
    ``execution_occupancy.resolve_slot_limit``, when configuration
    supplies nothing narrower.

    ``roles``, when supplied (a
    :class:`~hermes_orchestrator.role_bindings.RoleBindingsConfig`,
    e.g. from ``Settings.roles``), adds a top-level ``"roles"`` key
    reporting the calling lead's OWN ``project_key``'s resolved
    implementer/merger bindings -- runtime, model, role package, and
    (implementer only) the configured ``max_slices``. ``None`` (the
    default) omits the key entirely, leaving existing callers'
    contract shape unchanged.

    INFRA-358 correction b17f2a24 P2: when ``roles`` is supplied, the
    implementer binding's ``max_slices`` and the ``max_slices``
    argument compose under the ONE documented precedence
    (``execution_occupancy.resolve_slot_limit``): the cap is the
    minimum of the contract bound and whichever of the two is set, so a
    role binding narrows the global policy and neither can widen the
    other. Previously an explicit argument simply overrode the binding,
    which could report a cap wider than the seat's own configuration.

    ``pressure_hold`` (INFRA-437), when supplied, is the SAME host-
    pressure read the subagent gate refuses new children with
    (``resources.host_pressure_hold``); its answer is reported as
    ``capacity["new_children_hold"]`` (the hold reason, or ``None`` at
    green). It is the durable home of the ``hold`` a
    ``children.refill`` receipt used to carry in its wake, now that the
    receipt is settled silently. A resolver that raises reports
    ``None``, exactly as the gate lets a launch through on a broken
    check. Omitted (the default), the key is absent.

    INFRA-253: before a lead waits, it must evaluate whether there is
    ready work and, if not, retain a concrete reason. Four additive
    keys carry that: ``"ready_backlog"`` (runnable admitted issues not
    already bound to this seat's own assignments), ``"released_packets"``
    (planned subagent packets in this cell whose dependencies are all
    ``accepted``), ``"active_packets"`` (this cell's reserved-child
    count against the shared cap), and ``"wait_reason"`` -- ``None``
    when any of the above (or ``pending_corrections``) is non-empty,
    else one concrete string naming why there is nothing to dispatch.
    ``freshness_minutes``, when supplied, is passed straight to
    :func:`~hermes_orchestrator.cells.admission_priority_ceiling` (with
    ``now`` taken at call time) to compute the priority ceiling
    ``ready_backlog`` is filtered to; ``None`` (the default) requests
    no ceiling at all -- ``ready_backlog`` is then every runnable
    issue up to lane headroom, and the resource-ceiling ``wait_reason``
    variants can never fire.

    INFRA-340: ``ready_backlog`` is additionally narrowed to issues the
    durable work graph currently SELECTS for dispatch (the same
    ``scheduler.graph_snapshot`` / ``selected_issue_ids`` authority
    ``cli._dispatch_idle_lead`` and ``lead_wakes.commit_work_ready``
    already gate on) -- a queue-rank-runnable issue the graph parks
    (an unresolved prerequisite, a saturated lane, ...) never appears
    in ``ready_backlog``. Two additive keys explain the difference:
    ``"graph_parked"`` lists every such issue as
    ``{"issue_id": ..., "reason": <parked_reason>}``, and
    ``"graph_error"`` is ``None`` unless the graph read itself raised,
    in which case it carries the exception text and ``ready_backlog``
    falls back to the pre-INFRA-340 queue-rank-only set (no filtering,
    no ``graph_parked`` entries) rather than failing this whole read.
    ``"terminal_outcomes"`` (INFRA-252) always appears and lists every
    NOT-YET-CONSUMED ``review.settled`` or ``merge.activated``
    control-operation receipt bound to THIS session, oldest first --
    the resume/reconcile read a lead that missed the original wake
    (busy, idle, or resumed after a restart) uses to learn a
    candidate's terminal outcome on its next turn. Each entry's
    ``"state"`` is ``"published"`` or ``"acknowledged"`` -- the
    TRANSPORT envelope's delivery state (``intake-ack`` / :meth:`~
    hermes_orchestrator.control_operations.ControlOperations.
    acknowledge`), which settles independently of, and is never
    conflated with, an implementer's SEMANTIC consumption of the
    outcome (Sol correction, INFRA-252 reopen): acknowledging the
    envelope does NOT remove an entry from this list -- an
    acknowledged-but-unconsumed outcome keeps appearing here exactly
    like a published one, so an envelope ACK issued before a lead
    durably confirms it acted on the outcome can never erase the only
    resume-visible record of it. Only :meth:`~hermes_orchestrator.
    control_operations.ControlOperations.consume_outcome` removes an
    entry.
    """

    cell = _bound_cell(database, session_id, cell_id)
    # INFRA-184 (reopened): a replacement lead's FIRST turn runs before
    # the transfer that makes it the cell's durable owner. The ONLY
    # authority work-context recognizes for such a session is a live
    # ``handoff_execution_permits`` row naming it as the replacement: the
    # incumbent's cell is then reported provisionally (its rows selected
    # by the INCUMBENT session, which remains the exact durable owner),
    # and ``"provisional_authority"`` names the permit. Prompt wording is
    # never authorization; without a live permit the session is unbound.
    provisional: HandoffExecutionPermit | None = None
    row_session_id = session_id
    if cell is None:
        provisional = live_permit_for_replacement(
            database, session_id, cell_id=cell_id
        )
        if provisional is None:
            return None
        # The frozen incumbent is normally ``handoff_required`` here, so
        # any live cell state qualifies -- the permit already proved it.
        cell = database.execute(
            "SELECT cell_id, project_key, profile_alias FROM project_cells "
            "WHERE cell_id = ? AND session_id = ? AND state IN "
            "('starting', 'active', 'handoff_required', 'paused')",
            (provisional.cell_id, provisional.incumbent_session_id),
        ).fetchone()
        if cell is None:
            return None
        row_session_id = provisional.incumbent_session_id
    cell_id = str(cell["cell_id"])
    project_key = str(cell["project_key"])
    # INFRA-302: the durable acknowledged handoff naming THIS exact
    # session as replacement, once it owns the cell -- see
    # ``_acknowledged_handoff_for``. Looked up by ``session_id`` (the
    # caller's own raw identity), never ``row_session_id`` -- pre-
    # transfer that is the frozen INCUMBENT, which never acknowledged
    # anything as a replacement.
    handoff = _acknowledged_handoff_for(database, cell_id, session_id)

    # INFRA-278 (slice C): a bound cell is not necessarily intake-ready
    # -- the lead's own channel may be closed or never registered
    # (a hub restart, most commonly). ``registration`` is the newest
    # ``channel_registrations`` row this exact (cell, session) pair, so
    # a lead reading its own work context can tell "bound" apart from
    # "can currently receive an intake offer".
    channel_status = channel_registration_status(
        database, cell_id=cell_id, session_id=session_id
    )
    channel = {
        "registration": {
            "active": channel_status.active,
            "registration_id": channel_status.registration_id,
            "generation": channel_status.generation,
            "peer_pid": channel_status.peer_pid,
            "registered_at": channel_status.registered_at,
            "closed_at": channel_status.closed_at,
            "close_reason": channel_status.close_reason,
            "reason": channel_status.reason,
        },
        "intake_ready": channel_status.active,
    }

    role_bindings: dict[str, Any] | None = None
    if roles is not None:
        implementer = roles.resolve(project_key, "implementer")
        merger = roles.resolve(project_key, "merger")
        role_bindings = {
            "implementer": {
                "runtime": implementer.runtime,
                "model": implementer.model,
                "role_package": implementer.role_package,
                "max_slices": implementer.max_slices,
            },
            "merger": {
                "runtime": merger.runtime,
                "model": merger.model,
                "role_package": merger.role_package,
            },
        }

    # Scope strictly to THIS cell's own live rows: session_id alone is
    # not enough (a stale/rotated session id could otherwise reach a
    # different cell or project's assignments), so the exact selected
    # cell and project are both predicates too. The issue join
    # excludes terminal (done/cancelled) and on-hold (paused/blocked)
    # issues -- a lifecycle-dead issue must never be reported as an
    # active assignment even when the assignment row itself is still
    # ``published``/``acknowledged``.
    non_live_states = (*TERMINAL_ISSUE_STATES, *_NON_LIVE_ISSUE_STATES)
    non_live_placeholders = ", ".join("?" for _ in non_live_states)
    assignment_rows = database.execute(
        "SELECT a.assignment_id, a.issue_id, a.state, a.instruction_id, "
        "a.instruction_body, a.instruction_provenance, a.queue_transition, "
        "i.priority, i.overlap_risk FROM lead_assignments a "
        "JOIN admitted_issues i ON i.issue_id = a.issue_id "
        "AND i.project_key = a.project_key "
        "WHERE a.cell_id = ? AND a.session_id = ? AND a.project_key = ? "
        "AND a.state IN (?, ?) "
        f"AND i.state NOT IN ({non_live_placeholders}) "
        "ORDER BY a.created_at ASC, a.rowid ASC",
        (
            cell_id,
            row_session_id,
            project_key,
            *_LIVE_ASSIGNMENT_STATES,
            *non_live_states,
        ),
    ).fetchall()

    # INFRA-280: "dependency_ready" reported per assignment below is
    # derived from the work graph's own prerequisite edges (the same
    # authority ``ready_backlog`` -- via ``replenishment_targets`` --
    # and dispatch itself already use), never read from the persisted
    # ``admitted_issues.dependency_ready`` column. Computed once for
    # every issue in the project rather than once per assignment row.
    dependency_readiness = issue_dependency_readiness(
        database, project_key, now=datetime.now(UTC)
    )

    assignments: list[dict[str, Any]] = []
    for row in assignment_rows:
        issue_id = str(row["issue_id"])
        instruction_id = str(row["instruction_id"])
        instruction_body = row["instruction_body"]
        body_str = None if instruction_body is None else str(instruction_body)
        # INFRA-327: an assignment's provenance labels WHO authored its
        # instruction -- a durably recorded value wins, a legacy NULL
        # is classified on read from the body -- and its intent is
        # this exact issue's current revision for this exact seat.
        assignment_intent = issue_intent(
            database,
            project_key=project_key,
            issue_id=issue_id,
            session_id=row_session_id,
        )
        assignments.append(
            {
                "issue_id": issue_id,
                "assignment_id": str(row["assignment_id"]),
                "state": str(row["state"]),
                # INFRA-252: the operator's human-readable text when this
                # row carries one (every packet published since); falls
                # back to the opaque id for a historical NULL-body row,
                # which is all "instruction" ever reported before this.
                "instruction": (
                    instruction_id
                    if instruction_body is None
                    else str(instruction_body)
                ),
                "instruction_id": instruction_id,
                "queue_transition": str(row["queue_transition"]),
                "worktree": _worktree_for(database, project_key, issue_id),
                "dependency_ready": dependency_readiness[issue_id].ready,
                "dependency_parked_reason": dependency_readiness[issue_id].reason,
                "priority": int(row["priority"]),
                "overlap_risk": int(row["overlap_risk"]),
                "provenance": classify_instruction_provenance(
                    row["instruction_provenance"], body_str
                ),
                "intent": (
                    None if assignment_intent is None else assignment_intent.as_dict()
                ),
            }
        )

    # INFRA-359: the two capacity axes are now genuinely DIFFERENT
    # questions, reported on their own terms rather than both being
    # derived from the same issue-lifecycle (INFRA-358) or issue-
    # occupancy count.
    #
    # ``work_slices`` is worker CAPACITY -- how many current Builder
    # WORKERS (live ``lead_children`` executions plus unpaired launch
    # reservations, project-wide: ``execution_occupancy.
    # active_workers``) are running right now, out of the resolved
    # cap. This is the number a fresh launch reservation is actually
    # gated against (``SubagentPackets.reserve``).
    #
    # ``workstreams`` is a LIFECYCLE fact, never capacity: how many
    # admitted issues are still non-terminal for this project. An
    # issue with unresolved corrections, a held review, or simply many
    # queued lanes never consumes a worker slot -- ``admission_
    # headroom`` here is informational lane-lifecycle headroom against
    # the same cap, not a refusal boundary, and reads NOTHING from
    # ``execution_occupancy``.
    workers = active_workers(database, project_key=project_key)
    nonterminal_row = database.execute(
        "SELECT COUNT(*) AS nonterminal FROM admitted_issues "
        f"WHERE project_key = ? AND state NOT IN "
        f"({','.join('?' for _ in TERMINAL_ISSUE_STATES)})",
        (project_key, *TERMINAL_ISSUE_STATES),
    ).fetchone()
    nonterminal_issue_count = (
        int(nonterminal_row["nonterminal"]) if nonterminal_row else 0
    )
    # INFRA-358 correction 362ca8b2 P2: the caller resolves the ONE
    # authoritative limit for the project this session is actually bound
    # to. There is no optional ``max_slices`` here any more and no
    # internal fallback to six -- an un-threaded reporting caller used
    # to advertise headroom the commit guard would refuse.
    slice_cap = slot_limits(project_key)
    active_slices = workers.count
    available_slices = max(0, slice_cap - active_slices)
    admission_headroom = max(0, slice_cap - nonterminal_issue_count)

    correction_rows = database.execute(
        "SELECT correction_id, issue_id FROM lead_corrections "
        "WHERE project_key = ? AND state = 'pending' "
        "ORDER BY created_at ASC, rowid ASC",
        (project_key,),
    ).fetchall()
    # INFRA-313: each entry is enriched below (after the graph snapshot
    # ``dispatch`` is derived from) with its ``rework_packet`` view and
    # ``rework_refusal`` -- see ``_rework_packet_view``.
    pending_corrections: list[dict[str, Any]] = [
        {
            "correction_id": str(row["correction_id"]),
            "issue_id": str(row["issue_id"]),
            "rework_packet": None,
            "rework_refusal": None,
        }
        for row in correction_rows
    ]

    # INFRA-253: ready_backlog -- runnable admitted issues (up to lane
    # headroom, dependency-ready, not already bound to a live
    # worktree) this seat is not already carrying as an assignment.
    # ``ceiling`` is only computed when a freshness value was
    # supplied; a supplied-but-failed ceiling (no fresh, non-red
    # sample) refuses admission entirely rather than falling back to
    # an unceilinged read.
    ceiling: int | None = None
    if freshness_minutes is not None:
        ceiling = admission_priority_ceiling(
            database, now=datetime.now(UTC), freshness_minutes=freshness_minutes
        )
        # INFRA-358 correction b17f2a24 P2: the reported backlog is
        # bounded by the SAME authoritative limit this report's cap and
        # headroom use, so a narrowed policy cannot offer a seat work
        # its own commit guard would refuse.
        ceilinged_targets = (
            () if ceiling is None
            else replenishment_targets(
                database,
                project_key,
                priority_ceiling=ceiling,
                slot_limit=slice_cap,
            )
        )
    else:
        ceilinged_targets = replenishment_targets(
            database, project_key, slot_limit=slice_cap
        )

    assigned_issue_ids = {assignment["issue_id"] for assignment in assignments}
    candidate_issue_ids = [
        issue_id for issue_id in ceilinged_targets if issue_id not in assigned_issue_ids
    ]

    # INFRA-340: queue rank alone (``replenishment_targets`` above) has
    # no notion of the graph dispatch authority the real dispatcher
    # (``cli._dispatch_idle_lead`` / ``lead_wakes.commit_work_ready``,
    # via ``intent_revision.work_ready_graph_eligibility``) re-proves
    # before turning a queued issue into a live lead -- a queue-rank
    # "ready" issue can be graph-parked (an unresolved prerequisite, a
    # saturated lane, ...) with dispatch silently skipping it. This
    # narrows ``candidate_issue_ids`` to the SAME graph selection using
    # the SAME scheduler primitives (``graph_snapshot`` /
    # ``selected_issue_ids``, exactly as ``cells._graph_selected_issue``
    # and ``intent_revision.work_ready_graph_eligibility`` do) so a
    # lead's own view never diverges from what dispatch will actually
    # pick up. A graph read failure never fails this whole read: on
    # exception ``ready_backlog`` falls back to today's queue-rank-only
    # behavior (no filtering, no ``graph_parked`` entries) and the
    # failure is surfaced instead as ``graph_error``.
    graph_selected_ids: set[str] | None = None
    graph_parked_reasons: dict[str, str] = {}
    graph_error: str | None = None
    if candidate_issue_ids:
        try:
            from hermes_orchestrator.scheduler import (
                graph_snapshot as _graph_snapshot_for_backlog,
            )
            from hermes_orchestrator.scheduler import (
                selected_issue_ids as _selected_issue_ids_for_backlog,
            )

            backlog_graph, backlog_selection = _graph_snapshot_for_backlog(
                database,
                project_key,
                now=datetime.now(UTC),
                # INFRA-358 correction 362ca8b2 P2: the backlog's own
                # graph narrowing uses the SAME authoritative limit this
                # report's cap and headroom use.
                slot_limit=slice_cap,
            )
            graph_selected_ids = _selected_issue_ids_for_backlog(
                backlog_graph, backlog_selection
            )
            for issue_id in candidate_issue_ids:
                if issue_id in graph_selected_ids:
                    continue
                target = f"issue:{issue_id}"
                reason = "issue is not in the current graph dispatch selection"
                for node in backlog_graph.nodes:
                    if (
                        (node.execution_node or node.node_id) == target
                        and node.parked_reason
                    ):
                        reason = node.parked_reason
                        break
                graph_parked_reasons[issue_id] = reason
        except Exception as exc:
            graph_selected_ids = None
            graph_parked_reasons = {}
            graph_error = str(exc)

    ready_backlog: list[dict[str, Any]] = []
    graph_parked: list[dict[str, Any]] = []
    for issue_id in candidate_issue_ids:
        priority_row = database.execute(
            "SELECT priority FROM admitted_issues "
            "WHERE project_key = ? AND issue_id = ?",
            (project_key, issue_id),
        ).fetchone()
        priority = (
            int(priority_row["priority"]) if priority_row is not None else None
        )
        if graph_selected_ids is None or issue_id in graph_selected_ids:
            ready_backlog.append({"issue_id": issue_id, "priority": priority})
        else:
            graph_parked.append(
                {
                    "issue_id": issue_id,
                    "reason": graph_parked_reasons.get(
                        issue_id,
                        "issue is not in the current graph dispatch selection",
                    ),
                }
            )

    # INFRA-253: released_packets -- planned packets in this cell that
    # are dependency-released (every listed dependency accepted).
    planned_rows = _planned_packets(database, cell_id)
    released_packets = _released_packets(database, planned_rows)

    # INFRA-253: active_packets -- this cell's reserved (actively
    # executing) child count against the shared cap.
    reserved_row = database.execute(
        "SELECT COUNT(*) AS reserved_count FROM subagent_packets "
        "WHERE cell_id = ? AND state = 'reserved'",
        (cell_id,),
    ).fetchone()
    reserved = int(reserved_row["reserved_count"]) if reserved_row else 0
    active_packets = {"reserved": reserved, "cap": MAX_ACTIVE_CHILDREN}

    # INFRA-253: wait_reason -- a concrete reason to retain before
    # waiting, evaluated ONLY when there is genuinely nothing
    # dispatchable (no ready backlog, no released packet, no pending
    # correction to act on).
    # INFRA-253: the graph-derived selection the lead dispatches from --
    # the SAME snapshot the dashboard Graph panel renders. ``None`` when
    # the graph tables are not migrated yet; never raises.
    dispatch: dict[str, Any] | None = None
    dispatch_graph: Any | None = None
    dispatch_selection: Any | None = None
    try:
        from hermes_orchestrator.scheduler import graph_snapshot

        dispatch_graph, dispatch_selection = graph_snapshot(
            database,
            project_key,
            now=datetime.now(UTC),
            slot_limit=slice_cap,
        )
        dispatch = dispatch_selection.as_dict()
    except Exception:
        dispatch = None
        dispatch_graph = None
        dispatch_selection = None

    # INFRA-313: the rework packet each pending correction's delivery
    # planned (``lead_outbox.LeadCorrectionOutbox.plan_rework_packet_in``),
    # read from the SAME graph snapshot ``dispatch`` came from.
    for entry in pending_corrections:
        entry["rework_packet"], entry["rework_refusal"] = _rework_packet_view(
            database,
            dispatch_graph,
            dispatch_selection,
            project_key=project_key,
            correction_id=str(entry["correction_id"]),
            issue_id=str(entry["issue_id"]),
        )
        group_views = _rework_packet_views(
            database,
            dispatch_graph,
            dispatch_selection,
            correction_id=str(entry["correction_id"]),
        )
        if len(group_views) > 1:
            entry["rework_packets"] = group_views
        # INFRA-384: a group whose isolated packet the settlement tick
        # could not plan (no base, a failed checkout, a planner refusal)
        # is reported, never silently absent. With no packet at all the
        # correction's refusal is that group's code.
        missing_groups = _group_refusals(
            database, correction_id=str(entry["correction_id"])
        )
        if missing_groups:
            entry["rework_group_refusals"] = missing_groups
            if entry["rework_packet"] is None and entry["rework_refusal"] is None:
                entry["rework_refusal"] = missing_groups[-1]["code"]
    # A correction the lead must act on ITSELF: no live rework packet
    # (none planned, or its packet already settled), a packet the graph
    # reports eligible/selected, or a packet the graph could not be
    # read for (never hide a correction behind a graph read failure). A
    # correction whose rework packet the graph PARKED (child slots
    # exhausted, a worktree conflict, the parent issue not yet back in
    # development) is not dispatchable right now -- its park is the
    # wait reason, reported below instead of the forced ``None`` that
    # used to hide every parked return behind "there is a correction".
    actionable_corrections = [
        entry
        for entry in pending_corrections
        if entry["rework_packet"] is None
        or not entry["rework_packet"]["live"]
        or entry["rework_packet"]["graph_state"] is None
        or entry["rework_packet"]["dispatch_eligible"]
    ]
    parked_rework = [
        entry
        for entry in pending_corrections
        if entry not in actionable_corrections
        and entry["rework_packet"]["parked_reason"]
    ]

    wait_reason: str | None = None
    if not (ready_backlog or released_packets or actionable_corrections):
        if parked_rework:
            first = parked_rework[0]
            wait_reason = (
                f"rework packet {first['rework_packet']['packet_id']} "
                f"(correction {first['correction_id']}) is parked: "
                f"{first['rework_packet']['parked_reason']}"
            )
        elif dispatch_graph is not None and dispatch_graph.pause is not None:
            # INFRA-410: a durable operator pause outranks every
            # capacity/resource cause below it. The wind-down this
            # issue was filed for was FOR usage limits, which is
            # exactly when there is no fresh non-red resource sample
            # and the worker limit is reached -- so read lower down
            # the chain the paused seat was told "resource ceiling
            # refuses admission" and never the operator's own hold.
            # The sentence is ``ProjectPause.describe``'s, from the
            # same graph snapshot ``dispatch`` came from, so it is
            # byte-identical to the graph's own wait reason, the
            # parked reasons and the dashboard's idle note. A parked
            # rework packet still reports FIRST (above): its sentence
            # already ends in this same pause text.
            wait_reason = dispatch_graph.pause.describe()
        elif available_slices == 0:
            # INFRA-359: the genuine worker-capacity blocker -- every
            # current Builder worker slot (live executions plus
            # unpaired reservations) is occupied project-wide. This is
            # no longer "issues occupying a lane"; an issue holds no
            # slot by itself.
            wait_reason = (
                f"active worker limit reached "
                f"({active_slices}/{slice_cap} workers)"
            )
        elif freshness_minutes is not None and ceiling is None:
            wait_reason = (
                "resource ceiling refuses admission "
                "(no fresh non-red sample)"
            )
        elif (
            freshness_minutes is not None
            and ceiling is not None
            and not ceilinged_targets
            and (
                unceilinged_targets := replenishment_targets(
                    database, project_key, slot_limit=slice_cap
                )
            )
        ):
            wait_reason = (
                f"resource ceiling P{ceiling} excludes "
                f"{len(unceilinged_targets)} admitted issue(s)"
            )
        elif reserved >= MAX_ACTIVE_CHILDREN and planned_rows:
            wait_reason = (
                f"child slots exhausted ({reserved}/{MAX_ACTIVE_CHILDREN} "
                "reserved packets)"
            )
        elif dispatch is not None and dispatch.get("wait_reason"):
            wait_reason = str(dispatch["wait_reason"])
        else:
            wait_reason = (
                "no admitted ready work; waiting for child completion, "
                "review return, dependency release, or new admission"
            )

    # INFRA-252 (Sol correction, semantic-consumption reopen): the
    # resume/reconcile read for a durable terminal outcome (a proven
    # merge, a verified runtime activation) this session has not yet
    # SEMANTICALLY CONSUMED -- scoped to exactly THIS session (never
    # the whole project, unlike ``pending_corrections`` above), since a
    # receipt is bound to the one originating implementer session that
    # submitted the candidate. Both ``published`` AND ``acknowledged``
    # rows are surfaced -- the transport envelope's own ACK settles
    # delivery, not the implementer's durable confirmation that it
    # acted on the outcome -- and a row already marked ``consumed`` in
    # its own ``result_json`` (via ``ControlOperations.
    # consume_outcome``) is filtered out here, in Python, after the
    # read: only ``consume_outcome`` ever removes an entry.
    terminal_outcome_placeholders = ", ".join(
        "?" for _ in _TERMINAL_OUTCOME_KINDS
    )
    terminal_outcome_rows = database.execute(
        "SELECT operation_id, kind, state, result_json, created_at "
        "FROM control_operations WHERE session_id = ? "
        "AND state IN ('published', 'acknowledged') "
        f"AND kind IN ({terminal_outcome_placeholders}) "
        "ORDER BY created_at ASC, rowid ASC",
        (row_session_id, *_TERMINAL_OUTCOME_KINDS),
    ).fetchall()
    terminal_outcomes = []
    for row in terminal_outcome_rows:
        result = json.loads(str(row["result_json"]))
        if result.get("consumed") is True:
            continue
        terminal_outcomes.append(
            {
                "operation_id": str(row["operation_id"]),
                "kind": str(row["kind"]),
                "issue_id": result.get("issue_id"),
                "state": str(row["state"]),
                "result": result,
                "created_at": str(row["created_at"]),
                # INFRA-327: a receipt, never a user instruction -- it
                # can never acquire user authority by being read.
                "provenance": AGENT_REPORT,
            }
        )

    # INFRA-327: the seat-wide intent -- every live assignment this
    # exact (cell, session) carries, combined into one revision, plus
    # the durable project pause (if any) and any of this seat's own
    # automatic continuations superseded because the intent moved on.
    seat = seat_intent(
        database, project_key=project_key, cell_id=cell_id, session_id=row_session_id
    )
    pause_row = database.execute(
        "SELECT reason, actor, paused_at FROM project_pauses "
        "WHERE project_key = ?",
        (project_key,),
    ).fetchone()
    pause = (
        None
        if pause_row is None
        else {
            "reason": str(pause_row["reason"]),
            "actor": str(pause_row["actor"]),
            "paused_at": str(pause_row["paused_at"]),
        }
    )
    # INFRA-327 (Sol correction 86cf9b6c C05): every native prompt typed
    # into this seat's own pane that has not yet been reconciled against
    # the current directive (intent_revision.unreconciled_inputs) --
    # while any exists, every automatic continuation of this seat is
    # held, so the lead sees the fence directly, not just its effect.
    unreconciled_rows = database.execute(
        "SELECT operation_id, result_json, created_at FROM "
        "control_operations WHERE kind = ? AND session_id = ? "
        "AND state = 'published' ORDER BY created_at ASC, rowid ASC",
        (LEAD_INPUT_RECEIVED_KIND, row_session_id),
    ).fetchall()
    unreconciled_inputs_list = []
    for row in unreconciled_rows:
        result = json.loads(str(row["result_json"]))
        unreconciled_inputs_list.append(
            {
                "operation_id": str(row["operation_id"]),
                "input_event_id": result.get("input_event_id"),
                "prompt_sha256": result.get("prompt_sha256"),
                "created_at": str(row["created_at"]),
            }
        )
    intent = {
        "seat_revision": seat.revision,
        "project_paused": seat.project_paused,
        "pause": pause,
        "continuable_issue_ids": [
            issue.issue_id for issue in seat.continuable_issues
        ],
        "latest_human_input": latest_human_input(database, row_session_id),
        "last_compaction": latest_compaction(database, row_session_id),
        "unreconciled_inputs": unreconciled_inputs_list,
        "continuation_fenced": (
            bool(unreconciled_inputs_list) or seat.project_paused
        ),
        "stale_continuations": stale_continuations(
            database,
            project_key=project_key,
            cell_id=cell_id,
            session_id=row_session_id,
        ),
    }

    context: dict[str, Any] = {
        "session_id": session_id,
        "canonical_session_id": session_id,
        "provisional_authority": (
            {
                "permit_id": provisional.permit_id,
                "handoff_id": provisional.handoff_id,
                "incumbent_session_id": provisional.incumbent_session_id,
                "worktree_lease_id": provisional.worktree_lease_id,
                "worktree_path": provisional.worktree_path,
                "branch": provisional.branch,
                "head_sha": provisional.head_sha,
                "expires_at": provisional.expires_at,
            }
            if provisional is not None
            else None
        ),
        "cell_id": str(cell["cell_id"]),
        "project_key": project_key,
        "profile_alias": (
            str(cell["profile_alias"])
            if cell["profile_alias"] is not None
            else None
        ),
        "assignments": assignments,
        "capacity": {
            "work_slices": {
                "cap": slice_cap,
                "active": active_slices,
                "available": available_slices,
            },
            # INFRA-359: a lifecycle fact, not capacity -- ``active`` is
            # every admitted, non-terminal issue for this project
            # (unresolved corrections, held reviews and queued lanes
            # included); ``admission_headroom`` is the same cap minus
            # that lifecycle count, informational only. Neither reads
            # ``execution_occupancy`` and neither ever refuses a
            # dispatch or a reservation -- see ``work_slices`` above
            # for the actual worker-capacity axis.
            "workstreams": {
                "active": nonterminal_issue_count,
                "admission_headroom": admission_headroom,
            },
        },
        "pending_corrections": pending_corrections,
        "ready_backlog": ready_backlog,
        "graph_parked": graph_parked,
        "graph_error": graph_error,
        "released_packets": released_packets,
        "active_packets": active_packets,
        "wait_reason": wait_reason,
        "dispatch": dispatch,
        "terminal_outcomes": terminal_outcomes,
        "channel": channel,
        "handoff": handoff,
        "intent": intent,
        # INFRA-330: the durable system operating state, compact -- a
        # bound lead reads whether it is held before waiting on
        # anything automatic, without a separate ``system-status``
        # call.
        "system": _system_summary(database),
    }
    if role_bindings is not None:
        context["roles"] = role_bindings
    if pressure_hold is not None:
        try:
            hold = pressure_hold()
        except Exception:  # a broken check never reports a hold
            hold = None
        context["capacity"]["new_children_hold"] = hold or None
    return context
