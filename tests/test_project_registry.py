"""INFRA-353: the project owner's register/pause/archive/restore/start
operations, driven through :class:`ProjectRegistry` over a real migrated
database, real git repositories under ``tmp_path`` and schema-shaped rows
seeded through their own owners (``QueueService.admit``,
``ProjectTeamService.reserve``) or the exact ``project_cells`` shape.

The fixture project is ``fixture-demo`` (plus ``fixture-configured`` for
the connect path); no live project, config file or database is touched.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.project_registry import (
    PROJECT_ARCHIVED_EVENT,
    PROJECT_REGISTERED_EVENT,
    PROJECT_RESTORED_EVENT,
    PROJECT_START_FAILED_EVENT,
    PROJECT_START_OBSERVED_EVENT,
    PROJECT_START_REQUESTED_EVENT,
    ProjectRegistry,
    ProjectRegistryRefused,
    RegistrationRequest,
    StartOutcome,
    active_project_keys,
    archived_project_keys,
    open_harness_pull_requests,
)
from hermes_orchestrator.project_teams import ProjectTeamService
from hermes_orchestrator.queue import QueueService

NOW = "2026-09-23T12:00:00+00:00"
KEY_A = "a" * 24
KEY_B = "b" * 24
KEY_C = "c" * 24


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "HOME": str(cwd),
            "PATH": "/usr/bin:/bin:/opt/homebrew/bin",
        },
    )


def make_repo(path: Path, *, branches: tuple[str, ...] = ("main",)) -> Path:
    path.mkdir(parents=True)
    _git("init", "-q", "-b", branches[0], cwd=path)
    (path / "README").write_text("fixture\n")
    _git("add", "README", cwd=path)
    _git("commit", "-q", "-m", "init", cwd=path)
    for branch in branches[1:]:
        _git("branch", branch, cwd=path)
    return path.resolve()


def write_live_config(root: Path, projects: dict[str, tuple[Path, str]]) -> None:
    """A schema-shaped live config directory the real ``load_settings``
    reads: ``projects.yaml`` (one entry per fixture project) and
    ``policies.yaml``. Rewriting it is what a config adoption does."""

    config = root / "config"
    config.mkdir(parents=True, exist_ok=True)
    lines = ["projects:"]
    for key, (repo, branch) in projects.items():
        lines += [
            f"  {key}:",
            "    linear_team: ENG",
            f"    repo_path: {repo}",
            f"    integration_branch: {branch}",
            f"    github_repo: owner/{key}",
        ]
    if not projects:
        lines = ["projects: {}"]
    (config / "projects.yaml").write_text("\n".join(lines) + "\n")
    (config / "policies.yaml").write_text("mode: observe\n")


class World:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.database = Database.open(tmp_path / "state.db")
        self.events = EventStore(self.database)
        self.repo = make_repo(tmp_path / "repos" / "demo", branches=("main", "dev"))
        self.configured_repo = make_repo(tmp_path / "repos" / "configured")
        self.configured: dict[str, ProjectConfig] = {
            "fixture-configured": ProjectConfig(
                linear_team="ENG",
                repo_path=self.configured_repo,
                integration_branch="main",
                github_repo="owner/fixture-configured",
            )
        }
        self.registry = self.build(self.database)

    def build(self, database: Database) -> ProjectRegistry:
        return ProjectRegistry(
            database,
            events=EventStore(database),
            configured=lambda: self.configured,
            known_profiles=lambda: ("dev-profile",),
        )

    def request(self, **overrides: str | None) -> RegistrationRequest:
        values: dict[str, str | None] = {
            "project_key": "fixture-demo",
            "repo_path": str(self.repo),
            "integration_branch": "main",
            "linear_project": None,
            "profile_alias": None,
        }
        values.update(overrides)
        return RegistrationRequest(**values)  # type: ignore[arg-type]

    def counts(self) -> tuple[int, int, int, int]:
        return tuple(  # type: ignore[return-value]
            int(self.database.scalar(f"SELECT count(*) FROM {table}"))
            for table in (
                "project_registrations",
                "project_operations",
                "events",
                "project_pauses",
            )
        )

    def events_of(self, event_type: str) -> list[str]:
        return [
            str(row["aggregate_id"])
            for row in self.database.execute(
                "SELECT aggregate_id FROM events WHERE event_type = ? "
                "ORDER BY sequence",
                (event_type,),
            ).fetchall()
        ]

    def seed_live_cell(self, project_key: str, cell_id: str = "cell-1") -> None:
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO project_cells(cell_id, project_key, state, "
                "profile_alias, session_id, created_at, updated_at, lane_role) "
                "VALUES (?, ?, 'active', 'dev-profile', ?, ?, ?, 'development')",
                (cell_id, project_key, f"session-{cell_id}", NOW, NOW),
            )

    def admit(self, project_key: str, issue_id: str) -> None:
        QueueService(self.database, self.events, {project_key}).admit(
            AdmissionRequest(
                issue_id=issue_id,
                project_key=project_key,
                linear_priority=2,
                admitted_by="operator",
                instruction_id=f"chat-{issue_id}",
            )
        )


@pytest.fixture
def world(tmp_path: Path):
    value = World(tmp_path)
    try:
        yield value
    finally:
        value.database.close()


def refused(code: str):
    return pytest.raises(ProjectRegistryRefused, match=f"^{code}:")


# --------------------------------------------------------------------------
# list / search
# --------------------------------------------------------------------------


def test_empty_registry_lists_only_configured_projects(world: World) -> None:
    world.configured.clear()
    assert world.registry.list_projects() == []
    world.configured["fixture-configured"] = ProjectConfig(
        linear_team="ENG",
        repo_path=world.configured_repo,
        integration_branch="main",
        github_repo="owner/fixture-configured",
    )
    [item] = world.registry.list_projects()
    assert item.project_key == "fixture-configured"
    assert item.configured and item.registration is None and not item.archived


def test_search_matches_key_repository_branch_and_linear_project(world: World) -> None:
    world.registry.register(
        world.request(linear_project="demo-linear"), idempotency_key=KEY_A, actor="t"
    )
    keys = lambda q: [i.project_key for i in world.registry.list_projects(q)]  # noqa: E731
    assert keys("") == ["fixture-configured", "fixture-demo"]
    assert keys("DEMO-LIN") == ["fixture-demo"]
    assert keys("repos/configured") == ["fixture-configured"]
    assert keys("no-such-thing") == []


# --------------------------------------------------------------------------
# register
# --------------------------------------------------------------------------


def test_register_commits_row_operation_and_event_together(world: World) -> None:
    op = world.registry.register(
        world.request(linear_project="demo-linear", profile_alias="dev-profile"),
        idempotency_key=KEY_A,
        actor="dashboard-local",
    )

    assert op.kind == "register" and op.state == "observed" and not op.replayed
    assert op.result["workers_started"] is False
    assert op.result["linear_project_verified"] is False
    registration = world.registry.registration("fixture-demo")
    assert registration is not None
    assert registration.source == "dashboard"
    assert registration.repo_path == str(world.repo)
    assert registration.state == "active" and registration.revision == 1
    assert registration.profile_alias == "dev-profile"
    assert world.events_of(PROJECT_REGISTERED_EVENT) == ["fixture-demo"]
    # Registration never starts anything.
    assert world.database.scalar("SELECT count(*) FROM project_cells") == 0
    assert world.database.scalar("SELECT count(*) FROM project_teams") == 0


def test_register_replay_returns_the_same_operation_with_zero_writes(
    world: World,
) -> None:
    first = world.registry.register(world.request(), idempotency_key=KEY_A, actor="t")
    before = world.counts()

    again = world.registry.register(world.request(), idempotency_key=KEY_A, actor="t")

    assert again.operation_id == first.operation_id and again.replayed
    assert world.counts() == before


def test_reused_key_for_a_different_request_is_refused(world: World) -> None:
    world.registry.register(world.request(), idempotency_key=KEY_A, actor="t")
    before = world.counts()
    with refused("idempotency_key_conflict"):
        world.registry.register(
            world.request(integration_branch="dev"), idempotency_key=KEY_A, actor="t"
        )
    assert world.counts() == before


def test_duplicate_add_is_refused_with_zero_writes(world: World) -> None:
    world.registry.register(world.request(), idempotency_key=KEY_A, actor="t")
    before = world.counts()
    with refused("duplicate_project"):
        world.registry.register(world.request(), idempotency_key=KEY_B, actor="t")
    assert world.counts() == before


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"project_key": "Bad Key"}, "invalid_project_key"),
        ({"repo_path": "relative/path"}, "invalid_repository"),
        ({"repo_path": "/definitely/not/here"}, "invalid_repository"),
        ({"integration_branch": "nope"}, "invalid_branch"),
        ({"integration_branch": "bad..name"}, "invalid_branch"),
        ({"linear_project": "has space"}, "invalid_linear_project"),
        ({"profile_alias": "unknown-profile"}, "unknown_profile"),
    ],
)
def test_invalid_registration_is_refused_with_zero_writes(
    world: World, overrides: dict[str, str], code: str
) -> None:
    before = world.counts()
    with refused(code):
        world.registry.register(
            world.request(**overrides), idempotency_key=KEY_A, actor="t"
        )
    assert world.counts() == before


def test_a_directory_that_is_not_a_repository_root_is_refused(world: World) -> None:
    plain = world.tmp / "plain"
    plain.mkdir()
    nested = world.repo / "sub"
    nested.mkdir()
    for path in (plain, nested):
        with refused("invalid_repository"):
            world.registry.register(
                world.request(repo_path=str(path)), idempotency_key=KEY_A, actor="t"
            )
    assert world.counts()[:2] == (0, 0)


def test_connecting_a_configured_project_requires_its_configured_values(
    world: World,
) -> None:
    with refused("config_mismatch"):
        world.registry.register(
            world.request(project_key="fixture-configured"),
            idempotency_key=KEY_A,
            actor="t",
        )
    op = world.registry.register(
        world.request(
            project_key="fixture-configured", repo_path=str(world.configured_repo)
        ),
        idempotency_key=KEY_B,
        actor="t",
    )
    assert op.result["configured"] is True
    registration = world.registry.registration("fixture-configured")
    assert registration is not None and registration.source == "config"


def test_a_failed_event_append_leaves_no_registration(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(self, connection, event):
        raise RuntimeError("journal unavailable")

    monkeypatch.setattr(EventStore, "append", boom)
    with pytest.raises(RuntimeError):
        world.registry.register(world.request(), idempotency_key=KEY_A, actor="t")
    monkeypatch.undo()
    assert world.counts()[:2] == (0, 0)


# --------------------------------------------------------------------------
# pause / resume
# --------------------------------------------------------------------------


def test_pause_and_resume_reuse_the_pause_owner_in_one_transaction(
    world: World,
) -> None:
    world.registry.register(world.request(), idempotency_key=KEY_A, actor="t")
    paused = world.registry.pause("fixture-demo", idempotency_key=KEY_B, actor="t")
    assert paused.state == "observed" and paused.result["paused"] is True
    assert world.events_of("project.paused") == ["fixture-demo"]
    with refused("already_paused"):
        world.registry.pause("fixture-demo", idempotency_key="d" * 24, actor="t")

    resumed = world.registry.resume("fixture-demo", idempotency_key=KEY_C, actor="t")
    assert resumed.result == {
        "paused": False,
        "lifted": resumed.result["lifted"],
        "workers_started": False,
    }
    assert world.events_of("project.resumed") == ["fixture-demo"]
    before = world.counts()
    with refused("not_paused"):
        world.registry.resume("fixture-demo", idempotency_key="e" * 24, actor="t")
    with refused("unknown_project"):
        world.registry.pause("fixture-nope", idempotency_key="f" * 24, actor="t")
    assert world.counts() == before


def test_operator_pause_takes_over_a_daemon_path_pause(world: World) -> None:
    """INFRA-591 fix 1(a): a daemon path pause (actor
    ``daemon:project-path``, taken because ``repo_path`` was missing) is
    not ``already_paused`` from the dashboard's point of view -- the
    operator's pause takes it over in the same transaction. Once it has,
    the path returning and the next tick's reconciliation must never
    treat it as the daemon's pause to auto-lift."""

    from hermes_orchestrator.project_pauses import (
        PROJECT_PATH_PAUSE_ACTOR,
        ProjectPauses,
        project_path_missing_reason,
        read_pause,
    )

    world.registry.register(world.request(), idempotency_key=KEY_A, actor="t")
    pauses = ProjectPauses(world.database, events=world.events)
    pauses.pause(
        "fixture-demo",
        reason=project_path_missing_reason(world.repo),
        actor=PROJECT_PATH_PAUSE_ACTOR,
    )

    op = world.registry.pause("fixture-demo", idempotency_key=KEY_B, actor="t")

    assert op.state == "observed" and op.result["paused"] is True
    held = read_pause(world.database, "fixture-demo")
    assert held is not None
    assert held.actor == "t" and held.reason == "paused from the dashboard"
    assert world.events_of("project.paused") == ["fixture-demo", "fixture-demo"]

    # The path returns; the daemon's next tick reconciles. This is no
    # longer the daemon's pause to lift.
    result = pauses.reconcile_project_paths({"fixture-demo": world.repo})
    assert result.resumed == ()
    still_held = read_pause(world.database, "fixture-demo")
    assert still_held is not None and still_held.actor == "t"
    assert world.events_of("project.resumed") == []


