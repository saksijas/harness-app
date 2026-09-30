"""INFRA-328: durable, retryable, CAS-fenced reconciliation for the
HISTORICAL residue of the zero-custody retry-amplification defect.

A concurrent packet on this same issue makes the failure path itself
(``ProjectCellService._fail_unconfirmed_start``) retire a cell's active
worker binding the moment it fails, going forward, via
``work_claims.WorkerBindings.retire_in``. That stops the bleeding for
every NEW failure; it does nothing for the hundreds of cells that
already failed before that fix landed and are still sitting with an
``active`` ``worker_bindings`` row nothing will ever retire on its own.

This module is the ONE-TIME (replayable, idempotent) sweep that
converges that backlog. It is deliberately narrow:

* Scope is exactly ``project_cells`` rows with ``project_key = ?`` AND
  ``state = 'failed'`` -- never an active/starting/paused/
  handoff_required cell (the live one-active-cell-per-project index
  already keeps those disjoint from ``failed``), never another
  project, and never anything derived from the filesystem (worktrees,
  PR2 checkouts) -- this module issues no filesystem or git call at
  all.
* Within that project-scoped failed set, a cell is only ever WRITTEN
  to if it carries a durable ``project_cell.start_failed`` event
  (``aggregate_type='project_cell'``, ``aggregate_id=<cell_id>``) --
  the one fact that proves a cell belongs to THIS defect rather than
  some other, unrelated way a cell can end up ``failed``. A same-
  project failed cell without that event is reported ``skipped``, not
  silently dropped and not touched.
* The only write this module ever issues is retiring a still-``active``
  ``worker_bindings`` row for an in-scope cell, one compare-and-swap
  per cell, in its own small transaction -- reusing
  ``WorkerBindings.retire_in`` (now landed) so the exact same CAS
  predicate and ``worker_binding.retired`` event the live failure path
  emits going forward is emitted here for the backlog too. It NEVER
  closes a ``cmux_surface_bindings`` row or a ``channel_registrations``
  row -- closing either is the seat owner's job, and doing it here
  would weaken the strict channel-registration proof the live
  reconnect/restore machinery depends on. Those two tables are only
  ever read, to verify (not enforce) that nothing is still open.
* Idempotent: a cell whose active binding was already retired (by a
  prior run of this same reconciler, or by the live failure path
  itself for a fresh failure) has no active ``worker_bindings`` row
  left to CAS, so a rerun performs zero writes for it and reports it
  ``already_converged`` -- the CAS fence is simply "is there still an
  active row"; there is nothing else to race.

Sol correction 0b2b8c29 (reviewed commit cb06f21) -- C02 and C03:

* C02: every proof this module relies on -- the cell is still this
  project's failed cell, the incident evidence names THIS exact failed
  session, and the binding being retired is THAT exact failed
  incarnation's own -- must be re-established INSIDE the same
  ``BEGIN IMMEDIATE`` transaction as the retirement itself, never
  discovered earlier and carried in. A deterministic interleaving
  between discovery and this cell's own transaction (a reseat
  reactivating the cell and installing a generation-2 successor
  binding) must never have its freshly observed binding adopted as the
  CAS identity -- the fence is always the PROVEN failed session, never
  "whatever is active now". A cell whose live identity no longer
  matches what was proven is reported ``skipped``, with zero writes.
* C03: custody must be proven zero across EVERY active claim and EVERY
  non-superseded assignment bound to the cell -- never one arbitrarily
  selected row -- and PROCESS custody (a still-live launch/channel or
  cmux lead seat for the failed incarnation's own session) must be
  proven absent BEFORE any write, not merely read back afterward. Live
  or ambiguous process evidence is treated conservatively: the cell is
  reported ``blocked`` and nothing is written, rather than retiring the
  binding and merely noting the ambiguity in a ``partial`` report.

Sol correction a7fdf5ae (reviewed commit f34b268):

* The non-terminal ``subagent_packets`` custody check in
  ``_custody_reason`` is CELL-wide, not session-scoped: any outstanding
  ``planned``/``reserved``/``returned`` packet whose ``cell_id`` matches
  the cell under reconciliation blocks retirement, regardless of which
  session the packet itself names. An outstanding reserved packet from
  an OLDER session on the same cell is exactly the kind of live custody
  this sweep must never ignore just because it does not name the
  current failed incarnation's own session. This matches
  ``lane_intent._active_children``'s own cell-scoped reservation
  fallback (never session-scoped) for the same ``subagent_packets``
  table, and it is what ``failed_launch_reseat`` already fences on.
  Terminal packets (``accepted``, ``failed``, ``rejected``) never
  block, and packets bound to a different cell are irrelevant. The
  binding actually retired, and the proven-failed-session fence around
  it, are unchanged: only the custody *check* widened, not the write's
  identity fence.

Every one of (a)-(e) below is therefore proven fresh, on the same
connection, inside the one immediate transaction that may go on to
retire the binding -- see ``_reconcile_one_cell``. Discovery
(``_candidate_cell_ids``) only ever lists candidate cell ids; it proves
nothing and is never trusted for identity.

``reconcile_failed_launch_residue`` walks the in-scope cells (optionally
narrowed by ``cell_ids`` and bounded by ``limit``) and returns one
:class:`ResidueReport` -- never raises for an individual cell's
disposition; a cell that cannot be fully converged is reported
``partial``, ``blocked``, or ``skipped`` with its reason, not an
exception. Exactly one ``failed_launch_residue.reconciled`` summary
event is journaled per call, in addition to whatever per-binding
``worker_binding.retired`` events ``retire_in`` itself journals.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.work_claims import WorkerBindings

_START_FAILED_EVENT = "project_cell.start_failed"
_RECONCILED_EVENT = "failed_launch_residue.reconciled"

#: migration 0045's ``subagent_packets.state`` CHECK, minus its three
#: settled terminal values (``failed``, ``rejected``, ``accepted``) --
#: identical vocabulary to ``residual_completion._PACKET_NONTERMINAL_
#: STATES``/``terminal_ownership._PACKET_NONTERMINAL_STATES``.
_PACKET_NONTERMINAL_STATES = ("planned", "reserved", "returned")

_Classification = Literal["converged", "partial", "blocked", "skipped"]


@dataclass(frozen=True, slots=True)
class ResidueFinding:
    """One cell's disposition for a single reconciliation run."""

    cell_id: str
    session_id: str
    profile_alias: str
    failed_at: str
    binding_retired: bool
    binding_already_retired: bool
    surfaces_open: tuple[str, ...]
    registrations_open: tuple[str, ...]
    launches: int
    classification: _Classification
    reason: str | None


