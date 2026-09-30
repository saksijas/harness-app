"""Durable operator instructions delivered to the exact Orchestrator session.

INFRA-250: an authenticated Photon instruction must be recorded durably,
correlated across retries by its Photon message id, and never confused
with delivery or disposition — each is acknowledged separately and
proven from a durable row, never from transport acceptance alone.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.cmux import CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.lead_wakes import LeadTerminalWakes
from hermes_orchestrator.remote.orchestrator_instructions import (
    InstructionStatus,
    OrchestratorConsumer,
    OrchestratorInstructions,
    OrchestratorUnavailable,
    ProjectContext,
    resolve_orchestrator_owner,
    resolve_orchestrator_target,
    resolve_project_context,
)

NOW = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
#: The project's development-lead CONTEXT session -- never the
#: Orchestrator. Kept as a distinct constant from ORCHESTRATOR_SESSION
#: so a test that accidentally swaps the two fails loudly.
TARGET_SESSION = "11111111-1111-4111-8111-111111111111"
#: The exact global Orchestrator consumer session name -- distinct in
#: kind from the CONTEXT session above (a session NAME, not a session
#: id): the two identities must never be interchangeable.
ORCHESTRATOR_SESSION = "orchestrator-main"
OTHER_ORCHESTRATOR_SESSION = "orchestrator-stale"
INSTRUCTION_TEXT = "pause project demo and wait for operator confirmation"
INSTRUCTION_SHA256 = hashlib.sha256(INSTRUCTION_TEXT.encode("utf-8")).hexdigest()


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def build_instructions(database: Database) -> OrchestratorInstructions:
    events = EventStore(database)
    control = ControlOperations(database, events=events, now=lambda: NOW)
    wakes = LeadTerminalWakes(database=database, events=events, now=lambda: NOW)
    return OrchestratorInstructions(
        database, events=events, control=control, wakes=wakes, now=lambda: NOW
    )


def build_context() -> ProjectContext:
    return ProjectContext(
        project_key="demo",
        cell_id="cell-demo",
        session_id=TARGET_SESSION,
        profile_alias="max-a",
    )


def build_consumer() -> OrchestratorConsumer:
    return OrchestratorConsumer(
        session_name=ORCHESTRATOR_SESSION,
        resume_binding="hermes chat --continue orch --create-if-missing",
        workspace_marker="[hermes-orch:orch]",
    )


def receive_default(instructions: OrchestratorInstructions, **overrides: object):
    arguments: dict[str, object] = {
        "instruction": INSTRUCTION_TEXT,
        "instruction_sha256": INSTRUCTION_SHA256,
        "photon_message_id": "msg-1",
        "consumer": build_consumer(),
        "context": build_context(),
    }
    arguments.update(overrides)
    return instructions.receive(**arguments)  # type: ignore[arg-type]


def test_receive_creates_one_control_row_and_one_wake_for_the_exact_target(
    database: Database,
) -> None:
    instructions = build_instructions(database)

    receipt = receive_default(instructions)

    assert receipt.duplicate is False
    assert receipt.state == "received"

    control_rows = database.execute(
        "SELECT COUNT(*) AS n FROM control_operations"
    ).fetchone()
    assert control_rows["n"] == 1

    wake_rows = database.execute(
        "SELECT COUNT(*) AS n FROM lead_terminal_wakes"
    ).fetchone()
    assert wake_rows["n"] == 1

    wake_row = database.execute(
        "SELECT * FROM lead_terminal_wakes WHERE wake_id = ?",
        (receipt.wake_id,),
    ).fetchone()
    assert wake_row["kind"] == "operator_instruction"
    assert wake_row["session_id"] == TARGET_SESSION
    assert wake_row["cell_id"] == "cell-demo"
    assert wake_row["project_key"] == "demo"
    # NOT NULL column: a project-level instruction has no Linear issue,
    # so it is filled with a self-describing sentinel naming the
    # operation instead of a blank or bare project key.
    assert wake_row["issue_id"] == f"instruction:{receipt.operation_id[:8]}"

    control_row = database.execute(
        "SELECT * FROM control_operations WHERE operation_id = ?",
        (receipt.operation_id,),
    ).fetchone()
    assert control_row["kind"] == "operator.instruction"
    assert control_row["session_id"] == TARGET_SESSION
    assert control_row["cell_id"] == "cell-demo"


def test_second_receive_with_same_photon_message_id_is_a_durable_noop(
    database: Database,
) -> None:
    instructions = build_instructions(database)

    first = receive_default(instructions)
    second = receive_default(instructions)

    assert second.duplicate is True
    assert second.operation_id == first.operation_id
    assert second.wake_id == first.wake_id

    assert (
        database.execute(
            "SELECT COUNT(*) AS n FROM control_operations"
        ).fetchone()["n"]
        == 1
    )
    assert (
        database.execute(
            "SELECT COUNT(*) AS n FROM lead_terminal_wakes"
        ).fetchone()["n"]
        == 1
    )
    assert (
        database.execute(
            "SELECT COUNT(*) AS n FROM events WHERE event_type = "
            "'lead_wake.committed'"
        ).fetchone()["n"]
        == 1
    )


def test_receive_with_a_different_photon_message_id_is_a_new_instruction(
    database: Database,
) -> None:
    instructions = build_instructions(database)

    first = receive_default(instructions, photon_message_id="msg-1")
    second = receive_default(instructions, photon_message_id="msg-2")

    assert second.duplicate is False
    assert second.operation_id != first.operation_id
    assert second.wake_id != first.wake_id


def test_sha_mismatch_raises_and_writes_nothing(database: Database) -> None:
    instructions = build_instructions(database)

    with pytest.raises(ValueError):
        receive_default(instructions, instruction_sha256="0" * 64)

    assert (
        database.execute(
            "SELECT COUNT(*) AS n FROM control_operations"
        ).fetchone()["n"]
        == 0
    )
    assert (
        database.execute(
            "SELECT COUNT(*) AS n FROM lead_terminal_wakes"
        ).fetchone()["n"]
        == 0
    )


def test_status_delivered_is_false_until_mark_delivered(database: Database) -> None:
    instructions = build_instructions(database)
    receipt = receive_default(instructions)

    status = instructions.status(receipt.operation_id)
    assert status.delivered is False
    assert status.delivered_at is None
    assert status.wake_state == "pending"
    assert status.disposition is None

    wakes = LeadTerminalWakes(
        database=database, events=EventStore(database), now=lambda: NOW
    )
    wakes.mark_delivered(receipt.wake_id, consumer="orchestrator-surface")

    delivered_status = instructions.status(receipt.operation_id)
    assert delivered_status.delivered is True
    assert delivered_status.delivered_at is not None
    assert delivered_status.wake_state == "delivered"


def test_record_disposition_from_the_wrong_session_raises_and_changes_nothing(
    database: Database,
) -> None:
    instructions = build_instructions(database)
    receipt = receive_default(instructions)

    with pytest.raises(PermissionError):
        instructions.record_disposition(
            receipt.operation_id,
            consumer_session=OTHER_ORCHESTRATOR_SESSION,
            disposition="accepted",
        )

    control_row = database.execute(
        "SELECT state FROM control_operations WHERE operation_id = ?",
        (receipt.operation_id,),
    ).fetchone()
    assert control_row["state"] == "published"

    status = instructions.status(receipt.operation_id)
    assert status.disposition is None
    assert status.disposition_at is None

    assert (
        database.execute(
            "SELECT COUNT(*) AS n FROM events WHERE event_type = "
            "'operator_instruction.disposition'"
        ).fetchone()["n"]
        == 0
    )


def test_record_disposition_from_the_project_lead_session_is_also_refused(
    database: Database,
) -> None:
    """OPERATOR CORRECTION: the project lead is never the Orchestrator.

    ``TARGET_SESSION`` is the ProjectContext's own CONTEXT session --
    it must be refused here exactly like any other foreign caller,
    never accepted merely because it is the session the instruction's
    control/wake rows are filed under.
    """

    instructions = build_instructions(database)
    receipt = receive_default(instructions)

    with pytest.raises(PermissionError):
        instructions.record_disposition(
            receipt.operation_id,
            consumer_session=TARGET_SESSION,
            disposition="accepted",
        )

    status = instructions.status(receipt.operation_id)
    assert status.disposition is None


def test_record_disposition_from_the_right_session_acknowledges_and_stores_it(
    database: Database,
) -> None:
    instructions = build_instructions(database)
    receipt = receive_default(instructions)

    status = instructions.record_disposition(
        receipt.operation_id,
        consumer_session=ORCHESTRATOR_SESSION,
        disposition="completed",
        note="rolled back the migration",
    )

    assert isinstance(status, InstructionStatus)
    assert status.disposition == "completed"
    assert status.disposition_note == "rolled back the migration"
    assert status.disposition_at is not None

    control_row = database.execute(
        "SELECT state FROM control_operations WHERE operation_id = ?",
        (receipt.operation_id,),
    ).fetchone()
    assert control_row["state"] == "acknowledged"

    journaled = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'operator_instruction.disposition'"
    ).fetchall()
    assert len(journaled) == 1
    assert "rolled back the migration" not in str(journaled[0]["payload_json"])


def test_fetch_from_the_wrong_session_raises_permission_error(
    database: Database,
) -> None:
    instructions = build_instructions(database)
    receipt = receive_default(instructions)

    with pytest.raises(PermissionError):
        instructions.fetch(
            receipt.operation_id, consumer_session=OTHER_ORCHESTRATOR_SESSION
        )


def test_fetch_from_the_project_lead_session_is_also_refused(
    database: Database,
) -> None:
    instructions = build_instructions(database)
    receipt = receive_default(instructions)

    with pytest.raises(PermissionError):
        instructions.fetch(receipt.operation_id, consumer_session=TARGET_SESSION)


def test_fetch_from_the_right_session_returns_the_instruction_text(
    database: Database,
) -> None:
    instructions = build_instructions(database)
    receipt = receive_default(instructions)

    fetched = instructions.fetch(
        receipt.operation_id, consumer_session=ORCHESTRATOR_SESSION
    )

    assert fetched["instruction"] == INSTRUCTION_TEXT
    assert fetched["instruction_sha256"] == INSTRUCTION_SHA256
    assert fetched["instruction_length"] == len(INSTRUCTION_TEXT)
    assert fetched["project_key"] == "demo"


def test_no_event_payload_ever_contains_the_instruction_text(
    database: Database,
) -> None:
    instructions = build_instructions(database)
    receipt = receive_default(instructions)
    instructions.record_disposition(
        receipt.operation_id,
        consumer_session=ORCHESTRATOR_SESSION,
        disposition="accepted",
        note="acknowledged and starting now",
    )

    rows = database.execute("SELECT payload_json FROM events").fetchall()
    assert rows, "expected at least one journaled event"
    for row in rows:
        payload = str(row["payload_json"])
        assert INSTRUCTION_TEXT not in payload
        assert "acknowledged and starting now" not in payload


def test_pending_for_session_lists_only_undisposed_instructions(
    database: Database,
) -> None:
    instructions = build_instructions(database)
    first = receive_default(instructions, photon_message_id="msg-1")
    second = receive_default(instructions, photon_message_id="msg-2")

    pending = instructions.pending_for_session(TARGET_SESSION)
    assert {status.operation_id for status in pending} == {
        first.operation_id,
        second.operation_id,
    }

    instructions.record_disposition(
        first.operation_id,
        consumer_session=ORCHESTRATOR_SESSION,
        disposition="accepted",
    )

    still_pending = instructions.pending_for_session(TARGET_SESSION)
    assert len(still_pending) == 1
    assert still_pending[0].operation_id == second.operation_id


def test_reopening_the_database_leaves_status_unchanged(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "state.db"
    database = Database.open(db_path)
    try:
        instructions = build_instructions(database)
        receipt = receive_default(instructions)
        instructions.record_disposition(
            receipt.operation_id,
            consumer_session=ORCHESTRATOR_SESSION,
            disposition="completed",
            note="done",
        )
        before = instructions.status(receipt.operation_id)
    finally:
        database.close()

    reopened = Database.open(db_path)
    try:
        reopened_instructions = build_instructions(reopened)
        after = reopened_instructions.status(receipt.operation_id)
    finally:
        reopened.close()

    assert after == before


def test_resolve_project_context_reads_the_single_active_development_cell(
    database: Database,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, lane_role, "
            "state, profile_alias, session_id, created_at, updated_at) "
            "VALUES ('cell-demo', 'demo', 'development', 'active', "
            "'max-a', ?, ?, ?)",
            (TARGET_SESSION, NOW.isoformat(), NOW.isoformat()),
        )

    context = resolve_project_context(database, "demo")

    assert context == ProjectContext(
        project_key="demo",
        cell_id="cell-demo",
        session_id=TARGET_SESSION,
        profile_alias="max-a",
    )

    # The deprecated alias resolves identically.
    assert resolve_orchestrator_target(database, "demo") == context


def test_resolve_project_context_is_none_when_no_active_development_cell(
    database: Database,
) -> None:
    assert resolve_project_context(database, "demo") is None
    assert resolve_orchestrator_target(database, "demo") is None

    # A cell that exists but is not an ACTIVE development cell (e.g. a
    # harness lane, or a paused/failed development cell) still leaves
    # the project without a resolvable context.
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, lane_role, "
            "state, profile_alias, session_id, created_at, updated_at) "
            "VALUES ('cell-harness', 'demo', 'harness', 'active', "
            "'max-a', ?, ?, ?)",
            (TARGET_SESSION, NOW.isoformat(), NOW.isoformat()),
        )

    assert resolve_project_context(database, "demo") is None


# --- resolve_orchestrator_owner (INFRA-250 Sol correction 34fc7619) --------
#
# The daemon's OrchestratorWorkspaceLifecycle binds the live Orchestrator
# workspace durably in cmux_surface_bindings(role='orchestrator',
# state='active'); the Photon gateway shares this same state database, so
# this is a supported read-only proof of the live owner requiring no
# lifecycle object. bind_orchestrator/replace do not always set that
# row's session_id (a bind can still leave it NULL), so the resolver also
# accepts the newest provider_session.acknowledged receipt for the same
# generation as the durable session identity when session_id is NULL.


def build_bindings(database: Database) -> CmuxSurfaceBindings:
    events = EventStore(database)
    return CmuxSurfaceBindings(database=database, events=events, now=lambda: NOW)


def _seed_active_orchestrator(
    database: Database,
    *,
    session_id: str | None = None,
    workspace_uuid: str = "ws-orch",
    surface_uuid: str = "surface-orch",
):
    bindings = build_bindings(database)
    binding = bindings.bind_orchestrator(
        CmuxSurfaceRef(workspace_uuid=workspace_uuid, surface_uuid=surface_uuid)
    )
    if session_id is not None:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE cmux_surface_bindings SET session_id = ? "
                "WHERE binding_id = ?",
                (session_id, binding.binding_id),
            )
        binding = bindings.get(binding.binding_id)
    return binding


def _record_session_receipt(
    database: Database, *, generation: int, session_ref: str
) -> None:
    events = EventStore(database)
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type="provider_session.acknowledged",
                aggregate_type="provider_session",
                aggregate_id=f"orchestrator-{generation}",
                payload={
                    "role": "orchestrator",
                    "generation": generation,
                    "session_ref": session_ref,
                },
            ),
        )


def test_resolve_orchestrator_owner_refuses_when_no_active_binding(
    database: Database,
) -> None:
    with pytest.raises(OrchestratorUnavailable):
        resolve_orchestrator_owner(database, configured_session=ORCHESTRATOR_SESSION)


def test_resolve_orchestrator_owner_refuses_when_configured_session_missing(
    database: Database,
) -> None:
    _seed_active_orchestrator(database, session_id=ORCHESTRATOR_SESSION)

    with pytest.raises(OrchestratorUnavailable):
        resolve_orchestrator_owner(database, configured_session=None)
    with pytest.raises(OrchestratorUnavailable):
        resolve_orchestrator_owner(database, configured_session="")


def test_resolve_orchestrator_owner_refuses_stale_configured_session(
    database: Database,
) -> None:
    _seed_active_orchestrator(database, session_id=ORCHESTRATOR_SESSION)

    with pytest.raises(OrchestratorUnavailable):
        resolve_orchestrator_owner(
            database, configured_session=OTHER_ORCHESTRATOR_SESSION
        )


def test_resolve_orchestrator_owner_accepts_matching_binding_session_id(
    database: Database,
) -> None:
    binding = _seed_active_orchestrator(database, session_id=ORCHESTRATOR_SESSION)

    consumer = resolve_orchestrator_owner(
        database, configured_session=ORCHESTRATOR_SESSION
    )

    assert consumer.session_name == ORCHESTRATOR_SESSION
    assert consumer.resume_binding == f"{binding.binding_id}:1:binding"
    assert consumer.workspace_marker == "ws-orch"


def test_resolve_orchestrator_owner_refuses_null_session_id_without_receipt(
    database: Database,
) -> None:
    # bind_orchestrator itself always leaves session_id NULL -- no
    # override here.
    _seed_active_orchestrator(database)

    with pytest.raises(OrchestratorUnavailable):
        resolve_orchestrator_owner(database, configured_session=ORCHESTRATOR_SESSION)


def test_resolve_orchestrator_owner_accepts_null_session_id_with_matching_receipt(
    database: Database,
) -> None:
    binding = _seed_active_orchestrator(database)
    _record_session_receipt(
        database, generation=binding.generation, session_ref=ORCHESTRATOR_SESSION
    )

    consumer = resolve_orchestrator_owner(
        database, configured_session=ORCHESTRATOR_SESSION
    )

    expected_resume_binding = f"{binding.binding_id}:{binding.generation}:receipt"
    assert consumer.session_name == ORCHESTRATOR_SESSION
    assert consumer.resume_binding == expected_resume_binding
    assert consumer.workspace_marker == "ws-orch"


def test_resolve_orchestrator_owner_refuses_null_session_id_with_mismatched_receipt(
    database: Database,
) -> None:
    binding = _seed_active_orchestrator(database)
    _record_session_receipt(
        database,
        generation=binding.generation,
        session_ref=OTHER_ORCHESTRATOR_SESSION,
    )

    with pytest.raises(OrchestratorUnavailable):
        resolve_orchestrator_owner(database, configured_session=ORCHESTRATOR_SESSION)


def test_resolve_orchestrator_owner_ignores_a_stale_generations_receipt(
    database: Database,
) -> None:
    # A receipt for an earlier, already-retired generation must never
    # authorize the CURRENT active binding.
    binding = _seed_active_orchestrator(database)
    _record_session_receipt(
        database, generation=binding.generation + 1, session_ref=ORCHESTRATOR_SESSION
    )

    with pytest.raises(OrchestratorUnavailable):
        resolve_orchestrator_owner(database, configured_session=ORCHESTRATOR_SESSION)


def test_resolve_orchestrator_owner_ignores_non_active_bindings(
    database: Database,
) -> None:
    bindings = build_bindings(database)
    first = _seed_active_orchestrator(database, session_id=OTHER_ORCHESTRATOR_SESSION)
    # replace() retires `first` to 'stale' and activates a new
    # generation -- the resolver must read only the live successor, not
    # the retired row it ignores.
    second = bindings.replace(
        first.binding_id,
        CmuxSurfaceRef(workspace_uuid="ws-orch-2", surface_uuid="surface-orch-2"),
        reason="rebuilt",
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE cmux_surface_bindings SET session_id = ? WHERE binding_id = ?",
            (ORCHESTRATOR_SESSION, second.binding_id),
        )

    consumer = resolve_orchestrator_owner(
        database, configured_session=ORCHESTRATOR_SESSION
    )

    assert consumer.resume_binding == f"{second.binding_id}:{second.generation}:binding"
    assert consumer.workspace_marker == "ws-orch-2"


def test_resolve_orchestrator_owner_resolves_after_identity_reconciliation(
    database: Database, tmp_path: Path
) -> None:
    """Reviewer correction 2dc3c5a3, packet 1's second wake-consumer
    proof: once ``OrchestratorWorkspaceLifecycle.ensure()`` reconciles
    an existing legacy binding onto a newly configured identity
    (INFRA-287's correction), the Photon owner resolver -- a pure
    read-only proof over the SAME durable ``cmux_surface_bindings``
    table -- resolves the reconciled ``configured_session``, rather
    than raising ``OrchestratorUnavailable`` for a stale durable
    session identity (the exact defect the reviewer reproduced)."""

    import asyncio

    from hermes_orchestrator.orchestrator_workspace import (
        OrchestratorWorkspaceLifecycle,
    )
    from tests.test_orchestrator_workspace import FakeWorkspacePort

    bindings = build_bindings(database)
    port = FakeWorkspacePort()
    legacy = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        lineage=port,
    )
    legacy_state = asyncio.run(legacy.ensure())
    assert legacy_state.outcome == "created"

    # Before reconciliation: the resolver refuses the NEW identity --
    # the durable binding still names the legacy session.
    with pytest.raises(OrchestratorUnavailable):
        resolve_orchestrator_owner(database, configured_session="new-session")

    reconciled = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        name="new-name",
        title="New Title",
        session_name="new-session",
        lineage=port,
    )
    reconciled_state = asyncio.run(reconciled.ensure())
    assert reconciled_state.outcome == "identity_reconciled"

    consumer = resolve_orchestrator_owner(
        database, configured_session="new-session"
    )

    assert consumer.session_name == "new-session"
    assert consumer.workspace_marker == reconciled_state.workspace_uuid


def test_resolve_orchestrator_owner_resolves_a_reconciled_missing_session(
    database: Database, tmp_path: Path
) -> None:
    """Reviewer correction d708e19c, packet 2: an ACTIVE legacy binding
    whose ``session_id`` was never durably recorded (``NULL`` -- seeded
    here directly in ``cmux_surface_bindings``, with no package
    binding and no ``provider_session.acknowledged`` receipt naming its
    generation) is unproven identity on the supported unmanaged legacy
    path: the resolver must refuse it exactly as it already refuses any
    other NULL-session row with no matching receipt
    (``test_resolve_orchestrator_owner_refuses_null_session_id_without_receipt``).
    Once ``OrchestratorWorkspaceLifecycle.ensure()`` reconciles that
    missing session onto the newly configured one (INFRA-287's
    correction), the durable binding actually carries it and the
    resolver resolves it -- a pure read-only proof over the same
    ``cmux_surface_bindings`` table, requiring no package or provider
    receipt at all."""

    import asyncio

    from hermes_orchestrator.orchestrator_workspace import (
        OrchestratorWorkspaceLifecycle,
    )
    from tests.test_orchestrator_workspace import (
        DASHBOARD_COMMAND,
        HERMES_COMMAND,
        MARKER,
        REPO_ROOT,
        STATE_DIR,
        FakeWorkspacePort,
    )

    bindings = build_bindings(database)
    port = FakeWorkspacePort()
    # Same repo_root/state_dir as tests/test_orchestrator_workspace.py's
    # own module-level constants -- so this seeded workspace's title
    # marker and the ``owner`` lifecycle constructed below (which
    # derives its marker from the SAME state_dir) actually agree.
    upper, _lower = asyncio.run(
        port.create_two_pane_workspace(
            title=f"Orchestrator {MARKER}",
            cwd=REPO_ROOT,
            upper_command=DASHBOARD_COMMAND,
            lower_command=HERMES_COMMAND,
        )
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO cmux_surface_bindings("
            "binding_id, role, project_key, cell_id, session_id, "
            "profile_alias, workspace_uuid, surface_uuid, generation, "
            "state, lane_role, created_at, updated_at) VALUES ("
            "'legacy-orch-null-session', 'orchestrator', NULL, NULL, "
            "NULL, NULL, ?, ?, 1, 'active', 'development', ?, ?)",
            (
                upper.workspace_uuid,
                upper.surface_uuid,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )

    # Before reconciliation: no package, no provider receipt -- the
    # supported unmanaged legacy path's identity is unproven, exactly
    # like the pre-existing NULL-session-without-receipt case.
    with pytest.raises(OrchestratorUnavailable):
        resolve_orchestrator_owner(database, configured_session="new-session")

    owner = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        session_name="new-session",
        lineage=port,
    )
    reconciled_state = asyncio.run(owner.ensure())
    assert reconciled_state.outcome == "identity_reconciled"

    consumer = resolve_orchestrator_owner(
        database, configured_session="new-session"
    )

    assert consumer.session_name == "new-session"
    assert consumer.workspace_marker == reconciled_state.workspace_uuid
    assert consumer.resume_binding == (
        f"{reconciled_state.binding_id}:{reconciled_state.generation}:binding"
    )

    # Idempotent: repeating ensure never rebuilds again, and the owner
    # resolution stays stable.
    again_state = asyncio.run(owner.ensure())
    assert again_state.outcome in ("adopted", "recovered")
    assert again_state.generation == reconciled_state.generation
    again_consumer = resolve_orchestrator_owner(
        database, configured_session="new-session"
    )
    assert again_consumer.workspace_marker == reconciled_state.workspace_uuid


def test_second_active_orchestrator_binding_is_prevented_by_the_schema(
    database: Database,
) -> None:
    """A genuine two-active-owner row set can never be durably seeded.

    ``cmux_bindings_single_active_orchestrator`` (migration 0025) is a
    partial UNIQUE index on ``role`` WHERE ``role='orchestrator' AND
    state='active'`` -- the schema itself, not merely application code,
    makes ``resolve_orchestrator_owner``'s "more than one active
    binding" branch unreachable in a durable database. This is exactly
    why that branch is defense in depth rather than the primary guard.
    """

    _seed_active_orchestrator(database, session_id=ORCHESTRATOR_SESSION)

    with pytest.raises(sqlite3.IntegrityError), database.transaction() as connection:
        connection.execute(
            "INSERT INTO cmux_surface_bindings("
            "binding_id, role, project_key, cell_id, session_id, "
            "profile_alias, workspace_uuid, surface_uuid, generation, "
            "state, lane_role, created_at, updated_at) VALUES ("
            "'dup-orch', 'orchestrator', NULL, NULL, ?, NULL, "
            "'ws-orch-dup', 'surface-orch-dup', 99, 'active', "
            "'development', ?, ?)",
            (OTHER_ORCHESTRATOR_SESSION, NOW.isoformat(), NOW.isoformat()),
        )