# --------------------------------------------------------------------------
# archive / restore
# --------------------------------------------------------------------------


def test_archive_refuses_while_the_project_has_active_work_with_zero_writes(
    world: World,
) -> None:
    """INFRA-615: running work refuses archive with ``active_work``, the
    reason and the next command, and zero writes. The live seat is
    reported but is not itself a blocker (correction 34d6b4ce packet 2)."""

    world.registry.register(world.request(), idempotency_key=KEY_A, actor="t")
    world.seed_live_cell("fixture-demo")
    world.admit("fixture-demo", "ENG-1")
    ProjectTeamService(world.database).reserve(
        "fixture-demo", repo_path=str(world.repo), integration_branch="main"
    )

    preview = world.registry.archive_preview("fixture-demo")
    assert [cell.cell_id for cell in preview.live_cells] == ["cell-1"]
    assert ("issue", "ENG-1") in {(b.kind, b.identity) for b in preview.blockers}
    assert ("issue", "ENG-1") in {(b.kind, b.identity) for b in preview.active_work}
    assert "seat" not in {b.kind for b in preview.active_work}
    effects = " ".join(preview.effects)
    assert "Archive is refused while" in effects
    assert "development cell-1) are NOT stopped by archive" in effects
    assert "project archive fixture-demo" in effects
    assert "No repository, worktree, branch or Linear" in effects

    before = world.counts()
    with refused("active_work") as refusal:
        world.registry.archive(
            "fixture-demo",
            expected_revision=preview.revision,
            preview_digest=preview.digest,
            idempotency_key=KEY_B,
            actor="t",
        )
    detail = refusal.value.detail
    assert "seat cell-1" not in detail and "issue ENG-1" in detail
    assert "project archive fixture-demo" in detail
    assert world.counts() == before
    registration = world.registry.registration("fixture-demo")
    assert registration is not None and registration.state == "active"


