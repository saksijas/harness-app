"""INFRA-396: the managed review lane relaunches a dead Reviewer seat.

Drives :class:`~hermes_orchestrator.review_seat_lane.ReviewSeatRecovery`
-- the same object ``start-lane --lane review`` and the daemon
maintenance tick call -- over one real migrated SQLite database with the
collaborators ``runtime.open_runtime`` composes: a real
``SeatReviewerChannels`` and a real ``ProjectTeamService`` over the real
``SeatPackageBinder`` resolved from a real loaded topology, a real
``ReviewerSeatRegistry`` and a real ``ProfilePool``.

Only two things are doubles, and only because they are the process and
the terminal: the liveness probe (``managed_claude_worker_alive``, which
reads ``ps``) and the cmux seater (``CmuxLeadSeater.ensure``, which
creates a workspace). Both record exactly what they were asked.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hermes_orchestrator.cli import _run_daemon
from hermes_orchestrator.config import Settings, load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.hook_install import HookCommandSet, HookInstaller
from hermes_orchestrator.profiles import ProfileHealth, ProfilePool, ProfileRegistry
from hermes_orchestrator.project_teams import ProjectTeamService
from hermes_orchestrator.review_seat_lane import (
    REVIEW_LANE,
    STATUSES,
    ReviewSeatRecovery,
)
from hermes_orchestrator.reviewer_channel_store import SeatReviewerChannels
from hermes_orchestrator.reviewer_seats import (
    ReviewerSeatRegistry,
    reviewer_seat_cell_id,
)
from hermes_orchestrator.role_packages import RolePackageStore
from hermes_orchestrator.runtime import resolve_prompt_file
from hermes_orchestrator.seat_packages import SeatPackageBinder
from tests.test_cli import invoke
from tests.test_supervisor import FakeService

PROJECT = "demo"
OTHER_PROJECT = "codexed"
BUILDER_CELL = "cell-builder-396"
BUILDER_SESSION = "b0b0b0b0-0000-4000-8000-000000000396"
BUILDER_PROFILE = "max-a"
REVIEWER_SESSION = "5e5510a1-0000-4000-8000-000000000396"
REVIEWER_PROFILE = "max-b"
SEAT_CELL = reviewer_seat_cell_id(PROJECT)
NOW = datetime(2026, 9, 21, 12, 0, tzinfo=UTC)
NOW_ISO = NOW.isoformat()

_ROLES = """\
version: 2
templates:
  orchestrator:
    kind: orchestrator
    purpose: Global portfolio orchestrator
    runtime: hermes
    model: gpt-5.6-sol
    visible_panel: true
    role_package: portfolio-orchestrator-v1
    wake_route: orchestrator-surface
  implementer:
    kind: implementer
    purpose: Project lead
    runtime: claude-code
    model: fable
    visible_panel: true
    role_package: project-implementer-v1
    wake_route: channel
  claude-merger:
    kind: merger
    purpose: Bounded merger/reviewer on Claude Code
    runtime: claude-code
    model: claude-fable-5-1
    visible_panel: true
    role_package: bounded-merger-v1
    wake_route: none
  codex-merger:
    kind: merger
    purpose: Bounded merger/reviewer on Codex
    runtime: codex
    model: gpt-5.6-sol
    visible_panel: true
    role_package: bounded-merger-v1
    wake_route: none
defaults:
  implementer: implementer
  merger: claude-merger
assignments:
  - project: null
    role: orchestrator
    required: true
    lane_role: orchestrator
  - project: demo
    role: implementer
    required: true
    lane_role: development
  - project: demo
    role: claude-merger
    required: true
    lane_role: merger
  - project: codexed
    role: implementer
    required: true
    lane_role: development
  - project: codexed
    role: codex-merger
    required: true
    lane_role: merger
"""


# -- doubles ------------------------------------------------------------------


class FakeSeater:
    """``CmuxLeadSeater.ensure``, recorded.

    The real one creates a cmux workspace. The two DURABLE rows it also
    writes are reproduced here, because INFRA-396's opt-in reads exactly
    them: the active ``role='lead'`` ``cmux_surface_bindings`` row and
    the ``managed_launches`` row that proves the launch was managed. A
    double that omitted them would make every relaunched seat look
    hand-launched to the very gate under test.

    ``error`` makes ``ensure`` raise BEFORE either row is written --
    the real failure shape (``SeatAuthRefused``, a folder-trust prompt,
    cmux down), which must leave nothing behind.
    """

    def __init__(self, database: Database | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.error: Exception | None = None
        self._database = database

    async def ensure(self, **kwargs: Any) -> Any:
        self.calls.append(dict(kwargs))
        if self.error is not None:
            raise self.error
        if self._database is not None:
            seed_managed_launch(
                self._database,
                cell_id=str(kwargs["cell_id"]),
                session_id=str(kwargs["session_id"]),
                profile_alias=str(kwargs["profile_alias"]),
            )
        return object()


class FakeProcesses:
    """``managed_claude_worker_alive``: a tri-state answer per session
    id, defaulting to ``False`` (definitively absent) for a session the
    test never declared."""

    def __init__(self) -> None:
        self.answers: dict[str, bool | None] = {}
        self.probed: list[str] = []

    def __call__(self, session_id: str) -> bool | None:
        self.probed.append(session_id)
        return self.answers.get(session_id, False)


# -- fixtures -----------------------------------------------------------------


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "root"
    state_dir = tmp_path / "state"
    config = root / "config"
    config.mkdir(parents=True)
    state_dir.mkdir()
    (config / "projects.yaml").write_text(
        "projects:\n"
        f"  {PROJECT}:\n"
        "    linear_team: infrastructure\n"
        f"    repo_path: {state_dir / 'repo'}\n"
        "    integration_branch: main\n"
        "    github_repo: acme/demo\n"
        "    ci: none\n"
        f"  {OTHER_PROJECT}:\n"
        "    linear_team: infrastructure\n"
        f"    repo_path: {state_dir / 'repo2'}\n"
        "    integration_branch: main\n"
        "    github_repo: acme/codexed\n"
        "    ci: none\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text("mode: observe\n", encoding="utf-8")
    (config / "cmux.yaml").write_text("cli:\n  - /usr/bin/false\n", encoding="utf-8")
    (config / "roles.yaml").write_text(_ROLES, encoding="utf-8")
    prompts = root / "prompts"
    prompts.mkdir()
    source = Path(__file__).parent.parent / "prompts"
    for name in ("claude-merger.md", "review-contract.md"):
        (prompts / name).write_text(
            (source / name).read_text(encoding="utf-8"), encoding="utf-8"
        )
    for name in ("claude-lead.md", "codex-merger.md"):
        (prompts / name).write_text(f"# {name}\n", encoding="utf-8")
    return root, state_dir


@pytest.fixture
def settings(repo: tuple[Path, Path]) -> Settings:
    loaded = load_settings(*repo)
    assert loaded.topology is not None and loaded.topology_error is None
    assert loaded.roles.resolve(PROJECT, "merger").runtime == "claude-code"
    assert loaded.roles.resolve(OTHER_PROJECT, "merger").runtime == "codex"
    return loaded


@pytest.fixture
def database(repo: tuple[Path, Path]) -> Iterator[Database]:
    opened = Database.open(repo[1] / "state.db")
    try:
        _seed_builder(opened)
        yield opened
    finally:
        opened.close()


@pytest.fixture
def channels(database: Database, settings: Settings) -> SeatReviewerChannels:
    store = RolePackageStore(database)
    return SeatReviewerChannels(
        database=database,
        projects=settings.projects,
        now=lambda: NOW,
        merger_binding=lambda key: settings.roles.resolve(key, "merger"),
        package_binder=SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        ),
        package_store=store,
    )


@pytest.fixture
def teams(database: Database, settings: Settings) -> ProjectTeamService:
    store = RolePackageStore(database)
    return ProjectTeamService(
        database,
        now=lambda: NOW,
        merger_binding=lambda key: settings.roles.resolve(key, "merger"),
        package_binder=SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        ),
    )


@pytest.fixture
def pool(tmp_path: Path) -> ProfilePool:
    path = tmp_path / "profiles.yaml"
    path.write_text(
        "profiles:\n"
        "  - alias: max-a\n"
        f"    config_dir: {tmp_path / '.claude-max-a'}\n"
        "  - alias: max-b\n"
        f"    config_dir: {tmp_path / '.claude-max-b'}\n"
        "  - alias: max-c\n"
        f"    config_dir: {tmp_path / '.claude-max-c'}\n",
        encoding="utf-8",
    )
    registry = ProfileRegistry.load(path)
    built = ProfilePool(registry, now=lambda: NOW)
    for profile in registry.profiles:
        built.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=NOW,
            )
        )
    return built


@pytest.fixture
def profile_config_dirs(pool: ProfilePool, tmp_path: Path) -> dict[str, Path]:
    """The alias -> launch config directory map ``cli`` hands the seat
    registry, over the SAME ``profiles.yaml`` the pool leases from, with
    every directory gated by the production installer -- a host that has
    run ``hooks-install`` (Reviewer correction 7aab5ce7, packet 1).
    """

    registry = ProfileRegistry.load(tmp_path / "profiles.yaml")
    directories = {profile.alias: profile.config_dir for profile in registry.profiles}
    for directory in directories.values():
        directory.mkdir(parents=True, exist_ok=True)
    base = "/state/bin/hermes-orchestrator --repo-root /repo --state-dir /state"
    HookInstaller(
        profiles=directories,
        managed=True,
        commands=HookCommandSet(
            stop=f"{base} stop-callback",
            subagent_stop=f"{base} child-stop",
            child_start=f"{base} child-start",
            subagent_gate=f"{base} subagent-gate --freeze-dir /state/freezes",
            resume_gate=f"{base} resume-gate",
            cmux_hook=base,
        ),
    ).install()
    return directories


@pytest.fixture
def seater(database: Database) -> FakeSeater:
    return FakeSeater(database)


@pytest.fixture
def processes() -> FakeProcesses:
    return FakeProcesses()


@pytest.fixture
def recovery(
    database: Database,
    channels: SeatReviewerChannels,
    teams: ProjectTeamService,
    settings: Settings,
    pool: ProfilePool,
    seater: FakeSeater,
    processes: FakeProcesses,
    profile_config_dirs: dict[str, Path],
) -> ReviewSeatRecovery:
    sessions = iter(f"11111111-0000-4000-8000-{index:012d}" for index in range(1, 50))
    return ReviewSeatRecovery(
        database=database,
        events=EventStore(database),
        channels=channels,
        teams=teams,
        seats=ReviewerSeatRegistry(
            database,
            EventStore(database),
            profile_config_dirs=profile_config_dirs,
            now=lambda: NOW,
        ),
        profiles=pool,
        launcher=seater,
        merger_runtime=lambda key: str(settings.roles.resolve(key, "merger").runtime),
        project_keys=(PROJECT, OTHER_PROJECT),
        worker_alive=processes,
        now=lambda: NOW,
        ids=lambda: next(sessions),
    )


# -- seeding ------------------------------------------------------------------


def _seed_builder(database: Database) -> None:
    """The project's live development lane, on ``max-a``: the account
    the Reviewer must never be handed."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at, lane_role) "
            "VALUES (?, ?, 'active', ?, ?, ?, ?, 'development')",
            (
                BUILDER_CELL,
                PROJECT,
                BUILDER_PROFILE,
                BUILDER_SESSION,
                NOW_ISO,
                NOW_ISO,
            ),
        )
        connection.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, state, bound_at) "
            "VALUES (?, ?, 1, ?, ?, 'active', ?)",
            (
                f"wb-{BUILDER_CELL}-1",
                BUILDER_CELL,
                BUILDER_SESSION,
                BUILDER_PROFILE,
                NOW_ISO,
            ),
        )
        connection.execute(
            "INSERT INTO profile_leases(profile_alias, project_key, state, "
            "acquired_at, lane_role) VALUES (?, ?, 'active', ?, 'development')",
            (BUILDER_PROFILE, PROJECT, NOW_ISO),
        )


