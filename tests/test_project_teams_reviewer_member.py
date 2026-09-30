"""The pair's reviewer member after a project's Reviewer moves to a
Claude Code seat (INFRA-393).

Everything here runs on a real migrated SQLite database through the
entry points production composes: ``SeatReviewerChannels`` rotates the
reviewer channel exactly as ``reviewer-seat rotate`` does,
``ProjectTeamService.replace_reviewer_member`` is the one method that
handler calls, ``CandidateAdmission`` is ``submit-review``'s
pair-readiness check, ``reconcile_roles`` is ``roles status``, and
``runtime.reconcile_project_teams`` is the daemon-start reconcile.

Identities are deliberately distinct and linked: the Codex thread the
pair starts on (``thr-codex`` generation 1), the reviewing harness-lane
cell (``cell-reviewer``) whose WORKER generation is 3 while the CHANNEL
generation it takes over is 2, and the development lead (``cell-lead``).
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hermes_orchestrator.codex_merger import CodexMerger
from hermes_orchestrator.config import Settings, load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.manifests import (
    MANIFEST_VERSION,
    CandidateManifest,
    WakeEvent,
    wake_event_for,
    write_manifest,
)
from hermes_orchestrator.merge_flow import RoutedChannels
from hermes_orchestrator.project_teams import (
    REVIEWER_REQUIRED_MODEL,
    REVIEWER_REQUIRED_PROVIDER,
    ProjectTeam,
    ProjectTeamService,
    ReviewerMemberUnproven,
    ReviewerSeatCollision,
    SolModelMismatch,
    StaleTeamMember,
    TeamMemberMismatch,
)
from hermes_orchestrator.review_intake import CandidateAdmission, CandidateRejected
from hermes_orchestrator.reviewer_channel_store import (
    CLAUDE_SEAT_PROVIDER,
    SeatReviewerChannels,
)
from hermes_orchestrator.role_packages import RolePackageConflict, RolePackageStore
from hermes_orchestrator.role_reconcile import reconcile_roles
from hermes_orchestrator.runtime import reconcile_project_teams, resolve_prompt_file
from hermes_orchestrator.seat_packages import SeatPackageBinder

NOW = datetime(2026, 9, 20, 12, tzinfo=UTC)
NOW_ISO = NOW.isoformat()
HEAD = "1" * 40
BASE = "2" * 40

CLAUDE = "demo"
CODEX = "codexproj"
CODEX_THREAD = "thr-codex"
REVIEWER_CELL = "cell-reviewer"
REVIEWER_SESSION = "sess-reviewer"
MODEL = "fable"

_ROLES_V2 = """\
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
  merger:
    kind: merger
    purpose: Bounded merger on Codex
    runtime: codex
    model: gpt-5.6-sol
    visible_panel: true
    role_package: bounded-merger-v1
    wake_route: none
  claude-merger:
    kind: merger
    purpose: Bounded merger on Claude Code
    runtime: claude-code
    model: fable
    visible_panel: true
    role_package: bounded-merger-v1
    wake_route: none
defaults:
  implementer: implementer
  merger: merger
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
  - project: codexproj
    role: implementer
    required: true
    lane_role: development
  - project: codexproj
    role: merger
    required: true
    lane_role: merger
"""


# -- composition ------------------------------------------------------------


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """A version-2 topology with ``demo``'s merger on claude-code and
    ``codexproj``'s on codex -- the working flip edit, not the legacy
    override the committed version-2 file silently ignores."""

    config = tmp_path / "config"
    config.mkdir()
    (config / "projects.yaml").write_text(
        "projects:\n"
        + "".join(
            f"  {key}:\n"
            "    linear_team: ENG\n"
            f"    repo_path: {tmp_path}\n"
            "    integration_branch: main\n"
            f"    github_repo: owner/{key}\n"
            for key in (CLAUDE, CODEX)
        ),
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    (config / "roles.yaml").write_text(_ROLES_V2, encoding="utf-8")
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    for name in (
        "claude-lead.md",
        "codex-merger.md",
        "claude-merger.md",
        "review-contract.md",
    ):
        (prompts / name).write_text(f"# {name}\n", encoding="utf-8")
    loaded = load_settings(tmp_path, tmp_path / "state")
    assert loaded.topology is not None and loaded.topology_error is None
    return loaded


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


def _binder(database: Database, settings: Settings) -> SeatPackageBinder:
    return SeatPackageBinder(
        RolePackageStore(database, now=lambda: NOW),
        settings=settings,
        prompt_resolver=resolve_prompt_file,
    )


def _teams(database: Database, settings: Settings) -> ProjectTeamService:
    """``ProjectTeamService`` exactly as ``runtime.open_runtime`` composes
    it: the merger role's topology binding plus the seat package binder."""

    return ProjectTeamService(
        database,
        now=lambda: NOW,
        merger_binding=lambda project_key: settings.roles.resolve(
            project_key, "merger"
        ),
        package_binder=_binder(database, settings),
    )


@pytest.fixture
def teams(database: Database, settings: Settings) -> ProjectTeamService:
    return _teams(database, settings)


def _seat_channels(
    database: Database, settings: Settings, *, with_packages: bool
) -> SeatReviewerChannels:
    """``with_packages=False`` is the f913322 ``reviewer-seat`` handler's
    composition (no binder: the rotated channel stays unverified);
    ``True`` is ``build_claude_merger_stack``'s."""

    store = RolePackageStore(database, now=lambda: NOW)
    return SeatReviewerChannels(
        database=database,
        projects={CLAUDE: settings.projects[CLAUDE]},
        now=lambda: NOW,
        merger_binding=lambda project_key: settings.roles.resolve(
            project_key, "merger"
        ),
        package_binder=_binder(database, settings) if with_packages else None,
        package_store=store if with_packages else None,
    )