def test_archive_and_replay_of_an_idle_project(world: World) -> None:
    world.registry.register(world.request(), idempotency_key=KEY_A, actor="t")
    preview = world.registry.archive_preview("fixture-demo")
    assert preview.active_work == ()
    assert "No open pull requests or running work." in preview.effects

    op = world.registry.archive(
        "fixture-demo",
        expected_revision=preview.revision,
        preview_digest=preview.digest,
        idempotency_key=KEY_B,
        actor="t",
    )

    assert op.state == "observed"
    assert op.result["archived"] and op.result["paused"]
    assert op.result["workers_stopped"] is False and op.result["deleted"] == []
    registration = world.registry.registration("fixture-demo")
    assert registration is not None
    assert registration.state == "archived" and registration.revision == 2
    assert world.events_of(PROJECT_ARCHIVED_EVENT) == ["fixture-demo"]
    assert world.events_of("project.paused") == ["fixture-demo"]
    assert archived_project_keys(world.database) == {"fixture-demo"}
    assert active_project_keys(
        world.database, ("fixture-configured", "fixture-demo")
    ) == ("fixture-configured",)
    [listing] = [
        i for i in world.registry.list_projects() if i.project_key == "fixture-demo"
    ]
    assert listing.archived and listing.pause is not None

    # Replay of the same archive request is the same operation, no writes.
    before = world.counts()
    again = world.registry.archive(
        "fixture-demo",
        expected_revision=preview.revision,
        preview_digest=preview.digest,
        idempotency_key=KEY_B,
        actor="t",
    )
    assert again.operation_id == op.operation_id and again.replayed
    assert world.counts() == before