def seed_managed_launch(
    database: Database,
    *,
    cell_id: str,
    session_id: str,
    profile_alias: str,
) -> None:
    """The two durable rows ``CmuxLeadSeater.ensure`` leaves behind for
    a managed lead launch: the cell's ACTIVE ``role='lead'`` binding and
    the ``managed_launches`` row for that exact
    ``(cell_id, session_id, generation)``. Together they are the ONLY
    proof INFRA-396's daemon tick accepts that a Reviewer seat belongs
    to this mechanism. Any prior active binding for the cell is retired
    first, exactly as ``_retire_rotated_seat`` does."""

    with database.transaction() as connection:
        generation = (
            int(
                connection.execute(
                    "SELECT COALESCE(MAX(generation), 0) AS g FROM "
                    "cmux_surface_bindings WHERE cell_id = ?",
                    (cell_id,),
                ).fetchone()["g"]
            )
            + 1
        )
        connection.execute(
            "UPDATE cmux_surface_bindings SET state = 'closed', updated_at = ? "
            "WHERE cell_id = ? AND state = 'active'",
            (NOW_ISO, cell_id),
        )
        connection.execute(
            "INSERT INTO cmux_surface_bindings(binding_id, role, project_key, "
            "cell_id, session_id, profile_alias, workspace_uuid, surface_uuid, "
            "generation, state, created_at, updated_at, lane_role) "
            "VALUES (?, 'lead', ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)",
            (
                f"cb-{cell_id}-{generation}",
                PROJECT,
                cell_id,
                session_id,
                profile_alias,
                f"ws-{generation}",
                f"sf-{generation}",
                generation,
                NOW_ISO,
                NOW_ISO,
                REVIEW_LANE,
            ),
        )
        connection.execute(
            "INSERT INTO managed_launches(launch_id, cell_id, session_id, "
            "generation, hooks_disabled_env, launched_at) "
            "VALUES (?, ?, ?, ?, '1', ?)",
            (
                f"ml-{cell_id}-{generation}",
                cell_id,
                session_id,
                generation,
                NOW_ISO,
            ),
        )


async def _seat_a_live_reviewer(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
) -> None:
    """The starting state every test but the first-bind one shares: a
    registered reviewer seat at worker generation 1, a READY channel
    bound to it, and the pair naming it -- established through
    ``ReviewerSeatRegistry.register`` plus the recovery's own install,
    which is exactly what ``reviewer-seat register`` + ``bind`` commit."""

    team = teams.reserve(PROJECT, repo_path="/repo", integration_branch="main")
    teams.bind_fable(
        PROJECT,
        expected_generation=team.generation,
        cell_id=BUILDER_CELL,
        session_id=BUILDER_SESSION,
        profile_alias=BUILDER_PROFILE,
    )
    registry = ReviewerSeatRegistry(database, EventStore(database), now=lambda: NOW)
    registry.register(
        PROJECT, session_id=REVIEWER_SESSION, profile_alias=REVIEWER_PROFILE
    )
    # Adopted: the two durable rows a managed launch leaves behind. The
    # daemon tick only ever recovers a seat carrying them (INFRA-396
    # critique C-1); a hand-launched Reviewer has neither, and the tests
    # below that model one simply do not call this.
    seed_managed_launch(
        database,
        cell_id=SEAT_CELL,
        session_id=REVIEWER_SESSION,
        profile_alias=REVIEWER_PROFILE,
    )
    processes.answers[REVIEWER_SESSION] = True
    outcome = await recovery.recover(PROJECT)
    assert outcome.status == "rotated", outcome
    assert channel_of(database) == (SEAT_CELL, 1, "ready")


