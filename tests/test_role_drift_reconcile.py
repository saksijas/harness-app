"""INFRA-579 S10: the role topology drift reconciler, end to end.

One real migrated SQLite database, a real ``load_settings`` over a real
``config/roles.yaml`` (rewritten and reloaded between legs -- the daemon
restart that changes the desired topology), the real
``reconcile_roles`` observer and, for the Claude Reviewer, the real
``ReviewSeatRecovery.switch_in`` over the real channel store, pair
service, seat registry and profile pool. Only the terminal/process
boundary is a double: the cmux seater and the liveness probe (the
``test_review_seat_lane`` doubles), a Codex switch owner (none exists in
production -- see ``_RoleDriftPorts``) and the ``rotate-lead`` owner a
Builder switch calls.
"""

# ruff: noqa: F811 -- the review-seat fixtures are imported by name so
# pytest can see them; same-named parameters are fixture requests.

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.agent_seat_port import SeatRef
from hermes_orchestrator.codex_merger import CodexMerger
from hermes_orchestrator.codex_rpc import CodexRequestFailed, CodexTimeout
from hermes_orchestrator.config import Settings, load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.instance_profiles import OwnerAnswer, WorkerTarget
from hermes_orchestrator.profiles import ProfilePool
from hermes_orchestrator.project_teams import ProjectTeamService
from hermes_orchestrator.review_seat_lane import ReviewSeatRecovery
from hermes_orchestrator.reviewer_channel_store import SeatReviewerChannels
from hermes_orchestrator.reviewer_seats import ReviewerSeatRegistry
from hermes_orchestrator.role_drift_reconcile import (
    AGGREGATE_TYPE,
    EPISODE_STARTED,
    FENCE_PREFIX,
    START_REQUESTED,
    SWITCH_AGGREGATE_TYPE,
    BuilderRotationSwitch,
    Episode,
    ReviewerCodexSwitch,
    ReviewerSeatSwitch,
    RoleDriftReconciler,
    SeatIdentity,
    StepAnswer,
    UnavailableSwitch,
    _journal_start_sent_in,
    aggregate_id,
    builder_drain_blocker,
    fold,
    merger_drain_blocker,
    observe_seat,
    reconciling_status,
    unresolved_start,
    unresolved_starts,
)
from hermes_orchestrator.role_packages import RolePackageStore
from hermes_orchestrator.role_reconcile import reconcile_roles
from hermes_orchestrator.runtime import resolve_prompt_file
from hermes_orchestrator.seat_packages import SeatPackageBinder
from tests.test_cli import invoke
from tests.test_codex_merger import FakeRpc
from tests.test_review_seat_lane import (  # noqa: F401  (pytest fixtures)
    _ROLES,
    BUILDER_CELL,
    BUILDER_PROFILE,
    BUILDER_SESSION,
    NOW,
    NOW_ISO,
    PROJECT,
    SEAT_CELL,
    FakeProcesses,
    FakeSeater,
    _seat_a_live_reviewer,
    _seed_delivered_wake,
    channel_of,
    database,
    pool,
    processes,
    profile_config_dirs,
    repo,
    seater,
)

NEW_BUILDER_SESSION = "b0b0b0b0-0000-4000-8000-0000000579b2"
CODEX_THREAD = "thr-codex-579"

_CODEX_V2 = """\
  codex-merger-next:
    kind: merger
    purpose: Bounded merger/reviewer on the next Codex model
    runtime: codex
    model: gpt-5.7-sol
    visible_panel: true
    role_package: bounded-merger-v1
    wake_route: none
"""


def write_roles(
    repo: tuple[Path, Path],
    *,
    implementer: str = "fable",
    merger: str = "claude-merger",
) -> None:
    """Rewrite ``config/roles.yaml``: the Builder template's model and the
    ``demo`` merger assignment's template."""

    text = _ROLES.replace("    model: fable\n", f"    model: {implementer}\n", 1)
    text = text.replace("defaults:\n", _CODEX_V2 + "defaults:\n", 1).replace(
        "  - project: demo\n    role: claude-merger\n",
        f"  - project: demo\n    role: {merger}\n",
        1,
    )
    (repo[0] / "config" / "roles.yaml").write_text(text, encoding="utf-8")


# -- a "daemon" composed over one loaded settings ------------------------------


@dataclass
class Daemon:
    """What one daemon process composes from ``load_settings``: the
    topology, the package binder, and the review-lane recovery."""

    settings: Settings
    binder: SeatPackageBinder
    recovery: ReviewSeatRecovery
    channels: SeatReviewerChannels


def boot(
    repo: tuple[Path, Path],
    database: Database,
    pool: ProfilePool,
    seater: FakeSeater,
    processes: FakeProcesses,
    profile_config_dirs: dict[str, Path],
    sessions: Any,
) -> Daemon:
    settings = load_settings(*repo)
    assert settings.topology is not None and settings.topology_error is None
    store = RolePackageStore(database)

    def binder() -> SeatPackageBinder:
        return SeatPackageBinder(
            store, settings=settings, prompt_resolver=resolve_prompt_file
        )

    def merger(key: str) -> Any:
        return settings.roles.resolve(key, "merger")

    channels = SeatReviewerChannels(
        database=database,
        projects=settings.projects,
        now=lambda: NOW,
        merger_binding=merger,
        package_binder=binder(),
        package_store=store,
    )
    teams = ProjectTeamService(
        database, now=lambda: NOW, merger_binding=merger, package_binder=binder()
    )
    recovery = ReviewSeatRecovery(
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
        merger_runtime=lambda key: str(merger(key).runtime),
        project_keys=(PROJECT,),
        worker_alive=processes,
        now=lambda: NOW,
        ids=lambda: next(sessions),
    )
    return Daemon(settings, binder(), recovery, channels)


class FakeCodexSwitch:
    """The Codex switch owner production lacks (see the report's open
    question): moves the channel onto a Codex thread at the next
    generation and binds the configured Codex merger package there, then
    retires the old seat's bindings."""

    def __init__(self, database: Database, daemon: Daemon) -> None:
        self._database = database
        self._daemon = daemon
        self.starts: list[dict[str, object]] = []

    def drain_blocker(self, episode: Episode) -> StepAnswer | None:
        return merger_drain_blocker(self._database, episode.project_key, episode.old)

    async def start(self, episode: Episode) -> StepAnswer:
        if observe_seat(self._database, PROJECT, "merger") != episode.old:
            return StepAnswer.ok()
        self.starts.append(episode.old.as_dict())
        snapshot = self._daemon.binder.preview_snapshot(PROJECT, "merger")
        assert snapshot is not None
        store = RolePackageStore(self._database)
        generation = episode.old.generation + 1
        merger = self._daemon.settings.roles.resolve(PROJECT, "merger")
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE reviewer_channels SET thread_id = ?, generation = ?, "
                "prior_thread_id = ?, updated_at = ? WHERE project_key = ? "
                "AND thread_id = ? AND generation = ?",
                (
                    CODEX_THREAD,
                    generation,
                    episode.old.seat_id,
                    NOW_ISO,
                    PROJECT,
                    episode.old.seat_id,
                    episode.old.generation,
                ),
            )
            store.store_in(connection, snapshot)
            store.bind_in(connection, CODEX_THREAD, generation, snapshot)
            # The pair's reviewer member follows the channel, as every
            # real channel move's install transaction does.
            connection.execute(
                "UPDATE project_teams SET sol_thread_id = ?, sol_generation = ?, "
                "sol_model = ?, sol_provider = ? WHERE project_key = ? "
                "AND sol_thread_id = ?",
                (
                    CODEX_THREAD,
                    generation,
                    merger.model,
                    merger.provider,
                    PROJECT,
                    episode.old.seat_id,
                ),
            )
        return StepAnswer.ok()

    def move(self, episode: Episode) -> StepAnswer:
        assert episode.new is not None
        thread, generation, _ = channel_of(self._database)
        if (thread, generation) != (episode.new.seat_id, episode.new.generation):
            return StepAnswer.wait("channel_not_moved", "", "")
        return StepAnswer.ok()

    def retire(self, episode: Episode) -> StepAnswer:
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE worker_bindings SET state = 'retired', retired_at = ?, "
                "retired_reason = 'role_drift' WHERE cell_id = ? "
                "AND session_id = ? AND state = 'active'",
                (NOW_ISO, episode.old.seat_id, episode.old.session_id),
            )
            connection.execute(
                "UPDATE cmux_surface_bindings SET state = 'closed', updated_at = ? "
                "WHERE cell_id = ? AND session_id = ? AND state = 'active'",
                (NOW_ISO, episode.old.seat_id, episode.old.session_id),
            )
        return StepAnswer.ok()


class CodexApp(FakeRpc):
    """The schema-faithful ``FakeRpc`` App Server, stateful where the
    switch depends on it: ``thread/read``/``thread/resume`` answer with
    the thread's OWN id and the configured model/provider, and a task
    ``thread/name/set`` names is listed by ``thread/list`` from then on
    (so a created task is re-discoverable, as in Codex)."""

    def __init__(self, model: str, provider: str) -> None:
        super().__init__()
        self.model = model
        self.provider = provider
        self.named: dict[str, str] = {}

    def name_task(self, thread_id: str, name: str = f"Reviewer: {PROJECT}") -> None:
        self.named[thread_id] = name
        self.set_thread_list(
            archived=False,
            pages=[{"data": [{"id": tid, "name": n} for tid, n in self.named.items()]}],
        )

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        values = params or {}
        if method in ("thread/read", "thread/resume") and method not in (
            self._failures
        ):
            self._validate(method, params)
            self.requests.append((method, params))
            return {
                "thread": {
                    "id": values["threadId"],
                    "model": self.model,
                    "modelProvider": self.provider,
                }
            }
        result = await super().request(method, params, timeout)
        if method == "thread/name/set":
            self.name_task(str(values["threadId"]), str(values["name"]))
        return result

    def count(self, method: str) -> int:
        return self.methods.count(method)


@dataclass
class CodexSide:
    """What a daemon on a Codex merger composes for the switch: the
    RPC-backed channel store over the App Server, and the pair service."""

    app: CodexApp
    merger: CodexMerger
    switch: ReviewerCodexSwitch


def codex_side(
    database: Database,
    daemon: Daemon,
    repo: tuple[Path, Path],
    app: CodexApp | None = None,
) -> CodexSide:
    if app is None:
        app = CodexApp("", "")

    def merger_binding(key: str) -> Any:
        return daemon.settings.roles.resolve(key, "merger")

    merger = CodexMerger(
        rpc=app,
        database=database,
        projects=daemon.settings.projects,
        prompt_file=repo[0] / "prompts" / "codex-merger.md",
        now=lambda: NOW,
        merger_binding=merger_binding,
        package_binder=daemon.binder,
    )
    # The App Server's tasks run exactly what this daemon configures.
    app.model, app.provider = merger._configured_identity(PROJECT)
    teams = ProjectTeamService(
        database,
        now=lambda: NOW,
        merger_binding=merger_binding,
        package_binder=daemon.binder,
    )
    switch = ReviewerCodexSwitch(
        database, lambda _key: merger, lambda: teams, now=lambda: NOW
    )
    return CodexSide(app, merger, switch)


#: The switch journal of one create-mode Codex switch, start to settled.
CREATE_STEPS = ["fence", "start_sent", "created", "start", "resolved"]


def episode_id(database: Database) -> str:
    """The open (or last) merger episode's id."""

    return str(
        [p for t, p in journal(database, "merger") if t == EPISODE_STARTED][-1][
            "episode_id"
        ]
    )


def switch_steps(database: Database) -> list[str]:
    return [
        event.event_type.removeprefix("merger_switch.")
        for event in EventStore.for_aggregate(
            database, SWITCH_AGGREGATE_TYPE, aggregate_id(PROJECT, "merger")
        )
    ]


def roles_status_merger(repo: tuple[Path, Path]) -> dict[str, Any]:
    """The merger row of the REAL ``roles status --json`` command."""

    import json

    result = invoke(
        [
            "--repo-root",
            str(repo[0]),
            "--state-dir",
            str(repo[1]),
            "roles",
            "status",
            "--project",
            PROJECT,
            "--json",
        ]
    )
    assert result.exit_code == 0, result.output
    (row,) = [
        role
        for role in json.loads(result.stdout)["roles"]
        if role["kind"] == "merger" and role["project_key"] == PROJECT
    ]
    return row


def total_rows(database: Database) -> tuple[int, ...]:
    return tuple(
        int(database.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"])
        for table in (
            "events",
            "reviewer_channels",
            "project_teams",
            "worker_bindings",
            "cmux_surface_bindings",
            "seat_package_bindings",
        )
    )


def channel_row(database: Database) -> dict[str, Any]:
    row = database.execute(
        "SELECT * FROM reviewer_channels WHERE project_key = ?", (PROJECT,)
    ).fetchone()
    return dict(row)


@dataclass
class FakeRotateLead:
    """The ``_ProfileWorkerReplacer._builder`` owner, as the durable rows
    ``request_rotation`` + ``rotate-lead`` leave: the first call files
    the checkpoint (``awaiting_checkpoint``); the next rotates -- retires
    generation 1, binds the new session at generation 2 with a new lead
    surface and the daemon's CURRENT implementer package."""

    database: Database
    daemon: Daemon
    targets: list[WorkerTarget] = field(default_factory=list)

    async def __call__(self, target: WorkerTarget) -> OwnerAnswer:
        self.targets.append(target)
        if len(self.targets) == 1:
            return OwnerAnswer(note="awaiting_checkpoint")
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE worker_bindings SET state = 'retired', retired_at = ?, "
                "retired_reason = 'rotated' WHERE cell_id = ? AND session_id = ?",
                (NOW_ISO, target.seat_id, target.session_id),
            )
            connection.execute(
                "UPDATE cmux_surface_bindings SET state = 'closed', updated_at = ? "
                "WHERE cell_id = ? AND session_id = ?",
                (NOW_ISO, target.seat_id, target.session_id),
            )
            connection.execute(
                "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
                "session_id, profile_alias, state, bound_at) "
                "VALUES (?, ?, 2, ?, ?, 'active', ?)",
                (
                    f"wb-{BUILDER_CELL}-2",
                    BUILDER_CELL,
                    NEW_BUILDER_SESSION,
                    BUILDER_PROFILE,
                    NOW_ISO,
                ),
            )
        seed_lead_surface(self.database, NEW_BUILDER_SESSION, generation=2)
        assert self.daemon.binder.bind_seat(BUILDER_CELL, 2, PROJECT, "implementer")
        return OwnerAnswer()


class Ports:
    def __init__(self, **routes: Any) -> None:
        self.routes = routes

    def switch_for(self, route: str) -> Any:
        return self.routes.get(route) or UnavailableSwitch("route_unsupported", route)