def _seed_publication(
    world: World,
    publication_id: str,
    *,
    state: str = "published",
    pr_number: int | None = 7,
    project_key: str = "fixture-demo",
) -> None:
    with world.database.transaction() as connection:
        connection.execute(
            "INSERT INTO candidate_pull_requests(publication_id, project_key, "
            "repository, head_ref, head_sha, base_ref, first_event_id, state, "
            "pr_number, request_json, created_at, updated_at) "
            "VALUES (?, ?, 'owner/demo', ?, 'sha', 'main', 'ev', ?, ?, '{}', ?, ?)",
            (
                publication_id,
                project_key,
                f"feature/{publication_id}",
                state,
                pr_number,
                NOW,
                NOW,
            ),
        )


def test_an_open_harness_pull_request_refuses_archive_with_zero_writes(
    world: World,
) -> None:
    world.registry.register(world.request(), idempotency_key=KEY_A, actor="t")
    _seed_publication(world, "pub-1", pr_number=7)
    _seed_publication(world, "pub-2", state="pending", pr_number=None)
    _seed_publication(world, "pub-3", state="refused", pr_number=None)
    _seed_publication(world, "pub-4", pr_number=9, project_key="fixture-configured")

    open_prs = open_harness_pull_requests(world.database, "fixture-demo")
    assert [(b.kind, b.identity) for b in open_prs] == [
        ("pull_request", "#7"),
        ("pull_request", "pub-2"),
    ]
    preview = world.registry.archive_preview("fixture-demo")
    assert preview.open_pull_requests == open_prs
    before = world.counts()
    with refused("active_work") as refusal:
        world.registry.archive(
            "fixture-demo",
            expected_revision=preview.revision,
            preview_digest=preview.digest,
            idempotency_key=KEY_B,
            actor="t",
        )
    assert "pull_request #7" in refusal.value.detail
    assert world.counts() == before


