"""Resolve the immutable role-package hash bound to a cell's live seat.

INFRA-294: an actionable assignment must carry the exact package the
seat it targets was launched with. The durable chain is
``worker_bindings`` (the cell's ACTIVE generation) joined to
``seat_package_bindings`` (that exact ``(seat_id, generation)``'s
immutable ``content_hash``). Reading it on the caller's own connection
lets the composed target transaction prove the package INSIDE the same
``BEGIN IMMEDIATE`` that publishes, so a rotation landing between a
read and the commit can never publish a stale package.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class BoundPackage:
    """The live seat generation and its immutable package hash."""

    cell_id: str
    session_id: str
    generation: int
    package_hash: str


def bound_package_in(
    connection: sqlite3.Connection, cell_id: str
) -> BoundPackage | None:
    """The cell's ACTIVE worker binding and its bound package, or ``None``.

    ``None`` when the cell has no active worker binding, or when that
    generation was never bound to a package snapshot -- both are
    "unknown", never "no package", and a caller that requires a
    package-bearing target must refuse closed on ``None`` rather than
    publishing a ``NULL`` package.
    """

    row = connection.execute(
        "SELECT wb.session_id, wb.generation, spb.content_hash "
        "FROM worker_bindings AS wb "
        "LEFT JOIN seat_package_bindings AS spb "
        "ON spb.seat_id = wb.cell_id AND spb.generation = wb.generation "
        "WHERE wb.cell_id = ? AND wb.state = 'active'",
        (cell_id,),
    ).fetchone()
    if row is None or row["content_hash"] is None:
        return None
    return BoundPackage(
        cell_id=cell_id,
        session_id=str(row["session_id"]),
        generation=int(row["generation"]),
        package_hash=str(row["content_hash"]),
    )
