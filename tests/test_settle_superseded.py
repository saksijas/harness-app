"""INFRA-570: ``settle <issue> --superseded-by <issue>`` settles a folded
or superseded issue while its project has an ACTIVE project cell.

Every test drives the real CLI (``cli.main``) against a migrated state
database with an active project cell and distinct ids. The one
competing-mutation test drives ``QueueService.complete``, the exact call
``settle``'s second transaction makes.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.db import Database
from tests.test_cli import base_arguments, invoke

CELL_ID = "cell-demo-7f3a"
SESSION_ID = "session-lead-91c2"
FOLDED = "ENG-379"
ABSORBER = "ENG-560"


def _stamp() -> str:
    return datetime.now(UTC).isoformat()


def _admit(configured_repo: tuple[Path, Path], issue_id: str) -> None:
    result = invoke(
        [
            *base_arguments(configured_repo),
            "queue-add",
            issue_id,
            "--project",
            "demo",
            "--priority",
            "2",
            "--operator-instruction",
            f"chat-{issue_id}",
            "--json",
        ]
    )
    assert result.exit_code == 0, result.output


def _complete(configured_repo: tuple[Path, Path], issue_id: str) -> None:
    result = invoke(
        [
            *base_arguments(configured_repo),
            # INFRA-582 slice 2: ``queue-complete`` is removed (Q7).
            "issue",
            "complete",
            issue_id,
            "--evidence",
            f"https://github.example/pr/{issue_id}",
            "--json",
        ]
    )
    assert result.exit_code == 0, result.output


def _open(configured_repo: tuple[Path, Path]) -> Database:
    return Database.open(configured_repo[1] / "state.db")


def _seed_active_cell(database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at) "
            "VALUES (?, 'demo', 'active', 'max-c', ?, ?, ?)",
            (CELL_ID, SESSION_ID, _stamp(), _stamp()),
        )


def _seed_node(database: Database, *, node_id: str, issue_id: str) -> None:
    """The issue's own (unbound) roadmap node, as import writes it."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO work_nodes(node_id, schema_version, project_key, "
            "kind, issue_id, title, deliverable, authorized, optional, state, "
            "owner_role, claims_json, parked_reason, created_at, updated_at) "
            "VALUES (?, 1, 'demo', 'roadmap', ?, ?, NULL, 1, 0, 'planned', "
            "NULL, '[]', NULL, ?, ?)",
            (node_id, issue_id, f"node {node_id}", _stamp(), _stamp()),
        )