def seed_lead_surface(database: Database, session_id: str, *, generation: int) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO cmux_surface_bindings(binding_id, role, project_key, "
            "cell_id, session_id, profile_alias, workspace_uuid, surface_uuid, "
            "generation, state, created_at, updated_at, lane_role) "
            "VALUES (?, 'lead', ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, 'development')",
            (
                f"cb-{BUILDER_CELL}-{generation}",
                PROJECT,
                BUILDER_CELL,
                session_id,
                BUILDER_PROFILE,
                f"ws-b{generation}",
                f"sf-b{generation}",
                generation,
                NOW_ISO,
                NOW_ISO,
            ),
        )


def seed_stopped(database: Database, session_id: str) -> None:
    with database.transaction() as connection:
        EventStore(database).append(
            connection,
            EventInput(
                event_type="lead_turn.stopped",
                aggregate_type="lead_session",
                aggregate_id=session_id,
                actor="lead",
                payload={},
                occurred_at=(NOW + timedelta(seconds=1)).isoformat(),
            ),
        )


def tick_lane(reconciler: RoleDriftReconciler, lane_role: str) -> Any:
    outcomes = asyncio.run(reconciler.tick())
    return next(o for o in outcomes if o.lane_role == lane_role)


def row_of(database: Database, daemon: Daemon, lane_role: str) -> Any:
    view = reconcile_roles(
        database, daemon.settings.topology, project_keys=[PROJECT], now=NOW
    )
    return next(
        role
        for role in view.roles
        if role.project_key == PROJECT and role.lane_role == lane_role
    )


def journal(database: Database, lane_role: str) -> list[tuple[str, dict[str, Any]]]:
    return [
        (event.event_type, event.payload)
        for event in EventStore.for_aggregate(
            database, AGGREGATE_TYPE, aggregate_id(PROJECT, lane_role)
        )
    ]


def last_clearing(database: Database) -> str:
    """The clearing of the merger lane's newest journaled wait."""

    return next(
        str(payload["clearing"])
        for event_type, payload in reversed(journal(database, "merger"))
        if "clearing" in payload
    )


def run_until_settled(
    reconciler: RoleDriftReconciler, lane_role: str, limit: int = 12
) -> list[tuple[str, str | None, str | None]]:
    """Tick until the lane's outcome is ``idle``; every other outcome is
    one step. Returns ``(action, step, reason)`` per tick."""

    trail: list[tuple[str, str | None, str | None]] = []
    for _ in range(limit):
        outcomes = asyncio.run(reconciler.tick())
        outcome = next(o for o in outcomes if o.lane_role == lane_role)
        trail.append((outcome.action, outcome.step, outcome.reason))
        assert outcome.action != "error", outcome.detail
        if outcome.action == "idle":
            return trail
    raise AssertionError(f"did not settle: {trail} {outcome.detail}")


@pytest.fixture
def sessions() -> Any:
    return iter(f"22222222-0000-4000-8000-{index:012d}" for index in range(1, 50))


@pytest.fixture
def boot_daemon(
    repo: tuple[Path, Path],
    database: Database,
    pool: ProfilePool,
    seater: FakeSeater,
    processes: FakeProcesses,
    profile_config_dirs: dict[str, Path],
    sessions: Any,
) -> Any:
    def _boot(**roles: str) -> Daemon:
        write_roles(repo, **roles)
        return boot(
            repo, database, pool, seater, processes, profile_config_dirs, sessions
        )

    return _boot


async def _live_claude_reviewer(
    database: Database, daemon: Daemon, processes: FakeProcesses
) -> None:
    teams = ProjectTeamService(
        database,
        now=lambda: NOW,
        merger_binding=lambda key: daemon.settings.roles.resolve(key, "merger"),
        package_binder=daemon.binder,
    )
    await _seat_a_live_reviewer(database, teams, daemon.recovery, processes)


def reconciler_for(
    database: Database, daemon: Daemon, **routes: Any
) -> RoleDriftReconciler:
    return RoleDriftReconciler(
        database,
        daemon.settings.topology,
        Ports(**routes),
        project_keys=(PROJECT,),
        now=lambda: NOW,
    )


class _Killed(BaseException):
    """The process dies mid-RPC (SIGKILL): nothing after it runs."""


def killed_tick(reconciler: RoleDriftReconciler, lane_role: str) -> None:
    """One tick whose process is SIGKILLed mid-step: no ``except`` runs,
    so whatever the step committed before the kill (a fence) stays."""

    with pytest.raises(_Killed):
        tick_lane(reconciler, lane_role)


# -- acceptance ------------------------------------------------------------------


def daemon_runtime(
    database: Database,
    *,
    seater: FakeSeater | None = None,
    pool: ProfilePool | None = None,
    side: CodexSide | None = None,
) -> Any:
    """The ``Runtime`` fields ``cli._RoleDriftPorts`` composes from: the
    daemon's database, its merge flow (on a Codex merger: the RPC-backed
    channel store over the App Server double), its managed cmux seater
    (the terminal double) and its profile pool."""

    from types import SimpleNamespace

    return SimpleNamespace(
        database=database,
        merge_flow=(
            None if side is None else SimpleNamespace(rpc=side.app, merger=side.merger)
        ),
        cmux_seater=seater,
        profile_pool=pool,
    )


def drive_until_settled(
    settings: Settings, runtime: Any, lane_role: str, limit: int = 12
) -> list[tuple[str, str | None, str | None]]:
    """``run_until_settled`` through the DAEMON's step: each tick is one
    ``cli._drive_role_drift_reconcile`` over the production
    ``_RoleDriftPorts`` (``PROJECT`` opted in)."""

    from hermes_orchestrator import cli

    enabled = _with_flag(settings, True)
    trail: list[tuple[str, str | None, str | None]] = []
    for _ in range(limit):
        outcomes = asyncio.run(
            cli._drive_role_drift_reconcile(enabled, runtime, reported={})
        )
        assert not isinstance(outcomes, str)
        outcome = next(
            o
            for o in outcomes
            if o.project_key == PROJECT and o.lane_role == lane_role  # type: ignore[attr-defined]
        )
        trail.append((outcome.action, outcome.step, outcome.reason))  # type: ignore[attr-defined]
        assert outcome.action != "error", outcome.detail  # type: ignore[attr-defined]
        if outcome.action == "idle":  # type: ignore[attr-defined]
            return trail
    raise AssertionError(f"did not settle: {trail}")


def write_profiles_yaml(
    repo: tuple[Path, Path], profile_config_dirs: dict[str, Path]
) -> None:
    """``config/profiles.yaml`` over the pool's own aliases and hook-gated
    directories, so the production review-lane composition
    (``cli._seat_profile_config_dirs``) proves the real gate."""

    (repo[0] / "config" / "profiles.yaml").write_text(
        "profiles:\n"
        + "".join(
            f"  - alias: {alias}\n    config_dir: {directory}\n"
            for alias, directory in sorted(profile_config_dirs.items())
        ),
        encoding="utf-8",
    )


def test_merger_flips_claude_to_codex_to_claude_to_codex_with_no_hand_steps(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    seater: FakeSeater,
    pool: ProfilePool,
    profile_config_dirs: dict[str, Path],
    repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INFRA-579 S11 acceptance, through the DAEMON's entry point: every
    hop is driven by ``cli._drive_role_drift_reconcile`` over the
    production ``_RoleDriftPorts`` -- the Codex hops through
    ``ReviewerCodexSwitch`` over the RPC-backed channel store, the Claude
    hop through ``ReviewSeatRecovery.switch_in`` as
    ``_review_seat_lane_recovery`` composes it. Doubles only at the
    boundary: the App Server (``CodexApp``), the cmux seater and the
    ``ps`` liveness probe. Each hop ends ``adopted`` / ``identity
    matches`` in the real ``roles status --json``; the second hop onto
    Codex re-adopts the task the first one created (one
    ``thread/start`` in total), and each hop changes the merger driver
    split, so the daemon's split watch asks for its restart."""

    import hermes_orchestrator.review_seat_lane as lane_module
    from hermes_orchestrator import cli

    write_profiles_yaml(repo, profile_config_dirs)
    # The review lane's ``ps`` probe (the production composition resolves
    # this module attribute at construction).
    monkeypatch.setattr(lane_module, "managed_claude_worker_alive", processes)
    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    start = roles_status_merger(repo)
    assert (start["status"], start["reason"]) == ("adopted", "identity matches")
    old_seat = observe_seat(database, PROJECT, "merger")
    assert old_seat is not None and old_seat.seat_id == SEAT_CELL
    seat_session = old_seat.session_id
    one_hop = [
        ("started", None, None),
        ("step", "drain", None),
        ("step", "start", None),
        ("step", "move", None),
        ("step", "retire", None),
        ("completed", "adopt", None),
        ("idle", None, None),
    ]

    # Hop 1: restart on a codex merger. No task exists: one is created.
    codex = boot_daemon(merger="codex-merger")
    assert roles_status_merger(repo)["status"] == "drift"
    side = codex_side(database, codex, repo)
    runtime = daemon_runtime(database, seater=seater, pool=pool, side=side)
    watch = cli._MergerSplitWatch(codex.settings, runtime)  # type: ignore[arg-type]
    assert watch.composed == (PROJECT,)
    assert drive_until_settled(codex.settings, runtime, "merger") == one_hop
    assert watch.check()  # the channel left the seat driver: restart
    assert side.app.count("thread/start") == 1
    after_codex = roles_status_merger(repo)
    assert (after_codex["status"], after_codex["reason"]) == (
        "adopted",
        "identity matches",
    )
    row = channel_row(database)
    assert (row["thread_id"], row["generation"], row["state"]) == (
        "thr_demo",
        2,
        "ready",
    )
    assert row["prior_thread_id"] == SEAT_CELL
    assert row["model_verified_at"] is not None and row["configured_at"] is not None
    team = ProjectTeamService(database).live_team(PROJECT)
    assert team is not None
    assert (team.sol_thread_id, team.sol_generation) == ("thr_demo", 2)
    # The old seat is retired and its pane handed to the residual sweep.
    assert (
        database.execute(
            "SELECT 1 FROM worker_bindings WHERE session_id = ? AND state = 'active'",
            (seat_session,),
        ).fetchone()
        is None
    )
    assert {
        str(r["state"])
        for r in database.execute(
            "SELECT state FROM cmux_surface_bindings WHERE session_id = ?",
            (seat_session,),
        ).fetchall()
    } == {"residual"}
    assert switch_steps(database) == CREATE_STEPS
    assert unresolved_start(database, PROJECT) is None
    assert side.app.named == {"thr_demo": f"Reviewer: {PROJECT}"}

    # Hop 2: back on the claude merger. The relaunched daemon composes no
    # Codex stack; the switch-in is the production review-lane recovery.
    back = boot_daemon(merger="claude-merger")
    assert roles_status_merger(repo)["status"] == "drift"
    runtime = daemon_runtime(database, seater=seater, pool=pool)
    assert [
        action for action, _, _ in drive_until_settled(back.settings, runtime, "merger")
    ] == [action for action, _, _ in one_hop]
    final = roles_status_merger(repo)
    assert (final["status"], final["reason"]) == ("adopted", "identity matches")
    assert channel_of(database) == (SEAT_CELL, 3, "ready")
    assert len(seater.calls) == 1 and seater.calls[0]["cell_id"] == SEAT_CELL

    # Hop 3: codex again -- the task hop 1 created is RE-ADOPTED.
    again = boot_daemon(merger="codex-merger")
    side3 = codex_side(database, again, repo, app=side.app)
    runtime = daemon_runtime(database, seater=seater, pool=pool, side=side3)
    watch = cli._MergerSplitWatch(again.settings, runtime)  # type: ignore[arg-type]
    assert watch.composed == (PROJECT,)
    assert drive_until_settled(again.settings, runtime, "merger") == one_hop
    assert watch.check()
    assert side.app.count("thread/start") == 1
    assert channel_of(database) == ("thr_demo", 4, "ready")
    last = roles_status_merger(repo)
    assert (last["status"], last["reason"]) == ("adopted", "identity matches")

    types = [event_type for event_type, _ in journal(database, "merger")]
    assert types.count(EPISODE_STARTED) == 3
    assert types.count(START_REQUESTED) == 3
    assert reconciling_status(database, PROJECT, "merger") is None
    # Only the Codex hops journal (hop 3 re-adopts: no thread/start).
    assert switch_steps(database) == [*CREATE_STEPS, "fence", "start"]


def test_switching_to_codex_re_adopts_the_existing_reviewer_task(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
) -> None:
    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)
    side.app.name_task("thr-prior-reviewer")
    reconciler = reconciler_for(database, codex, reviewer_codex=side.switch)
    run_until_settled(reconciler, "merger")
    assert side.app.count("thread/start") == 0
    assert channel_of(database) == ("thr-prior-reviewer", 2, "ready")
    fence = next(
        event.payload
        for event in EventStore.for_aggregate(
            database, SWITCH_AGGREGATE_TYPE, aggregate_id(PROJECT, "merger")
        )
        if event.event_type == "merger_switch.start"
    )
    assert (fence["mode"], fence["target"]) == ("adopt", "thr-prior-reviewer")
    shown = roles_status_merger(repo)
    assert (shown["status"], shown["reason"]) == ("adopted", "identity matches")


def test_a_codex_drain_refusal_writes_zero_rows(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
) -> None:
    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    _seed_delivered_wake(database, event_id="wake-9", thread_id=SEAT_CELL, generation=1)
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)
    reconciler = reconciler_for(database, codex, reviewer_codex=side.switch)
    assert tick_lane(reconciler, "merger").action == "started"
    first = tick_lane(reconciler, "merger")
    assert (first.action, first.step, first.reason) == (
        "waiting",
        "drain",
        "drain_pending",
    )
    before = total_rows(database)
    channel = channel_row(database)
    for _ in range(3):
        outcome = tick_lane(reconciler, "merger")
        assert (outcome.step, outcome.reason) == ("drain", "drain_pending")
    assert total_rows(database) == before
    assert channel_row(database) == channel
    assert switch_steps(database) == []
    assert side.app.requests == []


def test_replaying_a_completed_codex_switch_is_a_no_op(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
) -> None:
    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)
    reconciler = reconciler_for(database, codex, reviewer_codex=side.switch)
    run_until_settled(reconciler, "merger")
    before, calls = total_rows(database), len(side.app.requests)
    channel = channel_row(database)
    for _ in range(3):
        assert tick_lane(reconciler, "merger").action == "idle"
    # Replaying the switch's own steps against the completed episode.
    (episode_started,) = [
        payload
        for event_type, payload in journal(database, "merger")
        if event_type == EPISODE_STARTED
    ]
    from hermes_orchestrator.role_drift_reconcile import fold

    episode, _ = fold(
        EventStore.for_aggregate(
            database, AGGREGATE_TYPE, aggregate_id(PROJECT, "merger")
        )
    )
    assert episode is not None and episode.state != "open"
    assert asyncio.run(side.switch.start(episode)).reason == "channel_moved"
    side.switch.release(episode)
    assert side.switch.retire(episode).done
    assert total_rows(database) == before
    assert channel_row(database) == channel
    assert side.app.count("thread/start") == 1
    assert episode_started["route"] == "reviewer_codex"
    assert len(side.app.requests) >= calls