def _seed_delivered_wake(
    database: Database, *, event_id: str, thread_id: str, generation: int
) -> None:
    """One ``wake_deliveries`` row a proven delivery left behind, bound
    to ``(thread_id, generation)`` -- the row a rotation must requeue."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries(project_key, event_id, status, "
            "issue_id, candidate_sha, base_sha, branch, manifest_path, "
            "manifest_digest, manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, thread_id, generation, "
            "dispatch_key, dispatch_thread_id, dispatch_generation, "
            "dispatched_at, input_digest, admission_kind, "
            "admission_proof_json, admitted_at, created_at, updated_at) "
            "VALUES (?, ?, 'FABLE_READY', 'ENG-9', ?, ?, 'feature/eng-9', "
            "?, 'digest', 0, 0, 0, 0, 0, 'delivered', ?, ?, ?, ?, ?, ?, "
            "'in-digest', 'channel_receipt', '{}', ?, ?, ?)",
            (
                PROJECT,
                event_id,
                "d" * 40,
                "2" * 40,
                f"{event_id}.json",
                thread_id,
                generation,
                f"{event_id}-key".ljust(64, "0"),
                thread_id,
                generation,
                NOW_ISO,
                NOW_ISO,
                NOW_ISO,
                NOW_ISO,
            ),
        )


# -- reads --------------------------------------------------------------------


def everything(database: Database) -> dict[str, list[tuple[Any, ...]]]:
    """Every whole row of every table, ``events`` included."""

    tables = [
        str(row["name"])
        for row in database.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    return {
        table: [
            tuple(row)
            for row in database.execute(
                f'SELECT * FROM "{table}" ORDER BY rowid'
            ).fetchall()
        ]
        for table in tables
    }


def event_count(database: Database) -> int:
    return int(database.scalar("SELECT count(*) FROM events"))


def last_sequence(database: Database) -> int:
    return int(database.scalar("SELECT COALESCE(MAX(sequence), 0) FROM events"))


def channel_of(database: Database) -> tuple[str, int, str]:
    row = database.execute(
        "SELECT thread_id, generation, state FROM reviewer_channels "
        "WHERE project_key = ?",
        (PROJECT,),
    ).fetchone()
    return (str(row["thread_id"]), int(row["generation"]), str(row["state"]))


def active_seats(database: Database) -> list[tuple[int, str, str]]:
    return [
        (int(row["generation"]), str(row["session_id"]), str(row["profile_alias"]))
        for row in database.execute(
            "SELECT generation, session_id, profile_alias FROM worker_bindings "
            "WHERE cell_id = ? AND state = 'active' ORDER BY generation",
            (SEAT_CELL,),
        ).fetchall()
    ]


# -- tests --------------------------------------------------------------------


def test_a_live_reviewer_seat_is_left_completely_alone(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
) -> None:
    """The probe says the bound session is up: two whole ticks change
    nothing at all -- not one row, not one event."""

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    before = everything(database)
    events_before = event_count(database)

    first = asyncio.run(recovery.tick())
    second = asyncio.run(recovery.tick())

    assert [outcome.status for outcome in first] == ["seat_alive", "channel_unbound"]
    assert [outcome.status for outcome in second] == ["seat_alive", "channel_unbound"]
    assert everything(database) == before
    assert event_count(database) == events_before
    assert seater.calls == []


def test_a_paused_project_is_never_probed_or_relaunched(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
) -> None:
    """INFRA-591: a project the daemon (or an operator) has paused --
    e.g. because its ``repo_path`` went missing -- is never probed or
    relaunched. Without this the daemon retried a ``git worktree list``
    and a launch attempt for it every tick until the path returned."""

    from hermes_orchestrator.project_pauses import ProjectPauses

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    ProjectPauses(database, events=EventStore(database)).pause(
        PROJECT, reason="project_path_missing: gone", actor="daemon:project-path"
    )
    before = everything(database)

    outcome = asyncio.run(recovery.recover(PROJECT))

    assert outcome.status == "project_paused"
    assert everything(database) == before
    assert seater.calls == []


def test_an_unknown_probe_answer_never_relaunches(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
) -> None:
    """``managed_claude_worker_alive`` returns ``None`` when ``ps``
    itself could not answer. Retiring on an unknown would tear down
    healthy seats on every hiccup, so an unknown is treated as alive."""

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    processes.answers[REVIEWER_SESSION] = None
    before = everything(database)

    outcome = asyncio.run(recovery.recover(PROJECT))

    assert outcome.status == "seat_probe_unknown"
    assert everything(database) == before
    assert seater.calls == []


def test_a_dead_reviewer_is_relaunched_rebound_and_its_wake_requeued(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
) -> None:
    """The one outcome this issue exists for: a definitively absent
    Reviewer session is relaunched onto a NON-Builder profile, the seat
    is re-registered at worker generation 2, the channel rotates to
    generation 2 bound to it, the wake the retired seat still held goes
    back to ``pending``, and the very next tick does nothing."""

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    _seed_delivered_wake(
        database, event_id="evt-held", thread_id=SEAT_CELL, generation=1
    )
    processes.answers[REVIEWER_SESSION] = False
    watermark = last_sequence(database)

    outcome = asyncio.run(recovery.recover(PROJECT))

    assert outcome.status == "relaunched"
    assert outcome.profile_alias == "max-b"
    assert outcome.profile_alias != BUILDER_PROFILE
    # Exactly one seat, at the next generation, on the new session.
    assert active_seats(database) == [(2, outcome.session_id, outcome.profile_alias)]
    assert channel_of(database) == (SEAT_CELL, 2, "ready")
    # The launch went through the unchanged managed path, in the review
    # lane, with no issue and a fresh (not resumed) session.
    assert len(seater.calls) == 1
    call = seater.calls[0]
    assert call["lane_role"] == REVIEW_LANE
    assert call["issue_id"] is None
    assert call["cell_id"] == SEAT_CELL
    assert call["session_id"] == outcome.session_id
    assert call["profile_alias"] == "max-b"
    assert call["classic_command"].startswith(
        f"claude --session-id {outcome.session_id} "
    )
    # The durable review-lane lease exists and names the same alias.
    assert [
        (str(row["profile_alias"]), str(row["project_key"]))
        for row in database.execute(
            "SELECT profile_alias, project_key FROM profile_leases WHERE lane_role = ?",
            (REVIEW_LANE,),
        ).fetchall()
    ] == [("max-b", PROJECT)]
    # The wake the retired seat held is back in ordinary delivery.
    held = database.execute(
        "SELECT state, thread_id, generation FROM wake_deliveries "
        "WHERE event_id = 'evt-held'"
    ).fetchone()
    assert str(held["state"]) == "pending"
    assert held["thread_id"] is None and held["generation"] is None
    # One relaunch event, carrying ids and an alias name only.
    relaunched = database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'review_seat.relaunched' AND sequence > ?",
        (watermark,),
    ).fetchall()
    assert len(relaunched) == 1

    before = everything(database)
    events_before = event_count(database)
    processes.answers[outcome.session_id] = True
    again = asyncio.run(recovery.recover(PROJECT))
    assert again.status == "seat_alive"
    assert everything(database) == before
    assert event_count(database) == events_before
    assert len(seater.calls) == 1


def test_an_ungated_profile_is_refused_before_anything_is_launched(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
    profile_config_dirs: dict[str, Path],
) -> None:
    """Reviewer correction 7aab5ce7 (packet 1): the leased profile's
    Ponytail review gate is pre-proven by the same pure read the
    registration re-proves, BEFORE the lease row and the launch -- so an
    ungated profile never becomes a running Claude this lane then
    refuses to register. Zero writes, no ``ensure`` call, and the typed
    reason names its clearing command.

    Critique F3: REPORTED as an outcome, never raised. A raise out of
    ``recover`` gave ``start-lane --lane review`` a traceback and the
    daemon tick (``with suppress(Exception)``) nothing at all."""

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    processes.answers[REVIEWER_SESSION] = False
    # The profile the pool would hand this lane (``max-a`` is the
    # Builder and excluded) is hand-edited back to ungated.
    (profile_config_dirs["max-b"] / "settings.json").write_text(
        "{}", encoding="utf-8"
    )
    before = everything(database)
    events_before = event_count(database)
    launches_before = len(seater.calls)

    outcome = asyncio.run(recovery.recover(PROJECT))

    assert outcome.status == "review_gate_missing"
    assert outcome.status in STATUSES
    detail = str(outcome.detail)
    assert "max-b" in detail
    assert "hermes-orchestrator hooks-install" in detail
    assert "hooks-verify --profile max-b" in detail
    assert len(seater.calls) == launches_before
    assert everything(database) == before
    assert event_count(database) == events_before


def test_only_builder_accounts_free_waits_then_relaunches_when_one_frees(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    pool: ProfilePool,
    seater: FakeSeater,
) -> None:
    """A project's Reviewer never runs on its Builder's account. When
    the Builder's alias is the only one the pool could hand back, this
    WAITS -- a typed outcome, zero writes, retried every tick -- rather
    than taking it and being refused by ``register`` forever. The
    moment another alias becomes eligible, the same call relaunches."""

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    processes.answers[REVIEWER_SESSION] = False
    # max-b is the retired seat's own alias and stays leased to it;
    # only max-a (the Builder's) and max-c exist besides, and max-c is
    # not eligible yet.
    for alias in ("max-b", "max-c"):
        pool.record_health(
            ProfileHealth(
                profile_alias=alias,
                eligible=False,
                reason="probe failed",
                last_checked_at=NOW,
            )
        )
    before = everything(database)
    events_before = event_count(database)

    waiting = asyncio.run(recovery.recover(PROJECT))

    assert waiting.status == "profile_unavailable"
    assert everything(database) == before
    assert event_count(database) == events_before
    assert seater.calls == []

    pool.record_health(
        ProfileHealth(
            profile_alias="max-c",
            eligible=True,
            reason="eligible",
            last_checked_at=NOW,
        )
    )
    relaunched = asyncio.run(recovery.recover(PROJECT))

    assert relaunched.status == "relaunched"
    assert relaunched.profile_alias == "max-c"
    assert active_seats(database) == [(2, relaunched.session_id, "max-c")]
    assert channel_of(database) == (SEAT_CELL, 2, "ready")


def test_a_crash_between_the_launch_and_the_install_reuses_the_workspace(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
) -> None:
    """The window the new order creates: ``ensure`` succeeded -- the
    workspace and its ``managed_launches`` row exist -- and the process
    died before the one install transaction registered the seat.

    The next tick must converge on exactly ONE Reviewer without
    launching a third: it finds the launched-but-unregistered session
    through the seater's OWN active lead binding, hands that same
    session back to ``ensure`` (which adopts the pane), and registers
    and rotates onto it."""

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    # The crashed attempt: launched, never registered.
    launched = "22222222-0000-4000-8000-000000000001"
    seed_managed_launch(
        database, cell_id=SEAT_CELL, session_id=launched, profile_alias="max-b"
    )
    processes.answers[REVIEWER_SESSION] = False
    processes.answers[launched] = True
    assert active_seats(database) == [(1, REVIEWER_SESSION, REVIEWER_PROFILE)]
    assert channel_of(database) == (SEAT_CELL, 1, "ready")

    outcome = asyncio.run(recovery.recover(PROJECT))

    assert outcome.status == "relaunched"
    # The SAME session -- no third workspace was minted.
    assert outcome.session_id == launched
    assert len(seater.calls) == 1
    assert seater.calls[0]["session_id"] == launched
    assert active_seats(database) == [(2, launched, outcome.profile_alias)]
    assert channel_of(database) == (SEAT_CELL, 2, "ready")

    before = everything(database)
    assert asyncio.run(recovery.recover(PROJECT)).status == "seat_alive"
    assert everything(database) == before
    assert len(seater.calls) == 1


def _seed_open_account_switch(database: Database, switch_id: str) -> None:
    """An ``account_switch.begun`` naming the Reviewer seat, with no
    ``completed``/``abandoned`` -- the fence ``open_switch_for_cell``
    reads (INFRA-537)."""

    with database.transaction() as connection:
        EventStore(database).append(
            connection,
            EventInput(
                event_type="account_switch.begun",
                aggregate_type="account_switch",
                aggregate_id=switch_id,
                payload={
                    "cell_id": SEAT_CELL,
                    "session_id": REVIEWER_SESSION,
                    "worker_generation": 1,
                    "source_alias": REVIEWER_PROFILE,
                    "destination_alias": "max-c",
                },
            ),
        )


def _close_account_switch(database: Database, switch_id: str) -> None:
    with database.transaction() as connection:
        EventStore(database).append(
            connection,
            EventInput(
                event_type="account_switch.abandoned",
                aggregate_type="account_switch",
                aggregate_id=switch_id,
                payload={"by": "test", "reason": "closed"},
            ),
        )


def test_a_dead_reviewer_waits_while_its_account_switch_is_open(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
) -> None:
    """INFRA-537: a relaunch would re-register the seat under the
    switch's frozen linkage, which ``register_in`` refuses. The lane
    WAITS -- zero writes, nothing launched, the resume/abandon command
    named -- and relaunches on the first tick after the switch closes."""

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    _seed_open_account_switch(database, "switch-open-537")
    processes.answers[REVIEWER_SESSION] = False
    before = everything(database)

    outcome = asyncio.run(recovery.recover(PROJECT))

    assert outcome.status == "account_switch_in_progress"
    assert "switch-open-537" in str(outcome.detail)
    assert "account-switch resume" in str(outcome.detail)
    assert "account-switch abandon" in str(outcome.detail)
    assert everything(database) == before
    assert seater.calls == []
    assert active_seats(database) == [(1, REVIEWER_SESSION, REVIEWER_PROFILE)]

    _close_account_switch(database, "switch-open-537")
    again = asyncio.run(recovery.recover(PROJECT))
    assert again.status == "relaunched"
    assert len(seater.calls) == 1
    assert active_seats(database) == [(2, again.session_id, again.profile_alias)]


def test_a_switch_begun_during_the_launch_defers_the_install(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
) -> None:
    """INFRA-537: the race past the pre-check -- a switch begins while
    ``ensure`` runs. The install refuses ``account_switch_in_progress``
    (rolled back: the seat and channel are untouched) and the lane
    returns the wait instead of raising; after the switch closes, the
    next tick adopts the SAME launched session, launching nothing new."""

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    processes.answers[REVIEWER_SESSION] = False
    real_ensure = seater.ensure

    async def racing_ensure(**kwargs: Any) -> Any:
        result = await real_ensure(**kwargs)
        _seed_open_account_switch(database, "switch-race-537")
        return result

    seater.ensure = racing_ensure  # type: ignore[method-assign]

    outcome = asyncio.run(recovery.recover(PROJECT))

    assert outcome.status == "account_switch_in_progress"
    assert "switch-race-537" in str(outcome.detail)
    assert active_seats(database) == [(1, REVIEWER_SESSION, REVIEWER_PROFILE)]
    assert channel_of(database) == (SEAT_CELL, 1, "ready")
    launched = str(seater.calls[0]["session_id"])

    seater.ensure = real_ensure  # type: ignore[method-assign]
    _close_account_switch(database, "switch-race-537")
    processes.answers[launched] = True
    again = asyncio.run(recovery.recover(PROJECT))
    assert again.status == "relaunched"
    assert again.session_id == launched
    assert [call["session_id"] for call in seater.calls] == [launched, launched]
    assert active_seats(database) == [(2, launched, again.profile_alias)]


def test_release_refuses_while_the_seat_has_an_open_account_switch(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
) -> None:
    """INFRA-537: the review lease is part of the switch's frozen
    linkage, so ``--release`` on a dead seat mid-switch would strand the
    switch. It refuses with zero writes until the switch closes."""

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    processes.answers[REVIEWER_SESSION] = False
    relaunched = asyncio.run(recovery.recover(PROJECT))
    assert relaunched.status == "relaunched"  # the lane now holds a lease
    processes.answers[str(relaunched.session_id)] = False
    _seed_open_account_switch(database, "switch-release-537")
    before = everything(database)

    refused = recovery.release_lease(PROJECT)

    assert refused.status == "account_switch_in_progress"
    assert "switch-release-537" in str(refused.detail)
    assert everything(database) == before

    _close_account_switch(database, "switch-release-537")
    assert recovery.release_lease(PROJECT).status == "lease_released"


def test_a_crash_window_session_that_also_died_is_never_registered(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
) -> None:
    """INFRA-396 critique D-5. The crash-window reuse above hands the
    launched-but-unregistered session back to ``ensure``, which adopts
    its pane WITHOUT probing it. If that session also died, the old code
    registered a corpse and rotated the channel onto it -- one wasted
    channel generation, every unreviewed wake requeued twice -- and only
    converged on the following tick.

    Probing it first (the same tri-state probe, definitive ``False``
    only) makes the tick go straight to a fresh relaunch: ONE ``ensure``
    call, ONE new seat generation, and the channel generation advances
    by exactly one."""

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    orphan = "22222222-0000-4000-8000-000000000002"
    seed_managed_launch(
        database, cell_id=SEAT_CELL, session_id=orphan, profile_alias="max-b"
    )
    processes.answers[REVIEWER_SESSION] = False
    processes.answers[orphan] = False
    assert channel_of(database) == (SEAT_CELL, 1, "ready")

    outcome = asyncio.run(recovery.recover(PROJECT))

    assert outcome.status == "relaunched"
    assert outcome.session_id != orphan
    assert len(seater.calls) == 1
    assert active_seats(database) == [(2, str(outcome.session_id), "max-b")]
    # One generation, not two: the corpse was never registered.
    assert channel_of(database) == (SEAT_CELL, 2, "ready")

    before = everything(database)
    processes.answers[str(outcome.session_id)] = True
    assert asyncio.run(recovery.recover(PROJECT)).status == "seat_alive"
    assert everything(database) == before
    assert len(seater.calls) == 1


def test_a_hand_registered_seat_the_channel_does_not_name_is_never_rotated(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
) -> None:
    """INFRA-396 critique I-2. A LIVE Reviewer whose channel does not
    name it, registered by hand and never launched by this lane, is
    NOT the crash window of this mechanism's own install -- it is a
    healthy Reviewer whose operator re-registered it a different number
    of times than the channel was rotated. Rotating it would requeue
    the wake it is reviewing right now and supersede its seat packet.

    Zero writes, and the delivered wake is untouched."""

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    # A hand ``reviewer-seat register``: a new generation, no launch.
    hand_run = "33333333-0000-4000-8000-000000000001"
    ReviewerSeatRegistry(database, EventStore(database), now=lambda: NOW).register(
        PROJECT,
        session_id=hand_run,
        profile_alias="max-c",
        expected_generation=1,
    )
    _seed_delivered_wake(
        database, event_id="evt-inflight", thread_id=SEAT_CELL, generation=1
    )
    processes.answers[hand_run] = True
    before = everything(database)
    events_before = event_count(database)

    outcome = asyncio.run(recovery.recover(PROJECT))

    assert outcome.status == "seat_unmanaged"
    assert "reviewer-seat rotate" in str(outcome.detail)
    assert everything(database) == before
    assert event_count(database) == events_before
    assert seater.calls == []
    held = database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-inflight'"
    ).fetchone()
    assert str(held["state"]) == "delivered"


def test_the_daemon_tick_never_recovers_a_hand_launched_reviewer(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
) -> None:
    """INFRA-396 critique C-1 -- the safety property this whole slice
    turns on. A Reviewer seat with NO ``managed_launches`` row was
    started by a human, in a terminal this lane knows nothing about.
    ``managed_claude_worker_alive`` was never a precondition of that
    registration, so its ``False`` here is not evidence of death: it can
    simply mean the session id is not in that process's argv.

    Two whole daemon ticks over such a seat, with the probe reading
    definitively dead, must change NOTHING -- no lease, no
    registration, no second workspace beside a possibly-live
    hand-launched one, not one event."""

    team = teams.reserve(PROJECT, repo_path="/repo", integration_branch="main")
    teams.bind_fable(
        PROJECT,
        expected_generation=team.generation,
        cell_id=BUILDER_CELL,
        session_id=BUILDER_SESSION,
        profile_alias=BUILDER_PROFILE,
    )
    registry = ReviewerSeatRegistry(database, EventStore(database), now=lambda: NOW)
    registry.register(
        PROJECT, session_id=REVIEWER_SESSION, profile_alias=REVIEWER_PROFILE
    )
    processes.answers[REVIEWER_SESSION] = True
    assert asyncio.run(recovery.recover(PROJECT)).status == "seat_unmanaged"

    # ... and now the probe cannot see it.
    processes.answers[REVIEWER_SESSION] = False
    before = everything(database)
    events_before = event_count(database)

    first = asyncio.run(recovery.tick())
    second = asyncio.run(recovery.tick())

    assert [outcome.status for outcome in first] == [
        "seat_unmanaged",
        "channel_unbound",
    ]
    assert [outcome.status for outcome in second] == [
        "seat_unmanaged",
        "channel_unbound",
    ]
    assert everything(database) == before
    assert event_count(database) == events_before
    assert seater.calls == []
    assert "start-lane" in str(first[0].detail)


def test_start_lane_review_adopts_a_dead_hand_launched_reviewer(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
) -> None:
    """The other half of C-1: adoption is EXPLICIT and per project.
    ``start-lane --lane review`` passes ``adopt=True``.

    * A hand-launched Reviewer the probe proves ALIVE is still left
      completely alone -- the documented procedure is "stop it first".
    * One that is not provably alive is launched under management, and
      from then on the ordinary daemon tick owns it."""

    team = teams.reserve(PROJECT, repo_path="/repo", integration_branch="main")
    teams.bind_fable(
        PROJECT,
        expected_generation=team.generation,
        cell_id=BUILDER_CELL,
        session_id=BUILDER_SESSION,
        profile_alias=BUILDER_PROFILE,
    )
    ReviewerSeatRegistry(database, EventStore(database), now=lambda: NOW).register(
        PROJECT, session_id=REVIEWER_SESSION, profile_alias=REVIEWER_PROFILE
    )
    processes.answers[REVIEWER_SESSION] = True
    before = everything(database)

    alive = asyncio.run(recovery.recover(PROJECT, adopt=True))

    assert alive.status == "seat_unmanaged"
    assert everything(database) == before
    assert seater.calls == []

    processes.answers[REVIEWER_SESSION] = False
    adopted = asyncio.run(recovery.recover(PROJECT, adopt=True))

    assert adopted.status == "relaunched"
    assert adopted.profile_alias != BUILDER_PROFILE
    assert active_seats(database) == [(2, adopted.session_id, adopted.profile_alias)]
    # The first bind seeds the channel generation from the worker's.
    assert channel_of(database) == (SEAT_CELL, 2, "ready")
    # The daemon tick now owns it: the seat is managed from here on.
    processes.answers[str(adopted.session_id)] = False
    followed = asyncio.run(recovery.recover(PROJECT))
    assert followed.status == "relaunched"


def test_a_relaunch_that_keeps_failing_writes_nothing_and_reports_once(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
) -> None:
    """INFRA-396 critique C-2 -- the boundedness the notes claimed and
    the candidate did not have.

    A profile that is not logged in, an unaccepted folder-trust prompt
    or a cmux outage makes ``ensure`` raise on every single tick. With
    the registration moved BELOW the launch, five such ticks leave the
    active seat row and its generation byte-identical, grow the event
    total by at most one (the single deduped
    ``review_seat.relaunch_failed``), and hold exactly one review lease.
    The old order climbed the seat generation once per tick and wrote
    three events every 30 seconds, forever, with no command that
    stopped it."""

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    processes.answers[REVIEWER_SESSION] = False
    seater.error = RuntimeError("cmux refused the workspace")
    seat_before = active_seats(database)
    events_before = event_count(database)

    outcomes = asyncio.run(recovery.tick())
    assert [outcome.status for outcome in outcomes] == [
        "relaunch_failed",
        "channel_unbound",
    ]
    # INFRA-396 critique D-4: the detail is truthful about the ONE
    # durable thing a failed launch leaves behind -- the review lease,
    # taken before the launch and reused by the next attempt -- and it
    # names the command that gives the account back.
    detail = str(outcomes[0].detail)
    assert "start-lane" in detail
    assert "nothing was written" not in detail
    assert "lease on 'max-b' is held" in detail
    assert "--release" in detail
    settled = everything(database)

    for _ in range(4):
        again = asyncio.run(recovery.tick())
        assert [outcome.status for outcome in again] == [
            "relaunch_failed",
            "channel_unbound",
        ]
        # Every tick after the first is a strict no-op: the report
        # event is written once per project per process, not per tick.
        assert everything(database) == settled

    assert len(seater.calls) == 5
    assert active_seats(database) == seat_before
    assert event_count(database) <= events_before + 1
    assert [
        str(row["profile_alias"])
        for row in database.execute(
            "SELECT profile_alias FROM profile_leases WHERE project_key = ? "
            "AND lane_role = ?",
            (PROJECT, REVIEW_LANE),
        ).fetchall()
    ] == ["max-b"]
    # The channel never moved onto a seat whose workspace never existed.
    assert channel_of(database)[1] == 1
    assert (
        int(
            database.scalar(
                "SELECT count(*) FROM events WHERE event_type = "
                "'review_seat.relaunch_failed'"
            )
        )
        == 1
    )

    # ... and the clearing step works: the very next launch that
    # succeeds relaunches normally.
    seater.error = None
    recovered = asyncio.run(recovery.recover(PROJECT, adopt=True))
    assert recovered.status == "relaunched"
    assert active_seats(database) == [(2, recovered.session_id, "max-b")]


def test_a_second_cause_in_the_same_process_is_reported_once_too(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
) -> None:
    """INFRA-396 critique D-3. The dedupe is keyed on the CAUSE, not on
    the project: a daemon runs for days, so "not logged in" gets fixed
    and a week later cmux goes down in the same process. Latching until
    a SUCCESS left that second cause with zero journal records.

    Same bound as before -- one event per distinct cause per project per
    process, no durable state, no clearing command."""

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    processes.answers[REVIEWER_SESSION] = False

    def failures() -> int:
        return int(
            database.scalar(
                "SELECT count(*) FROM events WHERE event_type = "
                "'review_seat.relaunch_failed'"
            )
        )

    seater.error = RuntimeError("cmux refused the workspace")
    for _ in range(3):
        assert asyncio.run(recovery.recover(PROJECT)).status == "relaunch_failed"
    assert failures() == 1

    # A DIFFERENT cause, same process: reported exactly once more.
    seater.error = ValueError("profile max-b is not logged in")
    for _ in range(2):
        assert asyncio.run(recovery.recover(PROJECT)).status == "relaunch_failed"
    assert failures() == 2
    assert [
        json.loads(str(row["payload_json"]))["error"].split(":")[0]
        for row in database.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'review_seat.relaunch_failed' ORDER BY sequence"
        ).fetchall()
    ] == ["RuntimeError", "ValueError"]

    # A success still clears it: the first cause is reportable again.
    seater.error = None
    assert asyncio.run(recovery.recover(PROJECT)).status == "relaunched"
    seat = active_seats(database)[0]
    processes.answers[seat[1]] = False
    seater.error = RuntimeError("cmux refused the workspace")
    assert asyncio.run(recovery.recover(PROJECT)).status == "relaunch_failed"
    assert failures() == 3


def test_the_review_lane_holds_one_lease_and_release_frees_it(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    pool: ProfilePool,
) -> None:
    """INFRA-396 critique I-4. ``profile_leases`` has a unique index on
    ``(project_key, lane_role)``, and this lane writes its row under
    exactly that predicate -- so however many times a Reviewer is
    relaunched, the project holds exactly ONE review lease, and a
    relaunch that lands on a different alias releases the previous one
    in the same write.

    ``start-lane --lane review --release`` is the supported way to give
    the alias back (:meth:`ReviewSeatRecovery.release_lease`), which is
    what a ``profile_unavailable`` on another project needs."""

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    processes.answers[REVIEWER_SESSION] = False
    first = asyncio.run(recovery.recover(PROJECT))
    assert first.status == "relaunched"

    def leases() -> list[tuple[str, str]]:
        return [
            (str(row["profile_alias"]), str(row["project_key"]))
            for row in database.execute(
                "SELECT profile_alias, project_key FROM profile_leases "
                "WHERE lane_role = ?",
                (REVIEW_LANE,),
            ).fetchall()
        ]

    assert leases() == [(str(first.profile_alias), PROJECT)]

    # A relaunch onto a different alias: release the lane, make the old
    # alias ineligible, and recover again.
    released = recovery.release_lease(PROJECT)
    assert released.status == "lease_released"
    assert released.profile_alias == first.profile_alias
    assert leases() == []
    pool.record_health(
        ProfileHealth(
            profile_alias=str(first.profile_alias),
            eligible=False,
            reason="capped",
            last_checked_at=NOW,
        )
    )
    processes.answers[str(first.session_id)] = False
    second = asyncio.run(recovery.recover(PROJECT))

    assert second.status == "relaunched"
    assert second.profile_alias != first.profile_alias
    assert leases() == [(str(second.profile_alias), PROJECT)]

    # Idempotent, and it is the clearing command for a stuck lane.
    # The relaunched session is dead to the probe (``FakeProcesses``
    # answers ``False`` for a session no test declared), which is the
    # precondition D-2 adds.
    assert recovery.release_lease(PROJECT).profile_alias == second.profile_alias
    assert recovery.release_lease(PROJECT).status == "lease_absent"
    assert leases() == []


def test_release_refuses_while_this_project_s_reviewer_is_still_running(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
) -> None:
    """INFRA-396 critique D-2. ``--release`` frees the Max account the
    Reviewer is using: the durable ``profile_leases`` row AND the pool's
    ``active_project_count``, which are the only two things keeping a
    Builder off that account (``builder_profile_aliases`` reads
    ``development`` rows only). Doing that under a LIVE Reviewer puts
    two sessions on one subscription through a supported command with
    exit 0.

    So it refuses, with zero writes and a detail naming both the session
    and the one step that clears it. A dead seat releases exactly as
    before -- the test above."""

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    processes.answers[REVIEWER_SESSION] = False
    relaunched = asyncio.run(recovery.recover(PROJECT))
    assert relaunched.status == "relaunched"
    session = str(relaunched.session_id)
    processes.answers[session] = True
    before = everything(database)
    events_before = event_count(database)

    refused = recovery.release_lease(PROJECT)

    assert refused.status == "lease_held_by_live_seat"
    assert refused.session_id == session
    assert refused.profile_alias == relaunched.profile_alias
    assert session in str(refused.detail)
    assert "stop that Reviewer" in str(refused.detail)
    assert "--release" in str(refused.detail)
    # Zero writes: every whole row of every table, and the event total.
    assert everything(database) == before
    assert event_count(database) == events_before

    # An unknown probe answer fails closed the same way -- never a
    # release on a session ``ps`` could not speak for.
    processes.answers[session] = None
    assert recovery.release_lease(PROJECT).status == "lease_held_by_live_seat"
    assert everything(database) == before

    # ... and the clearing step works: stop the Reviewer, release.
    processes.answers[session] = False
    freed = recovery.release_lease(PROJECT)
    assert freed.status == "lease_released"
    assert freed.profile_alias == relaunched.profile_alias
    assert (
        database.execute(
            "SELECT 1 FROM profile_leases WHERE project_key = ? AND lane_role = ?",
            (PROJECT, REVIEW_LANE),
        ).fetchone()
        is None
    )


def test_an_admitted_wake_is_named_in_the_relaunch_event(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
) -> None:
    """INFRA-396 critique I-3. ``_requeue_wakes_held_by`` deliberately
    never touches an ``admitted`` wake -- settlement owns it -- so a
    relaunch can orphan the one review that was actually in flight.
    ``reviewer-seat bind|rotate`` prints those event ids for the
    operator; the automatic path must at least NAME them in the
    journal, or the orphaning is invisible. The wake row itself stays
    exactly as it was (INFRA-397 owes the hand-off)."""

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    _seed_delivered_wake(
        database, event_id="evt-admitted", thread_id=SEAT_CELL, generation=1
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET state = 'admitted' WHERE event_id = ?",
            ("evt-admitted",),
        )
    wake_before = tuple(
        database.execute(
            "SELECT * FROM wake_deliveries WHERE event_id = 'evt-admitted'"
        ).fetchone()
    )
    processes.answers[REVIEWER_SESSION] = False

    outcome = asyncio.run(recovery.recover(PROJECT))

    assert outcome.status == "relaunched"
    assert outcome.admitted_unsettled_event_ids == ("evt-admitted",)
    payload = json.loads(
        str(
            database.execute(
                "SELECT payload_json FROM events WHERE event_type = "
                "'review_seat.relaunched' ORDER BY sequence DESC LIMIT 1"
            ).fetchone()["payload_json"]
        )
    )
    assert payload["admitted_unsettled_event_ids"] == ["evt-admitted"]
    # Untouched: settlement still owns it.
    assert (
        tuple(
            database.execute(
                "SELECT * FROM wake_deliveries WHERE event_id = 'evt-admitted'"
            ).fetchone()
        )
        == wake_before
    )


def test_a_codex_routed_reviewer_project_is_never_touched(
    database: Database,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
) -> None:
    """A project whose merger role resolves to a non-seat runtime keeps
    its own thread: this lane reads it and returns, whatever the probe
    would have said."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels(project_key, thread_id, generation, "
            "state, integration_branch, created_at, updated_at) "
            "VALUES (?, 'thr-codex', 5, 'ready', 'main', ?, ?)",
            (OTHER_PROJECT, NOW_ISO, NOW_ISO),
        )
    before = everything(database)

    outcome = asyncio.run(recovery.recover(OTHER_PROJECT))

    assert outcome.status == "channel_not_seat_routed"
    assert everything(database) == before
    assert seater.calls == []
    assert processes.probed == []


