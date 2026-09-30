"""The evidence contract between the daemon's seat-capacity observation
and the cell service's ingestion transition. Frozen, stdlib-only
dataclasses; never constructed from caller-supplied text.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class SeatAuthority:
    """The frozen managed identity one observation is bound to.

    Every field is read from durable runtime state or the exact live
    process -- never from the screen or a caller.
    """

    binding_id: str
    seat_generation: int
    worker_generation: int | None
    package_hash: str | None
    project_key: str
    cell_id: str
    session_id: str
    profile_alias: str
    lane_role: str
    workspace_uuid: str
    surface_uuid: str
    seat_pid: int
    #: INFRA-302 packet 1: the live process's own cwd, canonicalized,
    #: proven against the seat's durable worktree/lead location -- never
    #: guessed. ``None`` only when the authority was frozen without the
    #: full managed-provenance proof (no ``profile_dirs`` wired).
    cwd: str | None = None
    #: The proven route the seat is actually running under: always
    #: ``provider_routes.FIRST_PARTY_MAX`` for a classic managed lead
    #: (Bedrock is never a classic seat's intended route) -- ``None``
    #: when unproven, as with ``cwd`` above.
    provider: str | None = None
    #: The proven ``--model`` the live process is running, cross-checked
    #: against the exact durable managed launch command that started
    #: it. ``None`` means no ``--model`` was launched with (a default
    #: model), not "unproven" -- unproven is the same state as ``cwd``
    #: and ``provider`` above when the full proof never ran.
    model: str | None = None


@dataclass(frozen=True, slots=True)
class SeatCapacityObservation:
    """One classified terminal outcome bound to a :class:`SeatAuthority`.

    ``evidence_key`` identifies the observation durably: the same seat
    showing the same outcome is the same evidence on any tick.
    """

    authority: SeatAuthority
    limit_kind: str
    line: str
    resets_at: datetime | None
    observed_at: datetime
    evidence_key: str


def evidence_key_for(
    authority: SeatAuthority,
    *,
    limit_kind: str,
    line: str,
) -> str:
    """The stable identity of one managed observation: the exact seat
    (binding, generation, session, live pid) showing the exact outcome
    line. The reset resolved from that line is derived state and is
    deliberately NOT part of the identity -- the wall clock rolling
    past a displayed time re-resolves it to a later day, and that must
    never remint the same historical outcome as a new cap (Merger
    correction 9c9f9386 packet 3)."""

    material = json.dumps(
        [
            authority.binding_id,
            authority.seat_generation,
            authority.session_id,
            authority.seat_pid,
            limit_kind,
            line,
        ],
        sort_keys=False,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()

