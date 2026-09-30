"""INFRA-331 Sol correction 91985f59 (packet 2 of reviewer packet
91985f59): every supported project-team writer that introduces a Sol
thread identity must refuse atomically while that thread has a pending
``project_decommission`` external effect -- the same transaction-local
fence :meth:`ProjectTeamService.bind_sol` already consulted (INFRA-331
34d01be0) must also be consulted by :meth:`ProjectTeamService.
replace_sol` and by the Fable-rotation copy inside
``_rotate_fable_member`` (which carries a superseded generation's
``sol_thread_id`` forward into a NEW live row -- exactly as much
"introducing" a live team bound to that thread as a fresh bind is).

These tests drive the real fence (``external_effects`` rows written by
``close_external``) and the real ``ProjectTeamService`` writers against
the live schema; nothing about the fence predicate itself is mocked.
"""

# ruff: noqa: F811 -- the ``database`` fixture is imported by name so
# pytest can see it; every test/helper function's same-named parameter
# is that fixture request, not a real redefinition.

from __future__ import annotations

import ast
import asyncio
from pathlib import Path

import pytest

import hermes_orchestrator.project_teams as project_teams
from hermes_orchestrator.db import Database
from hermes_orchestrator.project_teams import (
    REVIEWER_REQUIRED_MODEL,
    REVIEWER_REQUIRED_PROVIDER,
    ProjectTeamService,
    TeamUncertain,
)
from tests.test_project_decommission_external import (
    _Blocking,
    _decommission,
    _FakeChannelLaunch,
    _FakeWorkspaceCloser,
    _replay,
    _retirement_state,
    _seed_ready_channel,
    database,  # noqa: F401
    seed_empty_duo,
)

NOW = "2026-09-14T00:00:00+00:00"


def _seed_live_cell(
    database: Database,
    *,
    project_key: str,
    cell_id: str,
    session_id: str,
    profile_alias: str = "max-r",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at, lane_role) "
            "VALUES (?, ?, 'active', ?, ?, ?, ?, 'development')",
            (cell_id, project_key, profile_alias, session_id, NOW, NOW),
        )


def _rebind_ready_channel_thread(
    database: Database,
    *,
    project_key: str,
    thread_id: str,
    generation: int,
) -> None:
    """Models the reviewer channel itself already having rotated onto a
    new thread (``codex_merger.py``'s business, not this module's) --
    the real precursor to a caller invoking ``replace_sol``. Updates the
    ONE ``reviewer_channels`` row for ``project_key`` in place, since
    ``project_key`` is its primary key."""

    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET thread_id = ?, generation = ?, "
            "updated_at = ? WHERE project_key = ?",
            (thread_id, generation, NOW, project_key),
        )


def _build_ready_team(
    database: Database,
    *,
    project_key: str,
    cell_id: str,
    session_id: str,
    thread_id: str,
    profile_alias: str = "max-r",
) -> ProjectTeamService:
    """A real, fully-bound ready team for ``project_key`` on
    ``thread_id`` -- built through the actual ``reserve``/``bind_fable``/
    ``bind_sol`` writers (never a raw insert), so it is exactly what a
    legitimately-bound live team looks like before any decommission
    fence exists."""

    teams = ProjectTeamService(database)
    _seed_live_cell(
        database,
        project_key=project_key,
        cell_id=cell_id,
        session_id=session_id,
        profile_alias=profile_alias,
    )
    _seed_ready_channel(database, project_key=project_key, thread_id=thread_id)
    team = teams.reserve(
        project_key, repo_path=f"/repo/{project_key}", integration_branch="main"
    )
    team = teams.bind_fable(
        project_key,
        expected_generation=team.generation,
        cell_id=cell_id,
        session_id=session_id,
        profile_alias=profile_alias,
    )
    teams.bind_sol(
        project_key,
        expected_generation=team.generation,
        thread_id=thread_id,
        sol_generation=1,
        model=REVIEWER_REQUIRED_MODEL,
        provider=REVIEWER_REQUIRED_PROVIDER,
    )
    return teams


def _rebind_team_sol_thread_directly(
    database: Database, *, project_key: str, thread_id: str
) -> None:
    """Overwrites the live team's ``sol_thread_id`` directly -- the same
    "behind the fenced writers' backs" shape ``_seed_ready_channel``/
    ``_insert_rebinding`` use elsewhere in this suite -- so a subsequent
    Fable rotation would copy THIS thread forward into a new live
    generation."""

    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_teams SET sol_thread_id = ?, sol_generation = 1, "
            "sol_model = ?, sol_provider = ?, updated_at = ? "
            "WHERE project_key = ? AND state NOT IN ('superseded', 'retired')",
            (
                thread_id,
                REVIEWER_REQUIRED_MODEL,
                REVIEWER_REQUIRED_PROVIDER,
                NOW,
                project_key,
            ),
        )


