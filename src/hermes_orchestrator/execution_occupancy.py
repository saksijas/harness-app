"""The ONE Builder active-worker predicate (INFRA-359).

Root cause this module exists to close
--------------------------------------

INFRA-358 fixed the counted ENTITY from an issue lifecycle position to
"a current Builder attempt for an issue", derived from claim/
assignment/correction/packet rows. That was still an ISSUE-shaped
count: an issue with several workers, or an issue with a reservation
but no live execution yet, was one slot either way, and an issue that
held its development claim through a long review-and-correction cycle
kept a slot the whole time even while genuinely idle between corrections.

The operator's clarification (2026-09-16): "Those slots shouldn't be
held for work that's unresolved. We should be limiting based on active
workers and keep work that's in progress moving through a queue." A
worker slot is now counted per EXECUTION, not per issue: two builders
working the same issue concurrently are two workers, and an issue with
zero live executions -- however long its history, however many
unresolved corrections or held reviews are queued against it -- holds
none.

What a Builder worker slot actually is
---------------------------------------

Counted per project, over the project's ACTIVE ``project_cells`` and
the sessions currently bound to them (see :data:`ACTIVE_CELL_STATES`,
mirroring ``cells._ACTIVE_CELL_STATES`` -- duplicated rather than
imported because ``cells`` imports this module). For each such
session:

* **A current native child execution** -- a ``lead_children`` row in
  state ``reserved`` (a resume launch reservation, migration 0113) or
  ``started`` (a running execution). One row is one EXECUTION of a
  child, not one row per child identity, so a resumed child has its
  own live row while its earlier completion stays in history.
* **An atomic Agent launch reservation** -- a ``subagent_packets`` row
  in state ``reserved`` for the session's cell.

Correction d1dc74cc (``docs/infra-359-active-workers.md`` section 7.3):
a reservation and the execution it launches are the SAME worker, but
they are paired by EXACT identity -- the PreToolUse ``tool_use_id`` --
never by cardinality, never by guessing which packet belongs to which
child:

    workers(session) = |{T : reserved packet with tool_use_id T}
                        union {T : execution in (reserved, started)
                                   bound to T}|
                     + |executions in (reserved, started) with NULL T|

A reservation and an execution collapse to one worker only when they
carry the identical ``tool_use_id``; two rows naming DIFFERENT
invocations, or one unbound (``tool_use_id IS NULL``) and one bound,
are always two DISTINCT workers -- never subtracted against each
other. This replaces the section-1 cardinality-subtraction formula
(``max(0, reserved_unbound - unbound_live)``), which paired an
unrelated unbound reservation against an unrelated unbound execution
by count alone and could undercount two genuinely distinct workers as
one. Multiple concurrent workers on one issue simply add: two live
executions for two different children of the same issue are two
workers.

Consuming **zero** worker slots, by contract, however many rows exist
and however long they have been open: admitted/unresolved issues in
ANY lifecycle state (queued, in_development, review, paused, ...),
published or acknowledged assignments, held or pending reviews,
pending or acknowledged corrections, retained work claims, worktree
leases, and ``returned``/``planned``/``completed``/``failed``/
``rejected``/``accepted`` packets. None of those tables are read by
:func:`active_workers` at all -- only ``lead_children`` and
``subagent_packets`` (state ``reserved``) are. A reservation whose
cell is not ACTIVE is likewise never counted -- and
:meth:`~hermes_orchestrator.subagent_packets.SubagentPackets.
_reserve_in` refuses (typed, zero writes) to create one, so a
reservation this count ignores can never durably exist.

The direct lead's own turn is likewise deliberately uncounted and
documented as such: there is no durable invocation row for a lead
composing its own turn, and a live process is never by itself evidence
that a countable unit of work is running -- only a child execution or
a launch reservation is. An idle lead -- one with no live child and no
reservation open -- holds zero worker slots no matter how long its
session has existed.

Issue attribution (``ActiveWorkers.issue_ids``) is best-effort
REPORTING, never part of ``count``: a reserved packet always names its
``issue_id`` directly; a live execution is attributed to an issue only
when the session's cell has EXACTLY ONE active ``development`` work
claim (an execution with no determinable owner -- ambiguous or
claim-less -- is simply not attributed to any issue, never guessed).

The cap is unchanged: :func:`resolve_slot_limit`
(:data:`MAX_BUILDER_EXECUTION_SLOTS`, narrowed only by
``ThroughputPolicy.max_slices`` and the implementer role's own
``max_slices``). :meth:`~hermes_orchestrator.subagent_packets.
SubagentPackets.reserve` enforces it inside its own ``BEGIN IMMEDIATE``
transaction against this same count, so up to the limit concurrent
invocations are admitted and the next is refused atomically, including
several workers reserving against the same issue at once.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from hermes_orchestrator.db import Database

#: The bound itself is unchanged by INFRA-358/INFRA-359: up to six
#: concurrent Builder worker slots per project (INFRA-219 R6). Only
#: the counted entity changed, first from an issue lifecycle position
#: to a current Builder attempt (INFRA-358), then from an issue-shaped
#: attempt to a per-execution worker (INFRA-359).
#: ``cells.MAX_DEVELOPMENT_ISSUE_LANES`` and
#: ``subagent_packets.MAX_ACTIVE_CHILDREN`` are aliases of this name so
#: every historical importer keeps working.
MAX_BUILDER_EXECUTION_SLOTS = 6

#: ``project_cells`` states in which a cell is durably in play, exactly
#: mirroring ``cells._ACTIVE_CELL_STATES``. Duplicated, not imported:
#: ``cells`` imports this module, so a module-level import back would
#: cycle. A cell in any of these states may have a session with live
#: executions or open reservations worth counting; a ``failed`` or
#: never-started cell has neither.
ACTIVE_CELL_STATES = ("starting", "active", "handoff_required", "paused")

#: The ``work_claims`` role a Builder worker is attributed under for
#: REPORTING purposes only (:attr:`ActiveWorkers.issue_ids`). Never
#: consulted by the worker COUNT itself.
BUILDER_CLAIM_ROLE = "development"

#: ``lead_corrections`` states describing an unresolved returned
#: correction. Retained here -- unused by :func:`active_workers`,
#: which no longer reads ``lead_corrections`` at all: an unresolved
#: correction consumes zero worker slots by contract -- purely so
#: ``lead_outbox.UNRESOLVED_CORRECTION_STATES`` keeps importing a
#: stable name rather than duplicating the literal tuple.
ACTIVE_CORRECTION_STATES = ("pending", "acknowledged")

#: ``subagent_packets`` states describing a live launch reservation.
ACTIVE_PACKET_STATES = ("reserved",)

#: ``lead_children`` states describing a live EXECUTION -- a resume
#: launch reservation (migration 0113) or a running child. Both count
#: toward section 7.3's exact-identity formula.
ACTIVE_EXECUTION_STATES = ("reserved", "started")


def resolve_slot_limit(
    *,
    throughput_max_slices: int | None = None,
    role_max_slices: int | None = None,
) -> int:
    """THE authoritative effective Builder slot limit. Precedence, once.

    Two configured knobs can narrow the shared six-slot contract bound:

    1. ``ThroughputPolicy.max_slices`` -- the global policy
       (``Settings.policy.throughput.max_slices``).
    2. the project's implementer role binding ``max_slices``
       (``Settings.roles.resolve(project_key, "implementer")``).

    The rule is NARROWING ONLY, and it composes: the answer is the
    minimum of :data:`MAX_BUILDER_EXECUTION_SLOTS` and whichever of the
    two is set. A role binding therefore narrows the global policy but
    can never widen it, the global policy can never widen the contract
    bound, and ``None`` on either side simply does not narrow. The
    result is always at least 1.

    Every production operation resolves this ONCE and threads the same
    integer through its read-only precheck AND its ``BEGIN IMMEDIATE``
    commit-time re-proof. INFRA-358 correction b17f2a24 P2: the
    precheck resolved a narrowed limit while the commit guard silently
    used the default six, so a configured narrower bound was advertised
    but never enforced. The commit guard is the enforcement; the
    precheck only avoids pointless work.
    """

    limit = MAX_BUILDER_EXECUTION_SLOTS
    for value in (throughput_max_slices, role_max_slices):
        if value is not None:
            limit = min(limit, int(value))
    return max(1, limit)


def configured_slot_limit(settings: Any, project_key: str | None) -> int:
    """:func:`resolve_slot_limit` applied to a resolved ``Settings``.

    The ONE production entry point every dispatch, target, refill,
    continuation, scheduler, graph, replenishment and wake path uses to
    turn configuration into the integer it then threads through both
    its precheck and its commit-time re-proof. It reads exactly the two
    knobs named in :func:`resolve_slot_limit` and nothing else.

    Duck-typed on purpose: ``config`` imports large parts of the
    package, so this module (which ``cells`` imports) must not import
    it back. A ``settings`` object without the expected shape simply
    contributes no narrowing -- it can never widen the bound.
    """

    policy = getattr(settings, "policy", None)
    throughput = getattr(policy, "throughput", None)
    throughput_max = getattr(throughput, "max_slices", None)
    role_max: int | None = None
    roles = getattr(settings, "roles", None)
    resolve = getattr(roles, "resolve", None)
    if resolve is not None and project_key:
        role_max = getattr(resolve(project_key, "implementer"), "max_slices", None)
    return resolve_slot_limit(
        throughput_max_slices=throughput_max, role_max_slices=role_max
    )


#: A composing caller's per-project resolver for the ONE authoritative
#: effective limit -- in production
#: ``lambda project_key: configured_slot_limit(settings, project_key)``.
SlotLimitResolver = Callable[[str], int]


def slot_limit_for(
    resolver: SlotLimitResolver | None, project_key: str
) -> int:
    """Resolve one project's effective limit, or the contract bound.

    INFRA-358 correction 362ca8b2 P2: the ONE place an unwired composer
    still lands on the plain contract bound, and it does so through
    :func:`resolve_slot_limit` rather than a literal six scattered
    across default arguments. Every production composition wires a
    resolver.
    """

    if resolver is None:
        return resolve_slot_limit()
    return resolver(project_key)


def effective_slot_limit(max_slices: int | None = None) -> int:
    """Back-compatible spelling of :func:`resolve_slot_limit` for a
    caller that knows only the global throughput knob."""

    return resolve_slot_limit(throughput_max_slices=max_slices)


@dataclass(frozen=True, slots=True)
class SessionWorkers:
    """One session's worker accounting -- the exact terms
    :func:`active_workers`'s docstring formula (section 7.3) names.

    ``live_executions`` is the raw count of ``lead_children`` rows in
    state ``reserved`` or ``started`` for this session; ``reserved_
    packets`` is the raw count of this cell's ``subagent_packets`` rows
    in state ``reserved``. ``distinct_invocations`` is the size of the
    union of every distinct, non-NULL ``tool_use_id`` named by either
    set -- the exact-identity term. ``unbound_executions`` is the count
    of executions whose own ``tool_use_id`` is still NULL. ``workers``
    is ``distinct_invocations + unbound_executions + unbound_reservations``
    (a reservation with no invocation id counts as its own worker), exactly the
    formula's two terms added."""

    session_id: str
    cell_id: str
    live_executions: int
    reserved_packets: int
    distinct_invocations: int
    unbound_executions: int
    workers: int


