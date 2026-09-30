"""Dispatch-window latency and attribution ledger (INFRA-253).

The refill contract promises that capacity becoming available for a
cell turns into *useful dispatch* within two minutes at least 90% of
the time. That promise has never had a durable measurement behind it
-- this module is that measurement, not a substitute for it.

A ``dispatch_windows`` row (migration ``0069_dispatch_windows.sql``)
covers the interval between capacity becoming available for one cell
(``open_window`` -- a child completing, a packet being accepted, a
merge activating, ``work_ready``, a review returning, and similar) and
that capacity being put to useful dispatch (``close_window`` -- a
packet reserving, an issue activating). While a window is open, human
nudges, detected conflicts, and rework cycles accrue on it as running
counters: each is evidence against a clean automatic refill even when
the window still closes inside the target latency.

``summary`` never fabricates a window to make a target look met.
"Adequate observed evidence" is deliberately the plain rule "at least
``minimum_windows`` CLOSED windows exist" -- below that floor,
``meets_target`` reads ``None`` (not proven, not disproven) rather
than a fraction computed from too little data pretending to be a
verdict.
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore

DISPATCH_WINDOW_SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class DispatchWindow:
    """One durable capacity-available -> useful-dispatch interval."""

    window_id: str
    schema_version: int
    project_key: str
    cell_id: str
    session_id: str
    opened_at: str
    opened_by: str
    opened_ref: str | None
    closed_at: str | None
    closed_by: str | None
    closed_ref: str | None
    latency_seconds: float | None
    nudges: int
    conflicts: int
    rework: int
    software_revision: str | None
    package_hash: str | None
    cohort: str | None
    runtime: str | None

    @property
    def is_open(self) -> bool:
        return self.closed_at is None


@dataclass(frozen=True, slots=True)
class DispatchSummary:
    """A project's refill-target evidence over some observed window.

    ``fraction_within_target`` is ``None`` when no window has closed
    yet (there is nothing to take a fraction of). ``adequate_evidence``
    is the minimum-window rule described in the module docstring;
    ``meets_target`` is ``None`` whenever evidence is inadequate, and
    otherwise ``True`` only when ``fraction_within_target`` is at
    least 90%.
    """

    project_key: str
    target_seconds: float
    minimum_windows: int
    windows_closed: int
    windows_open: int
    within_target: int
    fraction_within_target: float | None
    p50_latency_seconds: float | None
    p90_latency_seconds: float | None
    nudges_total: int
    conflicts_total: int
    rework_total: int
    adequate_evidence: bool
    meets_target: bool | None


def _now_utc() -> datetime:
    return datetime.now(UTC)


def _percentile(sorted_values: list[float], fraction: float) -> float | None:
    """Linear-interpolation percentile over an already-sorted sequence."""

    if not sorted_values:
        return None
    if len(sorted_values) == 1:
        return sorted_values[0]
    rank = (len(sorted_values) - 1) * fraction
    lower = int(rank)
    upper = min(lower + 1, len(sorted_values) - 1)
    if lower == upper:
        return sorted_values[lower]
    weight = rank - lower
    return (
        sorted_values[lower] * (1 - weight) + sorted_values[upper] * weight
    )


class DispatchMetrics:
    """Open, update, close, and summarize dispatch windows."""

    def __init__(
        self,
        database: Database,
        *,
        events: EventStore,
        now: Callable[[], datetime] | None = None,
        ids: Callable[[], str] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._now = now or _now_utc
        self._ids = ids or (lambda: uuid.uuid4().hex)

    def open_window(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        opened_by: str,
        opened_ref: str | None = None,
    ) -> DispatchWindow:
        """Record that capacity became available for ``cell_id``.

        Idempotent: a cell can have at most one open window (enforced
        by the migration's partial unique index), so a duplicate
        capacity-available signal for a cell that already has one open
        returns that window unchanged -- it never opens a second one,
        and no event is emitted for the duplicate.
        """

        existing = self.open_for_cell(cell_id)
        if existing is not None:
            return existing

        window_id = self._ids()
        opened_at = self._now().isoformat()
        inserted = False
        with self._database.transaction() as connection:
            try:
                connection.execute(
                    "INSERT INTO dispatch_windows("
                    "window_id, schema_version, project_key, cell_id, "
                    "session_id, opened_at, opened_by, opened_ref) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        window_id,
                        DISPATCH_WINDOW_SCHEMA_VERSION,
                        project_key,
                        cell_id,
                        session_id,
                        opened_at,
                        opened_by,
                        opened_ref,
                    ),
                )
                inserted = True
            except sqlite3.IntegrityError:
                # Lost a race against a concurrent opener for the same
                # cell: the loser reports the winner's window rather
                # than raising or opening a second one. The failed
                # INSERT's own statement is rolled back by SQLite; the
                # surrounding transaction still commits cleanly.
                pass
            if inserted:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="dispatch_window.opened",
                        aggregate_type="dispatch_window",
                        aggregate_id=window_id,
                        payload={
                            "project_key": project_key,
                            "cell_id": cell_id,
                            "session_id": session_id,
                            "opened_by": opened_by,
                            "opened_ref": opened_ref,
                        },
                    ),
                )
        if inserted:
            return self.get(window_id)
        winner = self.open_for_cell(cell_id)
        if winner is None:  # pragma: no cover - defensive
            raise RuntimeError(
                f"dispatch window insert for cell {cell_id!r} conflicted "
                "but no open window was found afterward"
            )
        return winner

    def record_nudge(
        self, cell_id: str, *, ref: str | None = None
    ) -> DispatchWindow | None:
        """Count one human nudge against the cell's open window.

        ``ref`` names the nudge for the caller's own bookkeeping; the
        ledger tracks only the count. No open window -> ``None``, no
        error.
        """

        del ref
        return self._increment(cell_id, "nudges")

    def record_conflict(
        self, cell_id: str, *, reason: str
    ) -> DispatchWindow | None:
        """Count one detected conflict against the cell's open window.

        ``reason`` is required so callers cannot record a conflict
        without naming one, but (like ``record_nudge``'s ``ref``) it is
        not itself persisted -- only the running count is. No open
        window -> ``None``, no error.
        """

        del reason
        return self._increment(cell_id, "conflicts")

    def record_rework(
        self, cell_id: str, *, ref: str | None = None
    ) -> DispatchWindow | None:
        """Count one rework cycle against the cell's open window.

        No open window -> ``None``, no error.
        """

        del ref
        return self._increment(cell_id, "rework")

    def _increment(self, cell_id: str, column: str) -> DispatchWindow | None:
        assert column in ("nudges", "conflicts", "rework")
        with self._database.transaction() as connection:
            row = connection.execute(
                "SELECT window_id FROM dispatch_windows "
                "WHERE cell_id = ? AND closed_at IS NULL",
                (cell_id,),
            ).fetchone()
            if row is None:
                return None
            window_id = str(row["window_id"])
            connection.execute(
                f"UPDATE dispatch_windows SET {column} = {column} + 1 "
                "WHERE window_id = ?",
                (window_id,),
            )
        return self.get(window_id)

    def close_window(
        self,
        *,
        cell_id: str,
        closed_by: str,
        closed_ref: str | None = None,
        software_revision: str | None = None,
        package_hash: str | None = None,
        cohort: str | None = None,
        runtime: str | None = None,
    ) -> DispatchWindow | None:
        """Record that ``cell_id``'s open window turned into useful
        dispatch, closing it and computing its latency, in its own
        transaction.

        Idempotent in the sense that matters: a cell with no open
        window (already closed, or never opened) returns ``None``
        rather than erroring or fabricating a window to close.
        """

        with self._database.transaction() as connection:
            return self.close_window_in(
                connection,
                cell_id=cell_id,
                closed_by=closed_by,
                closed_ref=closed_ref,
                software_revision=software_revision,
                package_hash=package_hash,
                cohort=cohort,
                runtime=runtime,
            )

    def close_window_in(
        self,
        connection: sqlite3.Connection,
        *,
        cell_id: str,
        closed_by: str,
        closed_ref: str | None = None,
        software_revision: str | None = None,
        package_hash: str | None = None,
        cohort: str | None = None,
        runtime: str | None = None,
    ) -> DispatchWindow | None:
        """Same as :meth:`close_window`, but composed on ``connection``
        -- a transaction the caller already holds open -- rather than
        opening a new one of its own.

        INFRA-338: :class:`~hermes_orchestrator.packet_admission.
        PacketAdmission` closes the cell's dispatch window from
        :meth:`~hermes_orchestrator.subagent_packets.SubagentPackets.
        reserve`'s ``after`` callback, on the same connection and
        inside the same ``BEGIN IMMEDIATE`` as the reservation's own
        CAS, so a crash between "reserved" and "window closed" can no
        longer happen -- both commit together or neither does.
        """

        row = connection.execute(
            "SELECT * FROM dispatch_windows "
            "WHERE cell_id = ? AND closed_at IS NULL",
            (cell_id,),
        ).fetchone()
        if row is None:
            return None
        open_window = self._record(row)

        closed_at_dt = self._now()
        opened_at_dt = datetime.fromisoformat(open_window.opened_at)
        latency_seconds = (closed_at_dt - opened_at_dt).total_seconds()
        closed_at = closed_at_dt.isoformat()

        connection.execute(
            "UPDATE dispatch_windows SET "
            "closed_at = ?, closed_by = ?, closed_ref = ?, "
            "latency_seconds = ?, software_revision = ?, "
            "package_hash = ?, cohort = ?, runtime = ? "
            "WHERE window_id = ? AND closed_at IS NULL",
            (
                closed_at,
                closed_by,
                closed_ref,
                latency_seconds,
                software_revision,
                package_hash,
                cohort,
                runtime,
                open_window.window_id,
            ),
        )
        self._events.append(
            connection,
            EventInput(
                event_type="dispatch_window.closed",
                aggregate_type="dispatch_window",
                aggregate_id=open_window.window_id,
                payload={
                    "latency_seconds": latency_seconds,
                    "opened_by": open_window.opened_by,
                    "closed_by": closed_by,
                    "nudges": open_window.nudges,
                    "conflicts": open_window.conflicts,
                    "rework": open_window.rework,
                },
            ),
        )
        updated = connection.execute(
            "SELECT * FROM dispatch_windows WHERE window_id = ?",
            (open_window.window_id,),
        ).fetchone()
        assert updated is not None  # just written, same transaction
        return self._record(updated)

    def get(self, window_id: str) -> DispatchWindow:
        row = self._database.execute(
            "SELECT * FROM dispatch_windows WHERE window_id = ?",
            (window_id,),
        ).fetchone()
        if row is None:
            raise KeyError(window_id)
        return self._record(row)

    def open_for_cell(self, cell_id: str) -> DispatchWindow | None:
        row = self._database.execute(
            "SELECT * FROM dispatch_windows "
            "WHERE cell_id = ? AND closed_at IS NULL",
            (cell_id,),
        ).fetchone()
        if row is None:
            return None
        return self._record(row)

    def summary(
        self,
        project_key: str,
        *,
        since: datetime | None = None,
        target_seconds: float = 120.0,
        minimum_windows: int = 10,
    ) -> DispatchSummary:
        """Summarize ``project_key``'s observed refill evidence.

        Only rows that actually exist are counted -- no window is ever
        synthesized to reach ``minimum_windows``. Below that floor,
        ``meets_target`` is ``None``: adequate observed evidence is a
        precondition for a verdict, not a detail folded into the
        fraction.
        """

        clauses = ["project_key = ?"]
        parameters: list[object] = [project_key]
        if since is not None:
            clauses.append("opened_at >= ?")
            parameters.append(since.isoformat())
        where = " AND ".join(clauses)

        all_rows = self._database.execute(
            f"SELECT closed_at, latency_seconds, nudges, conflicts, "
            f"rework FROM dispatch_windows WHERE {where}",
            tuple(parameters),
        ).fetchall()

        windows_open = 0
        latencies: list[float] = []
        nudges_total = 0
        conflicts_total = 0
        rework_total = 0
        for row in all_rows:
            nudges_total += int(row["nudges"])
            conflicts_total += int(row["conflicts"])
            rework_total += int(row["rework"])
            if row["closed_at"] is None:
                windows_open += 1
            else:
                latencies.append(float(row["latency_seconds"]))

        windows_closed = len(latencies)
        within_target = sum(
            1 for latency in latencies if latency <= target_seconds
        )
        fraction_within_target = (
            within_target / windows_closed if windows_closed > 0 else None
        )
        latencies.sort()
        adequate_evidence = windows_closed >= minimum_windows
        meets_target = (
            None
            if not adequate_evidence
            else fraction_within_target is not None
            and fraction_within_target >= 0.9
        )

        return DispatchSummary(
            project_key=project_key,
            target_seconds=target_seconds,
            minimum_windows=minimum_windows,
            windows_closed=windows_closed,
            windows_open=windows_open,
            within_target=within_target,
            fraction_within_target=fraction_within_target,
            p50_latency_seconds=_percentile(latencies, 0.5),
            p90_latency_seconds=_percentile(latencies, 0.9),
            nudges_total=nudges_total,
            conflicts_total=conflicts_total,
            rework_total=rework_total,
            adequate_evidence=adequate_evidence,
            meets_target=meets_target,
        )

    @staticmethod
    def _record(row: sqlite3.Row) -> DispatchWindow:
        return DispatchWindow(
            window_id=str(row["window_id"]),
            schema_version=int(row["schema_version"]),
            project_key=str(row["project_key"]),
            cell_id=str(row["cell_id"]),
            session_id=str(row["session_id"]),
            opened_at=str(row["opened_at"]),
            opened_by=str(row["opened_by"]),
            opened_ref=row["opened_ref"],
            closed_at=row["closed_at"],
            closed_by=row["closed_by"],
            closed_ref=row["closed_ref"],
            latency_seconds=(
                None
                if row["latency_seconds"] is None
                else float(row["latency_seconds"])
            ),
            nudges=int(row["nudges"]),
            conflicts=int(row["conflicts"]),
            rework=int(row["rework"]),
            software_revision=row["software_revision"],
            package_hash=row["package_hash"],
            cohort=row["cohort"],
            runtime=row["runtime"],
        )