@dataclass(frozen=True, slots=True)
class ResidueReport:
    """The full outcome of one ``reconcile_failed_launch_residue`` call."""

    project_key: str
    run_id: str
    failed_cells: int
    bindings_retired: int
    already_converged: int
    partial: int
    blocked: int
    skipped: int
    findings: tuple[ResidueFinding, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "project_key": self.project_key,
            "run_id": self.run_id,
            "failed_cells": self.failed_cells,
            "bindings_retired": self.bindings_retired,
            "already_converged": self.already_converged,
            "partial": self.partial,
            "blocked": self.blocked,
            "skipped": self.skipped,
            "findings": [
                {
                    "cell_id": finding.cell_id,
                    "session_id": finding.session_id,
                    "profile_alias": finding.profile_alias,
                    "failed_at": finding.failed_at,
                    "binding_retired": finding.binding_retired,
                    "binding_already_retired": finding.binding_already_retired,
                    "surfaces_open": list(finding.surfaces_open),
                    "registrations_open": list(finding.registrations_open),
                    "launches": finding.launches,
                    "classification": finding.classification,
                    "reason": finding.reason,
                }
                for finding in self.findings
            ],
        }


def _candidate_cell_ids(
    database: Database,
    *,
    project_key: str,
    cell_ids: Iterable[str] | None,
    limit: int | None,
) -> list[str]:
    """List candidate cell ids only -- this is DISCOVERY, not proof.

    Sol correction 0b2b8c29/C02: nothing read here (state, session,
    generation) is ever trusted downstream. Every predicate that
    matters is re-proven fresh inside each cell's own immediate
    transaction in ``_reconcile_one_cell``.
    """

    sql = (
        "SELECT cell_id FROM project_cells "
        "WHERE project_key = ? AND state = 'failed'"
    )
    parameters: list[Any] = [project_key]
    if cell_ids is not None:
        ids = list(cell_ids)
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        sql += f" AND cell_id IN ({placeholders})"
        parameters.extend(ids)
    sql += " ORDER BY created_at ASC, cell_id ASC"
    rows = database.execute(sql, tuple(parameters)).fetchall()
    result = [str(row["cell_id"]) for row in rows]
    if limit is not None:
        result = result[: max(0, int(limit))]
    return result