def test_a_crash_between_fence_and_install_recovers_on_the_next_tick(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)
    real_install = side.merger.complete_replacement

    def crash(*args: Any, **kwargs: Any) -> Any:
        raise _Killed("daemon killed before the install")

    monkeypatch.setattr(side.merger, "complete_replacement", crash)
    reconciler = reconciler_for(database, codex, reviewer_codex=side.switch)
    assert tick_lane(reconciler, "merger").action == "started"
    assert tick_lane(reconciler, "merger").step == "drain"
    killed_tick(reconciler, "merger")
    fenced = channel_row(database)
    assert (fenced["thread_id"], fenced["generation"], fenced["state"]) == (
        SEAT_CELL,
        1,
        "replacing",
    )
    assert str(fenced["replacement_reason"]).startswith(FENCE_PREFIX)
    assert fenced["replacement_reason"] == f"{FENCE_PREFIX}{episode_id(database)}"
    assert switch_steps(database) == ["fence", "start_sent", "created", "start"]
    # B2: the created id is recorded on the write-ahead record at once.
    record = unresolved_start(database, PROJECT)
    assert record is not None and record["thread_id"] == "thr_demo"

    # The restarted daemon: the next tick installs the SAME task.
    monkeypatch.setattr(side.merger, "complete_replacement", real_install)
    assert tick_lane(reconciler, "merger").step == "start"
    assert channel_of(database)[:2] == ("thr_demo", 2)
    trail = run_until_settled(reconciler, "merger")
    assert [step for _, step, _ in trail] == ["move", "retire", "adopt", None]
    assert side.app.count("thread/start") == 1
    assert channel_of(database) == ("thr_demo", 2, "ready")


def test_an_ambiguous_thread_start_never_mints_a_second_task(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
) -> None:
    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)
    side.app.fail("thread/start", CodexTimeout("thread/start timed out"))
    reconciler = reconciler_for(database, codex, reviewer_codex=side.switch)
    tick_lane(reconciler, "merger")
    tick_lane(reconciler, "merger")
    assert tick_lane(reconciler, "merger").action == "error"
    side.app.clear_failures()
    for _ in range(2):
        outcome = tick_lane(reconciler, "merger")
        assert (outcome.step, outcome.reason) == ("start", "switch_thread_uncertain")
        assert "roles switch-clear --project demo" in last_clearing(database)
    assert side.app.count("thread/start") == 1
    # The write-ahead record, id-less, gates creation; the wait released
    # the fence, so the old seat serves meanwhile (re-critique N1).
    record = unresolved_start(database, PROJECT)
    assert record is not None and record["thread_id"] is None
    assert channel_row(database)["state"] == "ready"
    # The operator names the one task the timed-out start created.
    side.app.name_task("thr-late")
    run_until_settled(reconciler, "merger")
    assert channel_of(database) == ("thr-late", 2, "ready")
    assert side.app.count("thread/start") == 1


def test_chatgpt_auth_refuses_the_start_before_any_fence(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
) -> None:
    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)
    side.app.respond(
        "account/read", {"account": {"type": "apiKey"}, "requiresOpenaiAuth": True}
    )
    reconciler = reconciler_for(database, codex, reviewer_codex=side.switch)
    tick_lane(reconciler, "merger")
    tick_lane(reconciler, "merger")
    outcome = tick_lane(reconciler, "merger")
    assert (outcome.step, outcome.reason) == ("start", "chatgpt_auth")
    assert outcome.detail.startswith("failed: chatgpt_auth (chatgpt_auth_required)")
    assert "sent no thread RPC" in outcome.detail
    assert channel_of(database) == (SEAT_CELL, 1, "ready")
    assert switch_steps(database) == []
    assert side.app.methods == ["account/read"]
    shown = roles_status_merger(repo)
    assert "chatgpt_auth" in shown["reason"]


def test_superseding_a_fenced_switch_releases_the_fence(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    prior_reason = channel_row(database)["replacement_reason"]
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)

    def crash(*args: Any, **kwargs: Any) -> Any:
        raise _Killed("daemon killed before the install")

    monkeypatch.setattr(side.merger, "complete_replacement", crash)
    reconciler = reconciler_for(database, codex, reviewer_codex=side.switch)
    for _ in range(2):
        tick_lane(reconciler, "merger")
    killed_tick(reconciler, "merger")
    assert channel_row(database)["state"] == "replacing"

    # The operator reverts roles.yaml and restarts: the episode is
    # superseded and the fence released -- the old seat serves again.
    reverted = boot_daemon(merger="claude-merger")
    # The relaunched daemon composes no Codex stack: the release is
    # plain SQL on the switch's own fence.
    revert = reconciler_for(
        database,
        reverted,
        reviewer_codex=ReviewerCodexSwitch(
            database, lambda _key: None, lambda: None, now=lambda: NOW
        ),
    )
    outcome = tick_lane(revert, "merger")
    assert (outcome.action, outcome.reason) == ("superseded", "desired_changed")
    row = channel_row(database)
    assert (row["thread_id"], row["generation"], row["state"]) == (
        SEAT_CELL,
        1,
        "ready",
    )
    assert row["replacement_reason"] == prior_reason
    shown = roles_status_merger(repo)
    assert (shown["status"], shown["reason"]) == ("adopted", "identity matches")
    # B3: the created, never-installed task's record survives the release ...
    record = unresolved_start(database, PROJECT)
    assert record is not None and record["thread_id"] == "thr_demo"
    # ... so a later switch installs THAT task by id: no second start.
    again = boot_daemon(merger="codex-merger")
    side2 = codex_side(database, again, repo, app=side.app)
    run_until_settled(
        reconciler_for(database, again, reviewer_codex=side2.switch), "merger"
    )
    assert side.app.count("thread/start") == 1
    assert channel_of(database) == ("thr_demo", 2, "ready")
    assert unresolved_start(database, PROJECT) is None


def test_the_driver_split_follows_the_bound_channel_runtime(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
) -> None:
    from types import SimpleNamespace

    from hermes_orchestrator import cli

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)
    flow = SimpleNamespace(rpc=side.app, merger=side.merger)
    settings = _with_flag(codex.settings, True)
    # Settings name a codex merger, but the channel is still the seat.
    assert cli._seat_driven_merger_projects(settings, flow) == ()
    assert cli._seat_driven_merger_projects(settings, flow, database) == (PROJECT,)
    runtime = SimpleNamespace(database=database, merge_flow=flow)
    watch = cli._MergerSplitWatch(settings, runtime)  # type: ignore[arg-type]
    assert watch.composed == (PROJECT,) and not watch.check()

    ports = cli._RoleDriftPorts(settings, runtime)  # type: ignore[arg-type]
    monkey = ports.switch_for("reviewer_codex")
    assert isinstance(monkey, ReviewerCodexSwitch)
    outcomes: list[Any] = []
    for _ in range(12):
        result = asyncio.run(
            cli._drive_role_drift_reconcile(
                settings,
                runtime,  # type: ignore[arg-type]
                reported={},
                split_watch=watch,
            )
        )
        outcomes.append(result)
        if result == "restart":
            break
    assert outcomes[-1] == "restart"
    assert watch.restart_requested
    assert channel_of(database)[:2] == ("thr_demo", 2)
    assert cli._seat_driven_merger_projects(settings, flow, database) == ()


def test_the_seat_driver_skips_a_replacing_channel() -> None:
    from types import SimpleNamespace

    from hermes_orchestrator.merger_session import SeatReviewDriver

    touched: list[str] = []

    class Channels:
        def read_channel(self, key: str) -> Any:
            return SimpleNamespace(
                state="replacing", replacement_reason=f"{FENCE_PREFIX}ep-1"
            )

        def __getattr__(self, name: str) -> Any:
            touched.append(name)
            raise AssertionError(name)

    flow = SimpleNamespace(merger=Channels())
    driver = SeatReviewDriver(
        flow,  # type: ignore[arg-type]
        (PROJECT,),
        seat_ref_for=lambda _key: None,
        execution_allowed=lambda: True,
    )
    (outcome,) = asyncio.run(driver.tick())
    assert (outcome.project_key, outcome.action) == (PROJECT, "waiting")
    assert outcome.reason.startswith("merger_switch_fenced")
    assert "roles status --project demo" in outcome.reason
    assert touched == []


# -- INFRA-579 S11 critique regressions -------------------------------------------


def _refused(message: str) -> CodexRequestFailed:
    return CodexRequestFailed(-32000, message)


def test_a_seat_rotated_in_during_a_fenced_wait_supersedes_the_codex_switch(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
) -> None:
    """B1: ``reviewer-seat rotate`` moves the channel from ANY state onto
    a seat at generation+1; the Codex route never takes that seat as its
    successor -- it supersedes ``seat_changed_not_codex``, and nothing is
    sent to the App Server for it."""

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)
    side.app.fail("thread/start", CodexTimeout("thread/start timed out"))
    reconciler = reconciler_for(database, codex, reviewer_codex=side.switch)
    tick_lane(reconciler, "merger")
    tick_lane(reconciler, "merger")
    assert tick_lane(reconciler, "merger").action == "error"
    side.app.clear_failures()
    waiting = tick_lane(reconciler, "merger")
    assert (waiting.step, waiting.reason) == ("start", "switch_thread_uncertain")
    # The wait released the fence (re-critique N1): the record gates.
    assert channel_row(database)["state"] == "ready"

    # The REAL ``reviewer-seat rotate`` entry point, onto the live seat.
    (binding,) = database.execute(
        "SELECT generation, session_id FROM worker_bindings WHERE cell_id = ? "
        "AND state = 'active'",
        (SEAT_CELL,),
    ).fetchall()
    claude.channels.rotate_seat(
        PROJECT,
        expected_thread_id=SEAT_CELL,
        expected_generation=1,
        seat_ref=SeatRef(
            "claude-code",
            PROJECT,
            "merger",
            SEAT_CELL,
            int(binding["generation"]),
            str(binding["session_id"]),
        ),
    )
    rotated = channel_row(database)
    assert (rotated["thread_id"], rotated["generation"], rotated["state"]) == (
        SEAT_CELL,
        2,
        "ready",
    )
    team_before = [dict(r) for r in database.execute("SELECT * FROM project_teams")]
    calls = len(side.app.requests)
    outcome = tick_lane(reconciler, "merger")
    assert (outcome.action, outcome.reason) == ("superseded", "seat_changed_not_codex")
    # The superseding tick sends nothing to the App Server.
    assert side.app.requests[calls:] == []
    # The drift remains, so a fresh switch starts over the rotated seat;
    # the timed-out start's evidence survived the rotation, so it waits
    # rather than minting a second task.
    trail = [tick_lane(reconciler, "merger") for _ in range(4)]
    assert (trail[-1].step, trail[-1].reason) == ("start", "switch_thread_uncertain")
    assert side.app.count("thread/start") == 1
    assert not any(SEAT_CELL in str(params) for _, params in side.app.requests)
    assert {method for method, _ in side.app.requests[calls:]} <= {
        "account/read",
        "thread/list",
    }
    after = channel_row(database)
    assert (after["thread_id"], after["generation"]) == (SEAT_CELL, 2)
    assert after["model"] == rotated["model"]
    assert after["provider"] == rotated["provider"]
    assert [
        dict(r) for r in database.execute("SELECT * FROM project_teams")
    ] == team_before
    assert (
        database.execute(
            "SELECT 1 FROM worker_bindings WHERE cell_id = ? AND state = 'active'",
            (SEAT_CELL,),
        ).fetchone()
        is not None
    )


def test_a_naming_failure_after_thread_start_completes_on_recovery(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
) -> None:
    """B2: the id ``thread/start`` returned is recorded with its launch
    cohort, so a failed ``thread/name/set`` never strands the switch:
    exactly one ``thread/start``, and the next tick after recovery
    completes."""

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)
    side.app.fail("thread/name/set", _refused("transient"))
    reconciler = reconciler_for(database, codex, reviewer_codex=side.switch)
    trail = [tick_lane(reconciler, "merger") for _ in range(5)]
    assert [(o.step, o.reason) for o in trail[-2:]] == [
        ("move", "switch_configure_failed"),
        ("move", "switch_configure_failed"),
    ]
    assert channel_of(database)[:2] == ("thr_demo", 2)
    side.app.clear_failures()
    assert tick_lane(reconciler, "merger").step == "move"
    run_until_settled(reconciler, "merger")
    assert side.app.count("thread/start") == 1
    assert channel_of(database) == ("thr_demo", 2, "ready")
    assert side.app.named == {"thr_demo": f"Reviewer: {PROJECT}"}


def _ambiguous_then_superseded(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
) -> CodexSide:
    """A switch whose ``thread/start`` timed out (an id-less write-ahead
    record), then reverted and superseded by a daemon that composes no
    Codex stack."""

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)
    side.app.fail("thread/start", CodexTimeout("thread/start timed out"))
    reconciler = reconciler_for(database, codex, reviewer_codex=side.switch)
    tick_lane(reconciler, "merger")
    tick_lane(reconciler, "merger")
    assert tick_lane(reconciler, "merger").action == "error"
    side.app.clear_failures()
    reverted = boot_daemon(merger="claude-merger")
    revert = reconciler_for(
        database,
        reverted,
        reviewer_codex=ReviewerCodexSwitch(
            database, lambda _key: None, lambda: None, now=lambda: NOW
        ),
    )
    outcome = tick_lane(revert, "merger")
    assert (outcome.action, outcome.reason) == ("superseded", "desired_changed")
    assert channel_of(database) == (SEAT_CELL, 1, "ready")
    record = unresolved_start(database, PROJECT)
    assert record is not None and record["thread_id"] is None
    return side


def test_a_superseded_ambiguous_start_never_mints_a_second_task(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
) -> None:
    """B3: ambiguous start, supersede, re-switch -> no second
    ``thread/start``; the re-switch waits (zero writes) until the one
    task is found by name, then adopts it and clears the record."""

    side = _ambiguous_then_superseded(database, boot_daemon, processes, repo)
    again = boot_daemon(merger="codex-merger")
    side2 = codex_side(database, again, repo, app=side.app)
    reconciler = reconciler_for(database, again, reviewer_codex=side2.switch)
    assert tick_lane(reconciler, "merger").action == "started"
    assert tick_lane(reconciler, "merger").step == "drain"
    channel = channel_row(database)
    for _ in range(2):
        outcome = tick_lane(reconciler, "merger")
        assert (outcome.step, outcome.reason) == ("start", "switch_thread_uncertain")
        assert "hermes-orchestrator roles switch-clear --project demo" in (
            last_clearing(database)
        )
    assert channel_row(database) == channel
    assert side.app.count("thread/start") == 1
    side.app.name_task("thr-late")
    run_until_settled(reconciler, "merger")
    assert side.app.count("thread/start") == 1
    assert channel_of(database) == ("thr-late", 2, "ready")
    assert unresolved_start(database, PROJECT) is None


