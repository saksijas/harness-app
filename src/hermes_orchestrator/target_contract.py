"""The immutable composed-target contract shared by every dispatch path.

INFRA-294 (reviewer correction 5f7de24f, packet 1): the explicit
``target-issue`` CLI, the Stop-hook idle dispatcher, and the daemon's
classic dispatch must all expose the SAME complete target -- an
immutable package, an instruction body, and the exact attachable lease
-- and must never retain an unusable legacy packet. This module holds
the two pieces both ``issue_targeting`` and ``cells`` need without
importing each other (``issue_targeting`` imports ``cells``).
"""

from __future__ import annotations

from typing import Protocol


class _PacketLike(Protocol):
    package_hash: str | None
    worktree_lease_id: str | None
    instruction_body: str | None
    seat_generation: int | None
    work_claim_id: str | None


def automatic_dispatch_instruction(
    issue_id: str, *, project_key: str, instruction_id: str
) -> str:
    """The durable instruction body an AUTOMATIC dispatch composes with.

    The composed target requires a non-empty body (a package-bearing
    epoch with a NULL body was the INFRA-239 shape). An operator-driven
    ``target-issue`` carries the operator's own text; the idle-boundary
    dispatcher and the daemon have only the admitted issue's durable
    ``instruction_id``, so they compose this deterministic body naming
    it. Linear and the admitted-issue row stay the authoritative
    sources; this text is provenance, never a second issue body.
    """

    return (
        f"Automatic dispatch of {issue_id} for project {project_key} "
        f"(durable instruction id {instruction_id}). Read the issue from "
        "Linear authoritatively before starting; work only this issue in "
        "its dedicated worktree lease."
    )


def composed_packet_complete(
    packet: _PacketLike,
    *,
    package_hash: str | None,
    lease_id: str | None,
    generation: int | None = None,
    claim_id: str | None = None,
    require_package: bool = True,
    require_lease: bool = True,
) -> bool:
    """Whether an EXISTING packet already IS the complete composed target.

    ``package_hash``/``lease_id`` are the identities re-proven on the
    caller's transaction (the seat's bound package, the issue's exact
    attachable lease). A packet is complete only when it names exactly
    those (when required), and carries a non-empty instruction body.
    ``NULL`` never matches: it is unknown, the legacy shape this
    contract replaces.
    """

    if require_package and (
        package_hash is None or packet.package_hash != package_hash
    ):
        return False
    if require_package and (
        generation is None or packet.seat_generation != generation
    ):
        # The same session id and package hash can recur under a later
        # seat generation; only the exact generation the target was
        # composed against is the same target.
        return False
    if require_lease and (
        lease_id is None or packet.worktree_lease_id != lease_id
    ):
        return False
    if claim_id is not None and packet.work_claim_id != claim_id:
        # The ORIGINAL claim, never any active claim with the same
        # (issue, cell, role) tuple: a closed-and-replaced claim is a
        # reassignment, not the same target.
        return False
    body = packet.instruction_body
    return body is not None and bool(body.strip())