# -- the two real entry points -------------------------------------------------


@pytest.fixture
def stubbed_collaborators(
    monkeypatch: pytest.MonkeyPatch, pool: ProfilePool, seater: FakeSeater
) -> None:
    """``start-lane --lane review`` composes its managed seater and
    profile pool through ``_open_rotation_collaborators``, which probes
    real profile config directories and talks to the cmux CLI. Only that
    composition is replaced; everything the command does with the result
    -- the real builder, the real recovery, the real channel store and
    pair service -- runs unchanged."""

    import hermes_orchestrator.cli as cli_module

    def _collaborators(*_args: Any, **_kwargs: Any) -> tuple[Any, FakeSeater]:
        return SimpleNamespace(profiles=pool), seater

    monkeypatch.setattr(cli_module, "_open_rotation_collaborators", _collaborators)


def test_start_lane_review_refuses_an_issue(repo: tuple[Path, Path]) -> None:
    """A Reviewer reviews whatever its channel delivers; it never holds
    an issue, so the flag is refused at the CLI boundary, nonzero."""

    result = invoke(
        [
            "--repo-root",
            str(repo[0]),
            "--state-dir",
            str(repo[1]),
            "start-lane",
            "--project",
            PROJECT,
            "--lane",
            "review",
            "--issue",
            "ENG-9",
            "--json",
        ]
    )

    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["error"] == "issue_not_permitted"


