"""INFRA-330 acceptance evidence: durable system wind-down and explicit
resume, exercised over composed REAL runtime paths -- the CLI's own
``open_runtime`` (``system-wind-down``/``system-status``/``system-
resume``/``status``), the daemon's ``_run_daemon``, and production
collaborator classes (``CmuxDeadLeadSweep``, ``RestartStalledLead``) --
against a real :class:`~hermes_orchestrator.db.Database`, never a
synthetic stand-in for the gates under test.

Each scenario below corresponds to one lettered item in
``docs/infra-330-system-winddown.md``'s "Acceptance evidence" section.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import pytest

from hermes_orchestrator.cli import _run_daemon
from hermes_orchestrator.cmux import CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.intent_revision import (
    LEAD_INPUT_RECEIVED_KIND,
    WORK_READY,
    admit_continuation,
    issue_intent,
    project_is_paused,
    unreconciled_inputs,
)
from hermes_orchestrator.lead_restart import RestartRefused
from hermes_orchestrator.scheduler import PlannedAction
from hermes_orchestrator.system_winddown import (
    advance_wind_down,
    complete_resume,
    current_system_state,
    execution_allowed,
    request_resume,
    request_wind_down,
)
from hermes_orchestrator.work_context import work_context
from tests.test_cli import base_arguments, invoke
from tests.test_cmux_surfaces import FakePort as CmuxFakePort
from tests.test_cmux_surfaces import _dead_lead_sweep, bind_demo_lead
from tests.test_cmux_surfaces import control_operation_kinds as cmux_control_kinds
from tests.test_cmux_surfaces import seed_cell as seed_cmux_demo_cell
from tests.test_lead_restart import FakePort as RestartFakePort
from tests.test_lead_restart import bind_lead as bind_stalled_lead
from tests.test_lead_restart import make_operation as make_restart_operation
from tests.test_supervisor import FakeService

STAMP = "2026-09-14T00:00:00+00:00"


# --- local fixtures --------------------------------------------------------


def _open(state_dir: Path) -> Database:
    state_dir.mkdir(parents=True, exist_ok=True)
    return Database.open(state_dir / "state.db")


def _row(database: Database, table: str, pk_col: str, pk_val: str) -> dict | None:
    row = database.execute(
        f"SELECT * FROM {table} WHERE {pk_col} = ?", (pk_val,)
    ).fetchone()
    return None if row is None else dict(row)


def _seed_admitted_issue(
    database: Database,
    *,
    issue_id: str,
    project_key: str = "demo",
    state: str = "in_development",
    dependency_ready: int = 1,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues(issue_id, project_key, priority, "
            "state, instruction_id, dependency_ready, overlap_risk, "
            "admitted_at, updated_at) VALUES "
            "(?, ?, 3, ?, ?, ?, 0, ?, ?)",
            (
                issue_id,
                project_key,
                state,
                f"instr-{issue_id}",
                dependency_ready,
                STAMP,
                STAMP,
            ),
        )


def _seed_live_seat(
    database: Database,
    *,
    cell_id: str,
    session_id: str,
    issue_id: str,
    project_key: str = "demo",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at, lane_role) "
            "VALUES (?, ?, 'active', 'max-a', ?, ?, ?, 'development')",
            (cell_id, project_key, session_id, STAMP, STAMP),
        )
        connection.execute(
            "INSERT INTO work_claims(claim_id, project_key, issue_id, "
            "cell_id, role, state, opened_at, updated_at) VALUES "
            "(?, ?, ?, ?, 'development', 'active', ?, ?)",
            (f"claim-{cell_id}", project_key, issue_id, cell_id, STAMP, STAMP),
        )


def _seed_worktree_lease(
    database: Database, *, lease_id: str, issue_id: str, project_key: str = "demo"
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worktree_leases(lease_id, project_key, issue_id, "
            "repo_path, path, branch, remote, state, acquired_at, "
            "updated_at) VALUES (?, ?, ?, '/repo', '/work', 'feature/x', "
            "'origin', 'active', ?, ?)",
            (lease_id, project_key, issue_id, STAMP, STAMP),
        )


def _seed_checkpoint_safety(
    database: Database, *, cell_id: str, session_id: str
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO checkpoint_safety(cell_id, session_id, state, "
            "boundary_kind, evidence_id, recorded_at) VALUES "
            "(?, ?, 'safe', 'checkpoint', 'evidence-1', ?)",
            (cell_id, session_id, STAMP),
        )


def _seed_child(
    database: Database, *, session_id: str, child_id: str, state: str = "started"
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, state, "
            "started_at) VALUES (?, ?, ?, ?)",
            (session_id, child_id, state, STAMP),
        )


def _seed_review(
    database: Database,
    *,
    review_id: str,
    issue_id: str,
    state: str = "submitted",
    project_key: str = "demo",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviews(review_id, project_key, issue_id, "
            "event_id, repository, branch, pr_number, reviewed_sha, "
            "state, created_at, updated_at) VALUES (?, ?, ?, 'evt-1', "
            "'org/repo', 'feature/x', 1, 'sha1', ?, ?, ?)",
            (review_id, project_key, issue_id, state, STAMP, STAMP),
        )


def _seed_correction(
    database: Database,
    *,
    correction_id: str,
    issue_id: str,
    state: str = "pending",
    project_key: str = "demo",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_corrections(correction_id, project_key, "
            "issue_id, source, repository, branch, pr_number, "
            "reviewed_sha, packets_json, state, created_at) VALUES "
            "(?, ?, ?, 'reviewer', 'org/repo', 'feature/x', 1, 'sha1', "
            "'[]', ?, ?)",
            (correction_id, project_key, issue_id, state, STAMP),
        )


def _seed_settlement(
    database: Database,
    *,
    settlement_id: str,
    issue_id: str,
    state: str = "merging",
    project_key: str = "demo",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO merge_settlements(settlement_id, project_key, "
            "issue_id, event_id, repository, branch, pr_number, "
            "base_sha, candidate_sha, thread_id, thread_generation, "
            "manifest_version, path, state, created_at, updated_at) "
            "VALUES (?, ?, ?, 'evt-1', 'org/repo', 'feature/x', 1, "
            "'base1', 'cand1', 'thread-1', 1, 1, 'guarded', ?, ?, ?)",
            (settlement_id, project_key, issue_id, state, STAMP, STAMP),
        )


def _seed_external_effect(
    database: Database,
    *,
    effect_id: str,
    adapter: str = "linear",
    operation: str = "update_status",
    state: str = "pending",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO external_effects(effect_id, adapter, operation, "
            "target, state, request_json, created_at, updated_at) VALUES "
            "(?, ?, ?, 'ENG-1', ?, '{}', ?, ?)",
            (effect_id, adapter, operation, state, STAMP, STAMP),
        )


async def _run_daemon_and_collect_dispatches(
    database: Database, issue_id: str
) -> list[str]:
    """The exact ``test_cli.py`` daemon scaffolding: a ``FakeService``
    that plans one executable dispatch action, driven through the real
    ``_run_daemon`` wrapper the daemon and Stop-hook idle path share.
    The wrapper -- not a real ``ProjectCellService`` turn -- is what
    INFRA-330 gates, so this proves the gate, not a full lead launch."""

    dispatched: list[str] = []

    async def dispatch(dispatched_issue_id: str) -> object:
        dispatched.append(dispatched_issue_id)
        return None

    service = FakeService(
        actions=(
            PlannedAction(
                kind="dispatch",
                project_key="demo",
                issue_id=issue_id,
                reason="ready",
                execute=True,
                evidence={},
            ),
        ),
    )
    await _run_daemon(
        service, once=True, interval=60, database=database, dispatch=dispatch
    )
    return dispatched


# --- a. wind-down during implementation -------------------------------


def test_wind_down_during_implementation_reports_exact_items_and_touches_nothing(
    configured_repo: tuple[Path, Path],
) -> None:
    _repo_root, state_dir = configured_repo
    database = _open(state_dir)
    try:
        _seed_admitted_issue(database, issue_id="ENG-1", state="in_development")
        _seed_live_seat(
            database, cell_id="cell-1", session_id="session-1", issue_id="ENG-1"
        )
        # Dirty: no checkpoint_safety recorded for this seat.
        _seed_worktree_lease(database, lease_id="wt-1", issue_id="ENG-1")
        _seed_child(database, session_id="session-1", child_id="child-1")
        _seed_review(database, review_id="review-1", issue_id="ENG-1")
        _seed_correction(database, correction_id="correction-1", issue_id="ENG-1")
        _seed_settlement(database, settlement_id="settlement-1", issue_id="ENG-1")

        before_claim = _row(database, "work_claims", "claim_id", "claim-cell-1")
        before_lease = _row(database, "worktree_leases", "lease_id", "wt-1")
        before_review = _row(database, "reviews", "review_id", "review-1")
        before_correction = _row(
            database, "lead_corrections", "correction_id", "correction-1"
        )
        before_intent = issue_intent(
            database._connection,
            project_key="demo",
            issue_id="ENG-1",
            session_id="session-1",
        )
        project_cells_before = int(
            database.scalar("SELECT count(*) FROM project_cells")
        )
    finally:
        database.close()

    result = invoke(
        [
            *base_arguments(configured_repo),
            "system-wind-down",
            "--reason",
            "operator maintenance window",
            "--json",
        ]
    )
    # The merging settlement alone forces "blocked" -- an honest
    # receipt, not a fabricated "winding_down" progress report.
    assert result.exit_code == 2
    payload = json.loads(result.stdout)
    assert payload["intent"] == "off"
    assert payload["phase"] == "blocked"
    got = {(item["kind"], item["identity"]) for item in payload["remaining"]}
    assert got == {
        ("child", "child-1"),
        ("worktree", "wt-1"),
        ("review", "review-1"),
        ("settlement", "settlement-1"),
    }

    database = _open(state_dir)
    try:
        assert _row(database, "work_claims", "claim_id", "claim-cell-1") == (
            before_claim
        )
        assert _row(database, "worktree_leases", "lease_id", "wt-1") == before_lease
        assert _row(database, "reviews", "review_id", "review-1") == before_review
        assert (
            _row(database, "lead_corrections", "correction_id", "correction-1")
            == before_correction
        )
        after_intent = issue_intent(
            database._connection,
            project_key="demo",
            issue_id="ENG-1",
            session_id="session-1",
        )
        assert after_intent == before_intent
        assert (
            int(database.scalar("SELECT count(*) FROM project_cells"))
            == project_cells_before
        )
        assert (
            int(
                database.scalar(
                    "SELECT count(*) FROM events WHERE event_type = 'issue.started'"
                )
            )
            == 0
        )
    finally:
        database.close()


# --- b. truthful receipt -----------------------------------------------


def test_truthful_receipt_only_when_the_inventory_genuinely_empties(
    configured_repo: tuple[Path, Path],
) -> None:
    _repo_root, state_dir = configured_repo
    database = _open(state_dir)
    try:
        _seed_admitted_issue(database, issue_id="ENG-2", state="in_development")
        _seed_live_seat(
            database, cell_id="cell-2", session_id="session-2", issue_id="ENG-2"
        )
        _seed_worktree_lease(database, lease_id="wt-2", issue_id="ENG-2")
        _seed_child(database, session_id="session-2", child_id="child-2")
        _seed_review(database, review_id="review-2", issue_id="ENG-2")
        _seed_correction(database, correction_id="correction-2", issue_id="ENG-2")
        _seed_settlement(database, settlement_id="settlement-2", issue_id="ENG-2")
    finally:
        database.close()

    args = [*base_arguments(configured_repo), "system-wind-down", "--reason", "m"]

    first = invoke([*args, "--json"])
    assert first.exit_code == 2
    first_payload = json.loads(first.stdout)
    assert first_payload["phase"] == "blocked"
    assert len(first_payload["remaining"]) == 4

    # Settle the child; everything else still stands in the way.
    database = _open(state_dir)
    try:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE lead_children SET state = 'completed', "
                "completed_at = ? WHERE child_id = 'child-2'",
                (STAMP,),
            )
    finally:
        database.close()
    step = json.loads(invoke([*args, "--json"]).stdout)
    assert step["phase"] == "blocked"
    assert {item["kind"] for item in step["remaining"]} == {
        "worktree",
        "review",
        "settlement",
    }

    # Checkpoint the dirty worktree.
    database = _open(state_dir)
    try:
        _seed_checkpoint_safety(database, cell_id="cell-2", session_id="session-2")
    finally:
        database.close()
    step = json.loads(invoke([*args, "--json"]).stdout)
    assert step["phase"] == "blocked"
    assert {item["kind"] for item in step["remaining"]} == {
        "review",
        "settlement",
    }

    # Finish the review and settle the merge; queued corrections stay saved.
    database = _open(state_dir)
    try:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE reviews SET state = 'merged' WHERE review_id = 'review-2'"
            )
    finally:
        database.close()
    step = json.loads(invoke([*args, "--json"]).stdout)
    assert step["phase"] == "blocked"
    assert [item["kind"] for item in step["remaining"]] == ["settlement"]

    database = _open(state_dir)
    try:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE merge_settlements SET state = 'settled' "
                "WHERE settlement_id = 'settlement-2'"
            )
    finally:
        database.close()

    final = invoke([*args, "--json"])
    assert final.exit_code == 0
    final_payload = json.loads(final.stdout)
    assert final_payload["phase"] == "off"
    assert final_payload["remaining"] == []
    assert final_payload["receipt"]["remaining"] == []
    assert final_payload["settled_at"] is not None


# --- c. daemon restart while off ----------------------------------------


@pytest.mark.asyncio
async def test_daemon_restart_while_off_stays_inspection_only(
    configured_repo: tuple[Path, Path],
) -> None:
    _repo_root, state_dir = configured_repo
    database = _open(state_dir)
    try:
        _seed_admitted_issue(database, issue_id="ENG-3", state="queued")
        _seed_live_seat(
            database, cell_id="cell-3", session_id="session-3", issue_id="ENG-3"
        )
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO resource_samples(sample_id, sampled_at, "
                "pressure, available_memory_bytes, total_memory_bytes, "
                "swap_used_bytes, load_one, logical_cpus, disk_json, "
                "managed_rss_bytes) VALUES ('s', ?, 'green', 1, 2, 0, "
                "0.1, 1, '{}', 1)",
                (STAMP,),
            )
        events = EventStore(database)
        request_wind_down(
            database, events=events, actor="operator", reason="host maintenance"
        )
        settled = advance_wind_down(database, events=events)
        assert settled.phase == "off"
        project_cells_before = int(
            database.scalar("SELECT count(*) FROM project_cells")
        )

        dispatched: list[str] = []

        async def dispatch(issue_id: str) -> object:
            dispatched.append(issue_id)
            return None

        service = FakeService(
            actions=(
                PlannedAction(
                    kind="dispatch",
                    project_key="demo",
                    issue_id="ENG-3",
                    reason="ready",
                    execute=True,
                    evidence={},
                ),
            ),
        )

        from hermes_orchestrator.channel_hub import ChannelCapabilities, ChannelHub

        with tempfile.TemporaryDirectory() as short:
            socket_path = Path(short) / "hub.sock"
            hub = ChannelHub(
                database=database,
                bindings=CmuxSurfaceBindings(database=database, events=events),
                capabilities=ChannelCapabilities(
                    database=database, state_dir=state_dir
                ),
                socket_path=socket_path,
            )
            await _run_daemon(
                service,
                once=True,
                interval=60,
                database=database,
                dispatch=dispatch,
                channel_hub=hub,
            )
            # Inspection-only still opens (and closes) the hub.
            assert service.ticks == 1
            assert not socket_path.exists()

        assert dispatched == []
        assert (
            int(
                database.scalar(
                    "SELECT count(*) FROM events "
                    "WHERE event_type = 'system.inspection_only'"
                )
            )
            == 1
        )
        assert (
            int(
                database.scalar(
                    "SELECT count(*) FROM events WHERE event_type = 'issue.started'"
                )
            )
            == 0
        )
        assert (
            int(database.scalar("SELECT count(*) FROM project_cells"))
            == project_cells_before
        )

        # work-context (the same summary the CLI's own handler embeds)
        # also shows the durable phase, composed against this seat.
        context = work_context(database, "session-3", cell_id="cell-3")
        assert context is not None
        assert context["system"]["phase"] == "off"
        assert context["system"]["execution_allowed"] is False
    finally:
        database.close()

    status = invoke([*base_arguments(configured_repo), "status", "--json"])
    assert status.exit_code == 0
    assert json.loads(status.stdout)["system"]["phase"] == "off"


# --- d. explicit resume --------------------------------------------------


@pytest.mark.asyncio
async def test_explicit_resume_blocks_then_the_same_queued_issue_dispatches(
    configured_repo: tuple[Path, Path],
) -> None:
    _repo_root, state_dir = configured_repo
    database = _open(state_dir)
    try:
        _seed_admitted_issue(database, issue_id="ENG-4", state="queued")
        events = EventStore(database)
        request_wind_down(
            database, events=events, actor="operator", reason="maintenance"
        )
        off_state = advance_wind_down(database, events=events)
        assert off_state.phase == "off"
        _seed_external_effect(database, effect_id="effect-4", state="pending")
    finally:
        database.close()

    blocked = invoke(
        [
            *base_arguments(configured_repo),
            "system-resume",
            "--reason",
            "reopen",
            "--json",
        ]
    )
    assert blocked.exit_code == 2
    blocked_payload = json.loads(blocked.stdout)
    assert blocked_payload["phase"] == "resuming"
    assert [item["identity"] for item in blocked_payload["remaining"]] == ["effect-4"]

    # Confirm nothing dispatches while still resuming, despite a
    # queued, dependency-ready issue and a plan that would dispatch it.
    database = _open(state_dir)
    try:
        dispatched_while_resuming = await _run_daemon_and_collect_dispatches(
            database, "ENG-4"
        )
    finally:
        database.close()
    assert dispatched_while_resuming == []

    database = _open(state_dir)
    try:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE external_effects SET state = 'completed' "
                "WHERE effect_id = 'effect-4'"
            )
    finally:
        database.close()

    reopened = invoke(
        [
            *base_arguments(configured_repo),
            "system-resume",
            "--reason",
            "reopen",
            "--json",
        ]
    )
    assert reopened.exit_code == 0
    assert json.loads(reopened.stdout)["phase"] == "on"

    # The SAME queued issue now dispatches through the ordinary path --
    # exactly once, not duplicated by having been held.
    database = _open(state_dir)
    try:
        dispatched_after_resume = await _run_daemon_and_collect_dispatches(
            database, "ENG-4"
        )
        again = await _run_daemon_and_collect_dispatches(database, "ENG-4")
    finally:
        database.close()
    assert dispatched_after_resume == ["ENG-4"]
    # A further tick keeps offering it (the fake plan is static; the
    # composed dispatch wrapper itself is what INFRA-330 gates, and it
    # is transparent once "on" -- deduping a repeatedly-planned action
    # is QueueService/ProjectCellService's own, separately-proven
    # contract, not this gate's).
    assert again == ["ENG-4"]


# --- e. repeated cycles and crash at every boundary ----------------------


def test_repeated_cycles_survive_a_database_reopen_at_every_boundary(
    configured_repo: tuple[Path, Path],
) -> None:
    _repo_root, state_dir = configured_repo

    def _cycle(reason_suffix: str) -> None:
        database = _open(state_dir)
        events = EventStore(database)
        request_wind_down(
            database, events=events, actor="operator", reason=f"off {reason_suffix}"
        )
        database.close()

        database = _open(state_dir)
        events = EventStore(database)
        off_state = advance_wind_down(database, events=events)
        assert off_state.phase == "off"
        database.close()

        database = _open(state_dir)
        events = EventStore(database)
        request_resume(
            database, events=events, actor="operator", reason=f"on {reason_suffix}"
        )
        database.close()

        database = _open(state_dir)
        events = EventStore(database)
        on_state = complete_resume(database, events=events)
        assert on_state.phase == "on"
        database.close()

    _cycle("cycle-1")
    _cycle("cycle-2")
    _cycle("cycle-3")

    # One final off, also surviving a reopen, to end in a durable "off".
    database = _open(state_dir)
    events = EventStore(database)
    request_wind_down(database, events=events, actor="operator", reason="final off")
    database.close()

    database = _open(state_dir)
    events = EventStore(database)
    final = advance_wind_down(database, events=events)
    assert final.phase == "off"
    database.close()

    database = _open(state_dir)
    try:
        sequences = [
            int(row["sequence"])
            for row in database.execute(
                "SELECT sequence FROM events WHERE event_type LIKE 'system.%' "
                "ORDER BY sequence"
            ).fetchall()
        ]
        assert sequences == sorted(sequences)
        assert len(sequences) == len(set(sequences))
        assert len(sequences) >= 3 * 2 + 2  # >= 3 full cycles + final off
        final_state = current_system_state(database._connection)
        assert final_state.intent == "off"
        assert final_state.phase == "off"
    finally:
        database.close()


# --- f. newer human instructions and pauses win --------------------------


def test_newer_human_instructions_and_pauses_win_across_resume(
    configured_repo: tuple[Path, Path],
) -> None:
    _repo_root, state_dir = configured_repo
    database = _open(state_dir)
    events = EventStore(database)
    try:
        # A durable pause on an UNRELATED project, isolating this proof
        # from the work-ready staleness proof below.
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_pauses(project_key, reason, actor, "
                "paused_at) VALUES ('other-project', 'operator hold', "
                "'operator', ?)",
                (STAMP,),
            )
        _seed_live_seat(
            database, cell_id="cell-5", session_id="session-5", issue_id="ENG-5"
        )
        control = ControlOperations(database, events=events)
        control.record(
            kind=LEAD_INPUT_RECEIVED_KIND,
            project_key="demo",
            cell_id="cell-5",
            session_id="session-5",
            result={"prompt": "please hold for review"},
        )
        # A SEPARATE project/seat/session from the one carrying the
        # unreconciled native input above -- otherwise that input alone
        # would hold this wake and the staleness path below would
        # never be reached, entangling the two proofs (and the
        # development lane allows only one live cell per project).
        _seed_live_seat(
            database,
            cell_id="cell-6",
            session_id="session-6",
            issue_id="ENG-9",
            project_key="demo-2",
        )
        _seed_admitted_issue(
            database, issue_id="ENG-9", state="in_development", project_key="demo-2"
        )
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_terminal_wakes(wake_id, schema_version, "
                "project_key, issue_id, cell_id, session_id, "
                "profile_alias, turn_key, kind, reason, state, "
                "created_at, intent_revision) VALUES ('wake-1', 1, "
                "'demo-2', 'ENG-9', 'cell-6', 'session-6', 'max-a', "
                "'work-ready:ENG-9#old', 'work_ready', 'replenish', "
                "'pending', ?, 'stale-revision-xyz')",
                (STAMP,),
            )

        request_wind_down(
            database, events=events, actor="operator", reason="maintenance"
        )
        off_state = advance_wind_down(database, events=events)
        assert off_state.phase == "off"
        request_resume(database, events=events, actor="operator", reason="reopen")
        on_state = complete_resume(database, events=events)
        assert on_state.phase == "on"
    finally:
        database.close()

    database = _open(state_dir)
    events = EventStore(database)
    try:
        # complete_resume wrote nothing to project_pauses or the native
        # input's own control_operations row -- both still hold.
        assert project_is_paused(database._connection, "other-project") is True
        assert unreconciled_inputs(database._connection, "session-5") != ()

        with database.transaction() as connection:
            admission = admit_continuation(
                connection,
                events=events,
                kind=WORK_READY,
                packet_id="wake-1",
                project_key="demo-2",
                cell_id="cell-6",
                session_id="session-6",
            )
        assert admission.outcome != "deliver"
        wake_row = database.execute(
            "SELECT state FROM lead_terminal_wakes WHERE wake_id = 'wake-1'"
        ).fetchone()
        assert str(wake_row["state"]) == "superseded"
    finally:
        database.close()


# --- g. no recovery loop respawns a stopped seat --------------------------


@pytest.mark.asyncio
async def test_no_recovery_loop_respawns_a_stopped_seat(tmp_path: Path) -> None:
    database = Database.open(tmp_path / "state.db")
    events = EventStore(database)
    try:
        bindings = CmuxSurfaceBindings(database=database, events=events)

        # Half 1: the dead-lead sweep keeps retiring a provably dead
        # seat -- and ONLY retiring, never seating/binding/launching a
        # replacement -- while the system is durably held off.
        seed_cmux_demo_cell(database)
        cmux_control = ControlOperations(database, events=events)
        dead_binding = bind_demo_lead(bindings)
        cmux_port = CmuxFakePort()

        request_wind_down(
            database, events=events, actor="operator", reason="host maintenance"
        )

        retired = await _dead_lead_sweep(
            database, bindings, cmux_port, control=cmux_control, worker_alive=False
        ).tick()
        assert retired == (dead_binding.binding_id,)
        assert bindings.active_lead("cell-demo") is None
        assert cmux_control_kinds(database) == ["lead.dead_worker_retired"]
        assert cmux_port.created == []
        assert cmux_port.resumes == []

        # Half 2: a SEPARATE, still-live but stalled seat -- the
        # explicit one-shot restart-stalled-lead path also refuses,
        # zero-write on the launch side, under the same durable hold.
        stalled_ref = CmuxSurfaceRef(
            workspace_uuid="66666666-6666-4666-8666-666666666666",
            surface_uuid="66666666-6666-4666-8666-777777777777",
        )
        # The default session (matching ``make_restart_operation``'s
        # default stored resume command) is reused on this SECOND,
        # distinct cell -- the first binding on it was already retired
        # above, freeing it.
        bind_stalled_lead(
            bindings,
            cell_id="cell-stalled",
            ref=stalled_ref,
        )
        restart_port = RestartFakePort()
        operation = make_restart_operation(database, bindings, restart_port)

        with pytest.raises(RestartRefused) as excinfo:
            await operation.run("cell-stalled", wait_seconds=0)
        assert excinfo.value.reason == "system_held"
        assert restart_port.respawn_calls == []

        # The gate lifts once the operator explicitly resumes -- proven
        # against the ONE predicate every such path consults, not a
        # re-run of the whole respawn machinery (already proven by
        # tests/test_lead_restart.py's own suite).
        request_resume(database, events=events, actor="operator", reason="reopen")
        complete_resume(database, events=events)
        assert execution_allowed(database._connection) is True
    finally:
        database.close()


# --- h. no external effect duplicated across the cycle --------------------


def test_no_external_effect_is_duplicated_across_the_cycle(
    configured_repo: tuple[Path, Path],
) -> None:
    _repo_root, state_dir = configured_repo
    database = _open(state_dir)
    try:
        _seed_external_effect(database, effect_id="linear-effect-1", state="pending")
        before_count = int(database.scalar("SELECT count(*) FROM external_effects"))
    finally:
        database.close()
    assert before_count == 1

    args = [*base_arguments(configured_repo)]
    blocked = invoke([*args, "system-wind-down", "--reason", "maintenance", "--json"])
    assert blocked.exit_code == 2
    assert json.loads(blocked.stdout)["phase"] == "blocked"

    database = _open(state_dir)
    try:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE external_effects SET state = 'completed' "
                "WHERE effect_id = 'linear-effect-1'"
            )
        assert int(database.scalar("SELECT count(*) FROM external_effects")) == 1
    finally:
        database.close()

    settled = invoke([*args, "system-wind-down", "--reason", "maintenance", "--json"])
    assert settled.exit_code == 0
    assert json.loads(settled.stdout)["phase"] == "off"

    resumed = invoke([*args, "system-resume", "--reason", "reopen", "--json"])
    assert resumed.exit_code == 0
    assert json.loads(resumed.stdout)["phase"] == "on"

    database = _open(state_dir)
    try:
        final_count = int(database.scalar("SELECT count(*) FROM external_effects"))
    finally:
        database.close()
    assert final_count == 1