def test_roles_switch_clear_lets_the_next_switch_create_one_task(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
) -> None:
    """B3's named clear, through the real CLI: once the operator asserts
    no task exists, the next tick creates exactly one; a second clear is
    a no-op."""

    import json

    side = _ambiguous_then_superseded(database, boot_daemon, processes, repo)
    again = boot_daemon(merger="codex-merger")
    side2 = codex_side(database, again, repo, app=side.app)
    reconciler = reconciler_for(database, again, reviewer_codex=side2.switch)
    for _ in range(3):
        tick_lane(reconciler, "merger")
    argv = [
        "--repo-root",
        str(repo[0]),
        "--state-dir",
        str(repo[1]),
        "roles",
        "switch-clear",
        "--project",
        PROJECT,
        "--json",
    ]
    result = invoke(argv)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["cleared"] is True
    assert [r["thread_id"] for r in payload["cleared_records"]] == [None]
    again_result = invoke(argv)
    assert again_result.exit_code == 0
    assert json.loads(again_result.stdout)["cleared"] is False
    run_until_settled(reconciler, "merger")
    assert side.app.count("thread/start") == 2
    assert channel_of(database) == ("thr_demo", 2, "ready")


def test_a_wake_landing_before_the_fence_releases_it_and_waits(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N1: the drain is re-proven UNDER the fence; a wake delivered to
    the old seat just before it releases the fence and waits, with no
    ``thread/start``."""

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    prior_reason = channel_row(database)["replacement_reason"]
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)
    real_fence = side.merger.begin_replacement

    def fence_after_a_wake(*args: Any, **kwargs: Any) -> Any:
        _seed_delivered_wake(
            database, event_id="wake-race", thread_id=SEAT_CELL, generation=1
        )
        return real_fence(*args, **kwargs)

    monkeypatch.setattr(side.merger, "begin_replacement", fence_after_a_wake)
    reconciler = reconciler_for(database, codex, reviewer_codex=side.switch)
    tick_lane(reconciler, "merger")
    tick_lane(reconciler, "merger")
    outcome = tick_lane(reconciler, "merger")
    assert (outcome.step, outcome.reason) == ("start", "drain_pending")
    row = channel_row(database)
    assert (row["thread_id"], row["generation"], row["state"]) == (
        SEAT_CELL,
        1,
        "ready",
    )
    assert row["replacement_reason"] == prior_reason
    assert side.app.count("thread/start") == 0


def test_a_target_reserved_after_the_plan_is_never_installed(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """N4: a sol-task retirement that lands on the re-adopt target after
    the plan is caught immediately before ``complete_replacement``: the
    switch waits ``switch_target_reserved`` and releases its fence."""

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)
    side.app.name_task("thr-prior-reviewer")
    real_status = side.merger.thread_status

    async def reserve_then_read(thread_id: str) -> Any:
        with database.transaction() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO sol_task_retirements(retirement_id, "
                "project_key, thread_id, reason, references_json, recorded_at, "
                "state) VALUES ('ret-1', ?, ?, 'operator', '[]', ?, 'intended')",
                (PROJECT, thread_id, NOW_ISO),
            )
        return await real_status(thread_id)

    monkeypatch.setattr(side.merger, "thread_status", reserve_then_read)
    reconciler = reconciler_for(database, codex, reviewer_codex=side.switch)
    tick_lane(reconciler, "merger")
    tick_lane(reconciler, "merger")
    outcome = tick_lane(reconciler, "merger")
    assert (outcome.step, outcome.reason) == ("start", "switch_target_reserved")
    assert channel_of(database) == (SEAT_CELL, 1, "ready")
    assert side.app.count("thread/start") == 0


# -- INFRA-579 S11 re-critique: ONE thread/start record ----------------------------


CHATGPT_ACCOUNT = {"account": {"type": "chatgpt"}, "requiresOpenaiAuth": False}
API_KEY_ACCOUNT = {"account": {"type": "apiKey"}, "requiresOpenaiAuth": True}


def _thread_start_outcome_lost(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
    error: BaseException,
) -> tuple[Daemon, CodexSide, RoleDriftReconciler]:
    """A Codex switch whose one ``thread/start`` raised ``error`` (its
    outcome unknown); the App Server answers normally afterwards."""

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)
    side.app.fail("thread/start", error)
    reconciler = reconciler_for(database, codex, reviewer_codex=side.switch)
    tick_lane(reconciler, "merger")
    tick_lane(reconciler, "merger")
    try:
        outcome = tick_lane(reconciler, "merger")
    except BaseException as escaped:  # a cancellation or a kill escapes
        assert escaped is error
    else:
        assert outcome.action == "error", outcome
    side.app.clear_failures()
    record = unresolved_start(database, PROJECT)
    assert record is not None and record["thread_id"] is None
    assert side.app.count("thread/start") == 1
    return claude, side, reconciler


def test_an_auth_blip_during_an_uncertain_start_never_mints_a_second_task(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
) -> None:
    """X1 (R1): a ``chatgpt_auth`` wait while a timed-out ``thread/start``
    is unresolved keeps the fence (the record, not the fence, is the
    evidence), and every later tick reads the record first: exactly one
    ``thread/start``."""

    _, side, reconciler = _thread_start_outcome_lost(
        database, boot_daemon, processes, repo, CodexTimeout("timed out")
    )
    waiting = tick_lane(reconciler, "merger")
    assert (waiting.step, waiting.reason) == ("start", "switch_thread_uncertain")
    fenced = channel_row(database)
    side.app.respond("account/read", API_KEY_ACCOUNT)
    blip = tick_lane(reconciler, "merger")
    assert (blip.step, blip.reason) == ("start", "chatgpt_auth")
    assert channel_row(database) == fenced
    side.app.respond("account/read", CHATGPT_ACCOUNT)
    for _ in range(3):
        outcome = tick_lane(reconciler, "merger")
        assert (outcome.step, outcome.reason) == ("start", "switch_thread_uncertain")
    assert side.app.count("thread/start") == 1
    clearing = last_clearing(database)
    assert "`thread/list`" in clearing and "NO name" in clearing
    assert "roles switch-clear --project demo" in clearing


def test_a_start_cancelled_mid_rpc_then_rotated_never_mints_a_second_task(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
) -> None:
    """X2 (R3): a ``CancelledError`` (daemon shutdown) during
    ``thread/start`` still leaves the write-ahead record; a
    ``reviewer-seat rotate`` supersedes the switch, and the fresh episode
    waits on the record instead of sending a second ``thread/start``."""

    claude, side, reconciler = _thread_start_outcome_lost(
        database, boot_daemon, processes, repo, asyncio.CancelledError()
    )
    (binding,) = database.execute(
        "SELECT generation, session_id FROM worker_bindings WHERE cell_id = ? "
        "AND state = 'active'",
        (SEAT_CELL,),
    ).fetchall()
    claude.channels.rotate_seat(
        PROJECT,
        expected_thread_id=SEAT_CELL,
        expected_generation=1,
        seat_ref=SeatRef(
            "claude-code",
            PROJECT,
            "merger",
            SEAT_CELL,
            int(binding["generation"]),
            str(binding["session_id"]),
        ),
    )
    trail = [tick_lane(reconciler, "merger") for _ in range(6)]
    assert (trail[0].action, trail[0].reason) == (
        "superseded",
        "seat_changed_not_codex",
    )
    assert (trail[-1].step, trail[-1].reason) == ("start", "switch_thread_uncertain")
    assert side.app.count("thread/start") == 1
    # The fresh episode waits before fencing: the rotated seat serves.
    assert channel_of(database) == (SEAT_CELL, 2, "ready")


def test_a_process_killed_mid_thread_start_never_sends_a_second(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
) -> None:
    """SIGKILL-shaped: ``start_sent`` is committed before the RPC and no
    id was ever recorded; the restarted daemon (a fresh Codex stack)
    never sends a second ``thread/start`` and waits
    ``switch_thread_uncertain``; ``roles switch-clear`` then lets it
    create exactly one."""

    _thread_start_outcome_lost(
        database, boot_daemon, processes, repo, _Killed("SIGKILL")
    )
    assert switch_steps(database) == ["fence", "start_sent"]
    restarted = boot_daemon(merger="codex-merger")
    side = codex_side(database, restarted, repo)
    reconciler = reconciler_for(database, restarted, reviewer_codex=side.switch)
    for _ in range(3):
        outcome = tick_lane(reconciler, "merger")
        assert (outcome.step, outcome.reason) == ("start", "switch_thread_uncertain")
    assert side.app.count("thread/start") == 0
    result = invoke(
        [
            "--repo-root",
            str(repo[0]),
            "--state-dir",
            str(repo[1]),
            "roles",
            "switch-clear",
            "--project",
            PROJECT,
            "--json",
        ]
    )
    assert result.exit_code == 0, result.output
    run_until_settled(reconciler, "merger")
    assert side.app.count("thread/start") == 1
    assert channel_of(database) == ("thr_demo", 2, "ready")
    assert unresolved_start(database, PROJECT) is None


def test_roles_switch_clear_refuses_a_record_that_names_its_task(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``thread/start`` record carrying the id it returned names a task
    that exists: ``roles switch-clear`` refuses it, typed, with zero
    writes, and the next switch adopts that task by id."""

    import json

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)

    def crash(*args: Any, **kwargs: Any) -> Any:
        raise _Killed("daemon killed before the install")

    real_install = side.merger.complete_replacement
    monkeypatch.setattr(side.merger, "complete_replacement", crash)
    reconciler = reconciler_for(database, codex, reviewer_codex=side.switch)
    for _ in range(2):
        tick_lane(reconciler, "merger")
    killed_tick(reconciler, "merger")
    before = total_rows(database)
    result = invoke(
        [
            "--repo-root",
            str(repo[0]),
            "--state-dir",
            str(repo[1]),
            "roles",
            "switch-clear",
            "--project",
            PROJECT,
            "--json",
        ]
    )
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert (payload["refused"], payload["thread_id"]) == (
        "switch_start_has_task",
        "thr_demo",
    )
    assert payload["refusal"]["code"] == "switch_start_has_task"
    assert total_rows(database) == before
    monkeypatch.setattr(side.merger, "complete_replacement", real_install)
    run_until_settled(reconciler, "merger")
    assert side.app.count("thread/start") == 1
    assert channel_of(database) == ("thr_demo", 2, "ready")


def _switch_clear(repo: tuple[Path, Path], *extra: str) -> Any:
    return invoke(
        [
            "--repo-root",
            str(repo[0]),
            "--state-dir",
            str(repo[1]),
            "roles",
            "switch-clear",
            "--project",
            PROJECT,
            *extra,
            "--json",
        ]
    )


def _reverted(database: Database, boot_daemon: Any) -> tuple[Daemon, Any]:
    """The config edit reverted to the Claude seat: the restarted daemon
    composes no Codex stack and supersedes the open switch."""

    back = boot_daemon(merger="claude-merger")
    return back, reconciler_for(
        database,
        back,
        reviewer_seat=ReviewerSeatSwitch(database, lambda: back.recovery),
        reviewer_codex=ReviewerCodexSwitch(
            database, lambda _key: None, lambda: None, now=lambda: NOW
        ),
    )