@pytest.mark.usefixtures("stubbed_collaborators")
def test_start_lane_review_seats_and_binds_a_reviewer_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
    repo: tuple[Path, Path],
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
) -> None:
    """``cli.main(["start-lane", "--lane", "review", ...])`` on a project
    whose Reviewer session is gone relaunches it, re-registers the seat
    and rotates the channel onto it -- and a second run, with the new
    session live, reports it and changes nothing."""

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    processes.answers[REVIEWER_SESSION] = False
    # The command opens its own Database over the same file, and
    # composes its own recovery -- which probes the real ``ps`` unless
    # the module attribute it resolves at construction is replaced.
    import hermes_orchestrator.review_seat_lane as lane_module

    launched: list[str] = []
    monkeypatch.setattr(
        lane_module,
        "managed_claude_worker_alive",
        lambda session_id: session_id in launched,
    )
    result = invoke(
        [
            "--repo-root",
            str(repo[0]),
            "--state-dir",
            str(repo[1]),
            "start-lane",
            "--project",
            PROJECT,
            "--lane",
            "review",
            "--json",
        ]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["status"] == "relaunched"
    assert payload["lane"] == REVIEW_LANE
    assert payload["profile"] != BUILDER_PROFILE
    assert payload["channel_generation"] == 2
    assert len(seater.calls) == 1
    assert seater.calls[0]["lane_role"] == REVIEW_LANE
    assert active_seats(database) == [(2, payload["session"], payload["profile"])]
    assert channel_of(database) == (SEAT_CELL, 2, "ready")

    # Idempotent: the same command against a live seat adopts it.
    launched.append(str(payload["session"]))
    before = everything(database)
    again = invoke(
        [
            "--repo-root",
            str(repo[0]),
            "--state-dir",
            str(repo[1]),
            "start-lane",
            "--project",
            PROJECT,
            "--lane",
            "review",
            "--json",
        ]
    )
    assert again.exit_code == 0, again.output
    assert json.loads(again.stdout)["status"] == "seat_alive"
    assert everything(database) == before
    assert len(seater.calls) == 1


@pytest.mark.usefixtures("stubbed_collaborators")
def test_start_lane_review_reports_an_ungated_profile_instead_of_raising(
    monkeypatch: pytest.MonkeyPatch,
    repo: tuple[Path, Path],
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
    profile_config_dirs: dict[str, Path],
) -> None:
    """Critique F3, at the CLI boundary: ``start-lane --lane review``
    exits 1 printing ``review_gate_missing`` and the clearing steps --
    never a traceback, and never silence.

    The existing end-to-end tests have no ``config/profiles.yaml`` in the
    repo root, so ``cli._seat_profile_config_dirs`` returns ``{}`` and
    the gate check is a no-op on every CLI path they cover. This test
    writes that file -- the same aliases and directories the pool leases
    from -- and hand-de-gates the two profiles the pool can hand this
    lane (``max-a`` is the Builder and excluded).
    """

    import hermes_orchestrator.review_seat_lane as lane_module

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    processes.answers[REVIEWER_SESSION] = False
    monkeypatch.setattr(
        lane_module, "managed_claude_worker_alive", lambda session_id: False
    )
    (repo[0] / "config" / "profiles.yaml").write_text(
        "profiles:\n"
        + "".join(
            f"  - alias: {alias}\n    config_dir: {directory}\n"
            for alias, directory in sorted(profile_config_dirs.items())
        ),
        encoding="utf-8",
    )
    for alias in ("max-b", "max-c"):
        (profile_config_dirs[alias] / "settings.json").write_text(
            "{}", encoding="utf-8"
        )
    before = everything(database)
    launches_before = len(seater.calls)

    result = invoke(
        [
            "--repo-root",
            str(repo[0]),
            "--state-dir",
            str(repo[1]),
            "start-lane",
            "--project",
            PROJECT,
            "--lane",
            "review",
            "--json",
        ]
    )

    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload["status"] == "review_gate_missing"
    assert payload["status"] in STATUSES
    assert "hermes-orchestrator hooks-install" in payload["detail"]
    assert "hooks-verify --profile" in payload["detail"]
    assert "Traceback" not in result.stderr
    assert len(seater.calls) == launches_before
    assert everything(database) == before


@pytest.mark.usefixtures("stubbed_collaborators")
def test_start_lane_review_adopts_and_reports_admitted_wakes(
    monkeypatch: pytest.MonkeyPatch,
    repo: tuple[Path, Path],
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
) -> None:
    """``start-lane --lane review`` IS the per-project opt-in (C-1): it
    adopts a Reviewer this lane never launched. Its JSON also carries
    the ``admitted_unsettled_event_ids`` report ``reviewer-seat
    bind|rotate`` print (I-3), so the one review that was in flight is
    never orphaned silently."""

    team = teams.reserve(PROJECT, repo_path="/repo", integration_branch="main")
    teams.bind_fable(
        PROJECT,
        expected_generation=team.generation,
        cell_id=BUILDER_CELL,
        session_id=BUILDER_SESSION,
        profile_alias=BUILDER_PROFILE,
    )
    ReviewerSeatRegistry(database, EventStore(database), now=lambda: NOW).register(
        PROJECT, session_id=REVIEWER_SESSION, profile_alias=REVIEWER_PROFILE
    )
    _seed_delivered_wake(
        database, event_id="evt-admitted", thread_id=SEAT_CELL, generation=1
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET state = 'admitted' WHERE event_id = ?",
            ("evt-admitted",),
        )
    import hermes_orchestrator.review_seat_lane as lane_module

    monkeypatch.setattr(
        lane_module, "managed_claude_worker_alive", lambda session_id: False
    )
    argv = [
        "--repo-root",
        str(repo[0]),
        "--state-dir",
        str(repo[1]),
        "start-lane",
        "--project",
        PROJECT,
        "--lane",
        "review",
        "--json",
    ]

    result = invoke(argv)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["status"] == "relaunched"
    assert payload["admitted_unsettled_event_ids"] == ["evt-admitted"]
    assert len(seater.calls) == 1
    assert processes.probed == []

    # ... and the lane's alias is given back by the one supported
    # clearing step, on the same command (I-4).
    released = invoke([*argv, "--release"])
    assert released.exit_code == 0, released.output
    assert json.loads(released.stdout)["status"] == "lease_released"
    assert json.loads(released.stdout)["profile"] == payload["profile"]
    assert (
        database.execute(
            "SELECT 1 FROM profile_leases WHERE project_key = ? AND lane_role = ?",
            (PROJECT, REVIEW_LANE),
        ).fetchone()
        is None
    )


def test_release_is_refused_outside_the_review_lane(
    repo: tuple[Path, Path],
) -> None:
    """``--release`` frees a REVIEW lane's alias and nothing else; the
    other lanes' leases belong to the cell lifecycle."""

    result = invoke(
        [
            "--repo-root",
            str(repo[0]),
            "--state-dir",
            str(repo[1]),
            "start-lane",
            "--project",
            PROJECT,
            "--lane",
            "development",
            "--release",
            "--json",
        ]
    )

    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["error"] == "release_requires_review_lane"


@pytest.mark.asyncio
async def test_the_daemon_maintenance_tick_relaunches_then_settles(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
) -> None:
    """The production daemon tick (``cli._run_daemon`` with ``once``)
    drives the same recovery: one pass relaunches and rebinds the dead
    Reviewer, and the next pass -- with the replacement live -- is a
    no-op."""

    await _seat_a_live_reviewer(database, teams, recovery, processes)
    processes.answers[REVIEWER_SESSION] = False

    await _run_daemon(
        FakeService(),
        once=True,
        interval=60,
        database=database,
        review_seat_recovery=recovery,
    )

    assert len(seater.calls) == 1
    session = str(seater.calls[0]["session_id"])
    assert active_seats(database) == [(2, session, seater.calls[0]["profile_alias"])]
    assert channel_of(database) == (SEAT_CELL, 2, "ready")

    processes.answers[session] = True
    before = everything(database)
    await _run_daemon(
        FakeService(),
        once=True,
        interval=60,
        database=database,
        review_seat_recovery=recovery,
    )

    assert len(seater.calls) == 1
    assert everything(database) == before


# -- INFRA-428 slice B: the lane's own checkout --------------------------------


def _recovery_with_checkout(
    base: ReviewSeatRecovery, ensure: Any
) -> ReviewSeatRecovery:
    """The ``recovery`` fixture, rebuilt with an ``ensure_checkout``.

    Rebuilt rather than reached into, so what these tests exercise is a
    real constructor argument on the real class -- the same one
    ``cli._review_seat_lane_recovery`` passes."""

    return ReviewSeatRecovery(
        database=base._database,
        events=base._events,
        channels=base._channels,
        teams=base._teams,
        seats=base._seats,
        profiles=base._profiles,
        launcher=base._launcher,
        merger_runtime=base._merger_runtime,
        project_keys=base._project_keys,
        ensure_checkout=ensure,
        worker_alive=base._worker_alive,
        now=base._now,
        ids=base._ids,
    )


def test_a_relaunch_provisions_the_lane_checkout_before_it_launches(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
) -> None:
    """INFRA-428 slice B: the review lane's checkout is validated (or
    provisioned) on the ONE path both entry points share, so
    ``start-lane --lane review`` and the daemon's maintenance tick can
    never launch into two different directories.

    Ordering is the assertion: the checkout is ensured BEFORE
    ``CmuxLeadSeater.ensure``, because the launch's cwd is that
    directory."""

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    processes.answers[REVIEWER_SESSION] = False
    order: list[str] = []
    ensured: list[str] = []

    def _ensure(project_key: str) -> None:
        ensured.append(project_key)
        order.append("checkout")

    original_ensure = seater.ensure

    async def _launch(**kwargs: Any) -> Any:
        order.append("launch")
        return await original_ensure(**kwargs)

    seater.ensure = _launch  # type: ignore[method-assign]
    outcome = asyncio.run(
        _recovery_with_checkout(recovery, _ensure).recover(PROJECT)
    )

    assert outcome.status == "relaunched", outcome
    assert ensured == [PROJECT]
    assert order == ["checkout", "launch"]


def test_a_refused_lane_checkout_is_a_zero_write_report(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
) -> None:
    """A foreign directory where the Reviewer's checkout belongs is
    REPORTED, never raised and never written around -- the same shape
    ``profile_unavailable`` and ``review_gate_missing`` already have on
    this lane.

    Raising would give ``start-lane --lane review`` a raw traceback and
    the daemon tick (which suppresses exceptions) no surface at all,
    every tick, forever -- the exact defect critique F3 fixed for the
    review gate. And because it runs before the lease, the launch and
    every write, a refusal costs zero durable state: the whole database
    is byte-identical, and no process was started. The detail carries
    the clearing step, which ``cells.ensure_lane_checkout`` names."""

    import hermes_orchestrator.cli as cli_module
    from hermes_orchestrator.cells import LaneCheckoutRefused

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    processes.answers[REVIEWER_SESSION] = False
    before = everything(database)
    launches_before = len(seater.calls)

    def _refuse(project_key: str) -> None:
        raise LaneCheckoutRefused(
            "review checkout /p/demo-review exists but is not a git worktree "
            "of /p/demo -- move or remove that directory to clear this"
        )

    outcome = asyncio.run(
        _recovery_with_checkout(recovery, _refuse).recover(PROJECT)
    )

    assert outcome.status == "lane_checkout_refused"
    # In the documented vocabulary, so the CLI's allow-list exits
    # nonzero on it and the status is not an undeclared one-off.
    assert outcome.status in STATUSES
    assert outcome.status not in cli_module._REVIEW_LANE_SUCCESS_STATUSES
    assert "move or remove that directory" in str(outcome.detail)
    assert everything(database) == before
    assert len(seater.calls) == launches_before


def test_every_reported_status_is_documented_in_the_runbook() -> None:
    """INFRA-428 slice B: ``lane_checkout_refused`` joined
    :data:`STATUSES`, and a status an operator can be shown must have a
    documented next step. Pins the whole vocabulary against
    ``docs/operations/reviewer-seat.md`` so the next status added
    without a runbook entry fails here rather than in front of an
    operator."""

    runbook = (
        Path(__file__).parent.parent / "docs/operations/reviewer-seat.md"
    ).read_text(encoding="utf-8")

    undocumented = [status for status in STATUSES if f"`{status}`" not in runbook]

    assert undocumented == []


# -- INFRA-515: profile-driven replacement ------------------------------------


def test_replace_relaunches_exactly_the_targeted_live_reviewer(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
) -> None:
    """``replace`` is the Reviewer owner a ``selected_workers`` rollout
    drives: the LIVE seat at the exact channel generation and session is
    relaunched through the managed path and rebound at the next
    generation (``replace_reviewer_member`` in the install)."""

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    assert channel_of(database) == (SEAT_CELL, 1, "ready")

    outcome = asyncio.run(
        recovery.replace(PROJECT, session_id=REVIEWER_SESSION, generation=1)
    )

    assert outcome is not None and outcome.status == "relaunched", outcome
    assert outcome.session_id != REVIEWER_SESSION
    assert active_seats(database) == [(2, outcome.session_id, outcome.profile_alias)]
    assert channel_of(database) == (SEAT_CELL, 2, "ready")
    assert len(seater.calls) == 1
    assert seater.calls[0]["session_id"] == outcome.session_id


def test_replace_of_a_generation_or_session_no_longer_live_writes_nothing(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
) -> None:
    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    before = everything(database)

    for session_id, generation in (
        (REVIEWER_SESSION, 2),
        (REVIEWER_SESSION, 0),
        ("11111111-0000-4000-8000-999999999999", 1),
        (None, 1),
    ):
        assert (
            asyncio.run(
                recovery.replace(PROJECT, session_id=session_id, generation=generation)
            )
            is None
        )
    assert everything(database) == before
    assert seater.calls == []


def test_replace_refuses_a_seat_this_lane_never_launched(
    database: Database,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
) -> None:
    """A seat without its managed-launch proof is not ours to replace:
    ``seat_unmanaged`` (whose detail names the adopting command), zero
    writes, nothing launched."""

    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    with database.transaction() as connection:
        connection.execute(
            "DELETE FROM managed_launches WHERE cell_id = ?", (SEAT_CELL,)
        )
    before = everything(database)

    outcome = asyncio.run(
        recovery.replace(PROJECT, session_id=REVIEWER_SESSION, generation=1)
    )

    assert outcome is not None and outcome.status == "seat_unmanaged"
    assert "start-lane" in str(outcome.detail)
    assert everything(database) == before
    assert seater.calls == []


def test_a_selected_reviewer_rollout_replaces_the_seat_end_to_end(
    database: Database,
    settings: Settings,
    teams: ProjectTeamService,
    recovery: ReviewSeatRecovery,
    processes: FakeProcesses,
    seater: FakeSeater,
    pool: ProfilePool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INFRA-515 correction df7c9fc7 5(i): a ``selected_workers`` row for
    this project's live Reviewer, driven by the daemon's own step
    (``cli._drive_profile_worker_rollouts``) through the REAL
    ``ReviewSeatRecovery.replace`` -- whose relaunch binds the next
    generation's package through the real merger ``SeatPackageBinder``,
    which runs launch-time profile selection. The row settles ``done``
    only once that package carries the row's revision."""

    import shutil

    from hermes_orchestrator import cli
    from hermes_orchestrator.instance_profiles import parse_worker_tokens

    shutil.copy(
        Path(__file__).parent.parent / "config" / "model-tiers.yaml",
        settings.repo_root / "config" / "model-tiers.yaml",
    )
    asyncio.run(_seat_a_live_reviewer(database, teams, recovery, processes))
    [rollout] = (
        cli._instance_profiles(settings, database)
        .apply_workers(
            # The instance overlay (a merger overlay is not a supported
            # role); the Reviewer's relaunch still selects its revision.
            document={"implementer": {"model": "sonnet"}},
            workers=parse_worker_tokens(f"{PROJECT}|merger|{SEAT_CELL}|1"),
            idempotency_key="reviewer-515",
            requested_by="operator-test",
        )
        .rollouts
    )
    assert rollout.target is not None
    assert rollout.target.session_id == REVIEWER_SESSION
    # The daemon composes the recovery from its runtime; here it is the
    # fixture's (same collaborators, doubles only at ps and cmux).
    composed: list[tuple[str, ...]] = []

    def compose(*args: Any, project_keys: Any, **kwargs: Any) -> Any:
        composed.append(tuple(project_keys))
        return recovery

    monkeypatch.setattr(cli, "_review_seat_lane_recovery", compose)
    runtime = SimpleNamespace(
        database=database, cmux_seater=object(), profile_pool=pool
    )

    def row() -> tuple[Any, ...]:
        return tuple(
            database.execute(
                "SELECT state, failure_reason FROM profile_rollouts "
                "WHERE rollout_id = ?",
                (rollout.rollout_id,),
            ).fetchone()
        )

    for _ in range(3):
        asyncio.run(cli._drive_profile_worker_rollouts(settings, runtime))
        if row()[0] != "pending":
            break
    assert row() == ("done", None)
    assert composed and set(composed) == {(PROJECT,)}
    assert len(seater.calls) == 1
    assert channel_of(database)[1:] == (2, "ready")
    package = database.execute(
        "SELECT canonical_json FROM role_package_snapshots JOIN "
        "seat_package_bindings USING (content_hash) "
        "WHERE seat_id = ? AND generation = 2",
        (SEAT_CELL,),
    ).fetchone()
    assert package is not None
    binding = json.loads(str(package[0]))["binding"]
    assert binding["profile_revision"] == rollout.revision_id
    # Settled: the next tick drives nothing and relaunches nothing.
    assert asyncio.run(cli._drive_profile_worker_rollouts(settings, runtime)) == ()
    assert len(seater.calls) == 1
