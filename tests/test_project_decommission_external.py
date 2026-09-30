"""INFRA-331 Sol corrections 6ab9f2ea (packets 2 & 3) and 34d01be0 for
``close_external``.

A decommission receipt is proof of an INTENT recorded at commit time, not
proof that the recorded workspace/task/session is still ours to destroy,
and a claim on a step is proof of an in-flight effect, never authority to
repeat it. These tests drive real rebinding/reuse against the live tables
and the real ownership writers and assert that ``close_external``

* re-proves exact current ownership immediately before each destructive
  call and refuses (uncertain, zero external call) on conflict;
* holds a RESOURCE-scoped fence (a ``pending`` ``external_effects`` row)
  that the supported ownership writers refuse against, so no new owner
  can commit onto a workspace, thread, or session mid-close;
* never lets elapsed time release a claim: a live (or unprovable) owner
  keeps the step untouched, a proven-dead owner's effect is reconciled by
  a positive probe before anything is re-executed, and an unknown outcome
  stays uncertain and fenced;
* writes the receipt settlement and the per-resource transition in ONE
  transaction bound to the exact claim, so a late completion after a
  lost claim writes nothing;
* treats a missing ``channel_launch`` collaborator as an honest uncertain
  step rather than a silent success.
"""

# ruff: noqa: F811 -- the ``database`` fixture is imported by name so
# pytest can see it; every test/helper function's same-named parameter
# is that fixture request, not a real redefinition.

from __future__ import annotations

import asyncio
import json

import pytest

from hermes_orchestrator.cmux import CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import CmuxBindingConflict, CmuxSurfaceBindings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.project_decommission import (
    EXTERNAL_CLAIM_LOST_DETAIL,
    EXTERNAL_FENCE_ADAPTER,
    EXTERNAL_OUTCOME_UNKNOWN_DETAIL,
    ExternalCloseInFlight,
    close_external,
    refuse_if_external_close_pending,
)
from hermes_orchestrator.project_teams import (
    REVIEWER_REQUIRED_MODEL,
    REVIEWER_REQUIRED_PROVIDER,
    ProjectTeamService,
    TeamUncertain,
)
from tests.test_project_decommission import (
    NOW,
    SeededDuo,
    _decommission,
    _event_types,
    database,  # noqa: F401
    seed_empty_duo,
)

ALIVE = lambda pid: True  # noqa: E731 -- the owner process is alive
DEAD = lambda pid: False  # noqa: E731 -- the owner process is proven gone


def _receipt_row(database: Database, project_key: str) -> tuple[str, str]:
    row = database.execute(
        "SELECT decommission_id, external_json FROM project_decommissions "
        "WHERE project_key = ?",
        (project_key,),
    ).fetchone()
    assert row is not None, f"no receipt for {project_key}"
    return str(row["decommission_id"]), str(row["external_json"])


def _external_items(database: Database, project_key: str) -> dict[str, dict]:
    return {
        item["kind"]: item
        for item in json.loads(_receipt_row(database, project_key)[1])
    }


def _decommission_id(database: Database, project_key: str) -> str:
    return str(_receipt_row(database, project_key)[0])


def _details(database: Database, decommission_id: str, event_type: str) -> list[str]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? AND aggregate_id = ? "
        "ORDER BY rowid",
        (event_type, decommission_id),
    ).fetchall()
    return [json.loads(str(row["payload_json"])).get("detail", "") for row in rows]


def _fence_rows(database: Database) -> list[tuple[str, str, bool]]:
    return [
        (
            str(row["target"]),
            str(row["state"]),
            bool(json.loads(str(row["request_json"])).get("in_flight")),
        )
        for row in database.execute(
            "SELECT target, state, request_json FROM external_effects "
            "WHERE adapter = ? ORDER BY target",
            (EXTERNAL_FENCE_ADAPTER,),
        ).fetchall()
    ]


def _binding_state(database: Database, binding_id: str) -> str:
    row = database.execute(
        "SELECT state FROM cmux_surface_bindings WHERE binding_id = ?",
        (binding_id,),
    ).fetchone()
    return str(row["state"])