def _seed_assignment(
    database: Database, *, assignment_id: str, issue_id: str, state: str
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_assignments(assignment_id, schema_version, "
            "project_key, issue_id, cell_id, session_id, profile_alias, "
            "instruction_id, queue_transition, state, created_at, updated_at, "
            "acknowledged_at) VALUES (?, 1, 'demo', ?, ?, ?, 'max-c', ?, "
            "'queued->queued', ?, ?, ?, ?)",
            (
                assignment_id,
                issue_id,
                CELL_ID,
                SESSION_ID,
                f"instr-{assignment_id}",
                state,
                _stamp(),
                _stamp(),
                _stamp() if state == "acknowledged" else None,
            ),
        )


def _settle(
    configured_repo: tuple[Path, Path], issue_id: str, superseded_by: str
) -> Any:
    return invoke(
        [
            *base_arguments(configured_repo),
            "settle",
            issue_id,
            "--superseded-by",
            superseded_by,
            "--evidence",
            f"folded into {superseded_by}, merged",
            "--json",
        ]
    )


def _snapshot(database: Database) -> tuple[Any, ...]:
    """Every row a settle could write."""

    def rows(sql: str) -> list[tuple[Any, ...]]:
        return [tuple(row) for row in database.execute(sql).fetchall()]

    return (
        rows("SELECT * FROM events ORDER BY rowid"),
        rows("SELECT * FROM admitted_issues ORDER BY issue_id"),
        rows("SELECT * FROM lead_assignments ORDER BY assignment_id"),
        rows("SELECT * FROM work_nodes ORDER BY node_id"),
        rows("SELECT * FROM work_claims ORDER BY claim_id"),
        rows("SELECT * FROM residual_dispositions ORDER BY rowid"),
    )


@pytest.fixture
def folded(configured_repo: tuple[Path, Path]) -> tuple[Path, Path]:
    """ENG-560 merged and done; ENG-379 (folded into it) still queued with
    its own roadmap node; the project's cell is ACTIVE."""

    _admit(configured_repo, ABSORBER)
    _complete(configured_repo, ABSORBER)
    _admit(configured_repo, FOLDED)
    database = _open(configured_repo)
    try:
        _seed_node(database, node_id="roadmap:eng-379", issue_id=FOLDED)
        _seed_active_cell(database)
    finally:
        database.close()
    return configured_repo


def test_settle_superseded_completes_with_the_cell_active(
    folded: tuple[Path, Path],
) -> None:
    database = _open(folded)
    try:
        events_before = int(database.scalar("SELECT max(rowid) FROM events"))
    finally:
        database.close()

    settled = _settle(folded, FOLDED, ABSORBER)

    assert settled.exit_code == 0, settled.output
    payload = json.loads(settled.stdout)
    assert payload["issue_id"] == FOLDED
    assert payload["state"] == "done"
    database = _open(folded)
    try:
        assert (
            database.scalar(
                "SELECT state FROM work_nodes WHERE node_id = 'roadmap:eng-379'"
            )
            == "done"
        )
        new_events = {
            str(row["event_type"]): json.loads(row["payload_json"])
            for row in database.execute(
                "SELECT event_type, payload_json FROM events WHERE rowid > ?",
                (events_before,),
            ).fetchall()
        }
        assert new_events["issue.completed"]["superseded_by"] == ABSORBER
        # The cell itself is untouched.
        assert (
            database.scalar(
                "SELECT state FROM project_cells WHERE cell_id = ?", (CELL_ID,)
            )
            == "active"
        )
        before_replay = _snapshot(database)
    finally:
        database.close()

    replay = _settle(folded, FOLDED, ABSORBER)

    assert replay.exit_code == 0, replay.output
    assert json.loads(replay.stdout)["state"] == "done"
    database = _open(folded)
    try:
        assert _snapshot(database) == before_replay
    finally:
        database.close()


def test_plain_completion_still_refuses_and_names_the_new_command(
    folded: tuple[Path, Path],
) -> None:
    """The active-cell guard stays for a plain completion; its typed
    refusal now points at ``settle --superseded-by``."""

    database = _open(folded)
    try:
        before = _snapshot(database)
    finally:
        database.close()

    refused = invoke(
        [
            *base_arguments(folded),
            "issue",
            "complete",
            FOLDED,
            "--evidence",
            "folded into ENG-560",
            "--json",
        ]
    )

    assert refused.exit_code == 1
    payload = json.loads(refused.stdout)
    assert payload["refused"] == "issue_in_active_cell"
    assert payload["refusal"]["clear"].endswith(
        f"issue complete {FOLDED} --superseded-by <superseding_issue> --evidence <text>"
    )
    database = _open(folded)
    try:
        assert _snapshot(database) == before
    finally:
        database.close()


def test_completion_dispose_obsolete_points_at_settle_superseded(
    folded: tuple[Path, Path],
) -> None:
    """``completion-dispose ... obsolete`` still records its disposition
    and still cannot complete the parent under an active cell; the
    completion error is now the typed ``issue_in_active_cell`` refusal
    whose clear is ``settle --superseded-by``."""

    database = _open(folded)
    try:
        # Two nodes carrying the issue: ambiguous, so both block.
        _seed_node(database, node_id="roadmap:eng-379-b", issue_id=FOLDED)
    finally:
        database.close()

    disposed = invoke(
        [
            *base_arguments(folded),
            "completion-dispose",
            FOLDED,
            "--project",
            "demo",
            "--disposition",
            "obsolete",
            "--decided-by",
            "operator",
            "--evidence",
            "note=folded into ENG-560",
            "--json",
        ]
    )

    assert disposed.exit_code == 1, disposed.output
    payload = json.loads(disposed.stdout)
    assert payload["refused"] == "issue_in_active_cell"
    assert "--superseded-by" in payload["refusal"]["clear"]

    settled = _settle(folded, FOLDED, ABSORBER)
    assert settled.exit_code == 0, settled.output
    assert json.loads(settled.stdout)["state"] == "done"


def test_settle_superseded_by_an_absorber_still_in_progress(
    folded: tuple[Path, Path],
) -> None:
    """The superseding issue need not be done: folding into work still
    in progress settles the folded issue now."""

    _admit(folded, "ENG-561")

    settled = _settle(folded, FOLDED, "ENG-561")

    assert settled.exit_code == 0, settled.output
    assert json.loads(settled.stdout)["state"] == "done"


@pytest.mark.parametrize("case", ["unknown", "self", "other_project", "residuals"])
def test_settle_superseded_by_invalid_writes_nothing(
    folded: tuple[Path, Path], case: str
) -> None:
    """``superseded_by_invalid`` writes nothing -- not even the obsolete
    disposition settle would otherwise record for a disposable residual
    (the ``residuals`` case: two nodes carrying the issue both block)."""

    superseded_by = {"unknown": "ENG-404", "self": FOLDED}.get(case, "OPS-12")
    database = _open(folded)
    try:
        if case == "other_project":
            with database.transaction() as connection:
                row = connection.execute(
                    "SELECT * FROM admitted_issues WHERE issue_id = ?",
                    (ABSORBER,),
                ).fetchone()
                values = dict(row)
                values.update(
                    issue_id="OPS-12", project_key="ops", instruction_id="chat-OPS-12"
                )
                columns = ", ".join(values)
                marks = ", ".join("?" for _ in values)
                connection.execute(
                    f"INSERT INTO admitted_issues({columns}) VALUES ({marks})",
                    tuple(values.values()),
                )
        if case == "residuals":
            _seed_node(database, node_id="roadmap:eng-379-b", issue_id=FOLDED)
        before = _snapshot(database)
    finally:
        database.close()

    refused = _settle(folded, FOLDED, superseded_by)

    assert refused.exit_code == 1, refused.output
    payload = json.loads(refused.stdout)
    assert payload["refused"] == "superseded_by_invalid"
    assert payload["refusal"]["code"] == "superseded_by_invalid"
    assert payload["superseded_by"] == superseded_by
    database = _open(folded)
    try:
        assert _snapshot(database) == before
    finally:
        database.close()


def test_settle_superseded_still_refuses_a_live_assignment(
    folded: tuple[Path, Path],
) -> None:
    """A live assignment stays live work for settle, flag or not:
    ``residual_not_disposable``, zero writes."""

    database = _open(folded)
    try:
        _seed_assignment(
            database,
            assignment_id="asg-eng379-published",
            issue_id=FOLDED,
            state="published",
        )
        before = _snapshot(database)
    finally:
        database.close()

    refused = _settle(folded, FOLDED, ABSORBER)

    assert refused.exit_code == 1, refused.output
    assert json.loads(refused.stdout)["refused"] == "residual_not_disposable"
    database = _open(folded)
    try:
        assert _snapshot(database) == before
    finally:
        database.close()
