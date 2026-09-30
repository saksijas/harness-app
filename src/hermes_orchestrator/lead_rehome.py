"""Read-only provenance for returning a managed lead to its recorded root.

Rehome relaunches the session in the canonical managed root recorded by its
launch. Where the old process ran is not evidence either way (INFRA-475).
"""

from __future__ import annotations

import os
from collections.abc import Callable
from pathlib import Path


def canonical_launch_cwd(
    reader: object,
    *,
    cell_id: str,
    session_id: str,
    generation: int,
    pid_exists: Callable[[int], bool],
) -> str | None:
    rows = reader.execute(  # type: ignore[attr-defined]
        "SELECT launch_id, launch_cwd, launch_pid, launch_create_time "
        "FROM managed_launches WHERE cell_id = ? AND session_id = ? AND generation = ? "
        "AND launched_at = (SELECT max(launched_at) FROM managed_launches "
        "WHERE cell_id = ? AND session_id = ? AND generation = ?)",
        (cell_id, session_id, generation, cell_id, session_id, generation),
    ).fetchall()
    if len(rows) != 1:
        return None
    row = rows[0]
    if any(
        row[key] is None for key in ("launch_cwd", "launch_pid", "launch_create_time")
    ):
        return None
    path = str(row["launch_cwd"])
    try:
        if (
            not Path(path).is_absolute()
            or not Path(path).is_dir()
            or os.path.realpath(path) != path
            or pid_exists(int(row["launch_pid"]))
        ):
            return None
    except Exception:
        return None
    return path


def custody_snapshot(reader: object, cell_id: str) -> str:
    """Freeze current work/lease facts without granting or changing custody."""
    import json

    rows = reader.execute(  # type: ignore[attr-defined]
        "SELECT c.*, l.* FROM work_claims c LEFT JOIN worktree_leases l "
        "ON l.project_key = c.project_key AND l.issue_id = c.issue_id "
        "WHERE c.cell_id = ? ORDER BY c.claim_id, l.lease_id",
        (cell_id,),
    ).fetchall()
    return json.dumps([tuple(row) for row in rows], separators=(",", ":"))