def test_merged_or_set_aside_pull_requests_do_not_block_archive(
    world: World,
) -> None:
    world.registry.register(world.request(), idempotency_key=KEY_A, actor="t")
    _seed_publication(world, "pub-merged", pr_number=7)
    _seed_publication(world, "pub-reviewed", pr_number=8)
    with world.database.transaction() as connection:
        connection.execute(
            "INSERT INTO merge_settlements(settlement_id, project_key, issue_id, "
            "event_id, repository, branch, pr_number, base_sha, candidate_sha, "
            "thread_id, thread_generation, manifest_version, path, state, "
            "created_at, updated_at) VALUES ('s-1', 'fixture-demo', 'ENG-7', "
            "'ev-7', 'owner/demo', 'b', 7, 'a', 'b', 't', 1, 1, 'guarded', "
            "'settled', ?, ?)",
            (NOW, NOW),
        )
        connection.execute(
            "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
            "repository, branch, pr_number, reviewed_sha, state, created_at, "
            "updated_at) VALUES ('r-8', 'fixture-demo', 'ENG-8', 'ev-8', "
            "'owner/demo', 'b', 8, 'sha', 'merged', ?, ?)",
            (NOW, NOW),
        )
    assert open_harness_pull_requests(world.database, "fixture-demo") == ()


def test_a_publication_is_bound_to_its_candidate_events_issue(world: World) -> None:
    """Correction 34d6b4ce packet 3: a publication's issue is the one of
    the candidate event that first caused it. While that issue is live
    the blocker names its explain command; once it is done or cancelled
    the publication no longer blocks, pull request number or not."""

    world.admit("fixture-demo", "ENG-9")
    _seed_publication(world, "pub-9", state="attempted", pr_number=None)
    with world.database.transaction() as connection:
        connection.execute(
            "UPDATE candidate_pull_requests SET first_event_id = 'ev-9' "
            "WHERE publication_id = 'pub-9'"
        )
        connection.execute(
            "INSERT INTO wake_deliveries(project_key, event_id, status, "
            "issue_id, candidate_sha, base_sha, branch, manifest_path, "
            "manifest_digest, manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, attempts, created_at, "
            "updated_at) VALUES ('fixture-demo', 'ev-9', 'ready', 'ENG-9', "
            "'sha', 'base', 'feature/pub-9', '/m', 'd', 1, 1, 1, 1, 420, "
            "'completed', 1, ?, ?)",
            (NOW, NOW),
        )
    [blocker] = open_harness_pull_requests(world.database, "fixture-demo")
    assert blocker.identity == "pub-9"
    assert "for ENG-9" in blocker.detail
    assert "explain issue ENG-9" in blocker.detail
    with world.database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'cancelled' WHERE issue_id = 'ENG-9'"
        )
    assert open_harness_pull_requests(world.database, "fixture-demo") == ()


def test_a_live_aggregate_pull_request_blocks_archive(world: World) -> None:
    with world.database.transaction() as connection:
        connection.execute(
            "INSERT INTO aggregate_pull_requests(project_key, repository, "
            "pr_number, branch, base_branch, head_sha, designated_at, "
            "designated_by, state, updated_at) VALUES ('fixture-demo', "
            "'owner/demo', 11, 'agg', 'main', 'sha', ?, 't', 'accepting', ?)",
            (NOW, NOW),
        )
    assert [
        b.identity for b in open_harness_pull_requests(world.database, "fixture-demo")
    ] == ["#11"]
    with world.database.transaction() as connection:
        connection.execute("UPDATE aggregate_pull_requests SET state = 'closed'")
    assert open_harness_pull_requests(world.database, "fixture-demo") == ()


