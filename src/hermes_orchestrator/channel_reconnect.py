"""``durable_lead_cwds``: the sole survivor of the retired channel-recovery
grant machinery (INFRA-278 slice D, retired by INFRA-504).

This module used to hold ``ChannelReconnect``: the exact-session recovery
grant mint/consume machinery, including the operator-facing ``recover``
minting path and the ``channel_hub.py`` consultation that let a live grant
excuse a stale-binding-generation or "peer is not the seat process"
refusal. INFRA-504 deleted the minting path and the one caller that
consulted a grant, leaving ``ChannelReconnect.consume_in`` and everything
that served it (``ReconnectGrant``, the authority-revalidation helpers,
the sidecar-fingerprint matcher, the peer-lineage scanner) with no
production caller at all -- ``git grep 'ChannelReconnect('`` across ``src/``
finds no instantiation anywhere outside this file. This correction pass
deleted the entire class and every symbol that existed only to serve it,
per review-contract section 5(c): no code path may remain for minting OR
honoring a reconnect grant.

``durable_lead_cwds`` (module-level, below) is the one exception: it is a
genuine, independent live import of ``seat_capacity.py`` (its own
worktree/terminal lead-cwd proof), not part of the grant mechanism's
call graph, so it -- and its own dependency ``_canonical_path`` -- are
kept here unchanged.

No migration drops ``channel_reconnect_grants``: the table and its row
shape are left exactly as they were. Nothing in ``src/`` reads or writes
it any more, but dropping it was never asked for and is out of scope for
this pass.
"""

from __future__ import annotations

import os
from typing import Any

from hermes_orchestrator.writer_roles import (
    BUILDER_WRITER,
    writer_role_sql_in,
)


def _canonical_path(value: str) -> str:
    try:
        return os.path.realpath(value)
    except OSError:
        return value


def durable_lead_cwds(
    database: Any, *, cell_id: str, session_id: str
) -> frozenset[str]:
    """The exact durable lead cwds this session may run in: the newest
    ``process_leases`` cwd recorded for this session's ``claude_lead``
    process, and the live ``fable`` worktree lease of the cell's open
    development claim. Nothing else -- an empty set proves no seat.
    Shared by the reboot re-association seat proof and ``restore-channel``'s
    incumbent proof."""

    cwds: set[str] = set()
    lease_row = database.execute(
        "SELECT cwd FROM process_leases WHERE worker_id = ? "
        "AND kind = 'claude_lead' AND cwd IS NOT NULL "
        "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
        (session_id,),
    ).fetchone()
    if lease_row is not None and lease_row["cwd"]:
        cwds.add(_canonical_path(str(lease_row["cwd"])))
    for row in database.execute(
        "SELECT l.path FROM work_claims AS c JOIN worktree_leases AS l "
        "ON l.issue_id = c.issue_id AND l.project_key = c.project_key "
        "WHERE c.cell_id = ? AND c.state = 'active' "
        "AND l.state != 'reclaimed' "
        f"AND l.writer_role IN {writer_role_sql_in(BUILDER_WRITER)}",
        (cell_id,),
    ).fetchall():
        cwds.add(_canonical_path(str(row["path"])))
    return frozenset(cwds)