def test_switch_clear_thread_clears_a_record_whose_task_is_gone(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S11 re-critique B1: a record naming a created task that is later
    gone in Codex. Every re-switch waits ``switch_target_unreadable``
    naming ``switch-clear --thread``; the bare clear still refuses, a
    ``--thread`` naming no open record refuses typed with zero writes,
    and ``--thread thr_demo`` resolves exactly that record (one event),
    after which the re-switch creates exactly one new task."""

    import json

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)

    def crash(*args: Any, **kwargs: Any) -> Any:
        raise _Killed("daemon killed before the install")

    monkeypatch.setattr(side.merger, "complete_replacement", crash)
    reconciler = reconciler_for(database, codex, reviewer_codex=side.switch)
    for _ in range(2):
        tick_lane(reconciler, "merger")
    killed_tick(reconciler, "merger")
    (record,) = unresolved_starts(database, PROJECT)
    assert record["thread_id"] == "thr_demo"
    _, revert = _reverted(database, boot_daemon)
    assert tick_lane(revert, "merger").action == "superseded"
    assert channel_of(database) == (SEAT_CELL, 1, "ready")
    # The task is gone in Codex (archived or deleted by hand).
    side.app.fail("thread/read", _refused("no such thread"))
    again = boot_daemon(merger="codex-merger")
    side2 = codex_side(database, again, repo, app=side.app)
    reconciler2 = reconciler_for(database, again, reviewer_codex=side2.switch)
    for _ in range(4):
        outcome = tick_lane(reconciler2, "merger")
    assert (outcome.step, outcome.reason) == ("start", "switch_target_unreadable")
    assert (
        "hermes-orchestrator roles switch-clear --project demo --thread thr_demo"
        in last_clearing(database)
    )
    before = total_rows(database)
    bare = _switch_clear(repo)
    assert bare.exit_code == 1, bare.output
    bare_payload = json.loads(bare.stdout)
    assert bare_payload["refused"] == "switch_start_has_task"
    assert "--thread thr_demo" in bare_payload["detail"]
    assert "--thread <thread>" in bare_payload["refusal"]["clear"]
    stranger = _switch_clear(repo, "--thread", "thr-unknown")
    assert stranger.exit_code == 1, stranger.output
    assert json.loads(stranger.stdout)["refused"] == "switch_record_not_found"
    assert total_rows(database) == before
    cleared = _switch_clear(repo, "--thread", "thr_demo")
    assert cleared.exit_code == 0, cleared.output
    payload = json.loads(cleared.stdout)
    assert payload["cleared"] is True
    assert [r["record_id"] for r in payload["cleared_records"]] == [record["record_id"]]
    after = total_rows(database)
    assert (after[0] - before[0], after[1:]) == (1, before[1:])
    assert unresolved_starts(database, PROJECT) == []
    # A second --thread clear finds no open record naming it.
    assert _switch_clear(repo, "--thread", "thr_demo").exit_code == 1
    side.app.clear_failures()
    run_until_settled(reconciler2, "merger")
    assert side.app.count("thread/start") == 2
    assert channel_of(database) == ("thr_demo", 2, "ready")
    assert unresolved_starts(database, PROJECT) == []


def test_a_revert_after_install_is_cleared_by_the_named_seat_rotate(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
) -> None:
    """S11 re-critique B2: the switch installed its task (``configuring``
    at generation 2) and the edit was reverted before ``move`` finished.
    ``roles status`` names ``reviewer-seat rotate`` as the clear; that
    exact command moves the channel back onto the seat (the pair naming
    the channel's recorded predecessor is accepted), the row reads
    ``adopted``, and a later Codex switch settles with the one task."""

    import shlex

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    (binding,) = database.execute(
        "SELECT generation, session_id FROM worker_bindings WHERE cell_id = ? "
        "AND state = 'active'",
        (SEAT_CELL,),
    ).fetchall()
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)
    side.app.fail("thread/name/set", CodexRequestFailed(-32000, "transient"))
    reconciler = reconciler_for(database, codex, reviewer_codex=side.switch)
    for _ in range(4):
        outcome = tick_lane(reconciler, "merger")
    assert (outcome.step, outcome.reason) == ("move", "switch_configure_failed")
    assert channel_of(database) == ("thr_demo", 2, "configuring")
    side.app.clear_failures()
    back, revert = _reverted(database, boot_daemon)
    assert tick_lane(revert, "merger").action == "superseded"
    assert tick_lane(revert, "merger").action == "idle"
    row = row_of(database, back, "merger")
    assert row.status == "missing"
    command = (
        "hermes-orchestrator reviewer-seat rotate --project demo "
        f"--session {binding['session_id']} "
        f"--expected-generation {binding['generation']}"
    )
    assert f"`{command}`" in row.reason, row.reason
    result = invoke(
        [
            "--repo-root",
            str(repo[0]),
            "--state-dir",
            str(repo[1]),
            *shlex.split(command)[1:],
            "--json",
        ]
    )
    assert result.exit_code == 0, result.output
    assert channel_of(database) == (SEAT_CELL, 3, "ready")
    row = row_of(database, back, "merger")
    assert (row.status, row.reason) == ("adopted", "identity matches")
    again = boot_daemon(merger="codex-merger")
    side2 = codex_side(database, again, repo, app=side.app)
    reconciler2 = reconciler_for(database, again, reviewer_codex=side2.switch)
    run_until_settled(reconciler2, "merger")
    assert side.app.count("thread/start") == 1
    assert channel_of(database) == ("thr_demo", 4, "ready")
    assert unresolved_starts(database, PROJECT) == []


def test_two_steppers_racing_the_write_ahead_send_one_thread_start(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S11 re-critique N2: two steppers on two connections both resolve
    "create" before either writes; the second's write-ahead re-reads the
    open records inside its own transaction and sends nothing
    (``switch_start_in_flight``). Exactly one ``thread/start``; the next
    tick installs the winner's task."""

    from concurrent.futures import ThreadPoolExecutor

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)

    async def died(*args: Any, **kwargs: Any) -> str:
        raise _Killed("daemon killed after the fence, before thread/start")

    real_start = side.merger.start_replacement_thread
    monkeypatch.setattr(side.merger, "start_replacement_thread", died)
    reconciler = reconciler_for(database, codex, reviewer_codex=side.switch)
    tick_lane(reconciler, "merger")
    tick_lane(reconciler, "merger")
    killed_tick(reconciler, "merger")
    assert switch_steps(database) == ["fence"]
    monkeypatch.setattr(side.merger, "start_replacement_thread", real_start)

    other = ThreadPoolExecutor(max_workers=1)
    held: dict[str, Any] = {}

    def open_other() -> None:
        held["db"] = Database.open(database.path)
        held["side"] = codex_side(held["db"], codex, repo, app=side.app)

        def install_dies(*args: Any, **kwargs: Any) -> Any:
            raise _Killed("stepper B killed before the install")

        held["side"].merger.complete_replacement = install_dies

    def other_start(episode: Episode) -> None:
        with pytest.raises(_Killed, match="stepper B"):
            asyncio.run(held["side"].switch.start(episode))

    real_adoptable = side.merger.adoptable_sol_task

    async def raced(project_key: str) -> Any:
        found = await real_adoptable(project_key)
        episode, _ = fold(
            EventStore.for_aggregate(
                database, AGGREGATE_TYPE, aggregate_id(PROJECT, "merger")
            )
        )
        # Stepper B's whole create lands after this stepper resolved
        # "create" and before its write-ahead.
        other.submit(other_start, episode).result()
        return found

    try:
        other.submit(open_other).result()
        monkeypatch.setattr(side.merger, "adoptable_sol_task", raced)
        lost = tick_lane(reconciler, "merger")
    finally:
        if "db" in held:
            other.submit(held["db"].close).result()
        other.shutdown()
    assert (lost.step, lost.reason) == ("start", "switch_start_in_flight")
    assert side.app.count("thread/start") == 1
    assert [r["thread_id"] for r in unresolved_starts(database, PROJECT)] == [
        "thr_demo"
    ]
    monkeypatch.setattr(side.merger, "adoptable_sol_task", real_adoptable)
    run_until_settled(reconciler, "merger")
    assert side.app.count("thread/start") == 1
    assert channel_of(database) == ("thr_demo", 2, "ready")
    assert unresolved_starts(database, PROJECT) == []


def test_the_install_resolves_only_its_own_thread_start_records(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
) -> None:
    """S11 re-critique N4: ``move`` resolves the record naming the
    installed task, never an unrelated id-less record of another switch
    that the install did not adopt."""

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)
    reconciler = reconciler_for(database, codex, reviewer_codex=side.switch)
    tick_lane(reconciler, "merger")
    tick_lane(reconciler, "merger")
    assert tick_lane(reconciler, "merger").step == "start"
    # A foreign id-less record lands after this episode's own create.
    from dataclasses import replace

    own, _ = fold(
        EventStore.for_aggregate(
            database, AGGREGATE_TYPE, aggregate_id(PROJECT, "merger")
        )
    )
    assert own is not None
    foreign = replace(own, episode_id="f" * 32)
    with database.transaction() as connection:
        _journal_start_sent_in(database, connection, foreign, now=NOW)
    run_until_settled(reconciler, "merger")
    assert channel_of(database) == ("thr_demo", 2, "ready")
    assert [
        (r["episode_id"], r["thread_id"]) for r in unresolved_starts(database, PROJECT)
    ] == [("f" * 32, None)]


def test_a_refused_thread_start_resolves_its_record_and_retries(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
) -> None:
    """A definitive ``CodexRequestFailed`` created no task: its record is
    resolved ``refused``, the fence released, and the next tick creates
    exactly one task."""

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    prior_reason = channel_row(database)["replacement_reason"]
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)
    side.app.fail("thread/start", _refused("overloaded"))
    reconciler = reconciler_for(database, codex, reviewer_codex=side.switch)
    tick_lane(reconciler, "merger")
    tick_lane(reconciler, "merger")
    outcome = tick_lane(reconciler, "merger")
    assert (outcome.step, outcome.reason) == ("start", "switch_thread_start_refused")
    assert unresolved_start(database, PROJECT) is None
    row = channel_row(database)
    assert (row["state"], row["replacement_reason"]) == ("ready", prior_reason)
    side.app.clear_failures()
    run_until_settled(reconciler, "merger")
    assert side.app.count("thread/start") == 2
    assert channel_of(database) == ("thr_demo", 2, "ready")


def test_an_unreadable_adopt_target_waits_without_fencing(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R4: the re-adopt target is read BEFORE the fence, so a target
    whose status read fails waits ``switch_target_unreadable`` with the
    channel untouched instead of fencing and releasing every tick."""

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)
    side.app.name_task("thr-existing")

    async def discovered(project_key: str) -> str:
        return "thr-existing"

    async def unreadable(thread_id: str) -> Any:
        raise _refused("flaky")

    # Discovery succeeds; only the pre-fence probe of its target fails.
    monkeypatch.setattr(side.merger, "adoptable_sol_task", discovered)
    monkeypatch.setattr(side.merger, "thread_status", unreadable)
    reconciler = reconciler_for(database, codex, reviewer_codex=side.switch)
    tick_lane(reconciler, "merger")
    tick_lane(reconciler, "merger")
    channel = channel_row(database)
    for _ in range(3):
        outcome = tick_lane(reconciler, "merger")
        assert (outcome.step, outcome.reason) == ("start", "switch_target_unreadable")
        assert channel_row(database) == channel
    assert switch_steps(database) == []


def roles_status_row(repo: tuple[Path, Path], kind: str) -> dict[str, Any]:
    """``PROJECT``'s ``kind`` row of the REAL ``roles status --json``."""

    import json

    result = invoke(
        [
            "--repo-root",
            str(repo[0]),
            "--state-dir",
            str(repo[1]),
            "roles",
            "status",
            "--project",
            PROJECT,
            "--json",
        ]
    )
    assert result.exit_code == 0, result.output
    (row,) = [
        role
        for role in json.loads(result.stdout)["roles"]
        if role["kind"] == kind and role["project_key"] == PROJECT
    ]
    return row


def test_implementer_flips_opus_to_fable_through_the_rotation_handoff(
    database: Database,
    boot_daemon: Any,
    pool: ProfilePool,
    repo: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """INFRA-579 S10 acceptance, through the DAEMON's entry point:
    ``cli._drive_role_drift_reconcile`` over the production
    ``_RoleDriftPorts`` -> ``BuilderRotationSwitch`` ->
    ``_ProfileWorkerReplacer._builder``, whose owners are the REAL
    ``ProjectCellService.request_rotation`` (the ``handoff_requests``
    row) and ``LeadRotation.rotate`` (its precondition gate, the
    host-wide queue and the transfer transaction that binds the new
    generation's implementer package). The incumbent's checkpoint is a
    durable ``HandoffService.submit`` row. Doubles only at the edges,
    exactly as ``test_profile_worker_real_owners`` builds them: the
    lead runner, Linear, the cmux seater and the worktree probe."""

    from hermes_orchestrator import cli
    from hermes_orchestrator.cells import ProjectCellService
    from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
    from hermes_orchestrator.handoffs import (
        HandoffDocument,
        HandoffService,
        HandoffTest,
    )
    from hermes_orchestrator.queue import QueueService
    from tests.test_lead_rotation import (
        RecordingLinear,
        RecordingRunner,
        RecordingSeater,
        make_rotation,
        make_worktree_state,
    )

    opus = boot_daemon(implementer="opus")
    seed_lead_surface(database, BUILDER_SESSION, generation=1)
    assert opus.binder.bind_seat(BUILDER_CELL, 1, PROJECT, "implementer")
    seed_stopped(database, BUILDER_SESSION)
    start = roles_status_row(repo, "implementer")
    assert (start["status"], start["reason"]) == ("adopted", "identity matches")

    fable = boot_daemon(implementer="fable")
    drifted = roles_status_row(repo, "implementer")
    assert drifted["status"] == "drift" and "model:" in drifted["reason"]
    # The production owners, over the fable daemon's own package binder
    # (the transfer binds the replacement generation's package).
    pool.restore(PROJECT, BUILDER_PROFILE, NOW)
    runner = RecordingRunner()
    runner.database = database
    handoffs = HandoffService(database)
    cells = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=QueueService(database, EventStore(database), {PROJECT}),
        profiles=pool,
        runner=runner,
        linear=RecordingLinear(),
        project_paths={PROJECT: tmp_path},
        handoffs=handoffs,
        packages=fable.binder,
    )
    bindings = CmuxSurfaceBindings(database=database, events=EventStore(database))
    lead_seater = RecordingSeater(bindings, database)
    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        lead_seater,
        worktree=make_worktree_state(),
    )
    monkeypatch.setattr(
        cli,
        "_open_rotation_collaborators",
        lambda settings, runtime: (cells, lead_seater),
    )
    monkeypatch.setattr(cli, "_compose_lead_rotation", lambda *a, **k: rotation)
    runtime = daemon_runtime(database)
    settings = _with_flag(fable.settings, True)

    def tick() -> tuple[str, str | None, str | None]:
        outcomes = asyncio.run(
            cli._drive_role_drift_reconcile(settings, runtime, reported={})
        )
        assert not isinstance(outcomes, str)
        outcome = next(
            o
            for o in outcomes
            if o.project_key == PROJECT and o.lane_role == "development"  # type: ignore[attr-defined]
        )
        assert outcome.action != "error", outcome.detail  # type: ignore[attr-defined]
        return (outcome.action, outcome.step, outcome.reason)  # type: ignore[attr-defined]

    assert [tick(), tick(), tick()] == [
        ("started", None, None),
        ("step", "drain", None),
        ("waiting", "start", "builder_rotation_pending"),
    ]
    # The real request_rotation filed the checkpoint for the session.
    request = database.execute(
        "SELECT reason, state FROM handoff_requests WHERE cell_id = ?",
        (BUILDER_CELL,),
    ).fetchone()
    assert request is not None and str(request["state"]) == "requested"
    assert lead_seater.calls == []
    # The incumbent answers with its durable handoff.
    handoffs.submit(
        HandoffDocument(
            cell_id=BUILDER_CELL,
            objective="Finish the demo issue",
            status="ready to rotate",
            decisions=["replace for a role topology change"],
            branch="feature/infra-197",
            commits=["deadbeef"],
            pull_request="https://example.invalid/pr/1",
            modified_files=["src/demo.py"],
            tests=[HandoffTest(command="pytest", outcome="passed")],
            blockers=[],
            remaining_steps=["seat the replacement"],
            commands=["pytest"],
            environment_notes=["none"],
            risks=[],
            next_action="continue the issue",
        )
    )
    trail = [tick()]
    while trail[-1][0] != "idle":
        assert len(trail) < 10, trail
        trail.append(tick())
    assert trail == [
        ("step", "start", None),
        ("step", "move", None),
        ("step", "retire", None),
        ("completed", "adopt", None),
        ("idle", None, None),
    ]
    assert len(lead_seater.calls) == 1
    final = roles_status_row(repo, "implementer")
    assert (final["status"], final["reason"]) == ("adopted", "identity matches")
    assert final["observed"]["session_id"] not in (None, BUILDER_SESSION)
    assert final["observed"]["model"] == "fable"


# -- edges -----------------------------------------------------------------------


def test_a_replayed_tick_is_a_no_op(
    database: Database, boot_daemon: Any, processes: FakeProcesses
) -> None:
    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    _seed_delivered_wake(database, event_id="wake-1", thread_id=SEAT_CELL, generation=1)
    codex = boot_daemon(merger="codex-merger")
    switch = FakeCodexSwitch(database, codex)
    reconciler = reconciler_for(database, codex, reviewer_codex=switch)
    asyncio.run(reconciler.tick())  # started
    stale_revision = EventStore.revision(
        EventStore.for_aggregate(
            database, AGGREGATE_TYPE, aggregate_id(PROJECT, "merger")
        )
    )
    asyncio.run(reconciler.tick())  # waiting at drain
    before = journal(database, "merger")

    for _ in range(3):
        outcome = tick_lane(reconciler, "merger")
        assert (outcome.action, outcome.step, outcome.reason) == (
            "waiting",
            "drain",
            "drain_pending",
        )
    assert journal(database, "merger") == before

    # A tick raced from the earlier revision writes nothing.
    events = EventStore.for_aggregate(
        database, AGGREGATE_TYPE, aggregate_id(PROJECT, "merger")
    )
    from hermes_orchestrator.role_drift_reconcile import fold

    episode, _ = fold(events)
    assert episode is not None
    assert (
        reconciler._commit(
            aggregate_id(PROJECT, "merger"),
            stale_revision,
            "role_drift.step_completed",
            episode,
            {"step": "drain"},
            key=f"{episode.episode_id}:drain",
        )
        is None
    )
    assert journal(database, "merger") == before
    assert switch.starts == []