def _start_failed_at_for_session(
    connection: sqlite3.Connection, cell_id: str, session_id: str
) -> str | None:
    """The occurred_at of THIS cell's own ``project_cell.start_failed``
    event whose payload names exactly ``session_id`` -- proof that this
    exact failed incarnation, not merely this cell id, belongs to the
    INFRA-328 defect. ``_fail_unconfirmed_start`` (cells.py) is the one
    writer and always carries ``session_id`` in the payload."""

    rows = connection.execute(
        "SELECT occurred_at, payload_json FROM events WHERE event_type = ? "
        "AND aggregate_type = 'project_cell' AND aggregate_id = ? "
        "ORDER BY sequence ASC",
        (_START_FAILED_EVENT, cell_id),
    ).fetchall()
    for row in rows:
        payload = json.loads(str(row["payload_json"]))
        if str(payload.get("session_id")) == session_id:
            return str(row["occurred_at"])
    return None


def _custody_reason(
    connection: sqlite3.Connection,
    *,
    cell_id: str,
    project_key: str,
    failed_session: str,
) -> tuple[str, str] | None:
    """Non-``None`` when ANY work or issue-output custody is present.

    Sol correction 0b2b8c29/C03: evaluated over ALL non-superseded
    assignments bound to the cell and ALL active claims -- never one
    arbitrarily selected row -- so an acknowledged assignment on a
    second claim can never be missed regardless of row order.

    Sol correction a7fdf5ae (reviewed commit f34b268): the non-terminal
    ``subagent_packets`` check is CELL-wide, not session-scoped -- any
    ``planned``/``reserved``/``returned`` packet on this ``cell_id``
    blocks retirement regardless of which session it names, mirroring
    ``lane_intent._active_children``'s own cell-scoped reservation
    fallback (``lane_intent.py``, ``WHERE cell_id = ? AND state =
    'reserved'``, no session filter). An outstanding reserved packet
    from an EARLIER session on the same cell must not be ignored just
    because the current failed incarnation's session differs from it.
    Terminal packets (``accepted``/``failed``/``rejected``) never
    block, and packets on other cells are irrelevant. The started-child
    check just above stays session-scoped -- managed children are
    tracked per session, not per cell.
    """

    acknowledged = connection.execute(
        "SELECT assignment_id, issue_id FROM lead_assignments WHERE "
        "cell_id = ? AND state = 'acknowledged' LIMIT 1",
        (cell_id,),
    ).fetchone()
    if acknowledged is not None:
        return (
            "acknowledged_custody",
            f"assignment {acknowledged['assignment_id']!r} for issue "
            f"{acknowledged['issue_id']!r} is acknowledged; custody is "
            "present, so this cell is not this defect's residue",
        )

    started_child = connection.execute(
        "SELECT child_id FROM lead_children WHERE session_id = ? "
        "AND state = 'started' LIMIT 1",
        (failed_session,),
    ).fetchone()
    if started_child is not None:
        return (
            "started_child_custody",
            f"failed session {failed_session!r} has a started managed "
            f"child {started_child['child_id']!r}",
        )

    placeholders = ",".join("?" for _ in _PACKET_NONTERMINAL_STATES)
    reserved_packet = connection.execute(
        "SELECT packet_id, session_id FROM subagent_packets WHERE "
        f"cell_id = ? AND state IN ({placeholders}) LIMIT 1",
        (cell_id, *_PACKET_NONTERMINAL_STATES),
    ).fetchone()
    if reserved_packet is not None:
        return (
            "reserved_packet_custody",
            f"cell {cell_id!r} has a non-terminal subagent packet "
            f"{reserved_packet['packet_id']!r} (session "
            f"{reserved_packet['session_id']!r}); packet custody is "
            "cell-wide and does not require the packet's own session to "
            f"match the proven failed session {failed_session!r}",
        )

    claims = connection.execute(
        "SELECT issue_id FROM work_claims WHERE cell_id = ? AND state = 'active'",
        (cell_id,),
    ).fetchall()
    for claim in claims:
        issue_id = str(claim["issue_id"])
        if (
            connection.execute(
                "SELECT 1 FROM candidate_provenance WHERE project_key = ? "
                "AND issue_id = ? LIMIT 1",
                (project_key, issue_id),
            ).fetchone()
            is not None
        ):
            return (
                "candidate_custody",
                f"issue {issue_id!r} already has a recorded candidate",
            )
        if (
            connection.execute(
                "SELECT 1 FROM reviews WHERE issue_id = ? LIMIT 1", (issue_id,)
            ).fetchone()
            is not None
        ):
            return (
                "review_custody",
                f"issue {issue_id!r} already has a recorded review",
            )
        if (
            connection.execute(
                "SELECT 1 FROM lead_terminal_wakes WHERE issue_id = ? LIMIT 1",
                (issue_id,),
            ).fetchone()
            is not None
        ):
            return (
                "wake_custody",
                f"issue {issue_id!r} already has a recorded terminal wake",
            )
    return None


