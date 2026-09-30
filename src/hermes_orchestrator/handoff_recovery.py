"""Preserve staged handoffs when their incumbent process exits."""

import json
from datetime import UTC, datetime

from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.handoff_permits import (
    PermitRefused,
    _row_to_permit,
    prove_permit_in,
)
from hermes_orchestrator.system_winddown import system_hold


def pending_handoff(reader, cell_id):
    return reader.execute(
        "SELECT p.* FROM handoff_execution_permits p JOIN handoffs h "
        "ON h.handoff_id=p.handoff_id JOIN project_cells c ON c.cell_id=p.cell_id "
        "WHERE p.cell_id=? AND p.state='active' AND h.state='acknowledged' "
        "AND h.replacement_session_id=p.replacement_session_id "
        "AND h.replacement_profile_alias=p.replacement_profile_alias "
        "AND c.session_id=p.incumbent_session_id "
        "AND h.rowid=(SELECT max(rowid) FROM handoffs "
        "WHERE cell_id=p.cell_id AND state='acknowledged')",
        (cell_id,),
    ).fetchone()


def pending_replacement(reader, binding):
    """Retention proof only; expiry still blocks replacement execution."""
    row = pending_handoff(reader, binding.cell_id)
    return row is not None and (
        row["replacement_session_id"] == binding.session_id
        and row["replacement_profile_alias"] == binding.profile_alias
    )


def recover_retired_handoff(database, cell_id):
    """Undo only dead-worker retirement of an otherwise proven staged handoff.

    This is not a generic failed-cell revival. The original owner, worker,
    package, assignment and lease must still prove, and the replacement must
    be absent, residual, or terminal with supported cleanup evidence. All changes roll
    back on any failed proof, before the caller advances the normal rotation.
    """
    if system_hold(database) is not None:
        return False
    try:
        with database.transaction() as connection:
            if system_hold(connection) is not None:
                return False
            cell = connection.execute(
                "SELECT * FROM project_cells WHERE cell_id=?",
                (cell_id,),
            ).fetchone()
            row = pending_handoff(connection, cell_id)
            if cell is None or cell["state"] != "failed" or row is None:
                return False
            occupied = connection.execute(
                "SELECT 1 FROM project_cells WHERE project_key=? AND lane_role=? "
                "AND cell_id<>? AND state IN ('starting','active',"
                "'handoff_required','paused')",
                (cell["project_key"], cell["lane_role"], cell_id),
            ).fetchone()
            lease_conflict = connection.execute(
                "SELECT 1 FROM profile_leases WHERE "
                "(profile_alias=? AND (project_key<>? OR lane_role<>?)) OR "
                "(project_key=? AND lane_role=? AND profile_alias<>?)",
                (
                    cell["profile_alias"],
                    cell["project_key"],
                    cell["lane_role"],
                    cell["project_key"],
                    cell["lane_role"],
                    cell["profile_alias"],
                ),
            ).fetchone()
            if occupied is not None or lease_conflict is not None:
                return False
            permit = _row_to_permit(row)
            # Expiry blocks execution, not repair of historical prerequisites.
            # Normal prepare_takeover must re-prove and renew before any action.
            retirement = connection.execute(
                "SELECT payload_json FROM events WHERE aggregate_id=? "
                "AND event_type='project_cell.dead_worker_retired' "
                "AND occurred_at>=? "
                "AND json_extract(payload_json,'$.previous_state')='handoff_required' "
                "AND json_extract(payload_json,'$.session_id')=?",
                (cell_id, cell["updated_at"], permit.incumbent_session_id),
            ).fetchone()
            replacement = connection.execute(
                "SELECT * FROM cmux_surface_bindings WHERE cell_id=? "
                "AND session_id=? AND profile_alias=? AND role='lead' "
                "ORDER BY generation DESC, rowid DESC LIMIT 1",
                (
                    cell_id,
                    permit.replacement_session_id,
                    permit.replacement_profile_alias,
                ),
            ).fetchone()
            conflict = connection.execute(
                "SELECT 1 FROM cmux_surface_bindings WHERE cell_id=? "
                "AND role='lead' AND state IN ('active','residual') "
                "AND NOT (session_id=? AND profile_alias=? AND state='residual')",
                (
                    cell_id,
                    permit.replacement_session_id,
                    permit.replacement_profile_alias,
                ),
            ).fetchone()
            if retirement is None or conflict is not None:
                return False
            if replacement is not None and replacement["state"] != "residual":
                if replacement["state"] not in ("closed", "lost"):
                    return False
                cleanup = connection.execute(
                    "SELECT 1 FROM events WHERE aggregate_id=? "
                    "AND event_type IN ('cmux_binding.closed','cmux_binding.lost') "
                    "AND occurred_at>=? AND json_extract(payload_json,'$.reason') "
                    "IN ('retired_surface_swept','residual_reclaimed',"
                    "'residual_workspace_vanished')",
                    (replacement["binding_id"], replacement["updated_at"]),
                ).fetchone()
                if cleanup is None:
                    return False
            # Missing/residual/supported-cleanup replacement shapes only.
            # This repairs prerequisites, not trust or execution authority.
            # Normal staging must satisfy its fresh trust/registration gates.
            retired_id = json.loads(retirement["payload_json"]).get("binding_id")
            incumbent = connection.execute(
                "SELECT * FROM cmux_surface_bindings WHERE binding_id=? "
                "AND cell_id=? AND session_id=? AND profile_alias=? "
                "AND lane_role=? AND state='closed' AND role='lead' "
                "AND updated_at=? AND NOT EXISTS (SELECT 1 FROM "
                "cmux_surface_bindings WHERE cell_id=? AND role='lead' "
                "AND state='active')",
                (
                    retired_id,
                    cell_id,
                    permit.incumbent_session_id,
                    cell["profile_alias"],
                    cell["lane_role"],
                    cell["updated_at"],
                    cell_id,
                ),
            ).fetchone()
            if incumbent is None:
                return False
            connection.execute(
                "UPDATE cmux_surface_bindings SET state='active', updated_at=? "
                "WHERE binding_id=?",
                (datetime.now(UTC).isoformat(), retired_id),
            )
            connection.execute(
                "INSERT OR IGNORE INTO profile_leases(profile_alias,project_key,"
                "state,acquired_at,lane_role) VALUES (?,?,'active',?,?)",
                (
                    cell["profile_alias"],
                    cell["project_key"],
                    datetime.now(UTC).isoformat(),
                    cell["lane_role"],
                ),
            )
            connection.execute(
                "UPDATE project_cells SET state='handoff_required', updated_at=? "
                "WHERE cell_id=?",
                (datetime.now(UTC).isoformat(), cell_id),
            )
            prove_permit_in(connection, permit)
            EventStore(database).append(
                connection,
                EventInput(
                    event_type="lead_rotation.retired_handoff_recovered",
                    aggregate_type="project_cell",
                    aggregate_id=cell_id,
                    payload={
                        "handoff_id": permit.handoff_id,
                        "restored_binding_id": retired_id,
                        "replacement_session": permit.replacement_session_id,
                    },
                ),
            )
        return True
    except PermitRefused:
        return False