def test_archive_refuses_a_stale_preview_or_revision_with_zero_writes(
    world: World,
) -> None:
    world.registry.register(world.request(), idempotency_key=KEY_A, actor="t")
    preview = world.registry.archive_preview("fixture-demo")
    # The project was paused after the preview: its digest moved.
    world.registry.pause("fixture-demo", idempotency_key=KEY_C, actor="t")
    before = world.counts()
    with refused("preview_stale"):
        world.registry.archive(
            "fixture-demo",
            expected_revision=preview.revision,
            preview_digest=preview.digest,
            idempotency_key=KEY_B,
            actor="t",
        )
    with refused("stale_revision"):
        world.registry.archive(
            "fixture-demo",
            expected_revision=preview.revision + 5,
            preview_digest=world.registry.archive_preview("fixture-demo").digest,
            idempotency_key=KEY_B,
            actor="t",
        )
    assert world.counts() == before


def test_competing_archives_on_two_connections_have_exactly_one_winner(
    world: World,
) -> None:
    world.registry.register(world.request(), idempotency_key=KEY_A, actor="t")
    other_database = Database.open(world.tmp / "state.db")
    try:
        other = world.build(other_database)
        preview_one = world.registry.archive_preview("fixture-demo")
        preview_two = other.archive_preview("fixture-demo")
        world.registry.archive(
            "fixture-demo",
            expected_revision=preview_one.revision,
            preview_digest=preview_one.digest,
            idempotency_key=KEY_B,
            actor="one",
        )
        before = world.counts()
        with pytest.raises(ProjectRegistryRefused) as loser:
            other.archive(
                "fixture-demo",
                expected_revision=preview_two.revision,
                preview_digest=preview_two.digest,
                idempotency_key=KEY_C,
                actor="two",
            )
        assert loser.value.reason_code == "archived"
        assert world.counts() == before
    finally:
        other_database.close()


def test_archiving_a_configured_but_unconnected_project_records_it(
    world: World,
) -> None:
    preview = world.registry.archive_preview("fixture-configured")
    assert preview.revision == 0
    world.registry.archive(
        "fixture-configured",
        expected_revision=0,
        preview_digest=preview.digest,
        idempotency_key=KEY_A,
        actor="t",
    )
    registration = world.registry.registration("fixture-configured")
    assert registration is not None
    assert registration.source == "config" and registration.state == "archived"


def test_restore_lifts_the_archive_pause_and_starts_nothing(world: World) -> None:
    world.registry.register(world.request(), idempotency_key=KEY_A, actor="t")
    preview = world.registry.archive_preview("fixture-demo")
    world.registry.archive(
        "fixture-demo",
        expected_revision=1,
        preview_digest=preview.digest,
        idempotency_key=KEY_B,
        actor="t",
    )
    with refused("stale_revision"):
        world.registry.restore(
            "fixture-demo", expected_revision=1, idempotency_key=KEY_C, actor="t"
        )

    op = world.registry.restore(
        "fixture-demo", expected_revision=2, idempotency_key=KEY_C, actor="t"
    )

    assert op.result == {
        "archived": False,
        "paused": False,
        "resumed": True,
        "workers_started": False,
        "configured": False,
    }
    registration = world.registry.registration("fixture-demo")
    assert registration is not None
    assert registration.state == "active" and registration.revision == 3
    assert world.events_of(PROJECT_RESTORED_EVENT) == ["fixture-demo"]
    assert world.events_of("project.resumed") == ["fixture-demo"]
    assert world.database.scalar("SELECT count(*) FROM project_pauses") == 0
    assert world.database.scalar("SELECT count(*) FROM project_cells") == 0
    assert archived_project_keys(world.database) == frozenset()
    # Replay of the same restore is the same operation, no writes.
    before = world.counts()
    again = world.registry.restore(
        "fixture-demo", expected_revision=2, idempotency_key=KEY_C, actor="t"
    )
    assert again.operation_id == op.operation_id and again.replayed
    assert world.counts() == before
    before = world.counts()
    with refused("not_archived"):
        world.registry.restore(
            "fixture-demo", expected_revision=3, idempotency_key="d" * 24, actor="t"
        )
    assert world.counts() == before


def test_restore_keeps_an_operator_pause_that_predates_the_archive(
    world: World,
) -> None:
    """INFRA-615: restore lifts only the pause archive itself took."""

    from hermes_orchestrator.project_pauses import read_pause

    world.registry.register(world.request(), idempotency_key=KEY_A, actor="t")
    world.registry.pause("fixture-demo", idempotency_key=KEY_B, actor="operator")
    preview = world.registry.archive_preview("fixture-demo")
    world.registry.archive(
        "fixture-demo",
        expected_revision=preview.revision,
        preview_digest=preview.digest,
        idempotency_key=KEY_C,
        actor="t",
    )
    op = world.registry.restore(
        "fixture-demo", expected_revision=2, idempotency_key="d" * 24, actor="t"
    )
    assert op.result["paused"] is True and op.result["resumed"] is False
    pause = read_pause(world.database, "fixture-demo")
    assert pause is not None and pause.actor == "operator"