class _RaisingRpc:
    """A Codex RPC client that fails the test on ANY touch."""

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the Codex RPC surface was touched: {name}")


def _routed(database: Database, settings: Settings) -> RoutedChannels:
    """The daemon's per-project routed channels: ``demo`` on the seat
    store, ``codexproj`` on a ``CodexMerger`` whose RPC raises."""

    codex = CodexMerger(
        rpc=_RaisingRpc(),  # type: ignore[arg-type]
        database=database,
        projects={CODEX: settings.projects[CODEX]},
        prompt_file=Path(__file__).parent.parent / "prompts" / "codex-merger.md",
        now=lambda: NOW,
    )
    return RoutedChannels(
        {
            CLAUDE: SimpleNamespace(  # type: ignore[dict-item]
                merger=_seat_channels(database, settings, with_packages=True)
            ),
            CODEX: SimpleNamespace(merger=codex),  # type: ignore[dict-item]
        },
        database,
    )


class _CellsReader:
    """The one read ``reconcile_project_teams`` makes of the cell
    service -- the live development cell -- served from the real
    ``project_cells`` table."""

    def __init__(self, database: Database) -> None:
        self._database = database

    def active_cell(self, project_key: str) -> Any:
        row = self._database.execute(
            "SELECT cell_id, session_id, profile_alias FROM project_cells "
            "WHERE project_key = ? AND lane_role = 'development' "
            "AND state = 'active'",
            (project_key,),
        ).fetchone()
        if row is None:
            return None
        return SimpleNamespace(
            cell_id=str(row["cell_id"]),
            session_id=str(row["session_id"]),
            profile_alias=str(row["profile_alias"]),
        )


def _daemon_start_reconcile(
    database: Database,
    settings: Settings,
    teams: ProjectTeamService,
    *,
    projects: tuple[str, ...] = (CLAUDE, CODEX),
) -> None:
    routed = _routed(database, settings)
    reconcile_project_teams(
        teams,
        cells=_CellsReader(database),  # type: ignore[arg-type]
        merger_channels=routed.read_channel,
        model_proven=routed.model_proven,
        projects={key: settings.projects[key] for key in projects},
    )


# -- durable seeds ----------------------------------------------------------


def _seed_cell(
    database: Database,
    *,
    cell_id: str,
    project_key: str,
    lane_role: str,
    session_id: str,
    worker_generation: int,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "created_at, updated_at, lane_role) "
            "VALUES (?, ?, 'active', 'max-c', ?, ?, ?, ?)",
            (cell_id, project_key, session_id, NOW_ISO, NOW_ISO, lane_role),
        )
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, profile_alias, "
            "cmux_surface_uuid, state, bound_at, retired_at, retired_reason"
            ") VALUES (?, ?, ?, ?, 'max-c', NULL, 'active', ?, NULL, NULL)",
            (
                f"binding-{cell_id}-{worker_generation}",
                cell_id,
                worker_generation,
                session_id,
                NOW_ISO,
            ),
        )


def _seed_codex_pair(
    database: Database, project_key: str, *, lead_cell: str, thread_id: str
) -> ProjectTeam:
    """The state every live project is in today: a ready pair whose
    reviewer member is a proven Codex thread at generation 1."""

    _seed_cell(
        database,
        cell_id=lead_cell,
        project_key=project_key,
        lane_role="development",
        session_id=f"sess-{lead_cell}",
        worker_generation=1,
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, integration_branch, "
            "model, provider, model_verified_at, created_at, updated_at) "
            "VALUES (?, ?, 1, 'ready', 'main', ?, ?, ?, ?, ?)",
            (
                project_key,
                thread_id,
                REVIEWER_REQUIRED_MODEL,
                REVIEWER_REQUIRED_PROVIDER,
                NOW_ISO,
                NOW_ISO,
                NOW_ISO,
            ),
        )
    legacy = ProjectTeamService(database, now=lambda: NOW)
    team = legacy.reserve(project_key, repo_path="/repo", integration_branch="main")
    team = legacy.bind_fable(
        project_key,
        expected_generation=team.generation,
        cell_id=lead_cell,
        session_id=f"sess-{lead_cell}",
        profile_alias="max-c",
    )
    return legacy.bind_sol(
        project_key,
        expected_generation=team.generation,
        thread_id=thread_id,
        sol_generation=1,
        model=REVIEWER_REQUIRED_MODEL,
        provider=REVIEWER_REQUIRED_PROVIDER,
    )


def _seed_reviewer_seat(database: Database, cell_id: str = REVIEWER_CELL) -> None:
    """A dedicated harness-lane reviewing cell. A project has one live
    cell per lane, so a second reviewer seat lives on the other
    project's harness lane."""

    _seed_cell(
        database,
        cell_id=cell_id,
        project_key=CLAUDE if cell_id == REVIEWER_CELL else CODEX,
        lane_role="harness",
        session_id=REVIEWER_SESSION if cell_id == REVIEWER_CELL else f"sess-{cell_id}",
        worker_generation=3,
    )


def _rotate_channel_to_seat(
    channels: SeatReviewerChannels,
    *,
    new_cell: str = REVIEWER_CELL,
    new_session: str = REVIEWER_SESSION,
) -> Any:
    """``reviewer-seat rotate``'s own channel compare-and-swap."""

    current = channels.read_channel(CLAUDE)
    assert current is not None
    channels.begin_replacement(
        CLAUDE,
        expected_thread_id=current.thread_id,
        expected_generation=current.generation,
        reason="reviewer_seat_rotate",
    )
    return channels.complete_replacement(
        CLAUDE,
        expected_thread_id=current.thread_id,
        expected_generation=current.generation,
        new_thread_id=new_cell,
        new_session_id=new_session,
    )


