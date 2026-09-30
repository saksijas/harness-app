"""Pending channel-push packets, read through a single derived query
(INFRA-474, delta step 3 toward INFRA-437).

**Scope, precisely** (pre-submit critique on 324bfccc): this module
answers "what has not yet been pushed (or acked) on the dedicated
channel" -- the exact predicate
:meth:`hermes_orchestrator.channel_hub.ChannelHub.publish_pending`
already used, previously scattered across five independent,
hand-duplicated SELECT statements, one per kind, each restating its own
notion of "pending" and its own target (``cell_id``/``session_id``)
resolution. :func:`pending_push_entries` is the ONE query that replaces
those five.

It does **not** answer "is anything pending for lead X" in full: two
other, separate per-kind query sets in ``lead_intake.py`` decide the
Stop-hook fallback path with their own, different predicates, and
neither is unified by this module (out of scope for this slice --
recorded in ``docs/infra-474-candidate-notes.md``):

* :meth:`hermes_orchestrator.lead_intake.LeadIntake.next_offer` (the
  poll a session's own Stop hook falls back to) filters control
  operations on ``SILENT_MAINTENANCE_CONTROL_KINDS`` alone, not
  :data:`hermes_orchestrator.control_operations.
  NOT_CHANNEL_DELIVERED_CONTROL_KINDS`, so it DOES offer a
  seat-originated op (e.g. ``lead_input.received``) that this module's
  control-operation branch deliberately excludes; it has no
  ``channel_events`` check on terminal wakes at all; and it counts a
  seat packet the moment it is ``published``, whether or not any
  ``channel_events`` row exists for it yet -- this module's seat-packet
  branch requires one (see that branch's docstring below).
* :meth:`hermes_orchestrator.lead_intake.LeadIntakeRouter.tick` (the
  seat-announcement fallback) is a third, separately-predicated query
  set, keyed against ``lead_intake_deliveries`` rather than
  ``channel_events``, and filters its own
  ``NOT_CHANNEL_DELIVERED_CONTROL_KINDS`` placeholders independently.

Folding those two into this one query is real future work, not done
here -- this slice unifies the channel-push predicate only, which is
exactly what ``publish_pending`` and (via
:func:`pending_push_counts_by_session`) ``roles status``'s
``pending_push`` field report.

:func:`pending_push_entries` is a single SQL statement, a ``UNION ALL``
of one branch per kind (correction, terminal wake, assignment, control
operation, seat packet), each branch a verbatim copy of that kind's own
prior pending predicate (state, exclusion of already-acked/superseded
channel events, replay holds, never-channel-delivered-kind filtering, or
-- uniquely for a correction -- a correlated lookup of its project's
active development-lane cell). No branch is deduced or inferred; each is
the literal rule that kind already used, so selection is byte-identical
to before. Adding a new wake kind means adding one more branch here --
``publish_pending``'s own loop over the result never changes.

Delivery (``ChannelHub.publish``) and acknowledgement (``ChannelHub.
_acknowledge`` for the three transport-settled kinds; the correction's
own ``fetch_correction``/``ack_correction`` two-step for the
deliberately-different fourth) are untouched -- this module is only the
read side.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from hermes_orchestrator.control_operations import (
    CONTROL_READY,
    NOT_CHANNEL_DELIVERED_CONTROL_KINDS,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.lead_assignments import ASSIGNMENT_READY
from hermes_orchestrator.lead_intake import CORRECTION_READY, PACKET_READY, WORK_READY
from hermes_orchestrator.transport_state import (
    LEAD_ASSIGNMENT_OFFERABLE_STATE,
    LEAD_TERMINAL_WAKE_OFFERABLE_STATE,
)

#: Frozen once so the placeholder count below and the bound values at
#: query time are guaranteed the same length -- ``NOT IN`` does not care
#: about order, only that both come from this one tuple. INFRA-507:
#: never-channel-delivered is silent maintenance kinds UNION
#: seat-originated kinds (e.g. ``lead_input.received``) -- the exact set
#: ``publish_pending``'s own control-operation branch excluded before
#: this module existed.
_MAINTENANCE_KINDS: tuple[str, ...] = tuple(sorted(NOT_CHANNEL_DELIVERED_CONTROL_KINDS))
_MAINTENANCE_PLACEHOLDERS = ",".join("?" * len(_MAINTENANCE_KINDS))

# Each branch selects an explicit ``rank`` (its position in the sequence
# ``publish_pending`` walked before this module existed: correction,
# wake, assignment, control operation, seat packet) and its own table's
# ``rowid`` as ``src_rowid``. Ordering then comes from one explicit outer
# ``ORDER BY rank, created_at, src_rowid`` (see ``_ORDER_BY``) rather
# than from relying on SQLite's (implementation-defined, not SQL
# standard) practice of concatenating ``UNION ALL`` arms in the order
# written when no outer ``ORDER BY`` is present -- pre-submit critique
# on 324bfccc.
_PENDING_PUSH_CORE_SQL = (
    f"SELECT 0 AS rank, '{CORRECTION_READY}' AS kind, "
    "correction_id AS packet_id, "
    "(SELECT pc.cell_id FROM project_cells AS pc "
    "WHERE pc.project_key = lead_corrections.project_key "
    "AND pc.state = 'active' AND pc.lane_role = 'development' "
    "ORDER BY pc.updated_at DESC, pc.rowid DESC LIMIT 1) AS cell_id, "
    "(SELECT pc.session_id FROM project_cells AS pc "
    "WHERE pc.project_key = lead_corrections.project_key "
    "AND pc.state = 'active' AND pc.lane_role = 'development' "
    "ORDER BY pc.updated_at DESC, pc.rowid DESC LIMIT 1) AS session_id, "
    "created_at AS created_at, rowid AS src_rowid "
    "FROM lead_corrections WHERE state = 'pending' "
    "UNION ALL "
    f"SELECT 1 AS rank, '{WORK_READY}' AS kind, w.wake_id AS packet_id, "
    "w.cell_id AS cell_id, w.session_id AS session_id, "
    "w.created_at AS created_at, w.rowid AS src_rowid "
    "FROM lead_terminal_wakes AS w WHERE w.state = ? "
    "AND NOT EXISTS (SELECT 1 FROM channel_events AS e "
    f"WHERE e.kind = '{WORK_READY}' AND e.packet_id = w.wake_id "
    "AND e.session_id = w.session_id "
    "AND e.state IN ('acked', 'superseded')) "
    "UNION ALL "
    f"SELECT 2 AS rank, '{ASSIGNMENT_READY}' AS kind, "
    "a.assignment_id AS packet_id, "
    "a.cell_id AS cell_id, a.session_id AS session_id, "
    "a.created_at AS created_at, a.rowid AS src_rowid "
    "FROM lead_assignments AS a WHERE a.state = ? "
    "AND NOT EXISTS (SELECT 1 FROM channel_events AS e "
    f"WHERE e.kind = '{ASSIGNMENT_READY}' AND e.packet_id = a.assignment_id "
    "AND e.session_id = a.session_id "
    "AND e.state IN ('acked', 'superseded')) "
    "AND a.assignment_id NOT IN (SELECT assignment_id "
    "FROM assignment_replay_holds WHERE released_at IS NULL) "
    "UNION ALL "
    f"SELECT 3 AS rank, '{CONTROL_READY}' AS kind, "
    "o.operation_id AS packet_id, "
    "o.cell_id AS cell_id, o.session_id AS session_id, "
    "o.created_at AS created_at, o.rowid AS src_rowid "
    "FROM control_operations AS o WHERE o.state = 'published' "
    f"AND o.kind NOT IN ({_MAINTENANCE_PLACEHOLDERS}) "
    "AND NOT EXISTS (SELECT 1 FROM channel_events AS e "
    f"WHERE e.kind = '{CONTROL_READY}' AND e.packet_id = o.operation_id "
    "AND e.session_id = o.session_id "
    "AND e.state IN ('acked', 'superseded')) "
    "UNION ALL "
    f"SELECT 4 AS rank, '{PACKET_READY}' AS kind, packet_id AS packet_id, "
    "seat_id AS cell_id, session_id AS session_id, "
    "created_at AS created_at, rowid AS src_rowid "
    "FROM seat_packets WHERE state = 'published' AND EXISTS ("
    "SELECT 1 FROM channel_events AS e "
    f"WHERE e.kind = '{PACKET_READY}' "
    "AND e.packet_id = seat_packets.packet_id "
    "AND e.session_id = seat_packets.session_id "
    "AND e.state = 'pending')"
)

#: Applied at whichever level is outermost (directly, or after an
#: optional ``session_id`` filter wraps the core union) so ordering is
#: always explicit, never inferred from arm-concatenation order.
_ORDER_BY = " ORDER BY rank, created_at ASC, src_rowid ASC"


def _base_params() -> tuple[Any, ...]:
    return (
        LEAD_TERMINAL_WAKE_OFFERABLE_STATE,
        LEAD_ASSIGNMENT_OFFERABLE_STATE,
        *_MAINTENANCE_KINDS,
    )


@dataclass(frozen=True, slots=True)
class InboxEntry:
    """One packet pending a channel push (or re-push) to its lead."""

    kind: str
    packet_id: str
    cell_id: str
    session_id: str
    created_at: str


def pending_push_entries(
    database: Database | sqlite3.Connection, *, session_id: str | None = None
) -> tuple[InboxEntry, ...]:
    """Every packet pending a channel push, across every kind, read in
    ONE query.

    This is ``publish_pending``'s own predicate ("not yet pushed on the
    channel, or pushed but not yet acked") -- not the broader "is
    anything pending for this lead at all" (the module docstring above
    names the two separate ``lead_intake.py`` query sets this does not
    cover). ``session_id`` narrows to one lead's pending-push set;
    omitted, this is the full derivation pass
    :meth:`ChannelHub.publish_pending` drives its push loop from.

    A correction whose project currently has no active development-lane
    cell resolves to a ``NULL`` target (mirroring the prior per-kind
    ``if target is None: continue`` skip) and is left out here too: it
    stays a durable fact, just not yet deliverable anywhere.
    """

    if session_id is None:
        sql = _PENDING_PUSH_CORE_SQL + _ORDER_BY
        params: tuple[Any, ...] = _base_params()
    else:
        sql = (
            f"SELECT * FROM ({_PENDING_PUSH_CORE_SQL}) "
            f"WHERE session_id = ?{_ORDER_BY}"
        )
        params = (*_base_params(), session_id)
    rows = database.execute(sql, params).fetchall()
    entries: list[InboxEntry] = []
    for row in rows:
        cell_id = row["cell_id"]
        row_session_id = row["session_id"]
        if cell_id is None or row_session_id is None:
            continue
        entries.append(
            InboxEntry(
                kind=str(row["kind"]),
                packet_id=str(row["packet_id"]),
                cell_id=str(cell_id),
                session_id=str(row_session_id),
                created_at=str(row["created_at"]),
            )
        )
    return tuple(entries)


def pending_push_counts_by_session(
    database: Database | sqlite3.Connection,
    *,
    entries: Iterable[InboxEntry] | None = None,
) -> dict[str, dict[str, int]]:
    """``{session_id: {kind: count}}`` of packets pending a channel push,
    for every lead with something pending -- what ``roles status``
    reports per role as ``pending_push``.

    Named (and scoped) for exactly what it counts: "not yet pushed on
    the channel", not "pending for this lead" in general -- see this
    module's docstring for the two separate ``lead_intake.py`` predicates
    this does not fold in.

    ``entries`` lets a caller that already paid for one
    :func:`pending_push_entries` pass reuse it instead of querying
    twice; omitted, this runs the one query itself.
    """

    counts: dict[str, dict[str, int]] = {}
    for entry in entries if entries is not None else pending_push_entries(database):
        by_kind = counts.setdefault(entry.session_id, {})
        by_kind[entry.kind] = by_kind.get(entry.kind, 0) + 1
    return counts