def test_archive_takes_over_a_daemon_path_pause_and_restore_lifts_it(
    world: World,
) -> None:
    """INFRA-591 fix 1(b): archiving a project the daemon had already
    path-paused takes that pause over (same as any other pause caller).
    INFRA-615: restore lifts the pause archive owns; if the path were
    still missing, the daemon's next path reconcile pauses it again."""

    from hermes_orchestrator.project_pauses import (
        PROJECT_PATH_PAUSE_ACTOR,
        ProjectPauses,
        project_path_missing_reason,
        read_pause,
    )

    world.registry.register(world.request(), idempotency_key=KEY_A, actor="t")
    pauses = ProjectPauses(world.database, events=world.events)
    pauses.pause(
        "fixture-demo",
        reason=project_path_missing_reason(world.repo),
        actor=PROJECT_PATH_PAUSE_ACTOR,
    )

    preview = world.registry.archive_preview("fixture-demo")
    world.registry.archive(
        "fixture-demo",
        expected_revision=preview.revision,
        preview_digest=preview.digest,
        idempotency_key=KEY_B,
        actor="t",
    )
    archived_pause = read_pause(world.database, "fixture-demo")
    assert archived_pause is not None and archived_pause.actor == "t"

    world.registry.restore(
        "fixture-demo", expected_revision=2, idempotency_key=KEY_C, actor="t"
    )
    assert read_pause(world.database, "fixture-demo") is None
    assert world.events_of("project.resumed") == ["fixture-demo"]

    # The path is present; the daemon's next tick has nothing to lift.
    result = pauses.reconcile_project_paths({"fixture-demo": world.repo})
    assert result.resumed == ()
    assert read_pause(world.database, "fixture-demo") is None


def test_an_archived_project_cannot_be_resumed(world: World) -> None:
    world.registry.register(world.request(), idempotency_key=KEY_A, actor="t")
    preview = world.registry.archive_preview("fixture-demo")
    world.registry.archive(
        "fixture-demo",
        expected_revision=1,
        preview_digest=preview.digest,
        idempotency_key=KEY_B,
        actor="t",
    )
    before = world.counts()
    with refused("archived"):
        world.registry.resume("fixture-demo", idempotency_key=KEY_C, actor="t")
    assert world.counts() == before


# --------------------------------------------------------------------------
# worker startup
# --------------------------------------------------------------------------


def test_start_is_refused_for_a_project_outside_the_desired_configuration(
    world: World,
) -> None:
    world.registry.register(world.request(), idempotency_key=KEY_A, actor="t")
    before = world.counts()
    with refused("not_in_desired_configuration"):
        world.registry.request_start(
            "fixture-demo", issue_id=None, idempotency_key=KEY_B, actor="t"
        )
    with refused("invalid_issue"):
        world.registry.request_start(
            "fixture-configured", issue_id="nope", idempotency_key=KEY_B, actor="t"
        )
    assert world.counts() == before


def test_start_request_then_observed_result_are_separate_commits(
    world: World,
) -> None:
    accepted = world.registry.request_start(
        "fixture-configured", issue_id="ENG-7", idempotency_key=KEY_A, actor="t"
    )
    assert accepted.state == "accepted"
    assert accepted.result == {"issue": "ENG-7", "effect": "pending"}
    assert world.events_of(PROJECT_START_REQUESTED_EVENT) == ["fixture-configured"]

    # A second start while one is accepted points at it instead of racing.
    with pytest.raises(ProjectRegistryRefused) as in_flight:
        world.registry.request_start(
            "fixture-configured", issue_id=None, idempotency_key=KEY_B, actor="t"
        )
    assert in_flight.value.reason_code == "start_in_flight"
    assert in_flight.value.operation_id == accepted.operation_id

    # Interrupted setup: the same key finds the same accepted operation.
    replay = world.registry.request_start(
        "fixture-configured", issue_id="ENG-7", idempotency_key=KEY_A, actor="t"
    )
    assert replay.operation_id == accepted.operation_id and replay.state == "accepted"

    observed = world.registry.record_start_result(
        accepted.operation_id,
        StartOutcome(observed=True, code="seated", detail={"cell_id": "cell-9"}),
    )
    assert observed.state == "observed"
    assert observed.result["code"] == "seated"
    assert world.events_of(PROJECT_START_OBSERVED_EVENT) == ["fixture-configured"]

    before = world.counts()
    late = world.registry.record_start_result(
        accepted.operation_id, StartOutcome(observed=False, code="late")
    )
    assert late.state == "observed" and world.counts() == before