def test_a_delivered_wake_blocks_the_drain_and_shows_in_roles_status(
    database: Database, boot_daemon: Any, processes: FakeProcesses
) -> None:
    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    _seed_delivered_wake(database, event_id="wake-7", thread_id=SEAT_CELL, generation=1)
    codex = boot_daemon(merger="codex-merger")
    switch = FakeCodexSwitch(database, codex)
    reconciler = reconciler_for(database, codex, reviewer_codex=switch)

    asyncio.run(reconciler.tick())
    outcome = tick_lane(reconciler, "merger")
    assert (outcome.action, outcome.step, outcome.reason) == (
        "waiting",
        "drain",
        "drain_pending",
    )
    assert "wake-7(delivered)" in outcome.detail
    assert switch.starts == []
    assert channel_of(database) == (SEAT_CELL, 1, "ready")

    shown = row_of(database, codex, "merger")
    assert shown.reason.startswith("reconciling: drain (waiting drain_pending: ")
    assert "clear: " in shown.reason
    assert shown.reconciling is not None and shown.reconciling["step"] == "drain"
    view = reconcile_roles(
        database, codex.settings.topology, project_keys=[PROJECT], now=NOW
    )
    merger_payload = next(
        role
        for role in view.as_dict()["roles"]  # type: ignore[union-attr]
        if role["project_key"] == PROJECT and role["lane_role"] == "merger"
    )
    assert merger_payload["reconciling"]["waiting"]["reason"] == "drain_pending"

    # The review settles: the drain completes and the start proceeds.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET state = 'stalled' WHERE event_id = 'wake-7'"
        )
    assert tick_lane(reconciler, "merger").step == "drain"
    assert tick_lane(reconciler, "merger").step == "start"
    assert len(switch.starts) == 1


def test_a_topology_edit_mid_reconcile_supersedes_and_never_mixes(
    database: Database, boot_daemon: Any, processes: FakeProcesses
) -> None:
    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    first_switch = FakeCodexSwitch(database, codex)
    first = reconciler_for(database, codex, reviewer_codex=first_switch)
    asyncio.run(first.tick())  # started
    assert tick_lane(first, "merger").step == "drain"
    first_episode = reconciling_status(database, PROJECT, "merger")
    assert first_episode is not None and first_episode["step"] == "start"

    # Restart on a different codex model before the start.
    edited = boot_daemon(merger="codex-merger-next")
    second_switch = FakeCodexSwitch(database, edited)
    second = reconciler_for(database, edited, reviewer_codex=second_switch)
    outcome = tick_lane(second, "merger")
    assert (outcome.action, outcome.reason) == ("superseded", "desired_changed")
    assert reconciling_status(database, PROJECT, "merger") is None
    outcome = tick_lane(second, "merger")
    assert outcome.action == "started"
    fresh = reconciling_status(database, PROJECT, "merger")
    assert fresh is not None
    assert fresh["episode_id"] != first_episode["episode_id"]
    assert fresh["completed_steps"] == []  # the old drain is not reused
    assert fresh["desired_digest"] != first_episode["desired_digest"]
    assert fresh["old"] == first_episode["old"]
    assert first_switch.starts == [] and second_switch.starts == []

    trail = run_until_settled(second, "merger")
    assert trail[-2][0] == "completed"
    final = row_of(database, edited, "merger")
    assert (final.status, final.reason) == ("adopted", "identity matches")
    assert final.desired["model"] == "gpt-5.7-sol"
    assert len(second_switch.starts) == 1


def test_reverting_the_edit_before_the_start_ends_the_episode(
    database: Database, boot_daemon: Any, processes: FakeProcesses
) -> None:
    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    switch = FakeCodexSwitch(database, codex)
    reconciler = reconciler_for(database, codex, reviewer_codex=switch)
    asyncio.run(reconciler.tick())
    asyncio.run(reconciler.tick())

    reverted = boot_daemon(merger="claude-merger")
    again = reconciler_for(database, reverted, reviewer_codex=switch)
    assert tick_lane(again, "merger").action == "superseded"
    assert tick_lane(again, "merger").action == "idle"
    assert switch.starts == []
    assert channel_of(database) == (SEAT_CELL, 1, "ready")


def test_a_builder_with_running_children_is_not_relaunched_until_idle(
    database: Database, boot_daemon: Any
) -> None:
    opus = boot_daemon(implementer="opus")
    seed_lead_surface(database, BUILDER_SESSION, generation=1)
    assert opus.binder.bind_seat(BUILDER_CELL, 1, PROJECT, "implementer")
    seed_stopped(database, BUILDER_SESSION)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, execution, state, "
            "started_at) VALUES (?, 'child-1', 'background', 'started', ?)",
            (BUILDER_SESSION, NOW_ISO),
        )
    fable = boot_daemon(implementer="fable")
    rotate = FakeRotateLead(database, fable)
    reconciler = reconciler_for(
        database,
        fable,
        builder_rotation=BuilderRotationSwitch(database, replace=rotate),
    )
    asyncio.run(reconciler.tick())
    for _ in range(3):
        outcome = tick_lane(reconciler, "development")
        assert (outcome.step, outcome.reason) == ("drain", "builder_children_running")
    assert rotate.targets == []
    shown = row_of(database, fable, "development")
    assert shown.reason.startswith(
        "reconciling: drain (waiting builder_children_running"
    )

    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_children SET state = 'completed', completed_at = ? "
            "WHERE child_id = 'child-1'",
            (NOW_ISO,),
        )
    trail = run_until_settled(reconciler, "development")
    assert ("completed", "adopt", None) in trail
    assert len(rotate.targets) == 2


def test_a_child_started_after_the_drain_blocks_the_start(
    database: Database, boot_daemon: Any
) -> None:
    opus = boot_daemon(implementer="opus")
    seed_lead_surface(database, BUILDER_SESSION, generation=1)
    assert opus.binder.bind_seat(BUILDER_CELL, 1, PROJECT, "implementer")
    seed_stopped(database, BUILDER_SESSION)
    fable = boot_daemon(implementer="fable")
    rotate = FakeRotateLead(database, fable)
    reconciler = reconciler_for(
        database,
        fable,
        builder_rotation=BuilderRotationSwitch(database, replace=rotate),
    )
    asyncio.run(reconciler.tick())
    assert tick_lane(reconciler, "development").step == "drain"
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_children(session_id, child_id, execution, state, "
            "started_at) VALUES (?, 'child-2', 'background', 'started', ?)",
            (BUILDER_SESSION, NOW_ISO),
        )
    outcome = tick_lane(reconciler, "development")
    assert (outcome.step, outcome.reason) == ("start", "builder_children_running")
    assert rotate.targets == []
    types = [event_type for event_type, _ in journal(database, "development")]
    assert START_REQUESTED not in types


def test_a_codex_switch_waits_when_the_daemon_composes_no_codex_stack(
    database: Database, boot_daemon: Any, processes: FakeProcesses
) -> None:
    from types import SimpleNamespace

    from hermes_orchestrator.cli import _RoleDriftPorts

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    ports = _RoleDriftPorts(codex.settings, SimpleNamespace(database=database))  # type: ignore[arg-type]
    reconciler = RoleDriftReconciler(
        database,
        codex.settings.topology,
        ports,
        project_keys=(PROJECT,),
        now=lambda: NOW,
    )
    asyncio.run(reconciler.tick())
    outcome = tick_lane(reconciler, "merger")
    assert (outcome.step, outcome.reason) == ("drain", "codex_unavailable")
    assert channel_of(database) == (SEAT_CELL, 1, "ready")
    shown = row_of(database, codex, "merger")
    assert "codex_unavailable" in shown.reason
    assert "revert the config/roles.yaml edit" in shown.reason


def test_switch_in_refuses_a_live_registered_seat_off_the_channel(
    database: Database, boot_daemon: Any, processes: FakeProcesses, seater: FakeSeater
) -> None:
    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET thread_id = ?, generation = 2 "
            "WHERE project_key = ?",
            (CODEX_THREAD, PROJECT),
        )
    calls = len(seater.calls)
    stale = asyncio.run(
        claude.recovery.switch_in(
            PROJECT, expected_thread_id=CODEX_THREAD, expected_generation=1
        )
    )
    assert stale is None
    outcome = asyncio.run(
        claude.recovery.switch_in(
            PROJECT, expected_thread_id=CODEX_THREAD, expected_generation=2
        )
    )
    assert outcome is not None and outcome.status == "seat_live_off_channel"
    assert len(seater.calls) == calls
    assert channel_of(database) == (CODEX_THREAD, 2, "ready")


# -- critique corrections ----------------------------------------------------------


def _codex_then_back(
    database: Database, boot_daemon: Any, processes: FakeProcesses
) -> Daemon:
    """A live Claude Reviewer, reconciled onto a Codex thread; returns the
    daemon restarted back on the Claude merger (the lane now drifts)."""

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    run_until_settled(
        reconciler_for(
            database, codex, reviewer_codex=FakeCodexSwitch(database, codex)
        ),
        "merger",
    )
    assert channel_of(database) == (CODEX_THREAD, 2, "ready")
    return boot_daemon(merger="claude-merger")


def _opus_builder_on_fable(database: Database, boot_daemon: Any) -> Daemon:
    opus = boot_daemon(implementer="opus")
    seed_lead_surface(database, BUILDER_SESSION, generation=1)
    assert opus.binder.bind_seat(BUILDER_CELL, 1, PROJECT, "implementer")
    seed_stopped(database, BUILDER_SESSION)
    return boot_daemon(implementer="fable")


def _wake_state(database: Database, event_id: str) -> str:
    row = database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = ?", (event_id,)
    ).fetchone()
    return str(row["state"])


def test_a_wake_delivered_while_the_start_waits_blocks_the_retry(
    database: Database, boot_daemon: Any, processes: FakeProcesses, seater: FakeSeater
) -> None:
    """Finding 1: the drain is re-proven before EVERY owner call, not only
    before the ``start_requested`` marker, so a retry never requeues a
    review wake delivered to the old seat while the start waited."""

    back = _codex_then_back(database, boot_daemon, processes)
    reconciler = reconciler_for(
        database,
        back,
        reviewer_seat=ReviewerSeatSwitch(database, lambda: back.recovery),
    )
    seater.error = RuntimeError("profile not logged in")
    trail = [tick_lane(reconciler, "merger") for _ in range(3)]
    assert (trail[-1].action, trail[-1].step) == ("waiting", "start")
    assert START_REQUESTED in [t for t, _ in journal(database, "merger")]
    launches = len(seater.calls)

    _seed_delivered_wake(
        database, event_id="wake-late", thread_id=CODEX_THREAD, generation=2
    )
    seater.error = None
    for _ in range(2):
        outcome = tick_lane(reconciler, "merger")
        assert (outcome.action, outcome.step, outcome.reason) == (
            "waiting",
            "start",
            "drain_pending",
        )
        assert "wake-late(delivered)" in outcome.detail
    assert _wake_state(database, "wake-late") == "delivered"
    assert channel_of(database) == (CODEX_THREAD, 2, "ready")
    assert len(seater.calls) == launches  # no owner call while blocked

    with database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET state = 'stalled' WHERE event_id = 'wake-late'"
        )
    outcome = tick_lane(reconciler, "merger")
    assert (outcome.action, outcome.step) == ("step", "start")
    assert channel_of(database) == (SEAT_CELL, 3, "ready")


def test_a_dispatched_pending_wake_blocks_the_drain(
    database: Database, boot_daemon: Any, processes: FakeProcesses
) -> None:
    """Finding 8: ``rotate_seat_in`` requeues a ``pending`` wake that
    carries a ``dispatch_key``, so the drain treats it as in flight."""

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    _seed_delivered_wake(database, event_id="wake-p", thread_id=SEAT_CELL, generation=1)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET state = 'pending' WHERE event_id = 'wake-p'"
        )
    old = observe_seat(database, PROJECT, "merger")
    assert old is not None
    blocker = merger_drain_blocker(database, PROJECT, old)
    assert blocker is not None and blocker.reason == "drain_pending"
    assert "wake-p(dispatched)" in blocker.detail

    with database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET dispatch_key = NULL, dispatch_thread_id = "
            "NULL, dispatch_generation = NULL WHERE event_id = 'wake-p'"
        )
    assert merger_drain_blocker(database, PROJECT, old) is None


def test_builder_drain_wait_names_the_abandon_command_when_stuck(
    database: Database,
) -> None:
    """Correction e677d58a packet 4: ``builder_drain_blocker``'s
    ``rotation_in_flight`` wait ordinarily names the daemon's own
    continuation, but once the cell's newest handoff carries a PENDING
    ``rotation_abandon_required`` decision -- the stuck-rotation signal
    ``LeadRotation._raise_abandon_required`` raises -- the daemon's
    continuation (``_rotation_continuation_owns``) will never actually
    finish that attempt, so the wait must name the exact clearing
    command instead."""

    from hermes_orchestrator.handoffs import (
        HandoffDocument,
        HandoffService,
        HandoffTest,
    )
    from hermes_orchestrator.operator_decisions import (
        ROTATION_ABANDON_REQUIRED_CATEGORY,
        DecisionOption,
        DecisionRequest,
        OperatorDecisions,
    )

    cell_id = "cell-stuck"
    handoffs = HandoffService(database)
    handoff_id = handoffs.submit(
        HandoffDocument(
            cell_id=cell_id,
            objective="finish INFRA-579",
            status="ready to rotate",
            decisions=["none"],
            branch="feature/infra-579",
            commits=["deadbeef"],
            pull_request="https://example.invalid/pr/1",
            modified_files=["src/hermes_orchestrator/lead_rotation.py"],
            tests=[HandoffTest(command="pytest", outcome="passed")],
            blockers=[],
            remaining_steps=["seat the replacement"],
            commands=["pytest"],
            environment_notes=["none"],
            risks=[],
            next_action="run the seat phase",
        )
    ).handoff_id
    old = SeatIdentity(seat_id=cell_id, session_id="session-stuck", generation=1)

    # Before the abandon-required decision exists: the generic clear.
    before = builder_drain_blocker(
        database, PROJECT, old, rotation_owner=lambda _: "rotation_attempt_open"
    )
    assert before is not None and before.reason == "rotation_in_flight"
    assert "the daemon's rotation continuation finishes it" in before.clearing

    OperatorDecisions(database).raise_request(
        DecisionRequest(
            issue_id=f"lead-rotation:{PROJECT}",
            project_key=PROJECT,
            cell_id=cell_id,
            session_id="session-stuck",
            requesting_role="harness",
            question=f"abandon the rotation on {cell_id}?",
            authority_reason="abandoning retires the seat for good",
            facts=("stuck",),
            options=(
                DecisionOption(label="Approve", tradeoffs="releases the queue"),
                DecisionOption(label="Reject", tradeoffs="stays held"),
            ),
            recommendation="approve",
            delay_impact="the queue head stays held",
            paused_scope=f"cell:{cell_id}",
            category=ROTATION_ABANDON_REQUIRED_CATEGORY,
            request_key=f"{ROTATION_ABANDON_REQUIRED_CATEGORY}:{handoff_id}",
        )
    )

    stuck = builder_drain_blocker(
        database, PROJECT, old, rotation_owner=lambda _: "rotation_attempt_open"
    )
    assert stuck is not None and stuck.reason == "rotation_in_flight"
    assert stuck.clearing == (
        f"run `rotate-lead --cell {cell_id} --abandon --handoff {handoff_id}`"
    )