def _retirement_state(database: Database, project_key: str) -> str:
    row = database.execute(
        "SELECT state FROM sol_task_retirements WHERE project_key = ?",
        (project_key,),
    ).fetchone()
    return str(row["state"])


class _FakeWorkspaceCloser:
    def __init__(self, *, live: set[str] | None = None) -> None:
        self.calls: list[str] = []
        self.live = live

    async def close_workspace(self, workspace_uuid: str) -> None:
        self.calls.append(workspace_uuid)
        if self.live is not None:
            self.live.discard(workspace_uuid)

    async def live_workspace_uuids(self) -> frozenset[str]:
        if self.live is None:
            raise RuntimeError("probe unavailable")
        return frozenset(self.live)


class _NoProbeCloser:
    """A closer with no positive outcome probe at all."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    async def close_workspace(self, workspace_uuid: str) -> None:
        self.calls.append(workspace_uuid)


class _FakeArchiver:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def __call__(self, thread_id: str) -> None:
        self.calls.append(thread_id)


class _FakeChannelLaunch:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[str] = []
        self.fail = fail

    def cleanup(self, session_id: str) -> None:
        self.calls.append(session_id)
        if self.fail:
            raise RuntimeError("launch files busy")


class _Blocking:
    """Records the call, signals ``entered``, then blocks on ``gate`` --
    lets a test act while the awaited effect is still in flight."""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.entered = asyncio.Event()
        self.calls: list[str] = []

    async def close_workspace(self, workspace_uuid: str) -> None:
        self.calls.append(workspace_uuid)
        self.entered.set()
        await self.gate.wait()

    async def __call__(self, thread_id: str) -> None:
        self.calls.append(thread_id)
        self.entered.set()
        await self.gate.wait()


def _replay(
    database: Database,
    duo: SeededDuo,
    *,
    workspace_closer: object,
    archive_task: object,
    channel_launch: object | None,
    process_alive=ALIVE,
    task_archived=None,
    pid: int = 4242,
):
    return close_external(
        database,
        events=EventStore(database),
        project_key=duo.project_key,
        generation=1,
        workspace_closer=workspace_closer,  # type: ignore[arg-type]
        archive_task=archive_task,  # type: ignore[arg-type]
        channel_launch=channel_launch,  # type: ignore[arg-type]
        task_archived=task_archived,
        process_alive=process_alive,
        pid=pid,
    )


def _insert_rebinding(database: Database, *, duo: SeededDuo, binding_id: str) -> None:
    """A NEW, currently-active binding on the SAME workspace, owned by
    the fold destination project -- inserted behind the writers' backs
    (the supported writer is fenced; see the bind_lead test)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO cmux_surface_bindings(binding_id, role, project_key, "
            "cell_id, session_id, profile_alias, workspace_uuid, surface_uuid, "
            "generation, state, created_at, updated_at) VALUES "
            "(?, 'lead', ?, ?, ?, ?, ?, ?, 1, 'active', ?, ?)",
            (
                binding_id,
                duo.fold_destination,
                f"cell-{duo.fold_destination}",
                f"session-{duo.fold_destination}",
                "max-f",
                duo.workspace_uuid,
                f"surface-{binding_id}",
                NOW,
                NOW,
            ),
        )