def test_failed_startup_is_recorded_and_a_retry_is_a_new_operation(
    world: World,
) -> None:
    first = world.registry.request_start(
        "fixture-configured", issue_id=None, idempotency_key=KEY_A, actor="t"
    )
    failed = world.registry.record_start_result(
        first.operation_id,
        StartOutcome(observed=False, code="no live cell in this lane"),
    )
    assert failed.state == "failed"
    assert world.events_of(PROJECT_START_FAILED_EVENT) == ["fixture-configured"]

    retry = world.registry.request_start(
        "fixture-configured", issue_id=None, idempotency_key=KEY_B, actor="t"
    )
    assert retry.operation_id != first.operation_id and retry.state == "accepted"


def test_start_is_refused_while_archived(world: World) -> None:
    preview = world.registry.archive_preview("fixture-configured")
    world.registry.archive(
        "fixture-configured",
        expected_revision=0,
        preview_digest=preview.digest,
        idempotency_key=KEY_A,
        actor="t",
    )
    before = world.counts()
    with refused("archived"):
        world.registry.request_start(
            "fixture-configured", issue_id=None, idempotency_key=KEY_B, actor="t"
        )
    assert world.counts() == before


# --------------------------------------------------------------------------
# Every other surface honours an archive (pre-submit critique 1)
# --------------------------------------------------------------------------


def _archive_configured_demo(repo_root: Path, state_dir: Path) -> None:
    """Archive the ``configured_repo`` fixture's ``demo`` project through the
    registry, over the same state database the CLI opens."""

    from hermes_orchestrator.config import load_settings

    settings = load_settings(repo_root, state_dir)
    database = Database.open(state_dir / "state.db")
    try:
        registry = ProjectRegistry(
            database, events=EventStore(database), configured=lambda: settings.projects
        )
        preview = registry.archive_preview("demo")
        registry.archive(
            "demo",
            expected_revision=0,
            preview_digest=preview.digest,
            idempotency_key=KEY_A,
            actor="t",
        )
    finally:
        database.close()


def test_the_cli_resume_intent_cannot_lift_an_archived_projects_pause(
    configured_repo: tuple[Path, Path],
) -> None:
    import json

    from tests.test_cli import base_arguments, invoke

    repo_root, state_dir = configured_repo
    invoke([*base_arguments(configured_repo), "init"])
    _archive_configured_demo(repo_root, state_dir)

    result = invoke(
        [
            *base_arguments(configured_repo),
            "hermes-command",
            "--json",
            json.dumps({"intent": "resume", "project_key": "demo"}),
        ]
    )

    payload = json.loads(result.stdout)
    assert payload["code"] == "rejected"
    assert payload["state"] == {"reason": "project_archived"}
    database = Database.open(state_dir / "state.db")
    try:
        assert database.scalar("SELECT count(*) FROM project_pauses") == 1
        assert (
            database.scalar(
                "SELECT count(*) FROM events WHERE event_type = 'project.resumed'"
            )
            == 0
        )
    finally:
        database.close()


def test_start_lane_refuses_an_archived_project_before_anything_else(
    configured_repo: tuple[Path, Path],
) -> None:
    import json

    from tests.test_cli import base_arguments, invoke

    repo_root, state_dir = configured_repo
    invoke([*base_arguments(configured_repo), "init"])
    _archive_configured_demo(repo_root, state_dir)

    result = invoke(
        [
            *base_arguments(configured_repo),
            "start-lane",
            "--project",
            "demo",
            "--issue",
            "ENG-1",
            "--json",
        ]
    )

    assert result.exit_code == 1
    assert json.loads(result.stdout) == {
        "error": "project_archived",
        "project_key": "demo",
    }
    database = Database.open(state_dir / "state.db")
    try:
        assert database.scalar("SELECT count(*) FROM project_cells") == 0
    finally:
        database.close()


def test_the_pause_owner_refuses_to_resume_an_archived_project(world: World) -> None:
    from hermes_orchestrator.project_pauses import ProjectArchived, ProjectPauses

    world.registry.register(world.request(), idempotency_key=KEY_A, actor="t")
    preview = world.registry.archive_preview("fixture-demo")
    world.registry.archive(
        "fixture-demo",
        expected_revision=1,
        preview_digest=preview.digest,
        idempotency_key=KEY_B,
        actor="t",
    )
    before = world.counts()
    with pytest.raises(ProjectArchived):
        ProjectPauses(world.database, events=world.events).resume(
            "fixture-demo", actor="anyone"
        )
    assert world.counts() == before