@pytest.fixture
def flipped(database: Database, settings: Settings) -> Any:
    """``demo`` right after the f913322 rotate: the channel names the
    seat at channel generation 2, unverified and with no package, and
    the pair still names the Codex thread."""

    _seed_codex_pair(database, CLAUDE, lead_cell="cell-lead", thread_id=CODEX_THREAD)
    _seed_reviewer_seat(database)
    channel = _rotate_channel_to_seat(
        _seat_channels(database, settings, with_packages=False)
    )
    assert (channel.thread_id, channel.generation) == (REVIEWER_CELL, 2)
    assert (channel.model, channel.provider) == (MODEL, CLAUDE_SEAT_PROVIDER)
    assert channel.state == "ready" and channel.model_verified_at is None
    return channel


def _rebind(
    teams: ProjectTeamService,
    database: Database,
    *,
    expected_previous: tuple[str, int] | None = (CODEX_THREAD, 1),
    thread_id: str = REVIEWER_CELL,
    generation: int = 2,
    runtime: str = "claude-code",
    model: str = MODEL,
    provider: str = CLAUDE_SEAT_PROVIDER,
) -> ProjectTeam | None:
    """What the ``reviewer-seat`` handler does: one call, inside its own
    open transaction."""

    with database.transaction() as connection:
        return teams.replace_reviewer_member(
            connection,
            CLAUDE,
            thread_id=thread_id,
            generation=generation,
            runtime=runtime,
            model=model,
            provider=provider,
            expected_previous=expected_previous,
        )


_TABLES = (
    "project_teams",
    "reviewer_channels",
    "seat_package_bindings",
    "role_package_snapshots",
)


def _snapshot(database: Database) -> dict[str, Any]:
    """Every whole row of every table this operation can touch, plus the
    event total."""

    state: dict[str, Any] = {
        table: [
            tuple(row)
            for row in database.execute(
                f"SELECT * FROM {table} ORDER BY 1, 2"
            ).fetchall()
        ]
        for table in _TABLES
    }
    state["events"] = database.scalar("SELECT COUNT(*) FROM events")
    return state


# -- submit-review's pair check and ``roles status`` ------------------------


def _wake(tmp_path: Path) -> WakeEvent:
    manifests = tmp_path / "manifests"
    manifests.mkdir(exist_ok=True)
    document = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id="evt-1",
        status="FABLE_READY",
        candidate_sha=HEAD,
        base_sha=BASE,
        branch="feature/eng-9",
        linear_issues=("ENG-9",),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "142 passed"),),
        blockers=(),
        created_at="2026-09-20T12:00:00+00:00",
    )
    path = manifests / "evt-1.json"
    if not path.exists():  # a manifest is immutable once published
        path = write_manifest(manifests, document, head_sha=HEAD)
    return wake_event_for(document, path)


class _PassingGate:
    def validate(self, project_key: str, candidate: CandidateManifest) -> None:
        return None


def _submit_review_pair_check(
    database: Database,
    settings: Settings,
    teams: ProjectTeamService,
    tmp_path: Path,
    *,
    generation: int,
) -> Any:
    """``submit-review``'s read-only prevalidation for a
    ``corrections_required`` verdict (no external gates), on the seat
    channel store the claude stack composes."""

    admission = CandidateAdmission(
        channels=_seat_channels(database, settings, with_packages=True),
        manifest_root=tmp_path / "manifests",
        branch_head=lambda project_key, branch: HEAD,
        base_policy=lambda project_key, base_sha: True,
        intake_gate=_PassingGate(),
        teams=teams,
    )
    return admission.validate_only(
        CLAUDE, _wake(tmp_path), received_generation=generation, external_gates=False
    )


def _merger_role_status(database: Database, settings: Settings, project: str) -> str:
    assert settings.topology is not None
    view = reconcile_roles(
        database, settings.topology, project_keys=(project,), now=NOW
    )
    (drift,) = [
        role
        for role in view.roles
        if role.kind == "merger" and role.project_key == project
    ]
    return f"{drift.status} | {drift.reason}"


# -- normal success ---------------------------------------------------------