def _seed_reserved_team(database: Database, *, project_key: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_teams(project_key, generation, state, repo_path, "
            "integration_branch, fable_generation, created_at, updated_at) "
            "VALUES (?, 1, 'reserved', '/repo/other', 'main', 0, ?, ?)",
            (project_key, NOW, NOW),
        )


def _seed_ready_channel(
    database: Database, *, project_key: str, thread_id: str
) -> None:
    """A verified ready reviewer channel on ``thread_id`` for another
    project -- the row ``bind_sol`` verifies against -- inserted behind
    the fenced reviewer-channel writers' backs."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels(project_key, thread_id, generation, "
            "state, integration_branch, model, provider, model_verified_at, "
            "created_at, updated_at) VALUES (?, ?, 1, 'ready', 'main', ?, ?, ?, ?, ?)",
            (
                project_key,
                thread_id,
                REVIEWER_REQUIRED_MODEL,
                REVIEWER_REQUIRED_PROVIDER,
                NOW,
                NOW,
                NOW,
            ),
        )


# --- rebinding before replay: uncertain, zero calls --------------------------


@pytest.mark.asyncio
async def test_rebound_workspace_receives_zero_close_calls(database: Database) -> None:
    duo = seed_empty_duo(database)
    _decommission(database, duo)
    _insert_rebinding(database, duo=duo, binding_id="surf-rebound")

    closer = _FakeWorkspaceCloser()
    outcome = await _replay(
        database,
        duo,
        workspace_closer=closer,
        archive_task=_FakeArchiver(),
        channel_launch=_FakeChannelLaunch(),
    )

    assert closer.calls == []
    external = _external_items(database, duo.project_key)
    assert external["cmux_surface"]["state"] == "uncertain"
    assert external["cmux_surface"]["detail"] == "rebound:surf-rebound"
    assert outcome.state == "partial"
    assert _binding_state(database, duo.surface_binding_id) == "residual"


@pytest.mark.asyncio
async def test_sol_task_reused_by_live_team_is_not_archived(database: Database) -> None:
    duo = seed_empty_duo(database)
    _decommission(database, duo)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_teams(project_key, generation, state, "
            "repo_path, integration_branch, fable_generation, sol_thread_id, "
            "created_at, updated_at) VALUES (?, 1, 'ready', '/repo/other', "
            "'main', 0, ?, ?, ?)",
            ("other-reuser", duo.thread_id, NOW, NOW),
        )

    archiver = _FakeArchiver()
    outcome = await _replay(
        database,
        duo,
        workspace_closer=_FakeWorkspaceCloser(),
        archive_task=archiver,
        channel_launch=_FakeChannelLaunch(),
    )

    assert archiver.calls == []
    external = _external_items(database, duo.project_key)
    assert external["reviewer_task"]["state"] == "uncertain"
    assert external["reviewer_task"]["detail"] == "reused:other-reuser"
    assert outcome.state == "partial"
    assert _retirement_state(database, duo.project_key) == "intended"


@pytest.mark.asyncio
async def test_session_reused_by_live_cell_is_not_cleaned(database: Database) -> None:
    duo = seed_empty_duo(database)
    _decommission(database, duo)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at, lane_role) "
            "VALUES (?, ?, 'active', ?, ?, ?, ?, 'development')",
            ("cell-reuser", "other-reuser", "max-z", duo.session_id, NOW, NOW),
        )

    channel_launch = _FakeChannelLaunch()
    outcome = await _replay(
        database,
        duo,
        workspace_closer=_FakeWorkspaceCloser(),
        archive_task=_FakeArchiver(),
        channel_launch=channel_launch,
    )

    assert channel_launch.calls == []
    external = _external_items(database, duo.project_key)
    assert external["channel_launch"]["state"] == "uncertain"
    assert external["channel_launch"]["detail"] == "session_reused:cell-reuser"
    assert outcome.state == "partial"


# --- 34d01be0 packet 1: the fence is authoritative to ownership writers -------


@pytest.mark.asyncio
async def test_supported_bind_lead_is_refused_while_the_close_is_in_flight(
    database: Database,
) -> None:
    duo = seed_empty_duo(database)
    _decommission(database, duo)
    blocking = _Blocking()
    first = asyncio.create_task(
        _replay(
            database,
            duo,
            workspace_closer=blocking,
            archive_task=_FakeArchiver(),
            channel_launch=_FakeChannelLaunch(),
        )
    )
    await blocking.entered.wait()

    bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
    ref = CmuxSurfaceRef(workspace_uuid=duo.workspace_uuid, surface_uuid="surf-new")
    with pytest.raises(CmuxBindingConflict, match="close in flight"):
        bindings.bind_lead(
            project_key=duo.fold_destination,
            cell_id="cell-new-owner",
            session_id="22222222-2222-4222-8222-222222222222",
            profile_alias="max-f",
            ref=ref,
        )
    assert bindings.active_lead("cell-new-owner") is None
    assert (f"cmux_workspace:{duo.workspace_uuid}", "pending", True) in _fence_rows(
        database
    )

    blocking.gate.set()
    outcome = await first
    assert outcome.state == "closed"
    assert _binding_state(database, duo.surface_binding_id) == "closed"
    assert (f"cmux_workspace:{duo.workspace_uuid}", "completed", True) in _fence_rows(
        database
    )

    # The fence lifts with the settled close: the same bind now succeeds.
    bound = bindings.bind_lead(
        project_key=duo.fold_destination,
        cell_id="cell-new-owner",
        session_id="22222222-2222-4222-8222-222222222222",
        profile_alias="max-f",
        ref=ref,
    )
    assert bound.state == "active"


@pytest.mark.asyncio
async def test_supported_bind_sol_is_refused_while_the_archive_is_in_flight(
    database: Database,
) -> None:
    duo = seed_empty_duo(database)
    _decommission(database, duo)
    _seed_reserved_team(database, project_key="other-reuser")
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
    # The archive is in flight: a channel row appears on the thread behind
    # the fenced writers' backs, and the supported team binding still
    # refuses on the resource fence.
    _seed_ready_channel(database, project_key="other-reuser", thread_id=duo.thread_id)

    teams = ProjectTeamService(database)
    with pytest.raises(TeamUncertain, match="close in flight"):
        teams.bind_sol(
            "other-reuser",
            expected_generation=1,
            thread_id=duo.thread_id,
            sol_generation=1,
            model=REVIEWER_REQUIRED_MODEL,
            provider=REVIEWER_REQUIRED_PROVIDER,
        )
    row = database.execute(
        "SELECT sol_thread_id FROM project_teams WHERE project_key = 'other-reuser'"
    ).fetchone()
    assert row["sol_thread_id"] is None

    blocking.gate.set()
    outcome = await first
    assert outcome.state == "closed"
    assert _retirement_state(database, duo.project_key) == "archived"


@pytest.mark.asyncio
async def test_session_fence_holds_until_a_failed_cleanup_is_settled(
    database: Database,
) -> None:
    """A cleanup that FINISHED by raising leaves the session fenced (the
    effect may or may not have applied) until a retry settles it; the
    cell and registration writers consult exactly this predicate."""

    duo = seed_empty_duo(database)
    _decommission(database, duo)
    failing = _FakeChannelLaunch(fail=True)
    outcome = await _replay(
        database,
        duo,
        workspace_closer=_FakeWorkspaceCloser(),
        archive_task=_FakeArchiver(),
        channel_launch=failing,
    )
    assert outcome.state == "partial"
    external = _external_items(database, duo.project_key)
    assert external["channel_launch"]["state"] == "uncertain"
    assert external["channel_launch"]["claim_token"] == ""  # finished, released
    assert (f"lead_session:{duo.session_id}", "pending", False) in _fence_rows(database)
    with database.transaction() as connection, pytest.raises(ExternalCloseInFlight):
        refuse_if_external_close_pending(
            connection,
            kind="channel_launch",
            ref=duo.session_id,
            what="lead session",
        )

    # An ordinary retry re-proves, re-claims the SAME fence row, and settles.
    working = _FakeChannelLaunch()
    second = await _replay(
        database,
        duo,
        workspace_closer=_FakeWorkspaceCloser(),
        archive_task=_FakeArchiver(),
        channel_launch=working,
    )
    assert working.calls == [duo.session_id]
    assert second.state == "closed"
    assert (f"lead_session:{duo.session_id}", "completed", True) in _fence_rows(
        database
    )
    with database.transaction() as connection:
        refuse_if_external_close_pending(
            connection, kind="channel_launch", ref=duo.session_id, what="lead session"
        )


# --- 34d01be0 packet 2: claims are released by proof, never by time ----------


@pytest.mark.asyncio
async def test_second_replay_while_the_owner_is_alive_performs_no_second_call(
    database: Database,
) -> None:
    duo = seed_empty_duo(database)
    _decommission(database, duo)
    blocking = _Blocking()
    first = asyncio.create_task(
        _replay(
            database,
            duo,
            workspace_closer=blocking,
            archive_task=_FakeArchiver(),
            channel_launch=_FakeChannelLaunch(),
        )
    )
    await blocking.entered.wait()
    mid = _external_items(database, duo.project_key)
    assert mid["cmux_surface"]["claim_token"]
    assert mid["cmux_surface"]["pid"] == 4242

    # Age is irrelevant: the owner is alive, so the step is untouched.
    second_closer = _FakeWorkspaceCloser(live={duo.workspace_uuid})
    await _replay(
        database,
        duo,
        workspace_closer=second_closer,
        archive_task=_FakeArchiver(),
        channel_launch=_FakeChannelLaunch(),
        process_alive=ALIVE,
        pid=9999,
    )
    assert second_closer.calls == []
    after = _external_items(database, duo.project_key)
    assert after["cmux_surface"] == mid["cmux_surface"]

    blocking.gate.set()
    outcome = await first
    assert blocking.calls == [duo.workspace_uuid]
    assert outcome.state == "closed"
    assert _event_types(database).count("project_decommission.external_closed") == 3


async def _crash_mid_flight(database: Database, duo: SeededDuo, blocking: _Blocking):
    """Start a replay and cancel it while its effect is in flight: the
    claim and fence row stay exactly as a crashed process would leave
    them (``in_flight`` true, owner pid recorded)."""

    task = asyncio.create_task(
        _replay(
            database,
            duo,
            workspace_closer=blocking,
            archive_task=_FakeArchiver(),
            channel_launch=_FakeChannelLaunch(),
        )
    )
    await blocking.entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    items = _external_items(database, duo.project_key)
    assert items["cmux_surface"]["claim_token"]
    assert items["cmux_surface"]["state"] == "pending"


@pytest.mark.asyncio
async def test_dead_owner_with_effect_proven_applied_settles_without_a_call(
    database: Database,
) -> None:
    duo = seed_empty_duo(database)
    _decommission(database, duo)
    await _crash_mid_flight(database, duo, _Blocking())

    closer = _FakeWorkspaceCloser(live=set())  # the workspace is gone
    outcome = await _replay(
        database,
        duo,
        workspace_closer=closer,
        archive_task=_FakeArchiver(),
        channel_launch=_FakeChannelLaunch(),
        process_alive=DEAD,
        pid=9999,
    )
    assert closer.calls == []
    items = _external_items(database, duo.project_key)
    assert items["cmux_surface"]["state"] == "closed"
    assert items["cmux_surface"]["detail"].startswith("reconciled: applied by pid")
    assert _binding_state(database, duo.surface_binding_id) == "closed"
    assert outcome.state == "closed"


@pytest.mark.asyncio
async def test_dead_owner_with_effect_proven_absent_takes_over_and_executes_once(
    database: Database,
) -> None:
    duo = seed_empty_duo(database)
    _decommission(database, duo)
    await _crash_mid_flight(database, duo, _Blocking())
    decommission_id = _decommission_id(database, duo.project_key)

    closer = _FakeWorkspaceCloser(live={duo.workspace_uuid})  # still there
    outcome = await _replay(
        database,
        duo,
        workspace_closer=closer,
        archive_task=_FakeArchiver(),
        channel_launch=_FakeChannelLaunch(),
        process_alive=DEAD,
        pid=9999,
    )
    assert closer.calls == [duo.workspace_uuid]
    items = _external_items(database, duo.project_key)
    assert items["cmux_surface"]["state"] == "closed"
    assert outcome.state == "closed"
    # One fence row for the workspace throughout: taken over, then completed.
    workspace_rows = [
        row for row in _fence_rows(database) if row[0].startswith("cmux_workspace:")
    ]
    assert workspace_rows == [
        (f"cmux_workspace:{duo.workspace_uuid}", "completed", True)
    ]
    assert EXTERNAL_CLAIM_LOST_DETAIL not in _details(
        database, decommission_id, "project_decommission.external_uncertain"
    )


@pytest.mark.asyncio
async def test_dead_owner_with_unknown_outcome_stays_uncertain_and_fenced(
    database: Database,
) -> None:
    duo = seed_empty_duo(database)
    _decommission(database, duo)
    await _crash_mid_flight(database, duo, _Blocking())
    decommission_id = _decommission_id(database, duo.project_key)

    closer = _NoProbeCloser()
    outcome = await _replay(
        database,
        duo,
        workspace_closer=closer,
        archive_task=_FakeArchiver(),
        channel_launch=_FakeChannelLaunch(),
        process_alive=DEAD,
        pid=9999,
    )
    assert closer.calls == []
    items = _external_items(database, duo.project_key)
    assert items["cmux_surface"]["state"] == "uncertain"
    assert items["cmux_surface"]["detail"].startswith(EXTERNAL_OUTCOME_UNKNOWN_DETAIL)
    assert items["cmux_surface"]["claim_token"]  # the dead owner's claim is kept
    assert (f"cmux_workspace:{duo.workspace_uuid}", "pending", True) in _fence_rows(
        database
    )
    assert outcome.state == "partial"
    assert _binding_state(database, duo.surface_binding_id) == "residual"
    # A repeated recovery without a probe changes nothing and calls nothing.
    again = _NoProbeCloser()
    await _replay(
        database,
        duo,
        workspace_closer=again,
        archive_task=_FakeArchiver(),
        channel_launch=_FakeChannelLaunch(),
        process_alive=DEAD,
        pid=9999,
    )
    assert again.calls == []
    assert (
        _details(
            database, decommission_id, "project_decommission.external_uncertain"
        ).count(f"{EXTERNAL_OUTCOME_UNKNOWN_DETAIL}: owner pid 4242 gone")
        == 2
    )

    # The bind_lead writer stays fenced the whole time.
    bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
    with pytest.raises(CmuxBindingConflict, match="close in flight"):
        bindings.bind_lead(
            project_key=duo.fold_destination,
            cell_id="cell-new-owner",
            session_id="22222222-2222-4222-8222-222222222222",
            profile_alias="max-f",
            ref=CmuxSurfaceRef(workspace_uuid=duo.workspace_uuid, surface_uuid="s"),
        )


@pytest.mark.asyncio
async def test_late_completion_after_claim_loss_writes_nothing(
    database: Database,
) -> None:
    """The first replay is still awaiting its close when a recovery,
    proving (here, wrongly) that its owner died and that the effect was
    not applied, takes the claim over and completes. When the first
    replay's call returns, its settlement finds the claim gone: no
    second closed record, no binding or fence write, only ``claim_lost``."""

    duo = seed_empty_duo(database)
    _decommission(database, duo)
    decommission_id = _decommission_id(database, duo.project_key)
    blocking = _Blocking()
    first = asyncio.create_task(
        _replay(
            database,
            duo,
            workspace_closer=blocking,
            archive_task=_FakeArchiver(),
            channel_launch=_FakeChannelLaunch(),
        )
    )
    await blocking.entered.wait()

    takeover = _FakeWorkspaceCloser(live={duo.workspace_uuid})
    second = await _replay(
        database,
        duo,
        workspace_closer=takeover,
        archive_task=_FakeArchiver(),
        channel_launch=_FakeChannelLaunch(),
        process_alive=DEAD,
        pid=9999,
    )
    assert takeover.calls == [duo.workspace_uuid]
    assert second.state == "closed"
    assert _binding_state(database, duo.surface_binding_id) == "closed"
    closed_before = _event_types(database).count("project_decommission.external_closed")

    # A new owner legitimately binds the workspace once the fence lifted.
    bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
    new_owner = bindings.bind_lead(
        project_key=duo.fold_destination,
        cell_id="cell-new-owner",
        session_id="22222222-2222-4222-8222-222222222222",
        profile_alias="max-f",
        ref=CmuxSurfaceRef(workspace_uuid=duo.workspace_uuid, surface_uuid="s2"),
    )

    blocking.gate.set()
    late = await first
    assert late.state == "closed"
    assert (
        _event_types(database).count("project_decommission.external_closed")
        == closed_before
    )
    assert EXTERNAL_CLAIM_LOST_DETAIL in _details(
        database, decommission_id, "project_decommission.external_uncertain"
    )
    assert _binding_state(database, new_owner.binding_id) == "active"
    assert (
        _fence_rows(database).count(
            (f"cmux_workspace:{duo.workspace_uuid}", "completed", True)
        )
        == 1
    )


@pytest.mark.asyncio
async def test_dead_owner_sol_task_without_probe_is_not_re_archived(
    database: Database,
) -> None:
    """The CLI composes no positive ``task_archived`` probe today, so a
    dead owner's archive stays uncertain and fenced; a probe that proves
    it applied settles it with no call."""

    duo = seed_empty_duo(database)
    _decommission(database, duo)
    blocking = _Blocking()
    task = asyncio.create_task(
        _replay(
            database,
            duo,
            workspace_closer=_FakeWorkspaceCloser(),
            archive_task=blocking,
            channel_launch=_FakeChannelLaunch(),
        )
    )
    await blocking.entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    archiver = _FakeArchiver()
    outcome = await _replay(
        database,
        duo,
        workspace_closer=_FakeWorkspaceCloser(),
        archive_task=archiver,
        channel_launch=_FakeChannelLaunch(),
        process_alive=DEAD,
        pid=9999,
    )
    assert archiver.calls == []
    assert outcome.state == "partial"
    assert _retirement_state(database, duo.project_key) == "intended"

    async def _archived(thread_id: str) -> bool:
        return thread_id == duo.thread_id

    settled = await _replay(
        database,
        duo,
        workspace_closer=_FakeWorkspaceCloser(),
        archive_task=archiver,
        channel_launch=_FakeChannelLaunch(),
        process_alive=DEAD,
        task_archived=_archived,
        pid=9999,
    )
    assert archiver.calls == []
    assert settled.state == "closed"
    assert _retirement_state(database, duo.project_key) == "archived"


# --- 6ab9f2ea packet 3: missing channel launcher ----------------------------


@pytest.mark.asyncio
async def test_missing_channel_launcher_is_uncertain_not_closed(
    database: Database,
) -> None:
    duo = seed_empty_duo(database)
    _decommission(database, duo)
    closer = _FakeWorkspaceCloser()
    archiver = _FakeArchiver()

    first = await _replay(
        database,
        duo,
        workspace_closer=closer,
        archive_task=archiver,
        channel_launch=None,
    )
    external = _external_items(database, duo.project_key)
    assert external["channel_launch"]["state"] == "uncertain"
    assert external["channel_launch"]["detail"] == "no channel launcher composed"
    assert external["cmux_surface"]["state"] == "closed"
    assert external["reviewer_task"]["state"] == "closed"
    assert first.state == "partial"
    event_types = _event_types(database)
    assert event_types.count("project_decommission.external_closed") == 2
    assert event_types.count("project_decommission.external_uncertain") == 1

    channel_launch = _FakeChannelLaunch()
    second = await _replay(
        database,
        duo,
        workspace_closer=closer,
        archive_task=archiver,
        channel_launch=channel_launch,
    )
    assert channel_launch.calls == [duo.session_id]
    assert second.state == "closed"
    assert _event_types(database).count("project_decommission.external_closed") == 3

    third = await _replay(
        database,
        duo,
        workspace_closer=closer,
        archive_task=archiver,
        channel_launch=channel_launch,
    )
    assert channel_launch.calls == [duo.session_id]
    assert third.state == "closed"
    assert _event_types(database).count("project_decommission.external_closed") == 3
