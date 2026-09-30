"""CLI child-start gate tests (INFRA-274 correction packet 5).

The Reviewer's finding: the production ``issue_resolver`` collaborator
(:func:`~hermes_orchestrator.lead_children.session_issue_resolver`) was
proven wired into ``LeadChildTracker`` in isolation, but the ACTUAL
child-start hook path -- ``cli.py``'s ``_child_event`` -- built its own
tracker without it, so a real ``child-start`` invocation could still
start a child for a session whose one live assignment names a
terminal (Done) parent issue. The lead has since wired
``issue_resolver=session_issue_resolver(database)`` into that tracker
construction (``cli.py`` is otherwise off limits here). These tests
prove the fix through the PUBLIC entry point -- ``cli.main`` -- rather
than by constructing a ``LeadChildTracker`` directly, mirroring how
``tests/test_cli.py`` invokes ``main([...])`` via its ``invoke``/
``base_arguments`` helpers and how its own child-start tests seed
``project_cells`` and ``lead_assignments`` and pass ``--session``/
``--child``.

``_child_event`` wraps its entire body in ``with suppress(Exception)``
and always returns 0 -- a hook must never break its lead. A refused
start is therefore NOT observable as a distinct CLI exit code or
stderr line (both a start and a refusal exit 0 with empty stdout and
stderr); the durable ``lead_child.start_refused`` event (and the
absence of a ``started`` ``lead_children`` row) is the only proof the
gate actually ran, so that is what every test here asserts.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from tests.test_cli import invoke

NOW = datetime(2026, 9, 8, 12, tzinfo=UTC)
SESSION = "abcdefab-1111-4111-8111-111111111111"
PROJECT_KEY = "demo"
CELL_ID = "cell-gate-demo"


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "state"
    directory.mkdir()
    return directory


def base_arguments(state_dir: Path) -> list[str]:
    return ["--state-dir", str(state_dir)]


def seed_active_cell(
    state_dir: Path, *, session_id: str = SESSION, cell_id: str = CELL_ID
) -> None:
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_cells("
                "cell_id, project_key, state, profile_alias, session_id, "
                "created_at, updated_at) VALUES (?, ?, 'active', 'max-c', "
                "?, ?, ?)",
                (cell_id, PROJECT_KEY, session_id, NOW.isoformat(), NOW.isoformat()),
            )
    finally:
        database.close()


def seed_admitted_issue(
    state_dir: Path, *, issue_id: str, state: str
) -> None:
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO admitted_issues("
                "issue_id, project_key, priority, state, admitted_at, "
                "updated_at) VALUES (?, ?, 1, ?, ?, ?)",
                (issue_id, PROJECT_KEY, state, NOW.isoformat(), NOW.isoformat()),
            )
    finally:
        database.close()


def seed_one_live_assignment(
    state_dir: Path,
    *,
    assignment_id: str,
    issue_id: str,
    session_id: str = SESSION,
    cell_id: str = CELL_ID,
    state: str = "published",
) -> None:
    """The exact shape ``session_issue_resolver`` reads: a session is
    only ever gated to an issue when it holds precisely one live
    (``published`` or ``acknowledged``) ``lead_assignments`` row."""

    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO lead_assignments("
                "assignment_id, schema_version, project_key, issue_id, "
                "cell_id, session_id, profile_alias, instruction_id, "
                "queue_transition, state, created_at, updated_at) "
                "VALUES (?, 1, ?, ?, ?, ?, 'max-a', 'instr', "
                "'queued->in_development', ?, ?, ?)",
                (
                    assignment_id,
                    PROJECT_KEY,
                    issue_id,
                    cell_id,
                    session_id,
                    state,
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )
    finally:
        database.close()


def lead_children_row(
    state_dir: Path, *, session_id: str = SESSION, child_id: str
) -> tuple[str, ...] | None:
    database = Database.open(state_dir / "state.db")
    try:
        row = database.execute(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = ?",
            (session_id, child_id),
        ).fetchone()
        return None if row is None else (str(row["state"]),)
    finally:
        database.close()


def start_refused_events(state_dir: Path) -> list[dict[str, object]]:
    database = Database.open(state_dir / "state.db")
    try:
        store = EventStore(database)
        return [
            record.payload
            for record in store.list_after(0)
            if record.event_type == "lead_child.start_refused"
        ]
    finally:
        database.close()


def test_child_start_refuses_for_a_done_parent_through_the_public_entry_point(
    state_dir: Path,
) -> None:
    """An active cell and exactly one live assignment naming a Done
    parent: ``child-start`` exits 0 (a hook never breaks its lead) but
    records no started ``lead_children`` row, and the refusal is
    durably visible as a ``lead_child.start_refused`` event with
    reason ``scope_required``."""

    seed_active_cell(state_dir)
    seed_admitted_issue(state_dir, issue_id="INFRA-274-done", state="done")
    seed_one_live_assignment(
        state_dir, assignment_id="assign-done", issue_id="INFRA-274-done"
    )

    result = invoke(
        [
            *base_arguments(state_dir),
            "child-start",
            "--session",
            SESSION,
            "--child",
            "agent-refused",
        ]
    )

    assert result.exit_code == 0
    assert result.stdout == ""
    assert result.stderr == ""
    assert lead_children_row(state_dir, child_id="agent-refused") is None

    events = start_refused_events(state_dir)
    assert len(events) == 1
    assert events[0]["reason"] == "scope_required"
    assert events[0]["session_id"] == SESSION
    assert events[0]["child_id"] == "agent-refused"
    assert events[0]["project_key"] == PROJECT_KEY
    assert events[0]["issue_id"] == "INFRA-274-done"


def test_child_start_admits_for_an_active_parent_through_the_public_entry_point(
    state_dir: Path,
) -> None:
    """The positive counterpart: an active (non-terminal) parent issue
    behind the session's one live assignment lets the same public
    entry point start the child, with no refusal event at all."""

    seed_active_cell(state_dir)
    seed_admitted_issue(
        state_dir, issue_id="INFRA-274-active", state="in_development"
    )
    seed_one_live_assignment(
        state_dir, assignment_id="assign-active", issue_id="INFRA-274-active"
    )

    result = invoke(
        [
            *base_arguments(state_dir),
            "child-start",
            "--session",
            SESSION,
            "--child",
            "agent-started",
        ]
    )

    assert result.exit_code == 0
    assert result.stdout == ""
    assert result.stderr == ""
    assert lead_children_row(state_dir, child_id="agent-started") == ("started",)
    assert start_refused_events(state_dir) == []


def test_duplicate_start_and_stop_stay_idempotent_through_the_public_entry_point(
    state_dir: Path,
) -> None:
    """Retaining positive coverage per the correction, updated for
    correction d1dc74cc (identity-exact start, no ``tool_use_id`` on
    the live SubagentStop payload): with no piped hook payload at all
    (no ``agent_transcript_path``, so no ``spawn_tool_use_id`` evidence
    of a NEW invocation either time), a duplicate ``child-start`` for
    the same child is an IDENTICAL REPLAY -- no ghost, no second
    execution, one ``lead_child.start_replayed`` event. The first
    ``child-stop`` then settles the one open execution normally; the
    second is a replayed stop (no open execution, nothing to absorb)
    and writes nothing -- through the SAME public entry point, with an
    active parent so nothing is gate-refused."""

    seed_active_cell(state_dir)
    seed_admitted_issue(
        state_dir, issue_id="INFRA-274-idempotent", state="in_development"
    )
    seed_one_live_assignment(
        state_dir, assignment_id="assign-idempotent", issue_id="INFRA-274-idempotent"
    )
    base = [
        *base_arguments(state_dir),
        "child-start",
        "--session",
        SESSION,
        "--child",
        "agent-dup",
    ]
    stop_base = [
        *base_arguments(state_dir),
        "child-stop",
        "--session",
        SESSION,
        "--child",
        "agent-dup",
    ]

    first_start = invoke(base)
    second_start = invoke(base)

    assert first_start.exit_code == 0
    assert second_start.exit_code == 0
    database = Database.open(state_dir / "state.db")
    try:
        rows = {
            int(row["execution"]): (str(row["state"]), int(row["stop_observed"]))
            for row in database.execute(
                "SELECT execution, state, stop_observed FROM lead_children "
                "WHERE session_id = ? AND child_id = 'agent-dup'",
                (SESSION,),
            ).fetchall()
        }
    finally:
        database.close()
    assert rows == {1: ("started", 1)}

    first_stop = invoke(stop_base)
    second_stop = invoke(stop_base)

    assert first_stop.exit_code == 0
    assert second_stop.exit_code == 0
    database = Database.open(state_dir / "state.db")
    try:
        final_rows = {
            int(row["execution"]): (
                str(row["state"]),
                int(row["stop_observed"]),
            )
            for row in database.execute(
                "SELECT execution, state, stop_observed FROM lead_children "
                "WHERE session_id = ? AND child_id = 'agent-dup'",
                (SESSION,),
            ).fetchall()
        }
    finally:
        database.close()
    assert final_rows == {1: ("completed", 1)}
    assert start_refused_events(state_dir) == []