def _process_custody_reason(
    connection: sqlite3.Connection, *, cell_id: str, failed_session: str
) -> tuple[str, str] | None:
    """Non-``None`` when live/ambiguous PROCESS evidence for the failed
    incarnation's OWN session is present -- reused verbatim from
    ``failed_launch_reseat.FailedLaunchReseat._prove_authorized``'s own
    process-custody predicates (broadened to also treat a ``residual``
    cmux lead seat as live, never merely ``active``, since this sweep's
    only recourse on ambiguity is to leave the binding alone)."""

    launch_with_active_registration = connection.execute(
        "SELECT 1 FROM managed_launches ml "
        "JOIN channel_registrations cr "
        "ON cr.session_id = ml.session_id AND cr.state = 'active' "
        "WHERE ml.cell_id = ? AND ml.session_id = ? LIMIT 1",
        (cell_id, failed_session),
    ).fetchone()
    if launch_with_active_registration is not None:
        return (
            "process_custody",
            f"failed session {failed_session!r} has a recorded managed "
            "launch with a still-active channel registration",
        )
    live_lead_surface = connection.execute(
        "SELECT 1 FROM cmux_surface_bindings WHERE cell_id = ? AND "
        "role = 'lead' AND state IN ('active', 'residual') "
        "AND session_id = ? LIMIT 1",
        (cell_id, failed_session),
    ).fetchone()
    if live_lead_surface is not None:
        return (
            "process_custody",
            f"failed session {failed_session!r} still holds an active "
            "or residual lead cmux seat",
        )
    return None


def _skipped(
    *,
    cell_id: str,
    session_id: str,
    profile_alias: str,
    failed_at: str,
    reason: str,
) -> ResidueFinding:
    return ResidueFinding(
        cell_id=cell_id,
        session_id=session_id,
        profile_alias=profile_alias,
        failed_at=failed_at,
        binding_retired=False,
        binding_already_retired=False,
        surfaces_open=(),
        registrations_open=(),
        launches=0,
        classification="skipped",
        reason=reason,
    )


def _blocked(
    *,
    cell_id: str,
    session_id: str,
    profile_alias: str,
    failed_at: str,
    reason: str,
) -> ResidueFinding:
    return ResidueFinding(
        cell_id=cell_id,
        session_id=session_id,
        profile_alias=profile_alias,
        failed_at=failed_at,
        binding_retired=False,
        binding_already_retired=False,
        surfaces_open=(),
        registrations_open=(),
        launches=0,
        classification="blocked",
        reason=reason,
    )