def test_rebind_makes_submit_review_pass_and_the_role_proof_adopted(
    database: Database,
    settings: Settings,
    teams: ProjectTeamService,
    flipped: Any,
    tmp_path: Path,
) -> None:
    # The gap as found: the pair still names the Codex thread.
    with pytest.raises(CandidateRejected, match="project pair not ready"):
        _submit_review_pair_check(database, settings, teams, tmp_path, generation=2)
    assert _merger_role_status(database, settings, CLAUDE).startswith("unproven")
    events_before = database.scalar("SELECT COUNT(*) FROM events")

    team = _rebind(teams, database)

    assert team is not None
    assert (team.generation, team.state) == (2, "ready")
    assert (team.sol_thread_id, team.sol_generation) == (REVIEWER_CELL, 2)
    assert (team.sol_model, team.sol_provider) == (MODEL, CLAUDE_SEAT_PROVIDER)
    assert (team.fable_cell_id, team.fable_generation) == ("cell-lead", 1)
    assert [
        (row["generation"], row["state"], row["sol_thread_id"])
        for row in database.execute(
            "SELECT * FROM project_teams WHERE project_key = ? ORDER BY generation",
            (CLAUDE,),
        )
    ] == [(1, "superseded", CODEX_THREAD), (2, "ready", REVIEWER_CELL)]
    # The proof: the merger package bound to the CHANNEL key (never the
    # seat's worker generation 3), and the stamp taken from it.
    bindings = [
        tuple(row)
        for row in database.execute(
            "SELECT p.seat_id, p.generation, r.role, p.bound_at "
            "FROM seat_package_bindings p JOIN role_package_snapshots r "
            "ON r.content_hash = p.content_hash"
        )
    ]
    assert bindings == [(REVIEWER_CELL, 2, "merger", NOW_ISO)]
    assert (
        database.scalar(
            "SELECT model_verified_at FROM reviewer_channels WHERE project_key = ?",
            (CLAUDE,),
        )
        == NOW_ISO
    )
    # The pair coordinator journals nothing of its own.
    assert database.scalar("SELECT COUNT(*) FROM events") == events_before

    admitted = _submit_review_pair_check(
        database, settings, teams, tmp_path, generation=2
    )
    assert (admitted.thread_id, admitted.generation) == (REVIEWER_CELL, 2)
    assert _merger_role_status(database, settings, CLAUDE) == (
        "adopted | identity matches"
    )
    assert _seat_channels(database, settings, with_packages=True).model_proven(CLAUDE)
    # The old Codex identity can no longer pass the pair check.
    with pytest.raises(CandidateRejected):
        _submit_review_pair_check(database, settings, teams, tmp_path, generation=1)


def test_rebind_adopts_the_package_the_channel_store_already_bound(
    database: Database, settings: Settings, teams: ProjectTeamService
) -> None:
    """With the binder wired into the channel store (the claude stack's
    composition), the rotation already bound the package and stamped the
    row: the rebind proves against that binding and changes neither."""

    _seed_codex_pair(database, CLAUDE, lead_cell="cell-lead", thread_id=CODEX_THREAD)
    _seed_reviewer_seat(database)
    channel = _rotate_channel_to_seat(
        _seat_channels(database, settings, with_packages=True)
    )
    assert channel.model_verified_at is not None
    before = _snapshot(database)

    team = _rebind(teams, database)

    assert team is not None and team.state == "ready"
    after = _snapshot(database)
    assert after["seat_package_bindings"] == before["seat_package_bindings"]
    assert after["reviewer_channels"] == before["reviewer_channels"]


# -- duplicate or replay ----------------------------------------------------


def test_replay_of_the_identical_rebind_writes_nothing(
    database: Database, settings: Settings, teams: ProjectTeamService, flipped: Any
) -> None:
    first = _rebind(teams, database)
    before = _snapshot(database)

    again = _rebind(teams, database)

    assert again == first
    assert _snapshot(database) == before


# -- stale input and refusals: typed, zero writes ---------------------------


@pytest.mark.parametrize(
    ("overrides", "refusal", "code"),
    [
        ({"expected_previous": (CODEX_THREAD, 7)}, StaleTeamMember, "stale_member"),
        ({"expected_previous": ("thr-other", 1)}, StaleTeamMember, "stale_member"),
        ({"expected_previous": None}, StaleTeamMember, "stale_member"),
        ({"generation": 3}, TeamMemberMismatch, "member_mismatch"),
        ({"thread_id": "cell-elsewhere"}, TeamMemberMismatch, "member_mismatch"),
        ({"runtime": "codex"}, SolModelMismatch, "identity_mismatch"),
        ({"model": "sonnet"}, SolModelMismatch, "identity_mismatch"),
        ({"provider": "openai"}, SolModelMismatch, "identity_mismatch"),
    ],
)
def test_a_stale_or_wrong_identity_refuses_typed_with_zero_writes(
    database: Database,
    settings: Settings,
    teams: ProjectTeamService,
    flipped: Any,
    overrides: dict[str, Any],
    refusal: type[Exception],
    code: str,
) -> None:
    before = _snapshot(database)

    with pytest.raises(refusal) as caught:
        _rebind(teams, database, **overrides)

    assert type(caught.value) is refusal
    assert caught.value.refusal == code  # type: ignore[attr-defined]
    assert _snapshot(database) == before


def test_a_refusal_keeps_no_write_even_when_the_caller_commits_anyway(
    database: Database, settings: Settings, teams: ProjectTeamService, flipped: Any
) -> None:
    """The method's own writes sit inside a savepoint: when it unwinds
    after the package rows were already written, a caller that swallows
    the failure and commits the rest of its transaction keeps the
    caller's write and none of the method's."""

    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_teams SET reason = 'rotation in progress' "
            "WHERE project_key = ? AND generation = 1",
            (CLAUDE,),
        )
        expected = _snapshot(database)
        failing = _FailingAfterBind(_binder(database, settings))
        with pytest.raises(RuntimeError, match="after the bind"):
            ProjectTeamService(
                database,
                now=lambda: NOW,
                merger_binding=lambda key: settings.roles.resolve(key, "merger"),
                package_binder=failing,
            ).replace_reviewer_member(
                connection,
                CLAUDE,
                thread_id=REVIEWER_CELL,
                generation=2,
                runtime="claude-code",
                model=MODEL,
                provider=CLAUDE_SEAT_PROVIDER,
                expected_previous=(CODEX_THREAD, 1),
            )
        assert failing.bound == 1

    assert _snapshot(database) == expected


class _FailingAfterBind:
    """The real binder, then a failure -- the bind's rows are in the
    caller's transaction when the method unwinds."""

    def __init__(self, binder: SeatPackageBinder) -> None:
        self._binder = binder
        self.bound = 0

    def bind_seat_in(self, *args: Any, **kwargs: Any) -> Any:
        self._binder.bind_seat_in(*args, **kwargs)
        self.bound += 1
        raise RuntimeError("failed after the bind")