def test_a_builder_seat_gone_after_the_start_supersedes(
    database: Database, boot_daemon: Any
) -> None:
    """Finding 2: the Builder seat disappears after ``start_requested``;
    the episode supersedes with a typed reason instead of calling the
    owner on a stale session forever."""

    fable = _opus_builder_on_fable(database, boot_daemon)
    calls: list[WorkerTarget] = []

    async def replace(target: WorkerTarget) -> OwnerAnswer:
        calls.append(target)
        return OwnerAnswer(note="awaiting_checkpoint")

    reconciler = reconciler_for(
        database,
        fable,
        builder_rotation=BuilderRotationSwitch(database, replace=replace),
    )
    for _ in range(3):
        tick_lane(reconciler, "development")
    assert START_REQUESTED in [t for t, _ in journal(database, "development")]
    assert len(calls) == 1
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired' WHERE session_id = ?",
            (BUILDER_SESSION,),
        )
    assert observe_seat(database, PROJECT, "implementer") is None

    outcomes = [
        o for o in asyncio.run(reconciler.tick()) if o.lane_role == "development"
    ]
    assert [(o.action, o.reason) for o in outcomes] == [
        ("superseded", "lane_seat_gone")
    ]
    assert reconciling_status(database, PROJECT, "development") is None
    before = journal(database, "development")
    for _ in range(2):
        outcomes = [
            o for o in asyncio.run(reconciler.tick()) if o.lane_role == "development"
        ]
        assert all(o.action == "idle" for o in outcomes)
    assert journal(database, "development") == before
    assert len(calls) == 1


def test_an_open_episode_on_a_lane_the_view_drops_is_superseded(
    database: Database, boot_daemon: Any, processes: FakeProcesses
) -> None:
    """Finding 2: ``tick`` also visits every lane with an open episode,
    even one ``reconcile_roles`` no longer reports."""

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    reconciler = reconciler_for(
        database, codex, reviewer_codex=FakeCodexSwitch(database, codex)
    )
    asyncio.run(reconciler.tick())
    assert reconciling_status(database, PROJECT, "merger") is not None

    class DroppedView:
        roles: tuple[Any, ...] = ()

    import hermes_orchestrator.role_reconcile as role_reconcile

    original = role_reconcile.reconcile_roles
    role_reconcile.reconcile_roles = lambda *a, **k: DroppedView()  # type: ignore[assignment]
    try:
        outcomes = asyncio.run(reconciler.tick())
        again = asyncio.run(reconciler.tick())
    finally:
        role_reconcile.reconcile_roles = original
    assert [(o.lane_role, o.action, o.reason) for o in outcomes] == [
        ("merger", "superseded", "lane_not_reported")
    ]
    assert again == ()
    assert reconciling_status(database, PROJECT, "merger") is None


def test_a_non_successor_seat_after_the_start_supersedes(
    database: Database, boot_daemon: Any
) -> None:
    """Finding 3c: a seat that differs from the old one but carries no
    higher generation is not accepted as the started seat."""

    fable = _opus_builder_on_fable(database, boot_daemon)

    async def replace(target: WorkerTarget) -> OwnerAnswer:
        return OwnerAnswer(note="awaiting_checkpoint")

    reconciler = reconciler_for(
        database,
        fable,
        builder_rotation=BuilderRotationSwitch(database, replace=replace),
    )
    for _ in range(3):
        tick_lane(reconciler, "development")
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET session_id = ? WHERE session_id = ?",
            (NEW_BUILDER_SESSION, BUILDER_SESSION),
        )
    outcome = tick_lane(reconciler, "development")
    assert (outcome.action, outcome.reason) == (
        "superseded",
        "seat_changed_not_successor",
    )
    types = [t for t, _ in journal(database, "development")]
    assert "role_drift.step_completed" not in types[types.index(START_REQUESTED) :]


def test_a_new_seat_that_is_never_adopted_names_a_runnable_clearing(
    database: Database, boot_daemon: Any
) -> None:
    """Finding 3a: the ``adopt`` wait names the command an agent runs."""

    fable = _opus_builder_on_fable(database, boot_daemon)

    @dataclass
    class UnboundRotateLead(FakeRotateLead):
        async def __call__(self, target: WorkerTarget) -> OwnerAnswer:
            answer = await super().__call__(target)
            if len(self.targets) == 2:
                # The new seat runs no package the daemon bound.
                with self.database.transaction() as connection:
                    connection.execute(
                        "DELETE FROM seat_package_bindings WHERE seat_id = ? "
                        "AND generation = 2",
                        (BUILDER_CELL,),
                    )
            return answer

    reconciler = reconciler_for(
        database,
        fable,
        builder_rotation=BuilderRotationSwitch(
            database, replace=UnboundRotateLead(database, fable)
        ),
    )
    trail = [tick_lane(reconciler, "development") for _ in range(8)]
    last = trail[-1]
    assert (last.action, last.step, last.reason) == (
        "waiting",
        "adopt",
        "new_seat_not_adopted",
    )
    status = reconciling_status(database, PROJECT, "development")
    assert status is not None
    clearing = status["waiting"]["clearing"]  # type: ignore[index]
    assert f"roles status --project {PROJECT}" in clearing
    assert (
        f"request-rotation --cell {BUILDER_CELL} --kind session --session "
        f"{NEW_BUILDER_SESSION}`" in clearing
    )
    assert f"rotate-lead --cell {BUILDER_CELL}` once its handoff" in clearing


def test_switch_in_on_an_unregistered_seat_names_the_lane_recovery(
    database: Database, boot_daemon: Any, processes: FakeProcesses, seater: FakeSeater
) -> None:
    """Finding 3b: a seat-routed channel with no registered session is a
    distinct typed outcome with zero writes, never ``None``."""

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired' WHERE cell_id = ?",
            (SEAT_CELL,),
        )
    calls = len(seater.calls)
    total = database.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]
    outcome = asyncio.run(
        claude.recovery.switch_in(
            PROJECT, expected_thread_id=SEAT_CELL, expected_generation=1
        )
    )
    assert outcome is not None and outcome.status == "seat_unregistered"
    assert f"start-lane --project {PROJECT} --lane review" in outcome.detail
    assert len(seater.calls) == calls
    assert database.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"] == total
    assert channel_of(database) == (SEAT_CELL, 1, "ready")


class _CrashingSeater(FakeSeater):
    """``ensure`` launches (its durable rows are written), then the
    daemon process dies before the install transaction."""

    def __init__(self, database: Database) -> None:
        super().__init__(database)
        self.crash = True

    async def ensure(self, **kwargs: Any) -> Any:
        launched = await super().ensure(**kwargs)
        if self.crash:
            self.crash = False
            raise SystemExit("daemon killed after the launch")
        return launched


def test_a_crash_after_the_start_marker_replays_to_one_launch(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    seater: FakeSeater,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Interrupted external action: ``start_requested`` is committed, the
    launch runs and the process dies before it returns. The replayed tick
    reuses the launched session: exactly one Reviewer is launched."""

    back = _codex_then_back(database, boot_daemon, processes)
    crashing = _CrashingSeater(database)
    monkeypatch.setattr(back.recovery, "_launcher", crashing)
    reconciler = reconciler_for(
        database,
        back,
        reviewer_seat=ReviewerSeatSwitch(database, lambda: back.recovery),
    )
    assert tick_lane(reconciler, "merger").action == "started"
    assert tick_lane(reconciler, "merger").step == "drain"
    with pytest.raises(SystemExit):
        asyncio.run(reconciler.tick())
    assert [t for t, _ in journal(database, "merger")].count(START_REQUESTED) == 2
    assert channel_of(database) == (CODEX_THREAD, 2, "ready")
    assert len(crashing.calls) == 1
    launched = str(crashing.calls[0]["session_id"])
    processes.answers[launched] = True  # the orphan still runs

    # The restarted daemon replays the same episode.
    trail = run_until_settled(reconciler, "merger")
    assert trail[0] == ("step", "start", None)
    assert ("completed", "adopt", None) in trail
    assert {str(call["session_id"]) for call in crashing.calls} == {launched}
    assert [t for t, _ in journal(database, "merger")].count(START_REQUESTED) == 2
    assert channel_of(database) == (SEAT_CELL, 3, "ready")
    seat = observe_seat(database, PROJECT, "merger")
    assert seat is not None and seat.session_id == launched


def test_two_connections_race_the_journal_revision_and_one_wins(
    database: Database, boot_daemon: Any, processes: FakeProcesses
) -> None:
    """Competing mutation: two daemons, each on its own thread and
    connection, read the same revision; the second writer's
    ``start_requested`` compare-and-set loses with zero writes and it
    never calls the owner."""

    from concurrent.futures import ThreadPoolExecutor

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    other = ThreadPoolExecutor(max_workers=1)
    held: dict[str, Any] = {}

    def open_winner() -> None:
        held["db"] = Database.open(database.path)
        own = Daemon(
            codex.settings,
            SeatPackageBinder(
                RolePackageStore(held["db"]),
                settings=codex.settings,
                prompt_resolver=resolve_prompt_file,
            ),
            codex.recovery,  # unused by the Codex switch
            codex.channels,
        )
        held["switch"] = FakeCodexSwitch(held["db"], own)
        held["reconciler"] = RoleDriftReconciler(
            held["db"],
            codex.settings.topology,
            Ports(reviewer_codex=held["switch"]),
            project_keys=(PROJECT,),
            now=lambda: NOW,
        )

    def winner_tick() -> Any:
        return tick_lane(held["reconciler"], "merger")

    try:
        other.submit(open_winner).result()
        assert other.submit(winner_tick).result().action == "started"
        assert other.submit(winner_tick).result().step == "drain"

        class RacedSwitch(FakeCodexSwitch):
            def drain_blocker(self, episode: Episode) -> StepAnswer | None:
                # The other daemon's whole start tick lands between this
                # tick's read of the revision and its compare-and-set.
                raced = other.submit(winner_tick).result()
                assert (raced.action, raced.step) == ("step", "start"), raced.detail
                return super().drain_blocker(episode)

        loser_switch = RacedSwitch(database, codex)
        loser = reconciler_for(database, codex, reviewer_codex=loser_switch)
        before = journal(database, "merger")
        outcome = tick_lane(loser, "merger")
        winner_starts = list(held["switch"].starts)
    finally:
        if "db" in held:
            other.submit(held["db"].close).result()
        other.shutdown()
    assert outcome.action == "conflict", outcome.detail
    assert loser_switch.starts == []
    assert len(winner_starts) == 1
    after = journal(database, "merger")
    # Exactly the winner's two writes (marker + start step), none from the loser.
    assert [t for t, _ in after[len(before) :]] == [
        START_REQUESTED,
        "role_drift.step_completed",
    ]
    assert [t for t, _ in after].count(START_REQUESTED) == 1


# -- the daemon wiring (cli) -----------------------------------------------------


def _with_flag(settings: Settings, enabled: bool, *projects: str) -> Settings:
    """``settings`` with ``policy.role_drift_reconcile`` listing
    ``projects`` (``PROJECT`` by default) when ``enabled``, else ``[]``."""

    listed = (projects or (PROJECT,)) if enabled else ()
    return settings.model_copy(
        update={
            "policy": settings.policy.model_copy(
                update={"role_drift_reconcile": tuple(listed)}
            )
        }
    )


def test_the_daemon_step_is_off_by_default_and_writes_nothing(
    database: Database, boot_daemon: Any, processes: FakeProcesses
) -> None:
    from types import SimpleNamespace

    from hermes_orchestrator.cli import _drive_role_drift_reconcile

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    assert codex.settings.policy.role_drift_reconcile == ()
    assert row_of(database, codex, "merger").status == "drift"
    runtime = SimpleNamespace(database=database, cmux_seater=None, profile_pool=None)
    total = database.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]
    for _ in range(3):
        outcomes = asyncio.run(
            _drive_role_drift_reconcile(codex.settings, runtime, reported={})  # type: ignore[arg-type]
        )
        assert outcomes == ()
    assert database.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"] == total
    assert journal(database, "merger") == []
    shown = row_of(database, codex, "merger")
    assert shown.reconciling is None and not shown.reason.startswith("reconciling")


def test_the_daemon_step_drives_the_production_ports_when_enabled(
    database: Database, boot_daemon: Any, processes: FakeProcesses
) -> None:
    from types import SimpleNamespace

    from hermes_orchestrator.cli import _drive_role_drift_reconcile

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    settings = _with_flag(codex.settings, True)
    runtime = SimpleNamespace(database=database, cmux_seater=None, profile_pool=None)
    first = asyncio.run(
        _drive_role_drift_reconcile(settings, runtime, reported={})  # type: ignore[arg-type]
    )
    merger = [o for o in first if (o.project_key, o.lane_role) == (PROJECT, "merger")]  # type: ignore[attr-defined]
    assert [o.action for o in merger] == ["started"]
    second = asyncio.run(
        _drive_role_drift_reconcile(settings, runtime, reported={})  # type: ignore[arg-type]
    )
    merger = [o for o in second if (o.project_key, o.lane_role) == (PROJECT, "merger")]  # type: ignore[attr-defined]
    assert [(o.step, o.reason) for o in merger] == [("drain", "codex_unavailable")]


def test_the_daemon_prints_a_lane_error_once_per_change(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from types import SimpleNamespace

    import hermes_orchestrator.cli as cli

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    settings = _with_flag(codex.settings, True)

    failure = {"text": "cmux down"}

    class Exploding(FakeCodexSwitch):
        def drain_blocker(self, episode: Episode) -> StepAnswer | None:
            raise RuntimeError(failure["text"])

    monkeypatch.setattr(
        cli,
        "_RoleDriftPorts",
        lambda _settings, _runtime: Ports(reviewer_codex=Exploding(database, codex)),
    )
    runtime = SimpleNamespace(database=database)
    reported: dict[tuple[str, str], str] = {}

    def run() -> str:
        asyncio.run(
            cli._drive_role_drift_reconcile(settings, runtime, reported=reported)
        )  # type: ignore[arg-type]
        return capsys.readouterr().err

    assert run() == ""  # started
    assert "merger failed: RuntimeError: cmux down" in run()
    assert run() == ""  # the same error again: not re-printed
    failure["text"] = "profile pool closed"
    assert "RuntimeError: profile pool closed" in run()
    assert run() == ""


# -- correction e677d58a packets 1-3: fence clearing, per-project opt-in,
# -- the maintenance loop's restart exit --------------------------------------


class _SeatFlow:
    """The seat driver's flow over the REAL channel store: ``merger`` is
    the daemon's ``CodexMerger`` (its ``read_channel`` is what the fence
    check reads); ``reviews``/``turns`` record that ``_tick_project``
    went past the fence into its steps."""

    def __init__(self, merger: Any) -> None:
        from types import SimpleNamespace

        self.merger = merger
        self.stepped: list[str] = []

        async def resume_settlements(project_key: str) -> None:
            self.stepped.append(f"resume_settlements:{project_key}")

        async def resume_graph_blocked(project_keys: Any) -> None:
            self.stepped.append("graph_blocked")

        self.reviews = SimpleNamespace(resume_settlements=resume_settlements)
        self.turns = SimpleNamespace(
            reconcile_orphaned_submissions=lambda key: self.stepped.append(
                f"orphans:{key}"
            ),
            resume_graph_blocked_settlements=resume_graph_blocked,
        )


def seat_tick(flow: _SeatFlow) -> list[Any]:
    from hermes_orchestrator.merger_session import SeatReviewDriver

    driver = SeatReviewDriver(
        flow,  # type: ignore[arg-type]
        (PROJECT,),
        seat_ref_for=lambda _key: None,
        execution_allowed=lambda: True,
    )
    return list(asyncio.run(driver.tick()))


def _killed_codex_start(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    seater: FakeSeater,
    pool: ProfilePool,
    repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Daemon, CodexSide, Any, Any]:
    """A claude->codex switch driven by the DAEMON step whose process is
    SIGKILLed inside the start, after ``thread/start`` created the task
    and before the install: the fence stays (no ``except`` ran). Returns
    ``(daemon, side, runtime, real_install)``."""

    from hermes_orchestrator import cli

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)
    real_install = side.merger.complete_replacement

    def killed(*args: Any, **kwargs: Any) -> Any:
        raise _Killed("daemon killed before the install")

    monkeypatch.setattr(side.merger, "complete_replacement", killed)
    runtime = daemon_runtime(database, seater=seater, pool=pool, side=side)
    enabled = _with_flag(codex.settings, True)
    for _ in range(2):
        asyncio.run(cli._drive_role_drift_reconcile(enabled, runtime, reported={}))
    with pytest.raises(_Killed):
        asyncio.run(cli._drive_role_drift_reconcile(enabled, runtime, reported={}))
    row = channel_row(database)
    assert row["state"] == "replacing"
    assert row["replacement_reason"] == f"{FENCE_PREFIX}{episode_id(database)}"
    assert side.app.count("thread/start") == 1
    return codex, side, runtime, real_install


RELEASE_FENCE = (
    f"hermes-orchestrator roles switch-clear --project {PROJECT} --release-fence"
)


def test_a_project_not_opted_in_has_its_left_fence_released_in_one_daemon_step(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    seater: FakeSeater,
    pool: ProfilePool,
    repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Correction e677d58a packet 1: a fenced claude->codex switch whose
    start died leaves ``replacing``; once ``PROJECT`` is no longer opted
    in (the operator's list names only the other project), ONE
    ``_drive_role_drift_reconcile`` step releases the fence through the
    switch's compare-and-set, the seat driver's ``_tick_project`` resumes
    past its ``merger_switch_fenced`` wait, and a replay writes nothing.
    Opting back in resumes the SAME episode: it re-fences and installs
    the task the dead start created (one ``thread/start`` in total)."""

    from hermes_orchestrator import cli

    codex, side, runtime, real_install = _killed_codex_start(
        database, boot_daemon, processes, seater, pool, repo, monkeypatch
    )
    flow = _SeatFlow(side.merger)
    (fenced,) = seat_tick(flow)
    assert (fenced.action, fenced.reason.split(":")[0]) == (
        "waiting",
        "merger_switch_fenced",
    )
    assert flow.stepped == []

    capsys.readouterr()
    other_only = _with_flag(codex.settings, True, "codexed")
    assert other_only.policy.role_drift_reconcile == ("codexed",)
    outcomes = asyncio.run(
        cli._drive_role_drift_reconcile(other_only, runtime, reported={})
    )
    assert not isinstance(outcomes, str)
    assert {o.project_key for o in outcomes} <= {"codexed"}  # type: ignore[attr-defined]
    row = channel_row(database)
    assert (row["thread_id"], row["generation"], row["state"]) == (
        SEAT_CELL,
        1,
        "ready",
    )
    # The prior reason the fence overwrote (the seat's own install left
    # none) is restored.
    assert row["replacement_reason"] is None
    assert "role drift reconcile is off for demo; released" in capsys.readouterr().err
    # The seat driver resumes: past the fence check into its steps.
    resumed = seat_tick(flow)
    assert resumed[0].action == "recovered"
    assert "resume_settlements:demo" in flow.stepped
    capsys.readouterr()  # the doubled flow's later steps report themselves
    # Replay: nothing left to release, nothing written.
    before = (total_rows(database), channel_row(database))
    asyncio.run(cli._drive_role_drift_reconcile(other_only, runtime, reported={}))
    assert (total_rows(database), channel_row(database)) == before
    assert capsys.readouterr().err == ""

    # Opted back in: the open episode re-fences and installs the created
    # task by id -- the record, not the fence, kept it.
    monkeypatch.setattr(side.merger, "complete_replacement", real_install)
    drive_until_settled(codex.settings, runtime, "merger")
    assert side.app.count("thread/start") == 1
    assert channel_of(database) == ("thr_demo", 2, "ready")
    shown = roles_status_merger(repo)
    assert (shown["status"], shown["reason"]) == ("adopted", "identity matches")