def _reconcile_one_cell(
    connection: sqlite3.Connection,
    *,
    cell_id: str,
    project_key: str,
    reason_prefix: str,
    bindings: WorkerBindings,
) -> ResidueFinding:
    """Re-prove every identity and custody predicate fresh on
    ``connection``, inside the caller's own ``BEGIN IMMEDIATE``
    transaction, and retire the binding only when every one of (a)-(e)
    holds. Never writes anything for a cell that fails any predicate.
    """

    # (a) the cell is still THIS project's failed cell -- captured here,
    # inside this transaction, as the FAILED INCARNATION. Never adopted
    # from discovery.
    cell = connection.execute(
        "SELECT project_key, state, session_id, profile_alias, updated_at "
        "FROM project_cells WHERE cell_id = ?",
        (cell_id,),
    ).fetchone()
    if cell is None:
        return _skipped(
            cell_id=cell_id,
            session_id="",
            profile_alias="",
            failed_at="",
            reason=f"cell {cell_id!r} no longer exists",
        )
    observed_session = (
        "" if cell["session_id"] is None else str(cell["session_id"])
    )
    observed_profile = (
        "" if cell["profile_alias"] is None else str(cell["profile_alias"])
    )
    if str(cell["project_key"]) != project_key or str(cell["state"]) != "failed":
        return _skipped(
            cell_id=cell_id,
            session_id=observed_session,
            profile_alias=observed_profile,
            failed_at=str(cell["updated_at"]),
            reason=(
                f"cell {cell_id!r} is no longer a failed cell in project "
                f"{project_key!r} (now project={cell['project_key']!r}, "
                f"state={cell['state']!r}); not this defect's residue"
            ),
        )
    if not observed_session:
        return _skipped(
            cell_id=cell_id,
            session_id="",
            profile_alias=observed_profile,
            failed_at=str(cell["updated_at"]),
            reason=f"cell {cell_id!r} carries no session_id to fence a retirement to",
        )
    failed_session = observed_session
    profile_alias = observed_profile

    # (b) incident evidence: a durable start_failed event naming THIS
    # exact failed session.
    start_failed_at = _start_failed_at_for_session(connection, cell_id, failed_session)
    if start_failed_at is None:
        return _skipped(
            cell_id=cell_id,
            session_id=failed_session,
            profile_alias=profile_alias,
            failed_at=str(cell["updated_at"]),
            reason=(
                f"no {_START_FAILED_EVENT!r} event for cell {cell_id!r} names "
                f"session {failed_session!r}; not in scope for the INFRA-328 "
                "defect residue"
            ),
        )

    # (c) the binding to retire must be the failed incarnation's OWN --
    # never a freshly observed successor's.
    active_binding = connection.execute(
        "SELECT binding_id, session_id FROM worker_bindings WHERE "
        "cell_id = ? AND state = 'active'",
        (cell_id,),
    ).fetchone()
    if (
        active_binding is not None
        and str(active_binding["session_id"]) != failed_session
    ):
        return _skipped(
            cell_id=cell_id,
            session_id=failed_session,
            profile_alias=profile_alias,
            failed_at=start_failed_at,
            reason=(
                "active_binding_belongs_to_successor: cell "
                f"{cell_id!r}'s active worker binding now names session "
                f"{active_binding['session_id']!r}, not the proven failed "
                f"session {failed_session!r}"
            ),
        )
    binding_present = active_binding is not None

    # (d) custody -- zero work/issue-output custody across every active
    # claim and every non-superseded assignment.
    custody = _custody_reason(
        connection,
        cell_id=cell_id,
        project_key=project_key,
        failed_session=failed_session,
    )
    if custody is not None:
        kind, detail = custody
        return _skipped(
            cell_id=cell_id,
            session_id=failed_session,
            profile_alias=profile_alias,
            failed_at=start_failed_at,
            reason=f"{kind}: {detail}",
        )

    # (e) process custody -- proven absent BEFORE any write.
    process_custody = _process_custody_reason(
        connection, cell_id=cell_id, failed_session=failed_session
    )
    if process_custody is not None:
        kind, detail = process_custody
        return _blocked(
            cell_id=cell_id,
            session_id=failed_session,
            profile_alias=profile_alias,
            failed_at=start_failed_at,
            reason=f"{kind}: {detail}",
        )

    # Every predicate held: retire, fenced to the PROVEN failed session,
    # never to whatever this connection just happened to observe.
    binding_retired = False
    binding_already_retired = not binding_present
    if binding_present:
        binding_retired = bindings.retire_in(
            connection,
            cell_id=cell_id,
            expected_session_id=failed_session,
            reason=reason_prefix,
        )
        # ``retire_in`` only refuses (returns False) when the row it
        # just saw is no longer there to CAS -- inside this cell's own
        # immediate transaction that means it was already retired;
        # either way there is nothing active left, so the outcome is
        # "already converged", not an error.
        binding_already_retired = not binding_retired

    surfaces_open = tuple(
        sorted(
            str(surface["surface_uuid"])
            for surface in connection.execute(
                "SELECT surface_uuid FROM cmux_surface_bindings "
                "WHERE cell_id = ? AND state != 'closed'",
                (cell_id,),
            ).fetchall()
        )
    )
    registrations_open = tuple(
        sorted(
            str(registration["registration_id"])
            for registration in connection.execute(
                "SELECT registration_id FROM channel_registrations "
                "WHERE cell_id = ? AND state != 'closed'",
                (cell_id,),
            ).fetchall()
        )
    )
    launches = int(
        connection.execute(
            "SELECT count(*) FROM managed_launches WHERE cell_id = ?",
            (cell_id,),
        ).fetchone()[0]
    )

    if surfaces_open or registrations_open:
        details = []
        if surfaces_open:
            details.append(f"{len(surfaces_open)} cmux surface(s) still open")
        if registrations_open:
            details.append(
                f"{len(registrations_open)} channel registration(s) still open"
            )
        return ResidueFinding(
            cell_id=cell_id,
            session_id=failed_session,
            profile_alias=profile_alias,
            failed_at=start_failed_at,
            binding_retired=binding_retired,
            binding_already_retired=binding_already_retired,
            surfaces_open=surfaces_open,
            registrations_open=registrations_open,
            launches=launches,
            classification="partial",
            reason="; ".join(details),
        )

    return ResidueFinding(
        cell_id=cell_id,
        session_id=failed_session,
        profile_alias=profile_alias,
        failed_at=start_failed_at,
        binding_retired=binding_retired,
        binding_already_retired=binding_already_retired,
        surfaces_open=(),
        registrations_open=(),
        launches=launches,
        classification="converged",
        reason=None,
    )