def test_an_unproven_seat_refuses_without_a_binder(
    database: Database, settings: Settings, flipped: Any
) -> None:
    """No binder wired and no package bound: nothing proves the member,
    so nothing is stamped or bound."""

    unwired = ProjectTeamService(
        database,
        now=lambda: NOW,
        merger_binding=lambda key: settings.roles.resolve(key, "merger"),
    )
    before = _snapshot(database)

    with pytest.raises(ReviewerMemberUnproven) as caught:
        _rebind(unwired, database)

    assert caught.value.refusal == "member_unproven"
    assert _snapshot(database) == before


def test_it_runs_only_on_the_callers_open_transaction(
    database: Database, teams: ProjectTeamService, flipped: Any
) -> None:
    before = _snapshot(database)
    with pytest.raises(RuntimeError, match="open transaction"):
        teams.replace_reviewer_member(
            database._connection,
            CLAUDE,
            thread_id=REVIEWER_CELL,
            generation=2,
            runtime="claude-code",
            model=MODEL,
            provider=CLAUDE_SEAT_PROVIDER,
            expected_previous=(CODEX_THREAD, 1),
        )
    assert _snapshot(database) == before


# -- competing mutation -----------------------------------------------------


def test_two_connections_competing_produce_exactly_one_new_generation(
    database: Database, settings: Settings, flipped: Any, tmp_path: Path
) -> None:
    barrier = threading.Barrier(2)
    results: list[Any] = []

    def _compete() -> None:
        own = Database.open(tmp_path / "state.db")
        try:
            service = _teams(own, settings)
            barrier.wait(timeout=10)
            try:
                with own.transaction() as connection:
                    results.append(
                        service.replace_reviewer_member(
                            connection,
                            CLAUDE,
                            thread_id=REVIEWER_CELL,
                            generation=2,
                            runtime="claude-code",
                            model=MODEL,
                            provider=CLAUDE_SEAT_PROVIDER,
                            expected_previous=(CODEX_THREAD, 1),
                        )
                    )
            except Exception as error:  # pragma: no cover - asserted below
                results.append(error)
        finally:
            own.close()

    workers = [threading.Thread(target=_compete) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=30)

    # One writer superseded generation 1; the other began after that
    # commit and saw its own input already applied.
    assert [isinstance(result, ProjectTeam) for result in results] == [True, True]
    assert results[0] == results[1]
    assert [
        (row["generation"], row["state"])
        for row in database.execute(
            "SELECT generation, state FROM project_teams WHERE project_key = ? "
            "ORDER BY generation",
            (CLAUDE,),
        )
    ] == [(1, "superseded"), (2, "ready")]
    assert database.scalar("SELECT COUNT(*) FROM seat_package_bindings") == 1


def test_a_competing_rotation_landing_first_makes_the_loser_stale(
    database: Database, settings: Settings, teams: ProjectTeamService, flipped: Any
) -> None:
    """A second connection's rebind names the member it read before the
    first one committed: refused, zero writes."""

    assert _rebind(teams, database) is not None
    _seed_reviewer_seat(database, "cell-reviewer-b")
    successor = _rotate_channel_to_seat(
        _seat_channels(database, settings, with_packages=False),
        new_cell="cell-reviewer-b",
        new_session="sess-cell-reviewer-b",
    )
    assert (successor.thread_id, successor.generation) == ("cell-reviewer-b", 3)
    before = _snapshot(database)

    with pytest.raises(StaleTeamMember):
        _rebind(
            teams,
            database,
            thread_id="cell-reviewer-b",
            generation=3,
            expected_previous=(CODEX_THREAD, 1),
        )

    assert _snapshot(database) == before
    winner = _rebind(
        teams,
        database,
        thread_id="cell-reviewer-b",
        generation=3,
        expected_previous=(REVIEWER_CELL, 2),
    )
    assert winner is not None
    assert (winner.generation, winner.sol_thread_id) == (3, "cell-reviewer-b")


# -- first bind -------------------------------------------------------------


def test_a_first_bind_proves_the_channel_and_binds_the_member_in_place(
    database: Database, settings: Settings, teams: ProjectTeamService
) -> None:
    """``reviewer-seat bind`` on a project that never had a reviewer:
    no pair yet proves the channel only (``None``); the daemon-start
    reconcile then derives the pair from it, with no Codex RPC."""

    _seed_reviewer_seat(database)
    channels = _seat_channels(database, settings, with_packages=False)
    from hermes_orchestrator.agent_seat_port import SeatRef

    asyncio.run(
        channels.ensure_thread(
            CLAUDE,
            seat_ref=SeatRef(
                runtime="claude-code",
                project_key=CLAUDE,
                role="merger",
                seat_id=REVIEWER_CELL,
                generation=3,
                session_id=REVIEWER_SESSION,
            ),
        )
    )

    assert _rebind(teams, database, generation=3, expected_previous=None) is None
    assert _merger_role_status(database, settings, CLAUDE) == (
        "adopted | identity matches"
    )

    _seed_cell(
        database,
        cell_id="cell-lead",
        project_key=CLAUDE,
        lane_role="development",
        session_id="sess-cell-lead",
        worker_generation=1,
    )
    _daemon_start_reconcile(database, settings, teams, projects=(CLAUDE,))

    team = teams.ready_team(CLAUDE)
    assert team is not None
    assert (team.sol_thread_id, team.sol_generation) == (REVIEWER_CELL, 3)
    assert (team.sol_model, team.sol_provider) == (MODEL, CLAUDE_SEAT_PROVIDER)
    # And with a pair that has no reviewer member, the same call binds it.
    before = _snapshot(database)
    assert _rebind(teams, database, generation=3, expected_previous=None) == team
    assert _snapshot(database) == before