def test_a_timed_out_thread_start_releases_its_fence_on_the_same_tick(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    seater: FakeSeater,
    pool: ProfilePool,
    repo: tuple[Path, Path],
) -> None:
    """Correction e677d58a packet 1: the start FAILED (``thread/start``
    timed out) -- the tick that failed releases its own fence, so the old
    seat serves at once and the seat driver never waits on it; the
    committed ``start_sent`` record still gates any second start."""

    from hermes_orchestrator import cli

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    prior_reason = channel_row(database)["replacement_reason"]
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)
    side.app.fail("thread/start", CodexTimeout("thread/start timed out"))
    runtime = daemon_runtime(database, seater=seater, pool=pool, side=side)
    enabled = _with_flag(codex.settings, True)
    results = [
        asyncio.run(cli._drive_role_drift_reconcile(enabled, runtime, reported={}))
        for _ in range(3)
    ]
    failed = next(
        o
        for o in results[-1]
        if (o.project_key, o.lane_role) == (PROJECT, "merger")  # type: ignore[union-attr]
    )
    assert failed.action == "error" and "timed out" in failed.detail  # type: ignore[union-attr]
    assert switch_steps(database) == ["fence", "start_sent"]
    row = channel_row(database)
    assert (row["thread_id"], row["generation"], row["state"]) == (
        SEAT_CELL,
        1,
        "ready",
    )
    assert row["replacement_reason"] == prior_reason
    flow = _SeatFlow(side.merger)
    assert seat_tick(flow)[0].action == "recovered"
    record = unresolved_start(database, PROJECT)
    assert record is not None and record["thread_id"] is None
    assert side.app.count("thread/start") == 1


def test_a_fence_a_killed_start_left_names_and_takes_the_release_command(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    seater: FakeSeater,
    pool: ProfilePool,
    repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Correction e677d58a packet 1: a SIGKILLed start leaves its fence
    (no ``except`` runs). The seat driver's ``merger_switch_fenced`` wait
    and ``roles status`` both name ``roles switch-clear --release-fence``;
    running it releases the fence (exit 0, ``released`` names it), a
    replay is exit 0 ``released: null`` with zero writes, and the open
    episode's next tick re-fences and installs the created task."""

    import json

    codex, side, runtime, real_install = _killed_codex_start(
        database, boot_daemon, processes, seater, pool, repo, monkeypatch
    )
    fence = str(channel_row(database)["replacement_reason"])
    (waiting,) = seat_tick(_SeatFlow(side.merger))
    assert waiting.reason.startswith("merger_switch_fenced")
    assert RELEASE_FENCE in waiting.reason
    shown = roles_status_merger(repo)
    assert RELEASE_FENCE in json.dumps(shown)

    both = _switch_clear(repo, "--thread", "thr_demo", "--release-fence")
    assert both.exit_code == 2  # one clear per invocation
    released = _switch_clear(repo, "--release-fence")
    assert released.exit_code == 0, released.output
    assert json.loads(released.stdout) == {"project_key": PROJECT, "released": fence}
    assert channel_row(database)["state"] == "ready"
    # The created task's record is untouched by the release.
    record = unresolved_start(database, PROJECT)
    assert record is not None and record["thread_id"] == "thr_demo"
    before = total_rows(database)
    again = _switch_clear(repo, "--release-fence")
    assert again.exit_code == 0, again.output
    assert json.loads(again.stdout) == {"project_key": PROJECT, "released": None}
    assert total_rows(database) == before

    monkeypatch.setattr(side.merger, "complete_replacement", real_install)
    drive_until_settled(codex.settings, runtime, "merger")
    assert side.app.count("thread/start") == 1
    assert channel_of(database) == ("thr_demo", 2, "ready")


def _project_rows(database: Database, project_key: str) -> tuple[Any, ...]:
    """Every column of ``project_key``'s events and reviewer channel."""

    events = database.execute(
        "SELECT * FROM events WHERE aggregate_id LIKE ? OR payload_json LIKE ? "
        "ORDER BY sequence",
        (f"{project_key}:%", f'%"{project_key}"%'),
    ).fetchall()
    channels = database.execute(
        "SELECT * FROM reviewer_channels WHERE project_key = ?", (project_key,)
    ).fetchall()
    return tuple(tuple(r) for r in events), tuple(tuple(r) for r in channels)


def test_the_reconciler_is_opt_in_per_project(
    database: Database,
    boot_daemon: Any,
    processes: FakeProcesses,
    seater: FakeSeater,
    pool: ProfilePool,
    repo: tuple[Path, Path],
) -> None:
    """Correction e677d58a packet 2 (S10: opt-in per project): an enabled
    and a disabled project in ONE daemon. ``policy.role_drift_reconcile:
    [demo]`` reconciles demo's switch to completion through
    ``_drive_role_drift_reconcile``; ``codexed`` -- whose topology also
    drifts from what runs -- gets no outcome, and its event and channel
    rows are byte-identical before and after. Listing it makes the same
    step act on it."""

    from hermes_orchestrator import cli

    claude = boot_daemon(merger="claude-merger")
    asyncio.run(_live_claude_reviewer(database, claude, processes))
    codex = boot_daemon(merger="codex-merger")
    side = codex_side(database, codex, repo)
    runtime = daemon_runtime(database, seater=seater, pool=pool, side=side)
    both = _with_flag(codex.settings, True, PROJECT, "codexed")
    view = reconcile_roles(
        database, codex.settings.topology, project_keys=["codexed"], now=NOW
    )
    assert any(role.status != "adopted" for role in view.roles)
    before = _project_rows(database, "codexed")

    demo_only = _with_flag(codex.settings, True)
    assert demo_only.policy.role_drift_reconcile == (PROJECT,)
    for _ in range(12):
        outcomes = asyncio.run(
            cli._drive_role_drift_reconcile(demo_only, runtime, reported={})
        )
        assert not isinstance(outcomes, str)
        assert {o.project_key for o in outcomes} == {PROJECT}  # type: ignore[attr-defined]
        merger = next(o for o in outcomes if o.lane_role == "merger")  # type: ignore[attr-defined]
        if merger.action == "idle":  # type: ignore[attr-defined]
            break
    assert channel_of(database) == ("thr_demo", 2, "ready")
    assert _project_rows(database, "codexed") == before

    # The control: listed, the same step acts on codexed.
    listed = asyncio.run(cli._drive_role_drift_reconcile(both, runtime, reported={}))
    assert not isinstance(listed, str)
    assert "codexed" in {o.project_key for o in listed}  # type: ignore[attr-defined]


def test_a_restart_from_the_reconcile_step_ends_the_maintenance_loop() -> None:
    """Correction e677d58a packet 3: ``_run_daemon``'s maintenance pass
    sets ``stop`` when the role-drift step answers ``restart`` -- the
    continuous loop ends on its own, with no shutdown signal, after ONE
    call."""

    from hermes_orchestrator.cli import _run_daemon
    from tests.test_supervisor import FakeService

    calls: list[int] = []

    async def reconcile() -> str:
        calls.append(1)
        return "restart"

    async def scenario() -> Any:
        shutdown = asyncio.Event()
        supervisor = await asyncio.wait_for(
            _run_daemon(
                FakeService(),
                once=False,
                interval=60,
                shutdown_event=shutdown,
                role_drift_reconcile=reconcile,
            ),
            30,
        )
        return supervisor, shutdown.is_set()

    supervisor, _signalled = asyncio.run(scenario())
    assert calls == [1]
    assert supervisor.events[-1] == "supervisor.stopped"


def test_the_daemon_command_exits_restart_when_the_split_watch_asks(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Correction e677d58a packet 3: the ``daemon`` command wires the
    role-drift step with ITS ``_MergerSplitWatch``; when that step
    reports ``restart`` (a switch moved a channel across drivers) the
    loop stops and the command exits ``ORCHESTRATOR_RESTART_EXIT`` so
    launchd relaunches it onto the new split."""

    from hermes_orchestrator import cli
    from hermes_orchestrator.orchestrator_replacement import (
        ORCHESTRATOR_RESTART_EXIT,
    )

    seen: list[Any] = []

    async def drive(
        settings: Any, runtime: Any, *, reported: Any, split_watch: Any
    ) -> str:
        seen.append(split_watch)
        split_watch.restart_requested = True
        return "restart"

    async def no_rollouts(settings: Any, runtime: Any) -> tuple[()]:
        return ()

    # The cmux gate that composes both selected-worker steps.
    monkeypatch.setattr(cli, "selected_workers_driven", lambda *_a: True)
    monkeypatch.setattr(cli, "_drive_role_drift_reconcile", drive)
    monkeypatch.setattr(cli, "_drive_profile_worker_rollouts", no_rollouts)
    result = invoke(
        [
            "--repo-root",
            str(configured_repo[0]),
            "--state-dir",
            str(configured_repo[1]),
            "daemon",
            "--once",
        ]
    )
    assert result.exit_code == ORCHESTRATOR_RESTART_EXIT, result.output
    assert len(seen) == 1 and isinstance(seen[0], cli._MergerSplitWatch)
    assert "merger runtime switch moved a reviewer channel" in result.stderr
