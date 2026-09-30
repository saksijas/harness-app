"""INFRA-328: the historical-residue reconciler for the zero-custody
retry-amplification defect.

Sol correction 0b2b8c29 (reviewed commit cb06f21) -- C02 and C03: every
identity and custody predicate the reconciler relies on must be
re-proven fresh, inside the exact same immediate transaction that may
go on to retire a binding, never discovered earlier and carried in;
custody must be proven zero across every active claim and every
non-superseded assignment, and PROCESS custody must be proven absent
BEFORE any write (``blocked``), not merely read back after.

Every fixture cell is seeded with direct SQL against a real
``Database.open`` (migrations applied), mirroring the shape the live
defect actually left behind: a ``project_cells`` row in state
``failed`` carrying a ``project_cell.start_failed`` event whose payload
names that exact session, and (unless a test says otherwise) a still-
``active`` ``worker_bindings`` row that nothing else will ever retire.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.failed_launch_residue import (
    ResidueFinding,
    reconcile_failed_launch_residue,
)

PROJECT = "harness-runtime-environments"
OTHER_PROJECT = "some-other-project"
NOW = "2026-09-13T23:34:56.761809+00:00"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def _seed_cell(
    database: Database,
    *,
    cell_id: str,
    project_key: str = PROJECT,
    state: str = "failed",
    session_id: str | None = None,
    profile_alias: str = "max-a",
    with_start_failed_event: bool = True,
    event_session_id: str | None = None,
    binding_state: str = "active",
    binding_session_id: str | None = None,
    generation: int = 1,
    surface_state: str | None = "closed",
    surface_role: str = "lead",
    registration_state: str | None = "closed",
    with_launch: bool = True,
) -> None:
    session_id = session_id or f"session-{cell_id}"
    binding_session_id = (
        session_id if binding_session_id is None else binding_session_id
    )
    event_session_id = session_id if event_session_id is None else event_session_id
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at) VALUES "
            "(?, ?, ?, ?, ?, ?, ?)",
            (cell_id, project_key, state, profile_alias, session_id, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, cmux_surface_uuid, state, "
            "bound_at) VALUES (?, ?, ?, ?, ?, NULL, ?, ?)",
            (
                f"wb-{cell_id}",
                cell_id,
                generation,
                binding_session_id,
                profile_alias,
                binding_state,
                NOW,
            ),
        )
        if with_start_failed_event:
            connection.execute(
                "INSERT INTO events(event_id, occurred_at, event_type, "
                "aggregate_type, aggregate_id, actor, payload_json) "
                "VALUES (?, ?, 'project_cell.start_failed', "
                "'project_cell', ?, 'orchestrator', ?)",
                (
                    f"evt-{cell_id}",
                    NOW,
                    cell_id,
                    json.dumps({"session_id": event_session_id}),
                ),
            )
        if surface_state is not None:
            connection.execute(
                "INSERT INTO cmux_surface_bindings(binding_id, role, "
                "project_key, cell_id, session_id, profile_alias, "
                "workspace_uuid, surface_uuid, generation, state, "
                "created_at, updated_at) VALUES "
                "(?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)",
                (
                    f"surf-{cell_id}",
                    surface_role,
                    project_key,
                    cell_id,
                    session_id,
                    profile_alias,
                    f"ws-{cell_id}",
                    f"surface-{cell_id}",
                    surface_state,
                    NOW,
                    NOW,
                ),
            )
        if registration_state is not None:
            connection.execute(
                "INSERT INTO channel_registrations(registration_id, "
                "project_key, cell_id, session_id, profile_alias, "
                "generation, state, connected_at) VALUES "
                "(?, ?, ?, ?, ?, 1, ?, ?)",
                (
                    f"reg-{cell_id}",
                    project_key,
                    cell_id,
                    session_id,
                    profile_alias,
                    registration_state,
                    NOW,
                ),
            )
        if with_launch:
            connection.execute(
                "INSERT INTO managed_launches(launch_id, cell_id, "
                "session_id, generation, launched_at) VALUES "
                "(?, ?, ?, 1, ?)",
                (f"launch-{cell_id}", cell_id, session_id, NOW),
            )


def _seed_active_claim(
    database: Database, *, cell_id: str, issue_id: str, claim_id: str | None = None
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO work_claims(claim_id, project_key, issue_id, "
            "cell_id, role, state, opened_at, updated_at) VALUES "
            "(?, ?, ?, ?, 'development', 'active', ?, ?)",
            (
                claim_id or f"claim-{cell_id}-{issue_id}",
                PROJECT,
                issue_id,
                cell_id,
                NOW,
                NOW,
            ),
        )


def _seed_acknowledged_assignment(
    database: Database,
    *,
    cell_id: str,
    session_id: str,
    issue_id: str,
    assignment_id: str | None = None,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments(assignment_id, schema_version, "
            "project_key, issue_id, cell_id, session_id, profile_alias, "
            "instruction_id, queue_transition, state, created_at, "
            "updated_at, acknowledged_at) VALUES "
            "(?, 1, ?, ?, ?, ?, 'max-a', 'instr-1', 'qt-1', "
            "'acknowledged', ?, ?, ?)",
            (
                assignment_id or f"assign-{cell_id}-{issue_id}",
                PROJECT,
                issue_id,
                cell_id,
                session_id,
                NOW,
                NOW,
                NOW,
            ),
        )


def _seed_started_child(database: Database, *, session_id: str, child_id: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, state, "
            "started_at) VALUES (?, ?, 'started', ?)",
            (session_id, child_id, NOW),
        )


def _seed_reserved_packet(
    database: Database,
    *,
    cell_id: str,
    session_id: str,
    issue_id: str,
    packet_id: str | None = None,
    state: str = "reserved",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO subagent_packets(packet_id, issue_id, "
            "project_key, cell_id, session_id, generation, model_tier, "
            "effort, allowed_files_json, worktree, depends_on_json, "
            "red_test, verification_json, invariants, resource_note, "
            "state, created_at, updated_at) VALUES "
            "(?, ?, ?, ?, ?, 1, 'sonnet', 'medium', '[]', '/tmp/wt', "
            "'[]', 'red', '[]', 'inv', 'note', ?, ?, ?)",
            (
                packet_id or f"packet-{cell_id}",
                issue_id,
                PROJECT,
                cell_id,
                session_id,
                state,
                NOW,
                NOW,
            ),
        )


def _seed_candidate_provenance(
    database: Database, *, issue_id: str, candidate_sha: str = "deadbeef"
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO candidate_provenance(project_key, issue_id, "
            "candidate_sha, event_id, capture_state, captured_at) "
            "VALUES (?, ?, ?, ?, 'partial', ?)",
            (PROJECT, issue_id, candidate_sha, f"evt-cand-{issue_id}", NOW),
        )


def _seed_review(
    database: Database, *, issue_id: str, review_id: str | None = None
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviews(review_id, project_key, issue_id, "
            "event_id, repository, branch, pr_number, reviewed_sha, "
            "state, created_at, updated_at) VALUES "
            "(?, ?, ?, ?, 'repo', 'branch', 1, 'sha', 'approved', ?, ?)",
            (
                review_id or f"review-{issue_id}",
                PROJECT,
                issue_id,
                f"evt-review-{issue_id}",
                NOW,
                NOW,
            ),
        )


def _seed_terminal_wake(
    database: Database,
    *,
    cell_id: str,
    session_id: str,
    issue_id: str,
    wake_id: str | None = None,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_terminal_wakes(wake_id, schema_version, "
            "project_key, issue_id, cell_id, session_id, profile_alias, "
            "turn_key, kind, reason, state, created_at) VALUES "
            "(?, 1, ?, ?, ?, ?, 'max-a', 'turn-1', 'completed', 'done', "
            "'pending', ?)",
            (
                wake_id or f"wake-{issue_id}",
                PROJECT,
                issue_id,
                cell_id,
                session_id,
                NOW,
            ),
        )


def _findings_by_cell(
    findings: tuple[ResidueFinding, ...],
) -> dict[str, ResidueFinding]:
    return {finding.cell_id: finding for finding in findings}


def _binding_state(database: Database, cell_id: str) -> str:
    return str(
        database.execute(
            "SELECT state FROM worker_bindings WHERE cell_id = ? "
            "ORDER BY generation DESC LIMIT 1",
            (cell_id,),
        ).fetchone()["state"]
    )


def _retired_event_count(database: Database) -> int:
    return int(
        database.scalar(
            "SELECT count(*) FROM events WHERE event_type = "
            "'worker_binding.retired'"
        )
    )


# ---------------------------------------------------------------------
# Baseline scoping/limit/cell_ids behavior.
# ---------------------------------------------------------------------


def _seed_full_scenario(database: Database) -> None:
    """The exact scenario set the issue enumerates, in one project."""

    for index in range(1, 4):
        _seed_cell(database, cell_id=f"converged-{index}")

    # Open surface/registration that is NOT process custody: a 'stale'
    # surface (not active/residual) and an active registration with no
    # correlated managed launch -- both still block convergence
    # (partial), neither trips the blocked/process-custody predicate.
    _seed_cell(
        database,
        cell_id="partial-surface",
        surface_state="stale",
    )
    _seed_cell(
        database,
        cell_id="partial-registration",
        registration_state="active",
        with_launch=False,
    )
    _seed_cell(
        database,
        cell_id="blocked-launch",
        registration_state="active",
    )
    _seed_cell(
        database,
        cell_id="blocked-surface",
        surface_state="residual",
    )
    _seed_cell(
        database,
        cell_id="active-cell",
        state="active",
    )
    _seed_cell(
        database,
        cell_id="other-project-cell",
        project_key=OTHER_PROJECT,
    )
    _seed_cell(
        database,
        cell_id="no-event-cell",
        with_start_failed_event=False,
    )
    _seed_cell(database, cell_id="custody-cell")
    _seed_active_claim(database, cell_id="custody-cell", issue_id="INFRA-999")
    _seed_acknowledged_assignment(
        database,
        cell_id="custody-cell",
        session_id="session-custody-cell",
        issue_id="INFRA-999",
    )


def test_reconcile_converges_scoped_failed_cells_only(database: Database) -> None:
    _seed_full_scenario(database)

    report = reconcile_failed_launch_residue(
        database, events=EventStore(database), project_key=PROJECT
    )

    by_cell = _findings_by_cell(report.findings)
    # The active cell and the other project's failed cell are never in
    # scope at all -- not even as a finding.
    assert "active-cell" not in by_cell
    assert "other-project-cell" not in by_cell

    for index in range(1, 4):
        finding = by_cell[f"converged-{index}"]
        assert finding.classification == "converged"
        assert finding.binding_retired is True
        assert finding.binding_already_retired is False
        assert finding.surfaces_open == ()
        assert finding.registrations_open == ()
        assert finding.reason is None

    partial_surface = by_cell["partial-surface"]
    assert partial_surface.classification == "partial"
    assert partial_surface.surfaces_open == ("surface-partial-surface",)
    assert partial_surface.registrations_open == ()
    # The binding is retired even though the surface is still open --
    # only the surface/registration verification blocks convergence.
    assert partial_surface.binding_retired is True

    partial_registration = by_cell["partial-registration"]
    assert partial_registration.classification == "partial"
    assert partial_registration.registrations_open == (
        "reg-partial-registration",
    )
    assert partial_registration.surfaces_open == ()
    assert partial_registration.binding_retired is True

    # Sol correction 0b2b8c29/C03: a managed launch whose session still
    # carries an active channel registration is PROCESS custody --
    # blocked, not partial, and the binding is left untouched.
    blocked_launch = by_cell["blocked-launch"]
    assert blocked_launch.classification == "blocked"
    assert "process_custody" in (blocked_launch.reason or "")
    assert blocked_launch.binding_retired is False
    assert blocked_launch.binding_already_retired is False

    blocked_surface = by_cell["blocked-surface"]
    assert blocked_surface.classification == "blocked"
    assert "process_custody" in (blocked_surface.reason or "")
    assert blocked_surface.binding_retired is False

    no_event = by_cell["no-event-cell"]
    assert no_event.classification == "skipped"
    assert "start_failed" in (no_event.reason or "")

    custody = by_cell["custody-cell"]
    assert custody.classification == "skipped"
    assert "acknowledged_custody" in (custody.reason or "")
    assert custody.binding_retired is False

    assert report.failed_cells == 9
    assert report.bindings_retired == 3
    assert report.already_converged == 0
    assert report.partial == 2
    assert report.blocked == 2
    assert report.skipped == 2

    # The custody, blocked, and never-touched active/other-project
    # bindings are still exactly as seeded.
    assert _binding_state(database, "custody-cell") == "active"
    assert _binding_state(database, "blocked-launch") == "active"
    assert _binding_state(database, "blocked-surface") == "active"
    assert _binding_state(database, "active-cell") == "active"
    assert _binding_state(database, "other-project-cell") == "active"
    # Surfaces and registrations are only ever read, never written.
    assert (
        database.execute(
            "SELECT state FROM cmux_surface_bindings "
            "WHERE binding_id = 'surf-partial-surface'"
        ).fetchone()["state"]
        == "stale"
    )
    assert (
        database.execute(
            "SELECT state FROM channel_registrations "
            "WHERE registration_id = 'reg-partial-registration'"
        ).fetchone()["state"]
        == "active"
    )

    # Exactly one summary event, plus one worker_binding.retired event
    # per binding actually retired -- the 3 converged cells and the 2
    # partial cells (their binding retires even though their surface
    # or registration is still open) -- 5 total. The 2 blocked cells
    # never write anything.
    assert (
        int(
            database.scalar(
                "SELECT count(*) FROM events WHERE event_type = "
                "'failed_launch_residue.reconciled'"
            )
        )
        == 1
    )
    reconciled_row = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'failed_launch_residue.reconciled'"
    ).fetchone()
    assert reconciled_row is not None
    assert f'"run_id":"{report.run_id}"' in str(reconciled_row["payload_json"])
    assert _retired_event_count(database) == 5


def test_rerun_is_idempotent_with_zero_writes(database: Database) -> None:
    _seed_full_scenario(database)
    events = EventStore(database)
    first = reconcile_failed_launch_residue(
        database, events=events, project_key=PROJECT
    )
    assert first.bindings_retired == 3

    retired_events_before = _retired_event_count(database)

    second = reconcile_failed_launch_residue(
        database, events=events, project_key=PROJECT
    )

    by_cell = _findings_by_cell(second.findings)
    for index in range(1, 4):
        finding = by_cell[f"converged-{index}"]
        assert finding.classification == "converged"
        assert finding.binding_retired is False
        assert finding.binding_already_retired is True

    assert second.bindings_retired == 0
    assert second.already_converged == 3
    # The partial cells' bindings were already retired on the first
    # run -- a rerun still finds their surfaces/registrations open, so
    # they stay "partial", but with zero binding writes this time.
    partial_surface = by_cell["partial-surface"]
    assert partial_surface.classification == "partial"
    assert partial_surface.binding_retired is False
    assert partial_surface.binding_already_retired is True

    # The blocked cells are still blocked -- their binding was never
    # touched by either run.
    assert by_cell["blocked-launch"].classification == "blocked"
    assert by_cell["blocked-surface"].classification == "blocked"

    assert _retired_event_count(database) == retired_events_before


def test_limit_bounds_the_number_of_cells_processed(database: Database) -> None:
    for index in range(1, 4):
        _seed_cell(database, cell_id=f"converged-{index}")

    report = reconcile_failed_launch_residue(
        database, events=EventStore(database), project_key=PROJECT, limit=2
    )

    assert report.failed_cells == 2
    assert {finding.cell_id for finding in report.findings} == {
        "converged-1",
        "converged-2",
    }
    # The third cell's binding is untouched -- never even considered.
    assert _binding_state(database, "converged-3") == "active"


def test_cell_ids_restricts_the_run(database: Database) -> None:
    for index in range(1, 4):
        _seed_cell(database, cell_id=f"converged-{index}")

    report = reconcile_failed_launch_residue(
        database,
        events=EventStore(database),
        project_key=PROJECT,
        cell_ids=["converged-2"],
    )

    assert report.failed_cells == 1
    assert report.findings[0].cell_id == "converged-2"
    assert _binding_state(database, "converged-1") == "active"
    assert _binding_state(database, "converged-3") == "active"


# ---------------------------------------------------------------------
# Sol correction 0b2b8c29/C02: proof must be re-established inside the
# per-cell transaction, never carried in from discovery.
# ---------------------------------------------------------------------


def test_deterministic_interleaving_reactivation_leaves_successor_untouched(
    database: Database,
) -> None:
    """A concurrent reseat lands between discovery and this cell's own
    transaction: the cell is reactivated on a NEW session and a
    generation-2 successor binding is installed. The reconciler must
    never adopt that freshly observed binding as its CAS identity --
    the cell is reported ``skipped`` and the successor binding is
    completely untouched."""

    _seed_cell(database, cell_id="target")
    successor_session = "session-target-successor"

    def reseat_before_transaction(cell_id: str) -> None:
        if cell_id != "target":
            return
        with database.transaction() as connection:
            connection.execute(
                "UPDATE project_cells SET state = 'active', "
                "session_id = ?, updated_at = ? WHERE cell_id = 'target'",
                (successor_session, NOW),
            )
            connection.execute(
                "UPDATE worker_bindings SET state = 'retired', "
                "retired_at = ?, retired_reason = 'reseat' "
                "WHERE cell_id = 'target' AND state = 'active'",
                (NOW,),
            )
            connection.execute(
                "INSERT INTO worker_bindings(binding_id, cell_id, "
                "generation, session_id, profile_alias, "
                "cmux_surface_uuid, state, bound_at) VALUES "
                "('wb-target-g2', 'target', 2, ?, 'max-a', NULL, "
                "'active', ?)",
                (successor_session, NOW),
            )

    retired_before = _retired_event_count(database)
    report = reconcile_failed_launch_residue(
        database,
        events=EventStore(database),
        project_key=PROJECT,
        cell_ids=["target"],
        before_cell_transaction=reseat_before_transaction,
    )

    assert len(report.findings) == 1
    finding = report.findings[0]
    assert finding.classification == "skipped"
    assert finding.binding_retired is False

    # The reconciler never wrote anything -- no new retired event.
    assert _retired_event_count(database) == retired_before

    successor = database.execute(
        "SELECT state, session_id, generation FROM worker_bindings "
        "WHERE binding_id = 'wb-target-g2'"
    ).fetchone()
    assert successor["state"] == "active"
    assert successor["session_id"] == successor_session
    assert successor["generation"] == 2

    cell = database.execute(
        "SELECT state, session_id FROM project_cells WHERE cell_id = 'target'"
    ).fetchone()
    assert cell["state"] == "active"
    assert cell["session_id"] == successor_session


def _mutate_state(connection) -> None:
    connection.execute(
        "UPDATE project_cells SET state = 'active' WHERE cell_id = 'target'"
    )


def _mutate_project(connection) -> None:
    connection.execute(
        "UPDATE project_cells SET project_key = 'some-other-project' "
        "WHERE cell_id = 'target'"
    )


def _mutate_session(connection) -> None:
    # project_cells' own session_id drifts to a new value with matching
    # incident evidence recorded for it -- (a) and (b) both still pass
    # against this NEW failed incarnation -- but the active
    # worker_bindings row was never moved off the ORIGINAL session, so
    # (c)'s binding-identity check is what must catch this, not (a)/(b).
    connection.execute(
        "UPDATE project_cells SET session_id = 'session-target-drifted' "
        "WHERE cell_id = 'target'"
    )
    connection.execute(
        "INSERT INTO events(event_id, occurred_at, event_type, "
        "aggregate_type, aggregate_id, actor, payload_json) VALUES "
        "('evt-target-drifted', ?, 'project_cell.start_failed', "
        "'project_cell', 'target', 'orchestrator', ?)",
        (NOW, json.dumps({"session_id": "session-target-drifted"})),
    )


@pytest.mark.parametrize(
    "mutate,expected_reason_fragment",
    [
        (_mutate_state, "no longer a failed cell"),
        (_mutate_project, "no longer a failed cell"),
        (_mutate_session, "active_binding_belongs_to_successor"),
    ],
    ids=["state_changed", "project_changed", "session_drifted"],
)
def test_project_state_or_session_changes_invalidate_the_candidate(
    database: Database, mutate, expected_reason_fragment: str
) -> None:
    _seed_cell(database, cell_id="target")

    def mutate_before_transaction(cell_id: str) -> None:
        if cell_id != "target":
            return
        with database.transaction() as connection:
            mutate(connection)

    retired_before = _retired_event_count(database)
    report = reconcile_failed_launch_residue(
        database,
        events=EventStore(database),
        project_key=PROJECT,
        cell_ids=["target"],
        before_cell_transaction=mutate_before_transaction,
    )

    assert len(report.findings) == 1
    finding = report.findings[0]
    assert finding.classification == "skipped"
    assert finding.binding_retired is False
    assert expected_reason_fragment in (finding.reason or "")
    assert _retired_event_count(database) == retired_before


def test_generation_change_via_successor_binding_invalidates_the_candidate(
    database: Database,
) -> None:
    """The cell stays ``failed`` and keeps naming the original session
    in ``project_cells``, but a concurrent process has already retired
    generation 1 and installed an active generation-2 binding under a
    DIFFERENT session for the same cell (e.g. a reseat that has not
    yet flipped the cell's own state column). The binding identity
    check must still refuse to adopt it."""

    _seed_cell(database, cell_id="target")
    other_session = "session-target-other"

    def install_successor_generation(cell_id: str) -> None:
        if cell_id != "target":
            return
        with database.transaction() as connection:
            connection.execute(
                "UPDATE worker_bindings SET state = 'retired', "
                "retired_at = ?, retired_reason = 'reseat' "
                "WHERE cell_id = 'target' AND state = 'active'",
                (NOW,),
            )
            connection.execute(
                "INSERT INTO worker_bindings(binding_id, cell_id, "
                "generation, session_id, profile_alias, "
                "cmux_surface_uuid, state, bound_at) VALUES "
                "('wb-target-g2', 'target', 2, ?, 'max-a', NULL, "
                "'active', ?)",
                (other_session, NOW),
            )

    retired_before = _retired_event_count(database)
    report = reconcile_failed_launch_residue(
        database,
        events=EventStore(database),
        project_key=PROJECT,
        cell_ids=["target"],
        before_cell_transaction=install_successor_generation,
    )

    assert len(report.findings) == 1
    finding = report.findings[0]
    assert finding.classification == "skipped"
    assert "active_binding_belongs_to_successor" in (finding.reason or "")
    assert _retired_event_count(database) == retired_before
    successor = database.execute(
        "SELECT state FROM worker_bindings WHERE binding_id = 'wb-target-g2'"
    ).fetchone()
    assert successor["state"] == "active"


def test_start_failed_event_naming_a_different_session_is_skipped(
    database: Database,
) -> None:
    _seed_cell(
        database,
        cell_id="target",
        event_session_id="session-target-elsewhere",
    )

    report = reconcile_failed_launch_residue(
        database, events=EventStore(database), project_key=PROJECT, cell_ids=["target"]
    )

    assert len(report.findings) == 1
    finding = report.findings[0]
    assert finding.classification == "skipped"
    assert finding.binding_retired is False
    assert "start_failed" in (finding.reason or "")
    assert _binding_state(database, "target") == "active"


# ---------------------------------------------------------------------
# Sol correction 0b2b8c29/C03: every custody kind, over ALL claims and
# ALL assignments, must be proven zero.
# ---------------------------------------------------------------------


def test_started_child_in_the_failed_session_prevents_retirement(
    database: Database,
) -> None:
    _seed_cell(database, cell_id="target")
    _seed_started_child(database, session_id="session-target", child_id="child-1")

    report = reconcile_failed_launch_residue(
        database, events=EventStore(database), project_key=PROJECT, cell_ids=["target"]
    )

    finding = report.findings[0]
    assert finding.classification == "skipped"
    assert "started_child_custody" in (finding.reason or "")
    assert _binding_state(database, "target") == "active"


def test_reserved_packet_prevents_retirement(database: Database) -> None:
    _seed_cell(database, cell_id="target")
    _seed_reserved_packet(
        database, cell_id="target", session_id="session-target", issue_id="INFRA-1"
    )

    report = reconcile_failed_launch_residue(
        database, events=EventStore(database), project_key=PROJECT, cell_ids=["target"]
    )

    finding = report.findings[0]
    assert finding.classification == "skipped"
    assert "reserved_packet_custody" in (finding.reason or "")
    assert _binding_state(database, "target") == "active"


def test_older_session_reserved_packet_on_the_cell_blocks_retirement(
    database: Database,
) -> None:
    """Sol correction a7fdf5ae: an outstanding reserved packet from an
    EARLIER session on the same cell must not be ignored just because
    it does not name the current failed incarnation's own session."""

    _seed_cell(database, cell_id="target", session_id="session-target")
    _seed_reserved_packet(
        database,
        cell_id="target",
        session_id="session-older",
        issue_id="INFRA-1",
        state="reserved",
    )
    retired_before = _retired_event_count(database)

    report = reconcile_failed_launch_residue(
        database, events=EventStore(database), project_key=PROJECT, cell_ids=["target"]
    )

    finding = report.findings[0]
    assert finding.classification == "skipped"
    assert "reserved_packet_custody" in (finding.reason or "")
    assert _binding_state(database, "target") == "active"
    assert _retired_event_count(database) == retired_before


def test_terminal_packets_do_not_block_and_other_cells_packets_are_ignored(
    database: Database,
) -> None:
    """Sol correction a7fdf5ae: terminal packets (accepted/failed/
    rejected) on the target cell never block, and a reserved packet
    bound to a DIFFERENT cell is irrelevant to this cell's custody."""

    _seed_cell(database, cell_id="target", session_id="session-target")
    _seed_reserved_packet(
        database,
        cell_id="target",
        session_id="session-target",
        issue_id="INFRA-1",
        packet_id="packet-accepted",
        state="accepted",
    )
    _seed_reserved_packet(
        database,
        cell_id="target",
        session_id="session-target",
        issue_id="INFRA-2",
        packet_id="packet-failed",
        state="failed",
    )
    _seed_reserved_packet(
        database,
        cell_id="target",
        session_id="session-target",
        issue_id="INFRA-3",
        packet_id="packet-rejected",
        state="rejected",
    )
    _seed_reserved_packet(
        database,
        cell_id="other-cell",
        session_id="session-other",
        issue_id="INFRA-4",
        packet_id="packet-other-cell",
        state="reserved",
    )

    events = EventStore(database)
    first = reconcile_failed_launch_residue(
        database, events=events, project_key=PROJECT, cell_ids=["target"]
    )
    finding = first.findings[0]
    assert finding.classification == "converged"
    assert finding.binding_retired is True
    assert _binding_state(database, "target") == "retired"
    retired_after_first = _retired_event_count(database)

    second = reconcile_failed_launch_residue(
        database, events=events, project_key=PROJECT, cell_ids=["target"]
    )
    finding = second.findings[0]
    assert finding.classification == "converged"
    assert finding.binding_retired is False
    assert finding.binding_already_retired is True
    assert _retired_event_count(database) == retired_after_first


def test_candidate_provenance_row_prevents_retirement(database: Database) -> None:
    _seed_cell(database, cell_id="target")
    _seed_active_claim(database, cell_id="target", issue_id="INFRA-1")
    _seed_candidate_provenance(database, issue_id="INFRA-1")

    report = reconcile_failed_launch_residue(
        database, events=EventStore(database), project_key=PROJECT, cell_ids=["target"]
    )

    finding = report.findings[0]
    assert finding.classification == "skipped"
    assert "candidate_custody" in (finding.reason or "")
    assert _binding_state(database, "target") == "active"


def test_review_row_prevents_retirement(database: Database) -> None:
    _seed_cell(database, cell_id="target")
    _seed_active_claim(database, cell_id="target", issue_id="INFRA-1")
    _seed_review(database, issue_id="INFRA-1")

    report = reconcile_failed_launch_residue(
        database, events=EventStore(database), project_key=PROJECT, cell_ids=["target"]
    )

    finding = report.findings[0]
    assert finding.classification == "skipped"
    assert "review_custody" in (finding.reason or "")
    assert _binding_state(database, "target") == "active"


def test_lead_terminal_wake_row_prevents_retirement(database: Database) -> None:
    _seed_cell(database, cell_id="target")
    _seed_active_claim(database, cell_id="target", issue_id="INFRA-1")
    _seed_terminal_wake(
        database, cell_id="target", session_id="session-target", issue_id="INFRA-1"
    )

    report = reconcile_failed_launch_residue(
        database, events=EventStore(database), project_key=PROJECT, cell_ids=["target"]
    )

    finding = report.findings[0]
    assert finding.classification == "skipped"
    assert "wake_custody" in (finding.reason or "")
    assert _binding_state(database, "target") == "active"


@pytest.mark.parametrize(
    "acknowledged_first",
    [True, False],
    ids=["acknowledged_first", "acknowledged_second"],
)
def test_acknowledged_assignment_on_either_claim_prevents_retirement(
    database: Database, acknowledged_first: bool
) -> None:
    """A multi-issue cell has two active claims; only ONE issue has an
    acknowledged assignment. Custody must be caught regardless of
    which claim happens to be inserted (and therefore read back)
    first -- never an arbitrarily selected single row."""

    _seed_cell(database, cell_id="target")
    issues = ["INFRA-1", "INFRA-2"]
    acknowledged_issue = issues[0] if acknowledged_first else issues[1]
    for issue_id in issues:
        _seed_active_claim(database, cell_id="target", issue_id=issue_id)
    _seed_acknowledged_assignment(
        database,
        cell_id="target",
        session_id="session-target",
        issue_id=acknowledged_issue,
    )

    report = reconcile_failed_launch_residue(
        database, events=EventStore(database), project_key=PROJECT, cell_ids=["target"]
    )

    finding = report.findings[0]
    assert finding.classification == "skipped"
    assert "acknowledged_custody" in (finding.reason or "")
    assert _binding_state(database, "target") == "active"


def test_historical_unrelated_failure_evidence_is_skipped(database: Database) -> None:
    """A same-project failed cell whose ONLY start_failed event names a
    session other than the currently failed one (a stale, historical
    incarnation's evidence) is not this defect's residue."""

    _seed_cell(
        database,
        cell_id="target",
        session_id="session-target-current",
        event_session_id="session-target-historical",
    )

    report = reconcile_failed_launch_residue(
        database, events=EventStore(database), project_key=PROJECT, cell_ids=["target"]
    )

    finding = report.findings[0]
    assert finding.classification == "skipped"
    assert "start_failed" in (finding.reason or "")
    assert _binding_state(database, "target") == "active"


# ---------------------------------------------------------------------
# Sol correction 0b2b8c29/C03: process custody must block, not merely
# annotate a "partial" write.
# ---------------------------------------------------------------------


def test_managed_launch_with_active_registration_blocks_retirement(
    database: Database,
) -> None:
    _seed_cell(database, cell_id="target", registration_state="active")

    report = reconcile_failed_launch_residue(
        database, events=EventStore(database), project_key=PROJECT, cell_ids=["target"]
    )

    finding = report.findings[0]
    assert finding.classification == "blocked"
    assert "process_custody" in (finding.reason or "")
    assert finding.binding_retired is False
    assert _binding_state(database, "target") == "active"


@pytest.mark.parametrize("surface_state", ["active", "residual"])
def test_live_lead_surface_blocks_retirement(
    database: Database, surface_state: str
) -> None:
    _seed_cell(database, cell_id="target", surface_state=surface_state)

    report = reconcile_failed_launch_residue(
        database, events=EventStore(database), project_key=PROJECT, cell_ids=["target"]
    )

    finding = report.findings[0]
    assert finding.classification == "blocked"
    assert "process_custody" in (finding.reason or "")
    assert finding.binding_retired is False
    assert _binding_state(database, "target") == "active"


# ---------------------------------------------------------------------
# Unchanged zero-custody residue still converges, once, idempotently.
# ---------------------------------------------------------------------


def test_unchanged_zero_custody_residue_converges_once_and_is_idempotent(
    database: Database,
) -> None:
    _seed_cell(database, cell_id="target")

    events = EventStore(database)
    first = reconcile_failed_launch_residue(
        database, events=events, project_key=PROJECT, cell_ids=["target"]
    )
    assert first.findings[0].classification == "converged"
    assert first.findings[0].binding_retired is True
    assert _binding_state(database, "target") == "retired"
    retired_after_first = _retired_event_count(database)

    second = reconcile_failed_launch_residue(
        database, events=events, project_key=PROJECT, cell_ids=["target"]
    )
    assert second.findings[0].classification == "converged"
    assert second.findings[0].binding_retired is False
    assert second.findings[0].binding_already_retired is True
    assert _retired_event_count(database) == retired_after_first