def test_a_pair_without_a_reviewer_member_is_bound_in_place(
    database: Database, settings: Settings, teams: ProjectTeamService
) -> None:
    _seed_cell(
        database,
        cell_id="cell-lead",
        project_key=CLAUDE,
        lane_role="development",
        session_id="sess-cell-lead",
        worker_generation=1,
    )
    reserved = teams.reserve(CLAUDE, repo_path="/repo", integration_branch="main")
    teams.bind_fable(
        CLAUDE,
        expected_generation=reserved.generation,
        cell_id="cell-lead",
        session_id="sess-cell-lead",
        profile_alias="max-c",
    )
    _seed_reviewer_seat(database)
    from hermes_orchestrator.agent_seat_port import SeatRef

    asyncio.run(
        _seat_channels(database, settings, with_packages=False).ensure_thread(
            CLAUDE,
            seat_ref=SeatRef(
                "claude-code", CLAUDE, "merger", REVIEWER_CELL, 3, REVIEWER_SESSION
            ),
        )
    )

    team = _rebind(teams, database, generation=3, expected_previous=None)

    assert team is not None
    assert (team.generation, team.state) == (1, "ready")
    assert (team.sol_thread_id, team.sol_generation) == (REVIEWER_CELL, 3)
    assert database.scalar("SELECT COUNT(*) FROM project_teams") == 1


# -- daemon-start reconcile -------------------------------------------------


def test_daemon_start_reconcile_keeps_a_proven_claude_member_without_codex(
    database: Database, settings: Settings, teams: ProjectTeamService, flipped: Any
) -> None:
    _seed_codex_pair(database, CODEX, lead_cell="cell-codex-lead", thread_id="thr-cx")
    assert _rebind(teams, database) is not None
    before = _snapshot(database)

    _daemon_start_reconcile(database, settings, teams)

    assert _snapshot(database) == before
    team = teams.ready_team(CLAUDE)
    assert team is not None and team.sol_thread_id == REVIEWER_CELL
    assert teams.ready_projects() == frozenset({CLAUDE, CODEX})


def test_daemon_start_reconcile_converges_a_rotation_whose_rebind_never_landed(
    database: Database, settings: Settings, teams: ProjectTeamService
) -> None:
    """The channel rotation committed (proven by the claude stack's own
    binder) and the process died before the pair was re-bound: the
    channel row records the bound member as its predecessor, so the
    reconcile converges through the same write path."""

    _seed_codex_pair(database, CLAUDE, lead_cell="cell-lead", thread_id=CODEX_THREAD)
    _seed_reviewer_seat(database)
    _rotate_channel_to_seat(_seat_channels(database, settings, with_packages=True))

    _daemon_start_reconcile(database, settings, teams, projects=(CLAUDE,))

    team = teams.live_team(CLAUDE)
    assert team is not None
    assert (team.generation, team.state, team.reason) == (2, "ready", None)
    assert (team.sol_thread_id, team.sol_generation) == (REVIEWER_CELL, 2)
    before = _snapshot(database)
    _daemon_start_reconcile(database, settings, teams, projects=(CLAUDE,))
    assert _snapshot(database) == before


def test_daemon_start_reconcile_recovers_a_pair_this_mismatch_left_uncertain(
    database: Database, settings: Settings, teams: ProjectTeamService, flipped: Any
) -> None:
    """The f913322 outcome -- ``uncertain`` with no supported way back --
    recovers once the successor is proven, and only for that reason."""

    _daemon_start_reconcile(database, settings, teams, projects=(CLAUDE,))
    stuck = teams.live_team(CLAUDE)
    assert stuck is not None and stuck.state == "uncertain"
    assert stuck.reason == (
        f"reconciliation observed reviewer channel {REVIEWER_CELL!r} generation 2 "
        f"but the bound member is {CODEX_THREAD!r} generation 1"
    )
    # Still unproven: a second pass changes nothing.
    before = _snapshot(database)
    _daemon_start_reconcile(database, settings, teams, projects=(CLAUDE,))
    assert _snapshot(database) == before

    # The seat's package is bound at the channel key and the row stamped
    # from it -- the durable state the claude stack's channel store
    # leaves for a channel it rotates with its binder wired.
    _binder(database, settings).bind_seat(REVIEWER_CELL, 2, CLAUDE, "merger")
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET model_verified_at = ? "
            "WHERE project_key = ? AND thread_id = ? AND generation = 2",
            (NOW_ISO, CLAUDE, REVIEWER_CELL),
        )
    assert _seat_channels(database, settings, with_packages=True).model_proven(CLAUDE)
    _daemon_start_reconcile(database, settings, teams, projects=(CLAUDE,))

    team = teams.live_team(CLAUDE)
    assert team is not None
    assert (team.generation, team.state, team.reason) == (2, "ready", None)
    assert (team.sol_thread_id, team.sol_generation) == (REVIEWER_CELL, 2)


def test_daemon_start_reconcile_still_marks_a_genuinely_stale_member_uncertain(
    database: Database, settings: Settings, teams: ProjectTeamService
) -> None:
    """Two rotations behind: the channel's recorded predecessor is NOT
    the bound member, so nothing proves the lineage."""

    _seed_codex_pair(database, CLAUDE, lead_cell="cell-lead", thread_id=CODEX_THREAD)
    _seed_reviewer_seat(database)
    _seed_reviewer_seat(database, "cell-reviewer-b")
    channels = _seat_channels(database, settings, with_packages=True)
    _rotate_channel_to_seat(channels)
    _rotate_channel_to_seat(
        channels, new_cell="cell-reviewer-b", new_session="sess-cell-reviewer-b"
    )
    assert channels.model_proven(CLAUDE)

    _daemon_start_reconcile(database, settings, teams, projects=(CLAUDE,))

    team = teams.live_team(CLAUDE)
    assert team is not None
    assert (team.generation, team.state) == (1, "uncertain")
    assert (team.sol_thread_id, team.sol_generation) == (CODEX_THREAD, 1)
    assert CLAUDE not in teams.ready_projects()