@dataclass(frozen=True, slots=True)
class ActiveWorkers:
    """One project's worker occupancy as of one bounded read.

    ``count`` is the ONLY number a capacity gate ever compares against
    a limit. ``sessions`` is the per-session breakdown the formula in
    the module docstring computes. ``issue_ids`` is best-effort
    REPORTING (see the module docstring's "Issue attribution"
    section) -- never re-derive a count from its length; a worker
    that could not be attributed to an issue is still a worker.
    """

    count: int
    sessions: tuple[SessionWorkers, ...]
    issue_ids: frozenset[str]


def _placeholders(values: tuple[str, ...]) -> str:
    return ",".join("?" * len(values))


def active_workers(
    reader: Database | sqlite3.Connection,
    *,
    project_key: str,
) -> ActiveWorkers:
    """Count every current Builder worker in ``project_key``, exactly.

    A bounded handful of small queries on ``reader`` -- the caller's
    already-open connection, so pass the transaction's
    ``sqlite3.Connection`` for a commit-time re-proof (two concurrent
    callers on ``BEGIN IMMEDIATE`` observe each other's writes and
    agree) or the :class:`Database` for a read-only precheck. No new
    table, no counter, no reservation ledger of its own: every number
    here is read fresh from ``project_cells``, ``lead_children`` and
    ``subagent_packets`` on every call.

    See the module docstring for the exact per-session formula and for
    which durable facts consume zero slots by contract.
    """

    cell_placeholders = _placeholders(ACTIVE_CELL_STATES)
    cell_rows = reader.execute(
        "SELECT cell_id, session_id FROM project_cells "
        f"WHERE project_key = ? AND state IN ({cell_placeholders}) "
        "AND session_id IS NOT NULL "
        "ORDER BY cell_id",
        (project_key, *ACTIVE_CELL_STATES),
    ).fetchall()

    sessions: list[SessionWorkers] = []
    issue_ids: set[str] = set()
    total = 0

    for cell_row in cell_rows:
        cell_id = str(cell_row["cell_id"])
        session_id = str(cell_row["session_id"])

        execution_state_placeholders = _placeholders(ACTIVE_EXECUTION_STATES)
        execution_rows = reader.execute(
            "SELECT tool_use_id FROM lead_children "
            f"WHERE session_id = ? AND state IN ({execution_state_placeholders})",
            (session_id, *ACTIVE_EXECUTION_STATES),
        ).fetchall()
        live_executions = len(execution_rows)

        packet_state_placeholders = _placeholders(ACTIVE_PACKET_STATES)
        reserved_rows = reader.execute(
            "SELECT issue_id, tool_use_id FROM subagent_packets "
            f"WHERE cell_id = ? AND state IN ({packet_state_placeholders})",
            (cell_id, *ACTIVE_PACKET_STATES),
        ).fetchall()
        for row in reserved_rows:
            # Every reservation names its issue directly -- reported
            # whether or not it turns out to be the exact-identity
            # pair of an already-counted execution.
            issue_ids.add(str(row["issue_id"]))

        # Section 7.3: exact-identity pairing only -- never cardinality.
        # A reservation's ``tool_use_id`` is always set (the CAS writes
        # it at reservation time); an execution's may still be NULL
        # (unbound, e.g. before its launch result or SubagentStart
        # metadata is evidenced).
        bound_invocations: set[str] = set()
        # A reservation that names no invocation (production always
        # binds one at the CAS; a legacy or hand-seeded row may not) is
        # still a launch reservation: it counts as its own worker and is
        # never merged with anything, exactly like an unbound execution.
        unbound_reservations = 0
        for row in reserved_rows:
            tool_use_id = row["tool_use_id"]
            if tool_use_id is None:
                unbound_reservations += 1
            else:
                bound_invocations.add(str(tool_use_id))
        unbound_executions = 0
        for row in execution_rows:
            tool_use_id = row["tool_use_id"]
            if tool_use_id is None:
                unbound_executions += 1
            else:
                bound_invocations.add(str(tool_use_id))

        distinct_invocations = len(bound_invocations)
        workers = distinct_invocations + unbound_executions + unbound_reservations
        total += workers
        sessions.append(
            SessionWorkers(
                session_id=session_id,
                cell_id=cell_id,
                live_executions=live_executions,
                reserved_packets=len(reserved_rows),
                distinct_invocations=distinct_invocations,
                unbound_executions=unbound_executions,
                workers=workers,
            )
        )

        if live_executions > 0:
            # Best-effort attribution only: a live execution is
            # attributed to an issue exactly when this cell's open
            # development claim is unambiguous. Zero or several open
            # claims leaves the execution unattributed rather than
            # guessed.
            claim_rows = reader.execute(
                "SELECT DISTINCT issue_id FROM work_claims "
                "WHERE cell_id = ? AND role = ? AND state = 'active'",
                (cell_id, BUILDER_CLAIM_ROLE),
            ).fetchall()
            if len(claim_rows) == 1:
                issue_ids.add(str(claim_rows[0]["issue_id"]))

    return ActiveWorkers(
        count=total, sessions=tuple(sessions), issue_ids=frozenset(issue_ids)
    )


def worker_slots_saturated(
    reader: Database | sqlite3.Connection,
    *,
    project_key: str,
    limit: int,
) -> bool:
    """True when ``project_key`` already has ``limit`` active workers.

    ``limit`` is REQUIRED, exactly like its INFRA-358 predecessor
    (:func:`resolve_slot_limit` / :func:`configured_slot_limit`
    resolved ONCE by the caller and threaded through both its precheck
    and its commit-time re-proof) -- there is no silent fallback to
    the contract bound of six here.
    """

    return active_workers(reader, project_key=project_key).count >= limit