def _team_row(database: Database, *, project_key: str, generation: int):
    return database.execute(
        "SELECT * FROM project_teams WHERE project_key = ? AND generation = ?",
        (project_key, generation),
    ).fetchone()


# --- replace_sol refuses while the archive is in flight ----------------------


@pytest.mark.asyncio
async def test_replace_sol_is_refused_while_the_archive_is_in_flight(
    database: Database,
) -> None:
    duo = seed_empty_duo(database)
    _decommission(database, duo)

    # "other-reuser" already has a live, ready team bound to some
    # UNRELATED Sol thread before the decommission's fence exists.
    _build_ready_team(
        database,
        project_key="other-reuser",
        cell_id="cell-other-reuser",
        session_id="session-other-reuser",
        thread_id="thread-other-reuser-original",
    )

    blocking = _Blocking()
    first = asyncio.create_task(
        _replay(
            database,
            duo,
            workspace_closer=_FakeWorkspaceCloser(),
            archive_task=blocking,
            channel_launch=_FakeChannelLaunch(),
        )
    )
    await blocking.entered.wait()

    # The archive is in flight: the reviewer channel for "other-reuser"
    # rotates onto the EXACT fenced thread behind the fenced writers'
    # backs, and the supported team rebind still refuses on the
    # resource fence.
    _rebind_ready_channel_thread(
        database, project_key="other-reuser", thread_id=duo.thread_id, generation=2
    )

    teams = ProjectTeamService(database)
    with pytest.raises(TeamUncertain, match="close in flight"):
        teams.replace_sol(
            "other-reuser",
            expected_generation=1,
            thread_id=duo.thread_id,
            sol_generation=2,
            model=REVIEWER_REQUIRED_MODEL,
            provider=REVIEWER_REQUIRED_PROVIDER,
        )

    generation_one = _team_row(database, project_key="other-reuser", generation=1)
    assert generation_one is not None
    assert generation_one["state"] == "ready"
    assert generation_one["sol_thread_id"] == "thread-other-reuser-original"
    assert _team_row(database, project_key="other-reuser", generation=2) is None

    blocking.gate.set()
    outcome = await first
    assert outcome.state == "closed"
    assert _retirement_state(database, duo.project_key) == "archived"


# --- the Fable-rotation copy refuses while the archive is in flight ----------


@pytest.mark.asyncio
async def test_fable_rotation_is_refused_while_its_sol_thread_is_being_archived(
    database: Database,
) -> None:
    duo = seed_empty_duo(database)
    _decommission(database, duo)

    # "other-rotator" is a real, fully-bound ready team bound to some
    # UNRELATED Sol thread before the decommission's fence exists --
    # exactly like ``test_replace_sol_is_refused_...``. Binding it
    # directly onto ``duo.thread_id`` BEFORE the archive starts would
    # make close_external itself see the thread already reused and
    # never invoke the archiver at all (see
    # ``test_sol_task_reused_by_live_team_is_not_archived``), so the
    # rebind onto the fenced thread happens only AFTER the archive is
    # already in flight and its claim already taken.
    _build_ready_team(
        database,
        project_key="other-rotator",
        cell_id="cell-other-rotator-1",
        session_id="session-other-rotator-1",
        thread_id="thread-other-rotator-original",
    )

    blocking = _Blocking()
    first = asyncio.create_task(
        _replay(
            database,
            duo,
            workspace_closer=_FakeWorkspaceCloser(),
            archive_task=blocking,
            channel_launch=_FakeChannelLaunch(),
        )
    )
    await blocking.entered.wait()

    # The archive is in flight: "other-rotator"'s live row is rebound
    # onto the EXACT fenced thread behind the fenced writers' backs (the
    # same shape ``_insert_rebinding``/``_seed_ready_channel`` use
    # elsewhere in this suite), so its next Fable rotation would copy
    # THAT thread forward into a new live generation.
    _rebind_team_sol_thread_directly(
        database, project_key="other-rotator", thread_id=duo.thread_id
    )

    # A new live cell for "other-rotator" to rotate its Fable member
    # onto -- a DIFFERENT cell, so this drives ``_rotate_fable_member``
    # (a supersede + insert), never the same-cell ``refresh_fable_in``
    # path. Only one live development cell may exist per project at a
    # time, so the prior one is released first.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET state = 'released' WHERE cell_id = ?",
            ("cell-other-rotator-1",),
        )
    _seed_live_cell(
        database,
        project_key="other-rotator",
        cell_id="cell-other-rotator-2",
        session_id="session-other-rotator-2",
    )

    teams = ProjectTeamService(database)
    with pytest.raises(TeamUncertain, match="close in flight"):
        teams.rotate_fable(
            "other-rotator",
            expected_generation=1,
            cell_id="cell-other-rotator-2",
            session_id="session-other-rotator-2",
            profile_alias="max-r",
        )

    generation_one = _team_row(database, project_key="other-rotator", generation=1)
    assert generation_one is not None
    assert generation_one["state"] == "ready"
    assert generation_one["fable_cell_id"] == "cell-other-rotator-1"
    assert generation_one["sol_thread_id"] == duo.thread_id
    assert _team_row(database, project_key="other-rotator", generation=2) is None

    blocking.gate.set()
    outcome = await first
    assert outcome.state == "closed"
    assert _retirement_state(database, duo.project_key) == "archived"