def reconcile_failed_launch_residue(
    database: Database,
    *,
    events: EventStore,
    project_key: str,
    now: Callable[[], datetime] | None = None,
    limit: int | None = None,
    cell_ids: Iterable[str] | None = None,
    before_cell_transaction: Callable[[str], None] | None = None,
) -> ResidueReport:
    """Converge the historical failed-launch residue for ``project_key``.

    Never raises for an individual cell's disposition -- a cell that
    cannot be fully converged is reported ``partial``, ``blocked``, or
    ``skipped``, not an exception. Idempotent: a rerun over cells
    already converged performs zero writes and reports them
    ``already_converged``.

    ``before_cell_transaction``, when given, is called with each
    candidate cell id immediately before that cell's own
    ``BEGIN IMMEDIATE`` transaction opens -- the same injectable-seam
    shape ``packet_admission.PacketAdmission``'s own ``headroom``
    callback uses to let a test deterministically interleave a
    concurrent mutation between discovery and the transaction that
    re-proves everything fresh. Production callers never pass it.
    """

    now = now or (lambda: datetime.now(UTC))
    run_id = uuid.uuid4().hex
    reason_prefix = f"failed_launch_residue:{run_id}"
    bindings = WorkerBindings(database, events=events, now=now)

    candidate_cell_ids = _candidate_cell_ids(
        database, project_key=project_key, cell_ids=cell_ids, limit=limit
    )

    findings: list[ResidueFinding] = []
    for cell_id in candidate_cell_ids:
        if before_cell_transaction is not None:
            before_cell_transaction(cell_id)
        with database.transaction() as connection:
            findings.append(
                _reconcile_one_cell(
                    connection,
                    cell_id=cell_id,
                    project_key=project_key,
                    reason_prefix=reason_prefix,
                    bindings=bindings,
                )
            )

    bindings_retired = 0
    already_converged = 0
    partial = 0
    blocked = 0
    skipped = 0
    for finding in findings:
        if finding.classification == "converged":
            if finding.binding_retired:
                bindings_retired += 1
            else:
                already_converged += 1
        elif finding.classification == "partial":
            partial += 1
        elif finding.classification == "blocked":
            blocked += 1
        else:
            skipped += 1

    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type=_RECONCILED_EVENT,
                aggregate_type="project",
                aggregate_id=project_key,
                payload={
                    "run_id": run_id,
                    "failed_cells": len(findings),
                    "bindings_retired": bindings_retired,
                    "already_converged": already_converged,
                    "partial": partial,
                    "blocked": blocked,
                    "skipped": skipped,
                },
            ),
        )

    return ResidueReport(
        project_key=project_key,
        run_id=run_id,
        failed_cells=len(findings),
        bindings_retired=bindings_retired,
        already_converged=already_converged,
        partial=partial,
        blocked=blocked,
        skipped=skipped,
        findings=tuple(findings),
    )