# -- codex-routed projects are unchanged ------------------------------------


def test_a_codex_routed_project_behaves_exactly_as_before(
    database: Database, settings: Settings, teams: ProjectTeamService
) -> None:
    """The same scenarios under the wired service and under the legacy
    (unwired) one leave byte-identical ``project_teams`` rows."""

    def _scenario(
        service: ProjectTeamService, project_key: str
    ) -> list[tuple[Any, ...]]:
        _seed_codex_pair(
            database,
            project_key,
            lead_cell=f"lead-{project_key}",
            thread_id=f"thr-{project_key}",
        )
        with database.transaction() as connection:
            connection.execute(
                "UPDATE reviewer_channels SET thread_id = ?, generation = 2, "
                "prior_thread_id = ? WHERE project_key = ?",
                (f"thr2-{project_key}", f"thr-{project_key}", project_key),
            )
        # A perfect recorded lineage never converges a pinned runtime.
        reconciled = service.reconcile_existing(
            project_key,
            repo_path="/repo",
            integration_branch="main",
            cell=(f"lead-{project_key}", f"sess-lead-{project_key}", "max-c"),
            channel=(
                f"thr2-{project_key}",
                2,
                REVIEWER_REQUIRED_MODEL,
                REVIEWER_REQUIRED_PROVIDER,
            ),
            channel_proven=True,
        )
        assert reconciled is not None and reconciled.state == "uncertain"
        service.resolve_uncertain(project_key, expected_generation=1)
        with pytest.raises(SolModelMismatch):
            service.replace_sol(
                project_key,
                expected_generation=1,
                thread_id=f"thr2-{project_key}",
                sol_generation=2,
                model=MODEL,
                provider=CLAUDE_SEAT_PROVIDER,
            )
        replaced = service.replace_sol(
            project_key,
            expected_generation=1,
            thread_id=f"thr2-{project_key}",
            sol_generation=2,
            model=REVIEWER_REQUIRED_MODEL,
            provider=REVIEWER_REQUIRED_PROVIDER,
        )
        assert (replaced.generation, replaced.state) == (2, "ready")
        return [
            tuple(row)[1:]
            for row in database.execute(
                "SELECT * FROM project_teams WHERE project_key = ? ORDER BY generation",
                (project_key,),
            )
        ]

    wired = _scenario(teams, CODEX)
    legacy = _scenario(ProjectTeamService(database, now=lambda: NOW), "legacyproj")

    def _neutral(rows: list[tuple[Any, ...]], key: str) -> list[tuple[Any, ...]]:
        return [
            tuple(
                value.replace(key, "<p>") if isinstance(value, str) else value
                for value in row
            )
            for row in rows
        ]

    assert _neutral(wired, CODEX) == _neutral(legacy, "legacyproj")
    # No package was bound or required, and nothing was stamped.
    assert database.scalar("SELECT COUNT(*) FROM seat_package_bindings") == 0


def test_reconcile_binds_a_codex_member_only_for_the_sol_identity(
    database: Database, settings: Settings, teams: ProjectTeamService
) -> None:
    _seed_cell(
        database,
        cell_id="cell-codex-lead",
        project_key=CODEX,
        lane_role="development",
        session_id="sess-codex-lead",
        worker_generation=1,
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, integration_branch, "
            "model, provider, model_verified_at, created_at, updated_at) "
            "VALUES (?, 'thr-cx', 1, 'ready', 'main', ?, ?, ?, ?, ?)",
            (CODEX, MODEL, CLAUDE_SEAT_PROVIDER, NOW_ISO, NOW_ISO, NOW_ISO),
        )
    cell = ("cell-codex-lead", "sess-codex-lead", "max-c")

    unbound = teams.reconcile_existing(
        CODEX,
        repo_path="/repo",
        integration_branch="main",
        cell=cell,
        channel=("thr-cx", 1, MODEL, CLAUDE_SEAT_PROVIDER),
        channel_proven=True,
    )
    assert unbound is not None and unbound.sol_thread_id is None

    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET model = ?, provider = ? "
            "WHERE project_key = ?",
            (REVIEWER_REQUIRED_MODEL, REVIEWER_REQUIRED_PROVIDER, CODEX),
        )
    bound = teams.reconcile_existing(
        CODEX,
        repo_path="/repo",
        integration_branch="main",
        cell=cell,
        channel=("thr-cx", 1, REVIEWER_REQUIRED_MODEL, REVIEWER_REQUIRED_PROVIDER),
        channel_proven=True,
    )
    assert bound is not None
    assert (bound.state, bound.sol_thread_id) == ("ready", "thr-cx")


# -- the (seat_id, generation) package key ----------------------------------