# --- every Sol-thread-introducing writer consults the fence -----------------


def test_every_sol_thread_writer_consults_the_fence_on_a_normal_team(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str]] = []
    real = project_teams.refuse_if_external_close_pending

    def _recording(connection, *, kind, ref, what):
        calls.append((kind, ref))
        return real(connection, kind=kind, ref=ref, what=what)

    monkeypatch.setattr(project_teams, "refuse_if_external_close_pending", _recording)

    teams = ProjectTeamService(database)
    _seed_live_cell(
        database,
        project_key="normal",
        cell_id="cell-normal-1",
        session_id="session-normal-1",
    )
    team = teams.reserve("normal", repo_path="/repo/normal", integration_branch="main")
    team = teams.bind_fable(
        "normal",
        expected_generation=team.generation,
        cell_id="cell-normal-1",
        session_id="session-normal-1",
        profile_alias="max-r",
    )
    _seed_ready_channel(database, project_key="normal", thread_id="thread-normal-1")
    team = teams.bind_sol(
        "normal",
        expected_generation=team.generation,
        thread_id="thread-normal-1",
        sol_generation=1,
        model=REVIEWER_REQUIRED_MODEL,
        provider=REVIEWER_REQUIRED_PROVIDER,
    )
    assert ("sol_task", "thread-normal-1") in calls

    calls.clear()
    _rebind_ready_channel_thread(
        database, project_key="normal", thread_id="thread-normal-2", generation=2
    )
    team = teams.replace_sol(
        "normal",
        expected_generation=team.generation,
        thread_id="thread-normal-2",
        sol_generation=2,
        model=REVIEWER_REQUIRED_MODEL,
        provider=REVIEWER_REQUIRED_PROVIDER,
    )
    assert ("sol_task", "thread-normal-2") in calls

    calls.clear()
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET state = 'released' WHERE cell_id = ?",
            ("cell-normal-1",),
        )
    _seed_live_cell(
        database,
        project_key="normal",
        cell_id="cell-normal-2",
        session_id="session-normal-2",
    )
    teams.rotate_fable(
        "normal",
        expected_generation=team.generation,
        cell_id="cell-normal-2",
        session_id="session-normal-2",
        profile_alias="max-r",
    )
    assert ("sol_task", "thread-normal-2") in calls


def test_only_the_known_sol_thread_writers_touch_sol_thread_id() -> None:
    """Static enumeration: a future writer that INSERTs or UPDATEs
    ``project_teams.sol_thread_id`` without going through
    ``_refuse_fenced_sol_thread`` must fail this test."""

    source = Path(project_teams.__file__).read_text()
    tree = ast.parse(source)

    def _body_source(node: ast.FunctionDef) -> str:
        return ast.get_source_segment(source, node) or ""

    introducing: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        body = _body_source(node)
        # INFRA-519: the column is named through ``TeamColumns``, and the
        # full-row INSERT is the shared ``_INSERT_FULL_TEAM`` statement.
        writes_sol_thread_id = (
            "_INSERT_FULL_TEAM" in body
            or "SET {_C.REVIEWER_THREAD_ID}" in body
            or ("INSERT INTO project_teams(" in body and "sol_thread_id" in body)
            or "SET sol_thread_id" in body
        )
        if writes_sol_thread_id:
            introducing[node.name] = body

    # ``reserve``'s INSERT never names sol_thread_id at all -- it is not
    # a Sol-thread-introducing writer, and must not appear here.
    assert "reserve" not in introducing
    # INFRA-393: ``replace_sol`` and ``replace_reviewer_member`` are thin
    # wrappers over the one reviewer-member write path,
    # ``_replace_reviewer_in`` -- which is therefore the fenced writer.
    assert set(introducing) == {
        "bind_sol",
        "_replace_reviewer_in",
        "_rotate_fable_member",
    }
    for name, body in introducing.items():
        assert "_refuse_fenced_sol_thread" in body, (
            f"{name} writes project_teams.sol_thread_id without consulting "
            "the _refuse_fenced_sol_thread fence"
        )
