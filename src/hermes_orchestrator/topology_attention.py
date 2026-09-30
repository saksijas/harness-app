"""Durable attention receipt for an invalid version-2 role topology.

INFRA-254 Merger correction 45eff5e6: ``load_settings`` fails OPEN on a
broken version-2 ``config/roles.yaml`` -- the legacy ``RoleBindingsConfig``
stays in effect and every diagnostic is collected, joined by ``"; "``,
on ``Settings.topology_error``. Before this module existed that fact
was visible only through a manual ``roles status`` invocation; no
daemon composition recorded a durable receipt and neither the
dashboard nor Photon surfaced it.

``TopologyAttention.reconcile`` closes that gap. Run at daemon startup
and on every tick (``service.py``), it converges one durable
``config.topology_invalid`` control operation per active project cell
on the current ``topology_error``:

* unset -> set: one receipt per active cell is recorded, keyed on the
  exact diagnostic text so an unchanged tick or a restart never
  republishes it (:meth:`ControlOperations.record`'s own dedup-key
  no-op carries that guarantee);
* set -> a DIFFERENT diagnostic: the prior receipt for that session is
  superseded and a fresh one recorded;
* set -> unset (the topology becomes valid again): every still
  ``published`` receipt of this kind is superseded -- settled.

Superseding goes through :meth:`ControlOperations.supersede_published`
rather than :meth:`~ControlOperations.acknowledge`: this receipt is
resolved by the daemon reconciling reality, never by a lead consuming
it, mirroring the same direct ``state = 'superseded'`` transition
``channel_hub``/``channel_trust`` already use for daemon-resolved
receipts.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from hermes_orchestrator.control_operations import ControlOperation, ControlOperations
from hermes_orchestrator.db import Database

#: The one control-operation kind this module ever records or supersedes.
TOPOLOGY_INVALID_KIND = "config.topology_invalid"

#: project_cells states counted as "active" for receipting purposes --
#: mirrors ControlOperations.record_for_active_cells' own query.
_ACTIVE_CELL_STATE = "active"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _diagnostics_digest(topology_error: str) -> str:
    return hashlib.sha256(topology_error.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class TopologyAttentionResult:
    """What one :meth:`TopologyAttention.reconcile` call durably changed."""

    recorded: tuple[ControlOperation, ...] = ()
    superseded: tuple[str, ...] = ()


class TopologyAttention:
    """Reconcile ``Settings.topology_error`` into a durable receipt."""

    def __init__(
        self,
        database: Database,
        control: ControlOperations,
        *,
        now: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._database = database
        self._control = control
        self._now = now

    def reconcile(self, topology_error: str | None) -> TopologyAttentionResult:
        """Idempotently converge the durable receipt on ``topology_error``.

        Called with ``None`` every valid tick and with the joined
        diagnostic string every invalid one -- callers never need to
        track the prior value themselves, the durable dedup key and
        the direct supersede transition do that.
        """

        if topology_error is None:
            superseded = self._control.supersede_published(
                kind=TOPOLOGY_INVALID_KIND
            )
            return TopologyAttentionResult(superseded=superseded)
        return self._record_for_active_cells(topology_error)

    def _record_for_active_cells(
        self, topology_error: str
    ) -> TopologyAttentionResult:
        digest = _diagnostics_digest(topology_error)
        rows = self._database.execute(
            "SELECT project_key, cell_id, session_id FROM project_cells "
            "WHERE state = ?",
            (_ACTIVE_CELL_STATE,),
        ).fetchall()
        recorded: list[ControlOperation] = []
        superseded: list[str] = []
        for row in rows:
            session_id = str(row["session_id"])
            dedup_key = f"{TOPOLOGY_INVALID_KIND}:{digest}:{session_id}"
            # A prior receipt for this exact session, still published
            # under a DIFFERENT diagnostic, is stale -- supersede it
            # before recording the fresh one so at most one published
            # receipt per session ever exists.
            superseded.extend(
                self._control.supersede_published(
                    kind=TOPOLOGY_INVALID_KIND,
                    session_id=session_id,
                    exclude_dedup_key=dedup_key,
                )
            )
            operation = self._control.record(
                kind=TOPOLOGY_INVALID_KIND,
                project_key=str(row["project_key"]),
                cell_id=str(row["cell_id"]),
                session_id=session_id,
                result={
                    "diagnostics": topology_error,
                    "fallback": "legacy_defaults",
                },
                reason=(
                    "roles topology invalid; continuing on legacy role "
                    "defaults -- fix config/roles.yaml (see `roles "
                    "validate`/`roles status`) to clear this receipt"
                ),
                dedup_key=dedup_key,
            )
            if operation is not None:
                recorded.append(operation)
        return TopologyAttentionResult(
            recorded=tuple(recorded), superseded=tuple(superseded)
        )