def test_the_package_key_collision_is_reachable_for_a_development_cell(
    database: Database, settings: Settings
) -> None:
    """``seat_package_bindings`` is keyed ``(seat_id, generation)``: a
    development cell's implementer package (worker generation) and a
    seat reviewer's merger package (channel generation) are two counters
    in one key space, and the production binder collides both ways."""

    binder = _binder(database, settings)
    assert binder.bind_seat("cell-dev", 2, CLAUDE, "implementer") is not None
    with pytest.raises(RolePackageConflict):
        binder.bind_seat("cell-dev", 2, CLAUDE, "merger")

    # The latent direction: the merger package lands first at a channel
    # generation the cell's worker generation later reaches -- the
    # in-transaction bind ``cells._finalize_transfer`` makes then raises,
    # rolling that lead's own rotation back.
    assert binder.bind_seat("cell-dev", 4, CLAUDE, "merger") is not None
    with database.transaction() as connection, pytest.raises(RolePackageConflict):
        binder.bind_seat_in(connection, "cell-dev", 4, CLAUDE, "implementer")


def test_a_development_cell_is_refused_as_the_reviewer_member(
    database: Database, settings: Settings, teams: ProjectTeamService
) -> None:
    _seed_codex_pair(database, CLAUDE, lead_cell="cell-lead", thread_id=CODEX_THREAD)
    _seed_cell(
        database,
        cell_id="cell-other-lead",
        project_key=CODEX,
        lane_role="development",
        session_id="sess-other-lead",
        worker_generation=1,
    )
    _rotate_channel_to_seat(
        _seat_channels(database, settings, with_packages=False),
        new_cell="cell-other-lead",
        new_session="sess-other-lead",
    )
    before = _snapshot(database)

    with pytest.raises(ReviewerSeatCollision) as caught:
        _rebind(teams, database, thread_id="cell-other-lead")

    assert caught.value.refusal == "seat_package_collision"
    assert _snapshot(database) == before


def test_a_key_already_holding_another_roles_package_is_refused(
    database: Database, settings: Settings, teams: ProjectTeamService, flipped: Any
) -> None:
    assert (
        _binder(database, settings).bind_seat(REVIEWER_CELL, 2, CLAUDE, "implementer")
        is not None
    )
    before = _snapshot(database)

    with pytest.raises(ReviewerSeatCollision):
        _rebind(teams, database)

    assert _snapshot(database) == before


def test_the_preflight_names_a_collision_before_any_channel_write(
    database: Database, settings: Settings, teams: ProjectTeamService, flipped: Any
) -> None:
    _seed_cell(
        database,
        cell_id="cell-other-lead",
        project_key=CODEX,
        lane_role="development",
        session_id="sess-other-lead",
        worker_generation=1,
    )
    before = _snapshot(database)

    assert teams.reviewer_seat_collision(REVIEWER_CELL, 2) is None
    assert (
        teams.reviewer_seat_collision("cell-other-lead", 9) == "development_lane_seat"
    )
    _binder(database, settings).bind_seat(REVIEWER_CELL, 5, CLAUDE, "implementer")
    assert (
        teams.reviewer_seat_collision(REVIEWER_CELL, 5)
        == "package_key_held_by_another_role"
    )
    assert _snapshot(database)["project_teams"] == before["project_teams"]
    assert _snapshot(database)["reviewer_channels"] == before["reviewer_channels"]


def test_reconcile_never_binds_a_development_cell_reviewer_and_never_raises(
    database: Database, settings: Settings, teams: ProjectTeamService
) -> None:
    """A stamped seat channel on a development-lane cell, carrying a
    merger package, is not a proven member: the daemon-start reconcile
    leaves the reviewer unbound rather than raising out of startup."""

    _seed_cell(
        database,
        cell_id="cell-lead",
        project_key=CLAUDE,
        lane_role="development",
        session_id="sess-cell-lead",
        worker_generation=1,
    )
    _seed_cell(
        database,
        cell_id="cell-other-lead",
        project_key=CODEX,
        lane_role="development",
        session_id="sess-other-lead",
        worker_generation=1,
    )
    _binder(database, settings).bind_seat("cell-other-lead", 4, CLAUDE, "merger")
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, integration_branch, "
            "model, provider, model_verified_at, created_at, updated_at) "
            "VALUES (?, 'cell-other-lead', 4, 'ready', 'main', ?, ?, ?, ?, ?)",
            (CLAUDE, MODEL, CLAUDE_SEAT_PROVIDER, NOW_ISO, NOW_ISO, NOW_ISO),
        )

    team = teams.reconcile_existing(
        CLAUDE,
        repo_path="/repo",
        integration_branch="main",
        cell=("cell-lead", "sess-cell-lead", "max-c"),
        channel=("cell-other-lead", 4, MODEL, CLAUDE_SEAT_PROVIDER),
        channel_proven=True,
    )

    assert team is not None
    assert (team.state, team.sol_thread_id) == ("builder_bound", None)


# -- production composition -------------------------------------------------


def test_open_runtime_composes_the_pair_with_the_topology_and_the_binder(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The daemon's own ``ProjectTeamService`` resolves each project's
    reviewer identity from the merger role's topology and binds seat
    packages through the runtime's one ``SeatPackageBinder``."""

    from hermes_orchestrator import runtime as runtime_module

    composed: list[ProjectTeamService] = []

    class _Recorded(ProjectTeamService):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            composed.append(self)

    monkeypatch.setattr(runtime_module, "ProjectTeamService", _Recorded)

    opened = runtime_module.open_runtime(settings, enable_live=False)
    try:
        (service,) = composed
        assert service._reviewer_identity(CLAUDE).runtime == "claude-code"
        assert service._reviewer_identity(CLAUDE).pinned is False
        codex = service._reviewer_identity(CODEX)
        assert (codex.pinned, codex.model, codex.provider) == (
            True,
            REVIEWER_REQUIRED_MODEL,
            REVIEWER_REQUIRED_PROVIDER,
        )
        assert isinstance(service._package_binder, SeatPackageBinder)
    finally:
        opened.close()
