"""Tests for the INFRA-220 ``target_issue`` / ``acknowledge_target``
transition (Sol corrections 7ecf4a57, 9944530c and 25689ebd)."""

from __future__ import annotations

import json
import sqlite3
import subprocess
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace

import pytest

from hermes_orchestrator.assignment_kinds import (
    HARNESS_VALIDATION,
    PRODUCT_IMPLEMENTATION,
)
from hermes_orchestrator.attribution_source import LiveAttributionSource
from hermes_orchestrator.cells import (
    DEVELOPMENT_LANE,
    HARNESS_LANE,
    MAX_DEVELOPMENT_ISSUE_LANES,
)
from hermes_orchestrator.config import (
    PolicyConfig,
    ProjectConfig,
    Settings,
    ThroughputPolicy,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.emission import CandidateEmitter
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.graph_same_scope import RETURN_EVENT
from hermes_orchestrator.intent_revision import AUTOMATIC_INSTRUCTION_PREFIX
from hermes_orchestrator.issue_targeting import (
    RESIDUAL_LINK_CELL_NOT_LIVE,
    RESIDUAL_LINK_LEASE_NOT_FABLE,
    RESIDUAL_LINK_SESSION_MISMATCH,
    RESIDUAL_LINK_STALE_CLAIM,
    RESIDUAL_LINK_WRONG_SHAPE,
    RESIDUAL_SAME_SCOPE_PREFIX,
    SAME_SCOPE_REPAIR_EVENT,
    ComposedTarget,
    IssueTargetingRefused,
    ResidualLinkRefused,
    _same_scope_return_needs_repair,
    acknowledge_target,
    compose_issue_target,
    compose_issue_target_in,
    repair_residual_same_scope_link_in,
    target_harness_followup,
)
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.role_packages import (
    AttributionContext,
    RolePackageSource,
    RolePackageStore,
    policy_hash,
    resolve_snapshot,
)
from hermes_orchestrator.role_topology import (
    TOPOLOGY_VERSION,
    DesiredTopology,
    RoleAssignment,
    RoleTemplate,
)
from hermes_orchestrator.work_claims import WorkClaims, WorkerBindings
from hermes_orchestrator.worktrees import (
    WorktreeLeaseInput,
    WorktreeLeases,
    dedicated_issue_path,
)
from tests.test_emission import HEAD as EMISSION_HEAD
from tests.test_emission import NOW as EMISSION_NOW

# INFRA-367 (Merger correction 680eb37e): the production-path
# provenance-capture regression reuses ``test_emission.py``'s own
# doubles/fixtures READ-ONLY -- a fake git runner and a fake wake
# deliverer are non-trivial to reproduce faithfully, and duplicating
# them would drift from the real ``CandidateEmitter`` tests exercise.
# Nothing in that module is modified here. Its own ``NOW``/``HEAD``
# module constants are aliased to avoid colliding with this module's
# own.
from tests.test_emission import (
    FakeDeliverer,
    clean_git,
)

NOW = datetime(2026, 8, 30, 12, tzinfo=UTC)
CELL_ID = "cell-demo"
SESSION_ID = "11111111-2222-4333-8444-555555555555"
OTHER_SESSION_ID = "66666666-7777-4888-9999-aaaaaaaaaaaa"
PACKAGE = "de188bf33145fa8f7b33c3c1187c0af6ef444bb8f85eb1eac7292a71cd2ca018"


class _FakeGit:
    """The worktree primitives ``prepare_issue_worktree`` needs (INFRA-294):
    a minimal double, identical in shape to the one
    ``test_issue_target_transition.py`` uses for the same purpose."""

    def __init__(self) -> None:
        self.registered: list[str] = []
        self.created: list[tuple[Path, str, str]] = []
        self.branches: dict[str, str] = {}

    def worktree_list(self, repo_path: Path) -> tuple[str, ...]:
        return tuple(self.registered)

    def branch(self, path: Path) -> str | None:
        return self.branches.get(str(path.resolve()))

    def local_branch_exists(self, repo_path: Path, branch: str) -> bool:
        return False

    def fetch(self, repo_path: Path, remote: str, branch: str) -> None:
        pass

    def worktree_add_new_branch(
        self, repo_path: Path, path: Path, branch: str, start_point: str
    ) -> None:
        self.created.append((path, branch, start_point))
        path.mkdir(parents=True, exist_ok=True)
        self.registered.append(str(path.resolve()))
        self.branches[str(path.resolve())] = branch

    def worktree_add_branch(self, repo_path: Path, path: Path, branch: str) -> None:
        raise AssertionError("no local branch exists in these tests")


class _RecordingLinear:
    """Minimal ``LinearProjector`` test double: never blocks activation."""

    def __init__(self) -> None:
        self.projected: list[str] = []
        self.effect_ids: list[str] = []

    async def project(self, issue_id: str, target: object, effect_id: str) -> object:
        self.projected.append(issue_id)
        self.effect_ids.append(effect_id)
        return object()


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def events(database: Database) -> EventStore:
    return EventStore(database)


@pytest.fixture
def assignments(database: Database, events: EventStore) -> LeadAssignments:
    return LeadAssignments(database, events=events, now=lambda: NOW)


@pytest.fixture
def leases(database: Database, events: EventStore) -> WorktreeLeases:
    return WorktreeLeases(database, events, now=lambda: NOW)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    path = tmp_path / "project"
    path.mkdir()
    return path


@pytest.fixture
def git() -> _FakeGit:
    return _FakeGit()


@pytest.fixture
def roles() -> DesiredTopology:
    """A minimal topology (INFRA-270): the "demo" project's implementer
    template authorizes product-implementation work, its harness-lead
    template authorizes harness-validation work only -- exactly the
    live ``config/roles.yaml`` shape, trimmed to what these tests need.
    """

    templates = {
        "implementer": RoleTemplate(
            name="implementer",
            kind="implementer",
            purpose="Implementer",
            runtime="claude-code",
            model="fable",
            role_package="project-implementer-v1",
            visible_panel=True,
            wake_route="channel",
            assignment_kinds=(PRODUCT_IMPLEMENTATION,),
        ),
        "harness-lead": RoleTemplate(
            name="harness-lead",
            kind="harness",
            purpose="Harness lead",
            runtime="claude-code",
            model="fable",
            role_package="harness-lead-v1",
            visible_panel=True,
            wake_route="channel",
            assignment_kinds=(HARNESS_VALIDATION,),
        ),
    }
    assignments_tuple = (
        RoleAssignment(
            project_key="demo",
            role="implementer",
            kind="implementer",
            required=True,
            lane_role="development",
        ),
        RoleAssignment(
            project_key="demo",
            role="harness-lead",
            kind="harness",
            required=False,
            lane_role="harness",
        ),
    )
    return DesiredTopology(
        version=TOPOLOGY_VERSION,
        templates=templates,
        assignments=assignments_tuple,
    )


def _seed_admitted(
    database: Database,
    *,
    issue_id: str,
    project_key: str = "demo",
    priority: int = 2,
    state: str = "queued",
    admitted_at: str = "2026-08-01T00:00:00+00:00",
    dependency_ready: bool = True,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (
                issue_id,
                project_key,
                priority,
                state,
                f"instr-{issue_id}",
                1 if dependency_ready else 0,
                admitted_at,
                admitted_at,
            ),
        )


def _seed_cell(
    database: Database,
    *,
    cell_id: str = CELL_ID,
    project_key: str = "demo",
    session_id: str = SESSION_ID,
    profile_alias: str = "max-c",
    state: str = "active",
    lane_role: str = DEVELOPMENT_LANE,
    lease: bool = True,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                cell_id,
                project_key,
                state,
                profile_alias,
                session_id,
                lane_role,
                "2026-08-01T00:00:00+00:00",
                "2026-08-01T00:00:00+00:00",
            ),
        )
        if lease:
            connection.execute(
                "INSERT INTO profile_leases("
                "profile_alias, project_key, state, lane_role, acquired_at) "
                "VALUES (?, ?, 'active', ?, ?)",
                (
                    profile_alias,
                    project_key,
                    lane_role,
                    "2026-08-01T00:00:00+00:00",
                ),
            )


def _seed_binding(
    database: Database,
    *,
    cell_id: str = CELL_ID,
    session_id: str = SESSION_ID,
    package_hash: str | None = PACKAGE,
    generation: int = 1,
) -> None:
    """INFRA-294: the cell's ACTIVE worker generation, and (unless
    ``package_hash`` is None) the immutable package snapshot it is
    bound to -- exactly what ``package_binding.bound_package_in``
    joins on to resolve ``compose_issue_target``'s package."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, profile_alias, "
            "state, bound_at) VALUES (?, ?, ?, ?, 'max-c', 'active', ?)",
            (
                f"binding-{cell_id}-{generation}",
                cell_id,
                generation,
                session_id,
                "2026-08-01T00:00:00+00:00",
            ),
        )
        if package_hash is not None:
            connection.execute(
                "INSERT OR IGNORE INTO role_package_snapshots("
                "content_hash, package_id, role, canonical_json, created_at) "
                "VALUES (?, 'project-implementer-v1', 'implementer', '{}', ?)",
                (package_hash, "2026-08-01T00:00:00+00:00"),
            )
            connection.execute(
                "INSERT INTO seat_package_bindings("
                "seat_id, generation, content_hash, bound_at) VALUES (?, ?, ?, ?)",
                (cell_id, generation, package_hash, "2026-08-01T00:00:00+00:00"),
            )


def _seed_target(
    database: Database,
    *,
    issue_id: str = "INFRA-9",
    project_key: str = "demo",
    cell_id: str = CELL_ID,
    session_id: str = SESSION_ID,
    priority: int = 2,
    state: str = "queued",
    admitted_at: str = "2026-08-01T00:00:00+00:00",
    dependency_ready: bool = True,
    profile_alias: str = "max-c",
    cell_state: str = "active",
    lane_role: str = DEVELOPMENT_LANE,
    lease: bool = True,
) -> None:
    """The common shape a composed-target test needs on top of an
    admitted issue and its live development cell (``_seed_admitted`` /
    ``_seed_cell``): the cell's package-bound worker generation
    ``compose_issue_target`` requires (``_seed_binding``)."""

    _seed_admitted(
        database,
        issue_id=issue_id,
        project_key=project_key,
        priority=priority,
        state=state,
        admitted_at=admitted_at,
        dependency_ready=dependency_ready,
    )
    _seed_cell(
        database,
        cell_id=cell_id,
        project_key=project_key,
        session_id=session_id,
        profile_alias=profile_alias,
        state=cell_state,
        lane_role=lane_role,
        lease=lease,
    )
    _seed_binding(database, cell_id=cell_id, session_id=session_id)


def _compose(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: object,
    repo: Path,
    *,
    issue_id: str = "INFRA-9",
    project_key: str = "demo",
    cell_id: str = CELL_ID,
    session_id: str = SESSION_ID,
    instruction: str = "focus on INFRA-9",
    known_projects: object = frozenset({"demo"}),
    linear_reads: object | None = None,
    worktree_root: Path | None = None,
) -> ComposedTarget:
    """INFRA-294: the one supported target operation, wrapping
    ``compose_issue_target`` with this module's fixtures the way
    ``test_issue_target_transition.py``'s ``_compose`` does."""

    return compose_issue_target(
        database,
        events=events,
        assignments=assignments,
        leases=leases,
        git=git,
        issue_id=issue_id,
        project_key=project_key,
        cell_id=cell_id,
        session_id=session_id,
        instruction=instruction,
        known_projects=known_projects,
        repo_path=repo,
        linear_reads=linear_reads,
        slot_limit=6,
        worktree_root=worktree_root,
    )


def _write_counts(database: Database) -> dict[str, int]:
    """Every table a composed target can write to, for a zero-writes
    refusal proof that is not fooled by a write to a table
    ``target_issue`` never touched (``worktree_leases``,
    ``work_claims``)."""

    return {
        "assignments": _assignment_count(database),
        "leases": int(
            database.scalar(
                "SELECT COUNT(*) FROM worktree_leases WHERE state != 'reclaimed'"
            )
        ),
        "claims": _work_claims_count(database),
        "events": int(database.scalar("SELECT COUNT(*) FROM events")),
    }


def _rotate_cell(
    database: Database,
    *,
    cell_id: str = CELL_ID,
    session_id: str | None = None,
    profile_alias: str | None = None,
    lane_role: str | None = None,
    project_key: str | None = None,
) -> None:
    """Rotate the named cell's durable identity in place.

    Models the cell moving on after a packet named it: a new Claude
    session, a different profile, another lane, another project. The
    packet's own row is left exactly as published.
    """

    columns: list[str] = []
    values: list[object] = []
    for column, value in (
        ("session_id", session_id),
        ("profile_alias", profile_alias),
        ("lane_role", lane_role),
        ("project_key", project_key),
    ):
        if value is not None:
            columns.append(f"{column} = ?")
            values.append(value)
    with database.transaction() as connection:
        connection.execute(
            f"UPDATE project_cells SET {', '.join(columns)} WHERE cell_id = ?",
            (*values, cell_id),
        )


def _set_lease_state(
    database: Database, *, profile_alias: str = "max-c", state: str
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE profile_leases SET state = ? WHERE profile_alias = ?",
            (state, profile_alias),
        )


def _assignment_row(database: Database, assignment_id: str) -> tuple[str, object]:
    row = database.execute(
        "SELECT state, acknowledged_at FROM lead_assignments WHERE assignment_id = ?",
        (assignment_id,),
    ).fetchone()
    return str(row["state"]), row["acknowledged_at"]


def _issue_state(database: Database, issue_id: str) -> str:
    row = database.execute(
        "SELECT state FROM admitted_issues WHERE issue_id = ?", (issue_id,)
    ).fetchone()
    return str(row["state"])


def _event_count(database: Database, event_type: str, aggregate_id: str) -> int:
    row = database.execute(
        "SELECT COUNT(*) AS n FROM events WHERE event_type = ? AND aggregate_id = ?",
        (event_type, aggregate_id),
    ).fetchone()
    return int(row["n"])


def _event_payload(database: Database, event_type: str, aggregate_id: str) -> dict:
    """The parsed payload of the latest matching event (INFRA-270)."""

    row = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? "
        "AND aggregate_id = ? ORDER BY sequence DESC LIMIT 1",
        (event_type, aggregate_id),
    ).fetchone()
    assert row is not None
    return json.loads(str(row["payload_json"]))


def _work_claims_count(database: Database) -> int:
    row = database.execute("SELECT COUNT(*) AS n FROM work_claims").fetchone()
    return int(row["n"])


def _cell_touch(database: Database, cell_id: str = CELL_ID) -> tuple[str, str]:
    row = database.execute(
        "SELECT state, updated_at FROM project_cells WHERE cell_id = ?",
        (cell_id,),
    ).fetchone()
    return str(row["state"]), str(row["updated_at"])


def _admitted_snapshot(database: Database) -> list[tuple[object, ...]]:
    rows = database.execute(
        "SELECT issue_id, state, priority, admitted_at FROM admitted_issues "
        "ORDER BY issue_id"
    ).fetchall()
    return [tuple(row) for row in rows]


def _admitted_state_and_touch(database: Database, issue_id: str) -> tuple[str, str]:
    """(state, updated_at) for one admitted issue -- INFRA-230's zero-write
    contract requires this pair untouched on a Linear-closed refusal, not
    just the ``state`` column ``_admitted_snapshot`` already covers."""

    row = database.execute(
        "SELECT state, updated_at FROM admitted_issues WHERE issue_id = ?",
        (issue_id,),
    ).fetchone()
    return str(row["state"]), str(row["updated_at"])


class _FakeLinearReads:
    """A stand-in for ``LinearReadPort`` (INFRA-230) that returns a fixed
    status, or raises a fixed error, for every ``get_issue`` call."""

    def __init__(
        self, status: str | None = None, *, error: Exception | None = None
    ) -> None:
        self._status = status
        self._error = error
        self.calls: list[str] = []

    def get_issue(self, issue_id: str) -> object:
        self.calls.append(issue_id)
        if self._error is not None:
            raise self._error
        return SimpleNamespace(status=self._status)


def _assignment_count(database: Database) -> int:
    row = database.execute("SELECT COUNT(*) AS n FROM lead_assignments").fetchone()
    return int(row["n"])


def _project_cells_count(database: Database) -> int:
    row = database.execute("SELECT COUNT(*) AS n FROM project_cells").fetchone()
    return int(row["n"])


def _seed_pending_decision(
    database: Database,
    *,
    issue_id: str,
    project_key: str = "demo",
    cell_id: str = CELL_ID,
    session_id: str = SESSION_ID,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO operator_decisions("
            "decision_id, issue_id, project_key, cell_id, session_id, "
            "actor, choice, status, recorded_at) "
            "VALUES (?, ?, ?, ?, ?, 'operator', 'hold', 'pending', ?)",
            (
                f"decision-{issue_id}",
                issue_id,
                project_key,
                cell_id,
                session_id,
                "2026-08-01T00:00:00+00:00",
            ),
        )


def _effect_count(database: Database, issue_id: str) -> int:
    """Durable ``In Development`` projection effect rows for the issue."""

    row = database.execute(
        "SELECT COUNT(*) AS n FROM external_effects WHERE target = ?",
        (issue_id,),
    ).fetchone()
    return int(row["n"])


def _consumed_count(database: Database) -> int:
    row = database.execute(
        "SELECT COUNT(*) AS n FROM lead_assignments WHERE state = 'acknowledged'"
    ).fetchone()
    return int(row["n"])


def test_happy_path_publishes_only_the_targeted_issue(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    # Two older, equal-priority queued rows the scheduler preview would
    # otherwise pick first; target-issue must leave both untouched.
    _seed_admitted(
        database,
        issue_id="INFRA-1",
        priority=2,
        admitted_at="2026-07-01T00:00:00+00:00",
    )
    _seed_admitted(
        database,
        issue_id="INFRA-2",
        priority=2,
        admitted_at="2026-07-15T00:00:00+00:00",
    )
    _seed_admitted(
        database,
        issue_id="INFRA-9",
        priority=2,
        admitted_at="2026-08-20T00:00:00+00:00",
    )
    _seed_cell(database)
    _seed_binding(database)
    before = _admitted_snapshot(database)

    result = _compose(database, assignments, events, leases, git, repo)

    assert result.idempotent is False
    assert result.assignment.issue_id == "INFRA-9"
    assert result.assignment.session_id == SESSION_ID
    assert result.assignment.state == "published"
    assert _assignment_count(database) == 1
    assert _admitted_snapshot(database) == before


def test_compose_issue_target_binds_the_lease_under_a_configured_worktree_root(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
    tmp_path: Path,
) -> None:
    """INFRA-385: ``compose_issue_target``'s ``worktree_root`` reaches
    the real materialization -- the freshly composed lease's checkout
    lands under the configured root, not beside ``repo_path``."""

    _seed_admitted(database, issue_id="INFRA-9")
    _seed_cell(database)
    _seed_binding(database)
    worktree_root = tmp_path / "harness-worktrees"

    result = _compose(
        database, assignments, events, leases, git, repo, worktree_root=worktree_root
    )

    lease_path = Path(result.lease.path)
    assert lease_path.parent == worktree_root
    assert lease_path.name == f"{repo.name}-issue-INFRA-9"


# -- INFRA-428 slice D: the held branch is a REFUSAL, not a traceback ------


def test_target_issue_refuses_naming_the_holder_instead_of_a_bare_git_error(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    tmp_path: Path,
) -> None:
    """The 2026-09-21 cost, closed. With the lane branch checked out in a
    Builder scratch worktree, ``prepare_issue_worktree`` raised a raw
    ``GitError`` reading only ``git worktree failed with exit code 128``;
    ``compose_issue_target`` catches ``IssueWorktreeRefused`` and
    ``ValueError`` and the ``target-issue`` CLI catches only
    ``IssueTargetingRefused``, so it escaped all three as a traceback.

    Real git, real ``WorktreeGit``: it is now an ``IssueTargetingRefused``
    that names the holding checkout and how to clear it, and nothing is
    written.
    """

    from hermes_orchestrator.git import WorktreeGit

    def run_git(*args: str, cwd: Path) -> None:
        subprocess.run(("git", *args), cwd=cwd, capture_output=True, check=True)

    origin = tmp_path / "origin.git"
    origin.mkdir()
    run_git("init", "-q", "--bare", "-b", "main", cwd=origin)
    repo = tmp_path / "real-project"
    repo.mkdir()
    run_git("init", "-q", "-b", "main", cwd=repo)
    run_git("config", "user.email", "t@example.invalid", cwd=repo)
    run_git("config", "user.name", "T", cwd=repo)
    (repo / "NOTES.md").write_text("seed", encoding="utf-8")
    run_git("add", "-A", cwd=repo)
    run_git("commit", "-q", "-m", "seed", cwd=repo)
    run_git("remote", "add", "origin", str(origin), cwd=repo)
    run_git("push", "-q", "origin", "main", cwd=repo)
    run_git("branch", "feature/infra-9", cwd=repo)
    scratch = tmp_path / "scratchpad" / "wt445d"
    run_git("worktree", "add", str(scratch), "feature/infra-9", cwd=repo)

    _seed_target(database)
    before = _write_counts(database)

    with pytest.raises(IssueTargetingRefused) as caught:
        _compose(database, assignments, events, leases, WorktreeGit(), repo)

    message = str(caught.value)
    assert "worktree could not be materialized" in message
    assert str(scratch.resolve()) in message
    assert f"git -C {repo} worktree remove -- {scratch.resolve()}" in message
    assert (
        "hermes-orchestrator worktree-cleanup --project demo --report" in message
    )
    assert "git worktree failed with exit code" in message
    assert _write_counts(database) == before
    assert not (repo.parent / "real-project-issue-INFRA-9").exists()


def test_target_issue_persists_the_same_instruction_body_as_the_event(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """INFRA-252: the durable row's ``instruction_body`` equals the
    exact ``instruction`` argument, and equals the human-readable text
    the same transaction journals as ``issue_targeting.instruction``'s
    ``operator_instruction`` -- never a truncated or diverging copy."""

    _seed_target(database)

    result = _compose(
        database,
        assignments,
        events,
        leases,
        git,
        repo,
        instruction="focus on INFRA-9: audit the live ledger",
    )

    assert result.assignment.instruction_body == (
        "focus on INFRA-9: audit the live ledger"
    )
    payload = _event_payload(
        database, "issue_targeting.instruction", result.assignment.assignment_id
    )
    assert payload["operator_instruction"] == result.assignment.instruction_body
    stored = assignments.get(result.assignment.assignment_id)
    assert stored.instruction_body == result.assignment.instruction_body
    # INFRA-327 (Sol correction C04): targeting is itself an agent lead
    # action -- operator-looking free text is never classified "human"
    # from its shape; with no override it reads "unknown".
    assert stored.instruction_provenance == "unknown"


def test_target_issue_with_an_automatic_dispatch_body_records_generated(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """INFRA-327: the deterministic automatic-dispatch body -- the idle
    dispatcher's own text, never operator-typed -- records ``generated``."""

    _seed_target(database)

    result = _compose(
        database,
        assignments,
        events,
        leases,
        git,
        repo,
        instruction=(AUTOMATIC_INSTRUCTION_PREFIX + "INFRA-9 (project demo, chat-1)"),
    )

    stored = assignments.get(result.assignment.assignment_id)
    assert stored.instruction_provenance == "generated"


def test_explicit_unknown_provenance_wins_over_an_automatic_dispatch_body(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """INFRA-327: an explicit ``instruction_provenance="unknown"`` is
    trusted verbatim even over a body that would otherwise classify
    ``generated`` -- the caller's explicit override wins."""

    _seed_target(database)

    result = compose_issue_target(
        database,
        events=events,
        assignments=assignments,
        leases=leases,
        git=git,
        issue_id="INFRA-9",
        project_key="demo",
        cell_id=CELL_ID,
        session_id=SESSION_ID,
        instruction=(AUTOMATIC_INSTRUCTION_PREFIX + "INFRA-9 (project demo, chat-1)"),
        known_projects=frozenset({"demo"}),
        repo_path=repo,
        instruction_provenance="unknown",
        slot_limit=6,
    )

    stored = assignments.get(result.assignment.assignment_id)
    assert stored.instruction_provenance == "unknown"


def test_explicit_coordinator_provenance_is_recorded_not_downgraded(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """INFRA-399: a library caller passing the already-declared
    ``coordinator`` label has it recorded verbatim. Before the fix
    ``_targeting_provenance`` omitted it from its accept tuple and the
    row silently read ``unknown``. The label is a record only: nothing
    grants authority on it."""

    _seed_target(database)

    result = compose_issue_target(
        database,
        events=events,
        assignments=assignments,
        leases=leases,
        git=git,
        issue_id="INFRA-9",
        project_key="demo",
        cell_id=CELL_ID,
        session_id=SESSION_ID,
        instruction="focus on INFRA-9",
        known_projects=frozenset({"demo"}),
        repo_path=repo,
        instruction_provenance="coordinator",
        slot_limit=6,
    )

    stored = assignments.get(result.assignment.assignment_id)
    assert stored.instruction_provenance == "coordinator"


def test_explicit_human_provenance_raises_before_any_write(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """INFRA-327 (Sol correction C04): composing a target is itself an
    agent lead action -- a caller asserting ``human`` provenance is
    refused outright, with zero durable writes."""

    _seed_target(database)
    before = _write_counts(database)

    with pytest.raises(ValueError, match="never records human provenance"):
        compose_issue_target(
            database,
            events=events,
            assignments=assignments,
            leases=leases,
            git=git,
            issue_id="INFRA-9",
            project_key="demo",
            cell_id=CELL_ID,
            session_id=SESSION_ID,
            instruction="focus on INFRA-9",
            known_projects=frozenset({"demo"}),
            repo_path=repo,
            instruction_provenance="human",
            slot_limit=6,
        )

    assert _write_counts(database) == before


def test_provenance_is_readable_after_reopen(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """The classified provenance is durable, not an in-memory artifact
    of the composing connection: it reads back identically through a
    fresh ``Database.open`` on the same path."""

    _seed_target(database)

    result = _compose(
        database,
        assignments,
        events,
        leases,
        git,
        repo,
        instruction=(AUTOMATIC_INSTRUCTION_PREFIX + "INFRA-9 (project demo, chat-1)"),
    )

    reopened = Database.open(database.path)
    try:
        row = reopened.execute(
            "SELECT instruction_provenance FROM lead_assignments "
            "WHERE assignment_id = ?",
            (result.assignment.assignment_id,),
        ).fetchone()
        assert str(row["instruction_provenance"]) == "generated"
    finally:
        reopened.close()


def test_repeat_while_pending_is_idempotent(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    _seed_target(database)

    first = _compose(database, assignments, events, leases, git, repo)
    second = _compose(
        database,
        assignments,
        events,
        leases,
        git,
        repo,
        instruction="focus on INFRA-9 again",
    )

    assert second.idempotent is True
    assert second.assignment.assignment_id == first.assignment.assignment_id
    assert _assignment_count(database) == 1
    assert len(git.created) == 1


def test_refuses_session_mismatch_with_zero_writes(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    _seed_target(database)
    before = _admitted_snapshot(database)
    writes_before = _write_counts(database)

    with pytest.raises(IssueTargetingRefused):
        _compose(
            database,
            assignments,
            events,
            leases,
            git,
            repo,
            session_id=OTHER_SESSION_ID,
        )

    assert _write_counts(database) == writes_before
    assert _admitted_snapshot(database) == before


def test_refuses_unadmitted_issue_with_zero_writes(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    _seed_cell(database)
    _seed_binding(database)
    before = _admitted_snapshot(database)
    writes_before = _write_counts(database)

    with pytest.raises(IssueTargetingRefused):
        _compose(
            database,
            assignments,
            events,
            leases,
            git,
            repo,
            issue_id="INFRA-404",
            instruction="focus on INFRA-404",
        )

    assert _write_counts(database) == writes_before
    assert _admitted_snapshot(database) == before


def test_refuses_empty_instruction_with_zero_writes(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    _seed_target(database)
    writes_before = _write_counts(database)

    with pytest.raises(IssueTargetingRefused):
        _compose(database, assignments, events, leases, git, repo, instruction="   ")

    assert _write_counts(database) == writes_before


# ---------------------------------------------------------------------------
# INFRA-343 -- the same-scope-return repair predicate: a supported,
# idempotent composition for an issue already left in the exact OLD-3150
# shape (``in_development``, a durable ``review.scope_returned`` event, no
# live assignment, no active claim, a fable-owned lease) with no new CLI
# flag -- never a general door to retargeting arbitrary in-development work.
# ---------------------------------------------------------------------------


def _seed_same_scope_returned_issue(
    database: Database,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
    *,
    issue_id: str = "INFRA-9",
    project_key: str = "demo",
    review_id: str = "review-old-3150",
    record_event: bool = True,
    lease_writer_role: str = "fable",
) -> str:
    """The exact OLD-3150 live shape a same-scope repair may compose
    into: an ``in_development`` issue with a live development cell/
    binding, a durable ``review.scope_returned`` event (unless
    ``record_event`` is False), no live assignment, no active claim, and
    a worktree lease at the issue's canonical dedicated checkout,
    registered with the ``git`` double so ``compose_issue_target``'s
    existing-lease validation adopts it (``lease_writer_role`` lets a
    test seed the ``sol``-owned variant that must still refuse). Returns
    the lease id.
    """

    _seed_target(
        database, issue_id=issue_id, project_key=project_key, state="in_development"
    )
    if record_event:
        with database.transaction() as connection:
            events.append(
                connection,
                EventInput(
                    event_type="review.scope_returned",
                    aggregate_type="review",
                    aggregate_id=review_id,
                    payload={
                        "issue_id": issue_id,
                        "reason": "production-shape defect found by "
                        "roadmap verification",
                    },
                ),
            )
    branch = f"feature/{issue_id.lower()}"
    path = dedicated_issue_path(repo, issue_id)
    path.mkdir(parents=True, exist_ok=True)
    git.registered.append(str(path.resolve()))
    git.branches[str(path.resolve())] = branch
    lease = leases.register(
        WorktreeLeaseInput(
            project_key=project_key,
            issue_id=issue_id,
            repo_path=str(repo),
            path=str(path),
            branch=branch,
            remote="origin",
        )
    )
    if lease_writer_role == "sol":
        leases.transfer_writer(
            lease.lease_id,
            expected_writer_role="fable",
            expected_writer_ref=None,
            to_writer_role="sol",
            to_writer_ref="thr_legacy:1",
            observed_head="d" * 40,
            tree_clean=True,
            submitted_candidate_sha="d" * 40,
        )
    return lease.lease_id


def test_same_scope_repair_admits_composes_target_and_replays_zero_write(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """The exact live OLD-3150 recovery shape: both prior assignments
    already superseded, the claim already closed. ``target_issue`` /
    ``compose_issue_target`` admits it with no new CLI flag, adopts the
    EXISTING lease (never a new worktree), opens the claim, and
    publishes one package-bearing assignment bound to that lease. A
    second call is a zero-write replay of the SAME composed target."""

    lease_id = _seed_same_scope_returned_issue(database, events, leases, git, repo)

    # Both prior lead assignments already superseded (the OLD-3150 shape).
    with database.transaction() as connection:
        prior = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id="INFRA-9",
            cell_id=CELL_ID,
            session_id=SESSION_ID,
            profile_alias="max-c",
            instruction_id="prior-instruction",
            queue_transition="queued->in_development",
        )
        assert prior is not None
        assert assignments.supersede_published_in(
            connection,
            prior.assignment_id,
            session_id=SESSION_ID,
            reason="test setup: prior epoch already consumed",
        )

    # And the prior development claim already closed.
    work_claims = WorkClaims(database, events=events)
    prior_claim = work_claims.open(
        project_key="demo", issue_id="INFRA-9", cell_id=CELL_ID, role=DEVELOPMENT_LANE
    )
    work_claims.close(claim_id=prior_claim.claim_id, reason="prior candidate submitted")

    result = _compose(database, assignments, events, leases, git, repo)

    assert result.idempotent is False
    assert result.assignment.issue_id == "INFRA-9"
    assert result.assignment.state == "published"
    assert result.assignment.package_hash == PACKAGE
    assert result.assignment.worktree_lease_id == lease_id
    assert result.lease.lease_id == lease_id
    assert result.assignment.queue_transition == "in_development->in_development"

    # The existing lease was adopted -- never a new worktree registered.
    assert git.created == []

    # The prior superseded assignment and closed claim are untouched.
    prior_row = database.execute(
        "SELECT state FROM lead_assignments WHERE assignment_id = ?",
        (prior.assignment_id,),
    ).fetchone()
    assert prior_row["state"] == "superseded"
    prior_claim_row = database.execute(
        "SELECT state FROM work_claims WHERE claim_id = ?", (prior_claim.claim_id,)
    ).fetchone()
    assert prior_claim_row["state"] == "closed"

    same_scope_repair_events = int(
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = ?",
            (SAME_SCOPE_REPAIR_EVENT,),
        )
    )
    assert same_scope_repair_events == 1

    # A second call is a zero-write replay of the SAME composed target.
    writes_before = _write_counts(database)
    before_admitted = _admitted_snapshot(database)
    replay = _compose(database, assignments, events, leases, git, repo)
    assert replay.idempotent is True
    assert replay.assignment.assignment_id == result.assignment.assignment_id
    assert replay.claim_id == result.claim_id
    assert _write_counts(database) == writes_before
    assert _admitted_snapshot(database) == before_admitted


def test_same_scope_repair_admits_over_a_legacy_scope_returned_result(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """Packet 2 (Sol correction d9084029): the exact live PR2/OLD-3150
    evidence -- a durable ``work_graph.scope_returned`` event already
    exists (from before INFRA-343 landed) whose stored result carries
    no ``assignment_id``/``claim_id`` at all. That legacy event's shape
    is irrelevant to this repair: ``_same_scope_return_needs_repair``
    reads the ``review.scope_returned`` event (seeded by
    ``_seed_same_scope_returned_issue``), never the graph return's own
    ``work_graph.scope_returned`` record, so ``target-issue`` /
    ``compose_issue_target`` publishes one fresh package-bearing
    assignment and opens one active development claim against the
    EXISTING lease -- never a new worktree -- and a second call replays
    that exact assignment/claim with zero writes. This is the
    supported repair the doc now names; replaying the legacy
    ``work-graph return-scope`` command instead only ever returns the
    same orphaned payload (see ``test_graph_same_scope.
    test_legacy_scope_returned_replay_stays_orphaned_zero_write``)."""

    lease_id = _seed_same_scope_returned_issue(database, events, leases, git, repo)

    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type=RETURN_EVENT,
                aggregate_type="work_node",
                aggregate_id="pr2-m3-fresh-prod-rehearsal:old-3150:18129bca",
                payload={
                    "issue_id": "INFRA-9",
                    "reviewed_sha": "1" * 40,
                    "merge_sha": "2" * 40,
                    "issue_state": "in_development",
                    "review_state": "qa_rejected",
                    "node_state": "blocked",
                    "replayed": False,
                    # Deliberately no assignment_id/claim_id/cell_id/
                    # session_id/package_hash -- the orphaned shape.
                },
            ),
        )

    result = _compose(database, assignments, events, leases, git, repo)

    assert result.idempotent is False
    assert result.assignment.issue_id == "INFRA-9"
    assert result.assignment.state == "published"
    assert result.assignment.package_hash == PACKAGE
    # The existing lease is reused -- never a new worktree.
    assert result.assignment.worktree_lease_id == lease_id
    assert result.lease.lease_id == lease_id
    assert git.created == []

    claim_row = database.execute(
        "SELECT state FROM work_claims WHERE claim_id = ?", (result.claim_id,)
    ).fetchone()
    assert claim_row is not None and claim_row["state"] == "active"

    # A second target-issue call replays the same assignment/claim with
    # zero writes -- never a fresh epoch, never a second worktree.
    writes_before = _write_counts(database)
    before_admitted = _admitted_snapshot(database)
    replay = _compose(database, assignments, events, leases, git, repo)
    assert replay.idempotent is True
    assert replay.assignment.assignment_id == result.assignment.assignment_id
    assert replay.claim_id == result.claim_id
    assert git.created == []
    assert _write_counts(database) == writes_before
    assert _admitted_snapshot(database) == before_admitted


def test_same_scope_repair_refuses_without_a_recorded_return(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """An ``in_development`` issue with no ``review.scope_returned``
    event at all refuses exactly as today -- not admitted."""

    _seed_same_scope_returned_issue(
        database, events, leases, git, repo, record_event=False
    )
    writes_before = _write_counts(database)

    with pytest.raises(IssueTargetingRefused, match="not admitted"):
        _compose(database, assignments, events, leases, git, repo)

    assert _write_counts(database) == writes_before


def test_same_scope_repair_refuses_with_a_live_assignment(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """A live (``published``) assignment already exists for the issue:
    this is not an orphaned return, so the ordinary admitted-state
    refusal stands."""

    _seed_same_scope_returned_issue(database, events, leases, git, repo)
    with database.transaction() as connection:
        live = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id="INFRA-9",
            cell_id=CELL_ID,
            session_id=SESSION_ID,
            profile_alias="max-c",
            instruction_id="live-instruction",
            queue_transition="queued->in_development",
        )
        assert live is not None
    writes_before = _write_counts(database)

    with pytest.raises(IssueTargetingRefused, match="not admitted"):
        _compose(database, assignments, events, leases, git, repo)

    assert _write_counts(database) == writes_before


def test_same_scope_repair_refuses_with_an_active_claim(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """An active development claim already exists for the issue: there
    is a live ownership claim to disturb, so the repair refuses."""

    _seed_same_scope_returned_issue(database, events, leases, git, repo)
    work_claims = WorkClaims(database, events=events)
    work_claims.open(
        project_key="demo", issue_id="INFRA-9", cell_id=CELL_ID, role=DEVELOPMENT_LANE
    )
    writes_before = _write_counts(database)

    with pytest.raises(IssueTargetingRefused, match="not admitted"):
        _compose(database, assignments, events, leases, git, repo)

    assert _write_counts(database) == writes_before


def test_same_scope_repair_refuses_with_a_sol_owned_lease(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """The issue's live lease writer is still ``sol`` (mid-review/
    candidate): never a repair target."""

    _seed_same_scope_returned_issue(
        database, events, leases, git, repo, lease_writer_role="sol"
    )
    writes_before = _write_counts(database)

    with pytest.raises(IssueTargetingRefused, match="not admitted"):
        _compose(database, assignments, events, leases, git, repo)

    assert _write_counts(database) == writes_before


def test_same_scope_repair_predicate_is_false_for_a_queued_issue(
    database: Database,
) -> None:
    """A queued issue is unaffected by the repair predicate at all -- it
    is admitted through the ordinary gate, never this one."""

    _seed_admitted(database, issue_id="INFRA-9", state="queued")
    with database.transaction() as connection:
        assert (
            _same_scope_return_needs_repair(
                connection, project_key="demo", issue_id="INFRA-9"
            )
            is False
        )


# ---------------------------------------------------------------------------
# INFRA-280 -- ``repair_residual_same_scope_link_in``: the bounded, supported
# repair for a live ``residual-same-scope:`` packet published (by the old
# bare-publisher defect) with NULL package/generation/lease/claim links --
# the exact shape ``target-issue``'s own orphan repair
# (``_same_scope_return_needs_repair``, above) refuses because a live
# assignment already exists for the issue.
# ---------------------------------------------------------------------------


def _seed_residual_orphan(
    database: Database,
    assignments: LeadAssignments,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
    *,
    issue_id: str = "INFRA-9",
    project_key: str = "demo",
    cell_id: str = CELL_ID,
    session_id: str = SESSION_ID,
    disposition_id: str = "disp-1",
    lease_writer_role: str = "fable",
) -> tuple[str, str]:
    """The exact live orphaned shape INFRA-280 repairs: an
    ``in_development`` issue with a live development cell/binding and a
    live worktree lease, plus a live ``published`` ``lead_assignments``
    row whose ``instruction_id`` is ``residual-same-scope:<disposition_id>``
    and whose package/generation/lease/claim columns are all NULL --
    exactly what ``residual_dispositions._apply_same_scope``'s old bare
    ``LeadAssignments.publish_in`` call used to leave behind. Returns
    ``(lease_id, assignment_id)``.
    """

    _seed_target(
        database,
        issue_id=issue_id,
        project_key=project_key,
        state="in_development",
        cell_id=cell_id,
        session_id=session_id,
    )
    branch = f"feature/{issue_id.lower()}"
    path = dedicated_issue_path(repo, issue_id)
    path.mkdir(parents=True, exist_ok=True)
    git.registered.append(str(path.resolve()))
    git.branches[str(path.resolve())] = branch
    lease = leases.register(
        WorktreeLeaseInput(
            project_key=project_key,
            issue_id=issue_id,
            repo_path=str(repo),
            path=str(path),
            branch=branch,
            remote="origin",
        )
    )
    if lease_writer_role == "sol":
        leases.transfer_writer(
            lease.lease_id,
            expected_writer_role="fable",
            expected_writer_ref=None,
            to_writer_role="sol",
            to_writer_ref="thr_legacy:1",
            observed_head="d" * 40,
            tree_clean=True,
            submitted_candidate_sha="d" * 40,
        )
    instruction_id = f"{RESIDUAL_SAME_SCOPE_PREFIX}{disposition_id}"
    with database.transaction() as connection:
        published = assignments.publish_in(
            connection,
            project_key=project_key,
            issue_id=issue_id,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias="max-c",
            instruction_id=instruction_id,
            queue_transition="in_development->in_development",
            instruction_body="please continue the residual review comments",
        )
    assert published is not None
    assert published.package_hash is None
    assert published.worktree_lease_id is None
    return lease.lease_id, published.assignment_id


def _link_columns(database: Database, assignment_id: str) -> tuple[object, ...]:
    row = database.execute(
        "SELECT package_hash, seat_generation, worktree_lease_id, "
        "work_claim_id FROM lead_assignments WHERE assignment_id = ?",
        (assignment_id,),
    ).fetchone()
    return tuple(row)


def test_repair_residual_link_fills_missing_links_in_place(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    lease_id, assignment_id = _seed_residual_orphan(
        database, assignments, leases, git, repo
    )
    work_claims = WorkClaims(database, events=events)

    with database.transaction() as connection:
        result = repair_residual_same_scope_link_in(
            connection,
            assignments=assignments,
            leases=leases,
            claims=work_claims,
            assignment_id=assignment_id,
            session_id=SESSION_ID,
        )

    assert result.already_linked is False
    assert result.assignment.assignment_id == assignment_id
    assert result.assignment.package_hash == PACKAGE
    assert result.assignment.seat_generation == 1
    assert result.assignment.worktree_lease_id == lease_id
    assert result.assignment.work_claim_id == result.claim_id
    # Preserved exactly.
    assert result.assignment.assignment_id == assignment_id
    assert result.assignment.instruction_id == f"{RESIDUAL_SAME_SCOPE_PREFIX}disp-1"
    assert result.assignment.state == "published"

    claim_row = database.execute(
        "SELECT state FROM work_claims WHERE claim_id = ?", (result.claim_id,)
    ).fetchone()
    assert claim_row is not None and claim_row["state"] == "active"

    assert (
        int(
            database.scalar(
                "SELECT COUNT(*) FROM events WHERE event_type = "
                "'assignment.residual_linked'"
            )
        )
        == 1
    )


def test_repair_residual_link_is_idempotent_zero_writes_on_replay(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    _, assignment_id = _seed_residual_orphan(database, assignments, leases, git, repo)
    work_claims = WorkClaims(database, events=events)

    with database.transaction() as connection:
        first = repair_residual_same_scope_link_in(
            connection,
            assignments=assignments,
            leases=leases,
            claims=work_claims,
            assignment_id=assignment_id,
            session_id=SESSION_ID,
        )
    assert first.already_linked is False

    writes_before = _write_counts(database)
    links_before = _link_columns(database, assignment_id)

    with database.transaction() as connection:
        replay = repair_residual_same_scope_link_in(
            connection,
            assignments=assignments,
            leases=leases,
            claims=work_claims,
            assignment_id=assignment_id,
            session_id=SESSION_ID,
        )

    assert replay.already_linked is True
    assert replay.assignment.assignment_id == assignment_id
    assert _write_counts(database) == writes_before
    assert _link_columns(database, assignment_id) == links_before


def test_repair_residual_link_converges_after_interrupt_between_claim_open_and_update(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """A crash right after the claim opens (before the row UPDATE) is
    modeled by opening the claim directly, out of band, first -- the
    repair's own ``WorkClaims.open_in`` is idempotent, so the replay
    reuses the SAME claim (never a duplicate) and still converges."""

    _, assignment_id = _seed_residual_orphan(database, assignments, leases, git, repo)
    work_claims = WorkClaims(database, events=events)
    pre_claim = work_claims.open(
        project_key="demo", issue_id="INFRA-9", cell_id=CELL_ID, role=DEVELOPMENT_LANE
    )
    assert _link_columns(database, assignment_id) == (None, None, None, None)

    with database.transaction() as connection:
        result = repair_residual_same_scope_link_in(
            connection,
            assignments=assignments,
            leases=leases,
            claims=work_claims,
            assignment_id=assignment_id,
            session_id=SESSION_ID,
        )

    assert result.already_linked is False
    assert result.claim_id == pre_claim.claim_id
    assert _work_claims_count(database) == 1


def test_repair_residual_link_refuses_sol_owned_lease_with_zero_writes(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    _, assignment_id = _seed_residual_orphan(
        database, assignments, leases, git, repo, lease_writer_role="sol"
    )
    work_claims = WorkClaims(database, events=events)
    writes_before = _write_counts(database)

    with (
        pytest.raises(ResidualLinkRefused) as excinfo,
        database.transaction() as connection,
    ):
        repair_residual_same_scope_link_in(
            connection,
            assignments=assignments,
            leases=leases,
            claims=work_claims,
            assignment_id=assignment_id,
            session_id=SESSION_ID,
        )

    assert excinfo.value.reason == RESIDUAL_LINK_LEASE_NOT_FABLE
    assert _write_counts(database) == writes_before
    assert _link_columns(database, assignment_id) == (None, None, None, None)


def test_repair_residual_link_refuses_non_residual_assignment_with_zero_writes(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    _seed_target(database, issue_id="INFRA-9", state="in_development")
    with database.transaction() as connection:
        ordinary = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id="INFRA-9",
            cell_id=CELL_ID,
            session_id=SESSION_ID,
            profile_alias="max-c",
            instruction_id="instr-INFRA-9",
            queue_transition="queued->in_development",
        )
    assert ordinary is not None
    work_claims = WorkClaims(database, events=events)
    writes_before = _write_counts(database)

    with (
        pytest.raises(ResidualLinkRefused) as excinfo,
        database.transaction() as connection,
    ):
        repair_residual_same_scope_link_in(
            connection,
            assignments=assignments,
            leases=leases,
            claims=work_claims,
            assignment_id=ordinary.assignment_id,
            session_id=SESSION_ID,
        )

    assert excinfo.value.reason == RESIDUAL_LINK_WRONG_SHAPE
    assert _write_counts(database) == writes_before


def test_repair_residual_link_refuses_session_mismatch_with_zero_writes(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    _, assignment_id = _seed_residual_orphan(database, assignments, leases, git, repo)
    work_claims = WorkClaims(database, events=events)
    writes_before = _write_counts(database)

    with (
        pytest.raises(ResidualLinkRefused) as excinfo,
        database.transaction() as connection,
    ):
        repair_residual_same_scope_link_in(
            connection,
            assignments=assignments,
            leases=leases,
            claims=work_claims,
            assignment_id=assignment_id,
            session_id=OTHER_SESSION_ID,
        )

    assert excinfo.value.reason == RESIDUAL_LINK_SESSION_MISMATCH
    assert _write_counts(database) == writes_before
    assert _link_columns(database, assignment_id) == (None, None, None, None)


# ---------------------------------------------------------------------------
# Sol correction b5881159 packet 1 -- the fully linked replay branch must
# re-prove the SAME live-seat proof and exact active-claim predicate
# composed-target replay/ACK use: package/generation/lease matching the live
# seat is not, by itself, proof the assignment still names the active claim,
# nor that the named cell is still a live, correctly-laned, leased seat.
# ---------------------------------------------------------------------------


def test_repair_residual_link_refuses_replay_when_original_claim_closed(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """(1) After a successful repair, closing its referenced claim makes
    an identical replay refuse with zero writes -- never
    ``already_linked``. Package, generation, and lease still match the
    live seat, but the claim they were bound alongside is no longer
    active."""

    _, assignment_id = _seed_residual_orphan(database, assignments, leases, git, repo)
    work_claims = WorkClaims(database, events=events)

    with database.transaction() as connection:
        first = repair_residual_same_scope_link_in(
            connection,
            assignments=assignments,
            leases=leases,
            claims=work_claims,
            assignment_id=assignment_id,
            session_id=SESSION_ID,
        )
    assert first.already_linked is False
    work_claims.close(
        claim_id=first.claim_id, reason="test: close original claim for replay"
    )

    writes_before = _write_counts(database)
    links_before = _link_columns(database, assignment_id)

    with (
        pytest.raises(ResidualLinkRefused) as excinfo,
        database.transaction() as connection,
    ):
        repair_residual_same_scope_link_in(
            connection,
            assignments=assignments,
            leases=leases,
            claims=work_claims,
            assignment_id=assignment_id,
            session_id=SESSION_ID,
        )

    assert excinfo.value.reason == RESIDUAL_LINK_STALE_CLAIM
    assert _write_counts(database) == writes_before
    assert _link_columns(database, assignment_id) == links_before


def test_repair_residual_link_refuses_replay_when_claim_replaced_with_same_tuple(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """(2) Closing the claim and opening a replacement naming the exact
    same (issue, cell) tuple still refuses the replay: the immutable
    assignment row names the OLD claim id, which is no longer active,
    and the repair never adopts the replacement silently."""

    _, assignment_id = _seed_residual_orphan(database, assignments, leases, git, repo)
    work_claims = WorkClaims(database, events=events)

    with database.transaction() as connection:
        first = repair_residual_same_scope_link_in(
            connection,
            assignments=assignments,
            leases=leases,
            claims=work_claims,
            assignment_id=assignment_id,
            session_id=SESSION_ID,
        )
    assert first.already_linked is False
    work_claims.close(
        claim_id=first.claim_id, reason="test: close claim before replacement"
    )
    replacement = work_claims.open(
        project_key="demo",
        issue_id="INFRA-9",
        cell_id=CELL_ID,
        role=DEVELOPMENT_LANE,
    )
    assert replacement.claim_id != first.claim_id

    writes_before = _write_counts(database)
    links_before = _link_columns(database, assignment_id)

    with (
        pytest.raises(ResidualLinkRefused) as excinfo,
        database.transaction() as connection,
    ):
        repair_residual_same_scope_link_in(
            connection,
            assignments=assignments,
            leases=leases,
            claims=work_claims,
            assignment_id=assignment_id,
            session_id=SESSION_ID,
        )

    assert excinfo.value.reason == RESIDUAL_LINK_STALE_CLAIM
    assert _write_counts(database) == writes_before
    assert _link_columns(database, assignment_id) == links_before
    # The immutable row still names the ORIGINAL (now-closed) claim --
    # never silently repointed at the replacement.
    assert links_before[3] == first.claim_id


def test_repair_residual_link_refuses_inactive_cell_before_writes(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """(3) An inactive cell refuses before either the fresh-link or the
    already-linked replay path opens a claim or touches the row --
    proven both for a never-yet-repaired row and for an already fully
    linked one."""

    _, assignment_id = _seed_residual_orphan(database, assignments, leases, git, repo)
    work_claims = WorkClaims(database, events=events)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET state = 'closed' WHERE cell_id = ?",
            (CELL_ID,),
        )
    writes_before = _write_counts(database)

    with (
        pytest.raises(ResidualLinkRefused) as excinfo,
        database.transaction() as connection,
    ):
        repair_residual_same_scope_link_in(
            connection,
            assignments=assignments,
            leases=leases,
            claims=work_claims,
            assignment_id=assignment_id,
            session_id=SESSION_ID,
        )

    assert excinfo.value.reason == RESIDUAL_LINK_CELL_NOT_LIVE
    assert _write_counts(database) == writes_before
    assert _link_columns(database, assignment_id) == (None, None, None, None)


def test_repair_residual_link_refuses_wrong_lane_cell_before_writes(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """(3) A cell rotated out of the development lane after a successful
    repair refuses the already-linked replay -- zero writes, never
    ``already_linked`` -- before the row is touched again."""

    _, assignment_id = _seed_residual_orphan(database, assignments, leases, git, repo)
    work_claims = WorkClaims(database, events=events)
    with database.transaction() as connection:
        first = repair_residual_same_scope_link_in(
            connection,
            assignments=assignments,
            leases=leases,
            claims=work_claims,
            assignment_id=assignment_id,
            session_id=SESSION_ID,
        )
    assert first.already_linked is False
    _rotate_cell(database, lane_role=HARNESS_LANE)

    writes_before = _write_counts(database)
    links_before = _link_columns(database, assignment_id)

    with (
        pytest.raises(ResidualLinkRefused) as excinfo,
        database.transaction() as connection,
    ):
        repair_residual_same_scope_link_in(
            connection,
            assignments=assignments,
            leases=leases,
            claims=work_claims,
            assignment_id=assignment_id,
            session_id=SESSION_ID,
        )

    assert excinfo.value.reason == RESIDUAL_LINK_CELL_NOT_LIVE
    assert _write_counts(database) == writes_before
    assert _link_columns(database, assignment_id) == links_before


def test_repair_residual_link_refuses_inactive_profile_lease_before_writes(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """(3) An expired/released profile lease refuses the already-linked
    replay before the row is touched again -- zero writes, never
    ``already_linked``."""

    _, assignment_id = _seed_residual_orphan(database, assignments, leases, git, repo)
    work_claims = WorkClaims(database, events=events)
    with database.transaction() as connection:
        first = repair_residual_same_scope_link_in(
            connection,
            assignments=assignments,
            leases=leases,
            claims=work_claims,
            assignment_id=assignment_id,
            session_id=SESSION_ID,
        )
    assert first.already_linked is False
    _set_lease_state(database, state="released")

    writes_before = _write_counts(database)
    links_before = _link_columns(database, assignment_id)

    with (
        pytest.raises(ResidualLinkRefused) as excinfo,
        database.transaction() as connection,
    ):
        repair_residual_same_scope_link_in(
            connection,
            assignments=assignments,
            leases=leases,
            claims=work_claims,
            assignment_id=assignment_id,
            session_id=SESSION_ID,
        )

    assert excinfo.value.reason == RESIDUAL_LINK_CELL_NOT_LIVE
    assert _write_counts(database) == writes_before
    assert _link_columns(database, assignment_id) == links_before


def test_target_issue_picks_up_repaired_residual_assignment_idempotently(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """Once the repair has filled a residual packet's links, an ordinary
    ``target-issue`` call for the same (issue, cell, session) recognizes
    it as the already-composed target (``composed_packet_complete``) and
    replays it with zero writes -- never publishing a second packet."""

    lease_id, assignment_id = _seed_residual_orphan(
        database, assignments, leases, git, repo
    )
    work_claims = WorkClaims(database, events=events)
    with database.transaction() as connection:
        repair_residual_same_scope_link_in(
            connection,
            assignments=assignments,
            leases=leases,
            claims=work_claims,
            assignment_id=assignment_id,
            session_id=SESSION_ID,
        )

    writes_before = _write_counts(database)
    replay = _compose(database, assignments, events, leases, git, repo)

    assert replay.idempotent is True
    assert replay.assignment.assignment_id == assignment_id
    assert replay.lease.lease_id == lease_id
    assert _write_counts(database) == writes_before


# ---------------------------------------------------------------------------
# INFRA-230 -- reject targeting completed Linear issues; a transient Linear
# read failure isolates only the issue it names.
# ---------------------------------------------------------------------------


def test_refuses_terminal_linear_status_with_zero_writes(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """A queued local row whose Linear issue has already reached ``Done``
    is refused before publication -- the base defect this packet fixes."""

    _seed_target(database)
    before_snapshot = _admitted_snapshot(database)
    before_touch = _admitted_state_and_touch(database, "INFRA-9")
    writes_before = _write_counts(database)
    linear = _FakeLinearReads(status="Done")

    with pytest.raises(IssueTargetingRefused, match="Done"):
        _compose(database, assignments, events, leases, git, repo, linear_reads=linear)

    assert linear.calls == ["INFRA-9"]
    assert _write_counts(database) == writes_before
    assert _admitted_snapshot(database) == before_snapshot
    assert _admitted_state_and_touch(database, "INFRA-9") == before_touch


def test_transient_linear_read_failure_isolates_this_issue_with_zero_writes(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """Requirement (c): a transient Linear read failure refuses THIS
    targeting closed -- it never raises anything but the module's own
    refusal type, and it leaves the local row exactly as it was."""

    _seed_target(database)
    before_touch = _admitted_state_and_touch(database, "INFRA-9")
    writes_before = _write_counts(database)
    linear = _FakeLinearReads(error=ConnectionError("linear.example is unreachable"))

    with pytest.raises(IssueTargetingRefused, match="linear read failed"):
        _compose(database, assignments, events, leases, git, repo, linear_reads=linear)

    assert _write_counts(database) == writes_before
    assert _admitted_state_and_touch(database, "INFRA-9") == before_touch


def test_non_terminal_linear_status_proceeds_exactly_as_before(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """A live Linear status (``In Development``) never blocks targeting --
    the happy path publishes exactly as it did before this packet."""

    _seed_target(database)
    linear = _FakeLinearReads(status="In Development")

    result = _compose(
        database, assignments, events, leases, git, repo, linear_reads=linear
    )

    assert linear.calls == ["INFRA-9"]
    assert result.idempotent is False
    assert result.assignment.issue_id == "INFRA-9"
    assert _assignment_count(database) == 1


def test_linear_reads_none_is_byte_identical_to_before_infra_230(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """Passing ``linear_reads=None`` explicitly (the default) behaves
    exactly like every pre-INFRA-230 caller that never heard of it."""

    _seed_target(database)

    result = _compose(
        database, assignments, events, leases, git, repo, linear_reads=None
    )

    assert result.idempotent is False
    assert result.assignment.issue_id == "INFRA-9"
    assert _assignment_count(database) == 1


# ---------------------------------------------------------------------------
# Sol correction 9944530c packet 1 -- exactly-once confirmation/activation.
# ---------------------------------------------------------------------------


def _publish(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: object,
    repo: Path,
    *,
    issue_id: str = "INFRA-9",
) -> str:
    result = _compose(
        database,
        assignments,
        events,
        leases,
        git,
        repo,
        issue_id=issue_id,
        instruction=f"focus on {issue_id}",
    )
    return result.assignment.assignment_id


@pytest.mark.asyncio
async def test_activation_failure_after_exact_confirmation_stays_retryable(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """Packet 1: an activation that refuses must NOT have burned the
    confirmation -- the packet stays published, pending, and retryable."""

    _seed_target(database)
    assignment_id = _publish(database, assignments, events, leases, git, repo)
    # The cell's profile lease drops between publication and the ACK, so
    # the canonical activation transaction refuses with zero writes.
    _set_lease_state(database, state="released")

    result = await acknowledge_target(
        database,
        events=events,
        linear=_RecordingLinear(),
        assignments=assignments,
        assignment_id=assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )

    assert result.activated is False
    assert _assignment_row(database, assignment_id) == ("published", None)
    assert _issue_state(database, "INFRA-9") == "queued"
    assert _event_count(database, "issue.started", "INFRA-9") == 0
    pending = assignments.pending_for_session(SESSION_ID)
    assert [row.assignment_id for row in pending] == [assignment_id]


@pytest.mark.asyncio
async def test_a_held_packet_cannot_be_acknowledged_until_released(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """INFRA-297: a published packet under a durable replay hold (a
    known-stale immutable instruction) is refused by the single ACK
    protocol with zero writes; once the hold is released it acknowledges
    exactly as before."""

    _seed_target(database)
    assignment_id = _publish(database, assignments, events, leases, git, repo)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO assignment_replay_holds(assignment_id, project_key, "
            "issue_id, session_id, reason, held_at) VALUES (?, 'demo', 'INFRA-9', "
            "?, 'stale instruction', '2026-09-09T00:00:00+00:00')",
            (assignment_id, SESSION_ID),
        )

    held = await acknowledge_target(
        database,
        events=events,
        linear=_RecordingLinear(),
        assignments=assignments,
        assignment_id=assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )

    assert held.activated is False
    assert _assignment_row(database, assignment_id) == ("published", None)
    assert _issue_state(database, "INFRA-9") == "queued"
    assert _event_count(database, "issue.started", "INFRA-9") == 0

    with database.transaction() as connection:
        connection.execute(
            "UPDATE assignment_replay_holds SET released_at = "
            "'2026-09-09T00:01:00+00:00', release_reason = 'superseded' "
            "WHERE assignment_id = ?",
            (assignment_id,),
        )
    released = await acknowledge_target(
        database,
        events=events,
        linear=_RecordingLinear(),
        assignments=assignments,
        assignment_id=assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )
    assert released.activated is True
    assert _issue_state(database, "INFRA-9") == "in_development"


@pytest.mark.asyncio
async def test_retry_after_recovery_activates_exactly_once(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """Packet 1: once the transient failure clears, the SAME retryable
    confirmation activates -- once, and is only then consumed."""

    _seed_target(database)
    assignment_id = _publish(database, assignments, events, leases, git, repo)
    _set_lease_state(database, state="released")
    linear = _RecordingLinear()

    first = await acknowledge_target(
        database,
        events=events,
        linear=linear,
        assignments=assignments,
        assignment_id=assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )
    _set_lease_state(database, state="active")
    second = await acknowledge_target(
        database,
        events=events,
        linear=linear,
        assignments=assignments,
        assignment_id=assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )

    assert first.activated is False
    assert second.activated is True
    assert second.issue_id == "INFRA-9"
    assert _issue_state(database, "INFRA-9") == "in_development"
    assert _event_count(database, "issue.started", "INFRA-9") == 1
    state, acknowledged_at = _assignment_row(database, assignment_id)
    assert state == "acknowledged"
    assert acknowledged_at is not None
    assert _assignment_count(database) == 1
    assert assignments.pending_for_session(SESSION_ID) == ()


@pytest.mark.asyncio
async def test_target_issue_then_ack_leaves_an_active_development_claim(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """INFRA-222: the ``target-issue`` / ``target-issue-ack`` pair opens
    (at publish) and confirms (at ACK) the SAME durable development
    work claim -- separate from whatever state the delivery packet
    itself ends up in."""

    _seed_target(database)
    assignment_id = _publish(database, assignments, events, leases, git, repo)

    claims = WorkClaims(database, events=events)
    published_claim = claims.current_for_cell(CELL_ID, role="development")
    assert published_claim is not None
    assert published_claim.issue_id == "INFRA-9"
    assert published_claim.state == "active"

    result = await acknowledge_target(
        database,
        events=events,
        linear=_RecordingLinear(),
        assignments=assignments,
        assignment_id=assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )

    assert result.activated is True
    acknowledged_claim = claims.current_for_cell(CELL_ID, role="development")
    assert acknowledged_claim is not None
    assert acknowledged_claim.claim_id == published_claim.claim_id
    assert acknowledged_claim.state == "active"
    assert _assignment_row(database, assignment_id)[0] == "acknowledged"


@pytest.mark.asyncio
async def test_duplicate_confirmation_after_success_has_no_second_effect(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """Packet 1: the consumed confirmation can never activate twice --
    the duplicate refuses without even entering activation."""

    _seed_target(database)
    assignment_id = _publish(database, assignments, events, leases, git, repo)
    linear = _RecordingLinear()

    first = await acknowledge_target(
        database,
        events=events,
        linear=linear,
        assignments=assignments,
        assignment_id=assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )
    after_success = (
        _admitted_snapshot(database),
        _cell_touch(database),
        _assignment_row(database, assignment_id),
    )
    duplicate = await acknowledge_target(
        database,
        events=events,
        linear=linear,
        assignments=assignments,
        assignment_id=assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )

    assert first.activated is True
    assert duplicate.activated is False
    assert _event_count(database, "issue.started", "INFRA-9") == 1
    assert _assignment_count(database) == 1
    assert linear.projected == ["INFRA-9"]
    assert (
        _admitted_snapshot(database),
        _cell_touch(database),
        _assignment_row(database, assignment_id),
    ) == after_success


@pytest.mark.asyncio
async def test_requeued_issue_gets_a_new_linear_projection_effect(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """A completed prior run must not suppress the next run's Linear state.

    INFRA-192 was started once in August, returned to Todo, and started
    again in September.  The old per-issue effect id made the second
    projection look completed before it ran.  Each assignment is the
    durable identity of one activation, so the two runs need two effect
    ids while retries of either run remain idempotent.

    INFRA-294: ``compose_issue_target``'s epoch is scoped to the exact
    (issue_id, session_id) pair, and it can never be recomposed once
    acknowledged for that exact session (an unchanged cell/package/lease
    is returned as the same idempotent epoch; anything else is refused
    as "already ... consumed ... cannot be recomposed" -- see
    ``test_ack_refuses_a_package_bearing_packet_with_no_lease_with_zero_writes``'s
    neighbourhood for the no-lease shape of that same guard). So the
    second September run is modelled the way it actually happens in
    production: the cell's worker has rotated to a NEW session by the
    time the issue is requeued -- the same rotation the packet-1 tests
    above exercise -- not a second compose against the same session."""

    _seed_target(database)
    linear = _RecordingLinear()

    first_assignment = _publish(database, assignments, events, leases, git, repo)
    first = await acknowledge_target(
        database,
        events=events,
        linear=linear,
        assignments=assignments,
        assignment_id=first_assignment,
        session_id=SESSION_ID,
        slot_limit=6,
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'queued' WHERE issue_id = ?",
            ("INFRA-9",),
        )
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired', retired_at = ? "
            "WHERE cell_id = ? AND state = 'active'",
            (NOW.isoformat(), CELL_ID),
        )
    _rotate_cell(database, session_id=OTHER_SESSION_ID)
    _seed_binding(database, session_id=OTHER_SESSION_ID, generation=2)
    second_result = _compose(
        database,
        assignments,
        events,
        leases,
        git,
        repo,
        session_id=OTHER_SESSION_ID,
    )
    second_assignment = second_result.assignment.assignment_id
    second = await acknowledge_target(
        database,
        events=events,
        linear=linear,
        assignments=assignments,
        assignment_id=second_assignment,
        session_id=OTHER_SESSION_ID,
        slot_limit=6,
    )

    assert first.activated is True
    assert second.activated is True
    assert first_assignment != second_assignment
    assert linear.effect_ids == [
        f"linear:INFRA-9:in-development:{first_assignment}",
        f"linear:INFRA-9:in-development:{second_assignment}",
    ]
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM external_effects WHERE target = 'INFRA-9'"
        )
        == 2
    )


@pytest.mark.asyncio
async def test_exact_confirmation_activates_once(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """Packet 4: the happy path itself. One exact, session-bound
    confirmation advances the issue and journals its projection exactly
    once -- the positive control the failure-mode tests are measured
    against."""

    _seed_target(database)
    assignment_id = _publish(database, assignments, events, leases, git, repo)
    linear = _RecordingLinear()

    result = await acknowledge_target(
        database,
        events=events,
        linear=linear,
        assignments=assignments,
        assignment_id=assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )

    assert result.activated is True
    assert _admitted_snapshot(database)[0][1] == "in_development"
    assert _event_count(database, "issue.started", "INFRA-9") == 1
    assert linear.projected == ["INFRA-9"]
    assert _assignment_row(database, assignment_id)[0] == "acknowledged"


@pytest.mark.asyncio
async def test_wrong_confirmation_changes_nothing(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """Packet 4: a confirmation that is not the exact bound one leaves
    the world byte-identical -- no activation, no projection, no
    consumed packet -- so the real confirmation stays retryable."""

    _seed_target(database)
    assignment_id = _publish(database, assignments, events, leases, git, repo)
    linear = _RecordingLinear()
    before = (
        _admitted_snapshot(database),
        _cell_touch(database),
        _assignment_row(database, assignment_id),
    )

    wrong_session = await acknowledge_target(
        database,
        events=events,
        linear=linear,
        assignments=assignments,
        assignment_id=assignment_id,
        session_id=OTHER_SESSION_ID,
        slot_limit=6,
    )
    unknown_packet = await acknowledge_target(
        database,
        events=events,
        linear=linear,
        assignments=assignments,
        assignment_id="assignment-that-does-not-exist",
        session_id=SESSION_ID,
        slot_limit=6,
    )

    assert wrong_session.activated is False
    assert unknown_packet.activated is False
    assert linear.projected == []
    assert _event_count(database, "issue.started", "INFRA-9") == 0
    assert (
        _admitted_snapshot(database),
        _cell_touch(database),
        _assignment_row(database, assignment_id),
    ) == before

    # The exact confirmation still works afterwards: nothing was consumed.
    recovered = await acknowledge_target(
        database,
        events=events,
        linear=linear,
        assignments=assignments,
        assignment_id=assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )
    assert recovered.activated is True


# ---------------------------------------------------------------------------
# Sol correction 9944530c packet 2 -- the canonical development-lane bound.
# ---------------------------------------------------------------------------


def _seed_occupying(database: Database, count: int) -> None:
    """``count`` OTHER issues each holding a CURRENT Builder attempt.

    INFRA-358: an ``admitted_issues`` row in ``in_development`` or
    ``review`` no longer occupies a Builder execution slot by itself --
    ``development_lane_saturated`` counts current attempts. Each issue
    therefore gets the development ``work_claims`` row the activation /
    targeting transaction opens, which IS the reservation. The states
    still alternate, and the ``review`` half proves a handed-off issue
    is pulled back into execution only by an unresolved returned
    correction, which is what these rows carry.
    """

    claims = WorkClaims(database, events=EventStore(database))
    for index in range(count):
        issue_id = f"INFRA-OCC-{index}"
        reviewing = bool(index % 2)
        _seed_admitted(
            database,
            issue_id=issue_id,
            state="review" if reviewing else "in_development",
        )
        with database.transaction() as connection:
            claims.open_in(
                connection,
                project_key="demo",
                issue_id=issue_id,
                cell_id=f"cell-occ-{index}",
                role="development",
            )
            if reviewing:
                connection.execute(
                    "INSERT INTO lead_corrections("
                    "correction_id, project_key, issue_id, source, "
                    "repository, branch, pr_number, reviewed_sha, "
                    "packets_json, state, created_at) VALUES "
                    "(?, 'demo', ?, 'codex_review', 'j-paterson/demo', ?, "
                    "?, ?, '[]', 'pending', ?)",
                    (
                        f"corr-{index}",
                        issue_id,
                        f"feature/{issue_id.lower()}",
                        9000 + index,
                        "a" * 40,
                        NOW.isoformat(),
                    ),
                )


def test_safe_lanes_below_the_canonical_limit_permit_targeting(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """Packet 2: the canonical model allows up to
    MAX_DEVELOPMENT_ISSUE_LANES concurrent issue lanes, so existing
    active issues below that bound must NOT refuse a new target."""

    _seed_occupying(database, MAX_DEVELOPMENT_ISSUE_LANES - 1)
    _seed_target(database)

    result = _compose(database, assignments, events, leases, git, repo)

    assert result.idempotent is False
    assert result.assignment.issue_id == "INFRA-9"
    assert _assignment_count(database) == 1


def test_at_or_past_the_canonical_lane_limit_targeting_still_composes(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """INFRA-359 (operator clarification 2026-09-16) supersedes the
    INFRA-358 capacity guard this test used to require: issue
    targeting no longer holds or checks a worker slot AT ALL --
    ``_prove_development_target``'s ``development_lane_saturated``
    re-proof is REMOVED. Even AT (or past) ``MAX_DEVELOPMENT_ISSUE_
    LANES`` worth of ``work_claims``-only "occupying" issues (the OLD
    counted entity, never a live worker), a fresh target still
    composes -- what actually gates a worker is the LATER, separate
    ``SubagentPackets.reserve`` launch, never targeting/ACK."""

    _seed_occupying(database, MAX_DEVELOPMENT_ISSUE_LANES)
    _seed_target(database)

    result = _compose(database, assignments, events, leases, git, repo)

    assert result.idempotent is False
    assert result.assignment.issue_id == "INFRA-9"
    assert _assignment_count(database) == 1


# ---------------------------------------------------------------------------
# Sol correction 9944530c packet 3 -- exact named development cell.
# ---------------------------------------------------------------------------


def test_named_development_cell_is_selected_regardless_of_row_order(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """Packet 3: the named development cell is found by an exact
    cell_id + lane_role + active-state query, not by whichever project
    row the database happens to return first."""

    _seed_admitted(database, issue_id="INFRA-9")
    # Both of these are inserted BEFORE the named development cell, so
    # an unordered "any active cell for this project" select returns one
    # of them first: a terminal harness-run row, then the live HARNESS
    # lane cell that legitimately coexists with the development lane.
    _seed_cell(
        database,
        cell_id="cell-failed",
        session_id=OTHER_SESSION_ID,
        profile_alias="max-failed",
        state="failed",
        lease=False,
    )
    _seed_cell(
        database,
        cell_id="cell-harness",
        session_id=OTHER_SESSION_ID,
        profile_alias="max-harness",
        state="active",
        lane_role=HARNESS_LANE,
    )
    _seed_cell(database)
    _seed_binding(database)

    result = _compose(database, assignments, events, leases, git, repo)

    assert result.assignment.cell_id == CELL_ID
    assert result.assignment.profile_alias == "max-c"
    assert result.assignment.session_id == SESSION_ID


def test_harness_cell_is_never_an_eligible_target(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """Packet 3: naming the harness lane's own cell must refuse -- the
    lane_role predicate is in the query, not a post-hoc comparison."""

    _seed_admitted(database, issue_id="INFRA-9")
    _seed_cell(
        database,
        cell_id="cell-harness",
        session_id=OTHER_SESSION_ID,
        profile_alias="max-harness",
        state="active",
        lane_role=HARNESS_LANE,
    )
    _seed_binding(database, cell_id="cell-harness", session_id=OTHER_SESSION_ID)

    with pytest.raises(IssueTargetingRefused):
        _compose(
            database,
            assignments,
            events,
            leases,
            git,
            repo,
            cell_id="cell-harness",
            session_id=OTHER_SESSION_ID,
        )

    assert _assignment_count(database) == 0


# ---------------------------------------------------------------------------
# Sol correction 25689ebd packet 1 -- the activation transaction re-proves
# the CELL's own current identity, not merely the assignment row.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_rotated_cell_identity_refuses_activation_and_stays_retryable(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """Packet 1: the cell rotates to another session on another profile
    between publication and the ACK. The stale session can neither
    activate nor consume its packet -- and the packet stays retryable.

    The profile lease the packet named is deliberately left ACTIVE, so
    the pre-existing lease predicate cannot catch this: only re-proving
    the cell's CURRENT ``session_id``/``profile_alias`` can."""

    _seed_target(database)
    assignment_id = _publish(database, assignments, events, leases, git, repo)
    linear = _RecordingLinear()
    _rotate_cell(database, session_id=OTHER_SESSION_ID, profile_alias="max-rotated")
    before = _admitted_snapshot(database)

    stale = await acknowledge_target(
        database,
        events=events,
        linear=linear,
        assignments=assignments,
        assignment_id=assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )

    assert stale.activated is False
    assert _admitted_snapshot(database) == before
    assert _issue_state(database, "INFRA-9") == "queued"
    assert _event_count(database, "issue.started", "INFRA-9") == 0
    assert _effect_count(database, "INFRA-9") == 0
    assert linear.projected == []
    # Nor was the confirmation consumed: it is still published, still
    # pending for its session, and no ACK was ever journaled.
    assert _assignment_row(database, assignment_id) == ("published", None)
    assert _event_count(database, "assignment.acknowledged", assignment_id) == 0
    pending = assignments.pending_for_session(SESSION_ID)
    assert [row.assignment_id for row in pending] == [assignment_id]

    # The cell's NEW session cannot consume the stale session's packet
    # either -- the packet is bound to the session that was named.
    rotated = await acknowledge_target(
        database,
        events=events,
        linear=linear,
        assignments=assignments,
        assignment_id=assignment_id,
        session_id=OTHER_SESSION_ID,
        slot_limit=6,
    )

    assert rotated.activated is False
    assert _assignment_row(database, assignment_id) == ("published", None)
    assert _issue_state(database, "INFRA-9") == "queued"
    assert _event_count(database, "issue.started", "INFRA-9") == 0


@pytest.mark.asyncio
async def test_cell_rotated_out_of_the_development_lane_refuses_activation(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """Packet 1: the development lane is part of the cell's identity.
    A cell moved to the harness lane after publication is no longer the
    cell the packet named, and its packet activates nothing."""

    _seed_target(database)
    assignment_id = _publish(database, assignments, events, leases, git, repo)
    linear = _RecordingLinear()
    _rotate_cell(database, lane_role=HARNESS_LANE)
    before = _admitted_snapshot(database)

    result = await acknowledge_target(
        database,
        events=events,
        linear=linear,
        assignments=assignments,
        assignment_id=assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )

    assert result.activated is False
    assert _admitted_snapshot(database) == before
    assert _event_count(database, "issue.started", "INFRA-9") == 0
    assert _effect_count(database, "INFRA-9") == 0
    assert linear.projected == []
    assert _assignment_row(database, assignment_id) == ("published", None)


@pytest.mark.asyncio
async def test_cell_rotated_to_another_project_refuses_activation(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """Packet 1: so is the project. A cell that now belongs to a
    different project is not the cell the packet named."""

    _seed_target(database)
    assignment_id = _publish(database, assignments, events, leases, git, repo)
    linear = _RecordingLinear()
    _rotate_cell(database, project_key="other")
    before = _admitted_snapshot(database)

    result = await acknowledge_target(
        database,
        events=events,
        linear=linear,
        assignments=assignments,
        assignment_id=assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )

    assert result.activated is False
    assert _admitted_snapshot(database) == before
    assert _event_count(database, "issue.started", "INFRA-9") == 0
    assert _assignment_row(database, assignment_id) == ("published", None)


# ---------------------------------------------------------------------------
# Sol correction 25689ebd packet 2 -- the confirmation is consumed INSIDE
# the canonical activation transaction: both commit, or neither does.
# ---------------------------------------------------------------------------


class _Crash(RuntimeError):
    """A process death at the exact ACK/activation boundary."""


class _SupersedingAssignments(LeadAssignments):
    """Models a supersession landing in the window between activation's
    eligibility checks and the ACK compare-and-swap.

    It supersedes the packet immediately before whichever consume
    primitive the production code uses, so the CAS that follows finds
    no ``published`` row and fails."""

    def __init__(self, database: Database, *, events: EventStore) -> None:
        super().__init__(database, events=events, now=lambda: NOW)
        self.db = database

    @staticmethod
    def _supersede(connection: object, assignment_id: str) -> None:
        connection.execute(  # type: ignore[attr-defined]
            "UPDATE lead_assignments SET state = 'superseded' WHERE assignment_id = ?",
            (assignment_id,),
        )

    def acknowledge_in(
        self, connection: object, assignment_id: str, *, session_id: str
    ) -> bool:
        self._supersede(connection, assignment_id)
        return super().acknowledge_in(connection, assignment_id, session_id=session_id)

    def acknowledge(self, assignment_id: str, *, session_id: str) -> bool:
        # The same race for any ordering that consumes in a SECOND
        # transaction after activation has already committed.
        with self.db.transaction() as connection:
            self._supersede(connection, assignment_id)
        return super().acknowledge(assignment_id, session_id=session_id)


class _ObservingAssignments(LeadAssignments):
    """Records, at the moment the confirmation is consumed, both what
    the consuming connection can see and what a SEPARATE connection --
    i.e. the committed database -- can see.

    That pair is the atomicity proof. If the consume runs inside the
    activation transaction, the consuming connection already sees the
    staged transition while the outside observer still sees ``queued``,
    because nothing has committed yet. If the consume runs in a second
    transaction after activation committed, the outside observer sees
    ``in_development`` -- the very window a supersession can exploit."""

    def __init__(self, database: Database, *, events: EventStore) -> None:
        super().__init__(database, events=events, now=lambda: NOW)
        self.db = database
        self.observed: list[tuple[str, str]] = []

    def _outside_view(self, issue_id: str) -> str:
        """The committed issue state, read on its own connection."""

        observer = sqlite3.connect(self.db.path, timeout=1.0)
        try:
            row = observer.execute(
                "SELECT state FROM admitted_issues WHERE issue_id = ?",
                (issue_id,),
            ).fetchone()
        finally:
            observer.close()
        return str(row[0])

    def acknowledge_in(
        self, connection: object, assignment_id: str, *, session_id: str
    ) -> bool:
        row = connection.execute(  # type: ignore[attr-defined]
            "SELECT packet.issue_id AS issue_id, issues.state AS state "
            "FROM lead_assignments packet "
            "JOIN admitted_issues issues ON issues.issue_id = packet.issue_id "
            "WHERE packet.assignment_id = ?",
            (assignment_id,),
        ).fetchone()
        self.observed.append(
            (str(row["state"]), self._outside_view(str(row["issue_id"])))
        )
        return super().acknowledge_in(connection, assignment_id, session_id=session_id)


class _CrashingAssignments(LeadAssignments):
    """Dies at the ACK boundary while ``armed``, having consumed."""

    def __init__(self, database: Database, *, events: EventStore) -> None:
        super().__init__(database, events=events, now=lambda: NOW)
        self.armed = True

    def acknowledge_in(
        self, connection: object, assignment_id: str, *, session_id: str
    ) -> bool:
        consumed = super().acknowledge_in(
            connection, assignment_id, session_id=session_id
        )
        if self.armed:
            raise _Crash("process died at the ACK boundary")
        return consumed

    def acknowledge(self, assignment_id: str, *, session_id: str) -> bool:
        consumed = super().acknowledge(assignment_id, session_id=session_id)
        if self.armed:
            raise _Crash("process died at the ACK boundary")
        return consumed


@pytest.mark.asyncio
async def test_supersession_racing_the_ack_commits_neither_half(
    database: Database,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """Packet 2: a supersession that lands after every eligibility check
    but before the ACK CAS must leave NEITHER half durable -- not an
    activated issue whose confirmation was never consumed."""

    racing = _SupersedingAssignments(database, events=events)
    _seed_target(database)
    assignment_id = _publish(database, racing, events, leases, git, repo)
    linear = _RecordingLinear()
    before = _admitted_snapshot(database)

    result = await acknowledge_target(
        database,
        events=events,
        linear=linear,
        assignments=racing,
        assignment_id=assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )

    assert result.activated is False
    # Neither the activation...
    assert _admitted_snapshot(database) == before
    assert _issue_state(database, "INFRA-9") == "queued"
    assert _event_count(database, "issue.started", "INFRA-9") == 0
    assert _effect_count(database, "INFRA-9") == 0
    assert linear.projected == []
    # ...nor the consume -- and the racing supersession rolled back with
    # them, so the exact packet is still published and still retryable.
    assert _assignment_row(database, assignment_id) == ("published", None)
    assert _consumed_count(database) == 0
    assert _event_count(database, "assignment.acknowledged", assignment_id) == 0


@pytest.mark.asyncio
async def test_confirmation_is_consumed_inside_the_activation_transaction(
    database: Database,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """Packet 2, the positive half of the same guarantee: when the ACK
    CAS runs, the issue transition is already staged on that very
    connection and NOT yet visible to any other connection -- consume
    and activation are one commit, not two."""

    observing = _ObservingAssignments(database, events=events)
    _seed_target(database)
    assignment_id = _publish(database, observing, events, leases, git, repo)
    linear = _RecordingLinear()

    result = await acknowledge_target(
        database,
        events=events,
        linear=linear,
        assignments=observing,
        assignment_id=assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )

    assert result.activated is True
    assert observing.observed == [("in_development", "queued")]
    assert _issue_state(database, "INFRA-9") == "in_development"
    assert _assignment_row(database, assignment_id)[0] == "acknowledged"
    assert _event_count(database, "issue.started", "INFRA-9") == 1
    assert _event_count(database, "assignment.acknowledged", assignment_id) == 1


@pytest.mark.asyncio
async def test_retry_across_the_crash_boundary_activates_exactly_once(
    database: Database,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """Packet 2: a crash at the ACK boundary leaves NOTHING durable, and
    the retry produces exactly one ``issue.started``, one projection
    effect, and one consumed assignment."""

    crashing = _CrashingAssignments(database, events=events)
    _seed_target(database)
    assignment_id = _publish(database, crashing, events, leases, git, repo)
    linear = _RecordingLinear()
    before = _admitted_snapshot(database)

    with pytest.raises(_Crash):
        await acknowledge_target(
            database,
            events=events,
            linear=linear,
            assignments=crashing,
            assignment_id=assignment_id,
            session_id=SESSION_ID,
            slot_limit=6,
        )

    # The crash took the whole transaction with it: no half-transition.
    assert _admitted_snapshot(database) == before
    assert _issue_state(database, "INFRA-9") == "queued"
    assert _event_count(database, "issue.started", "INFRA-9") == 0
    assert _effect_count(database, "INFRA-9") == 0
    assert _assignment_row(database, assignment_id) == ("published", None)
    assert _consumed_count(database) == 0

    crashing.armed = False
    retry = await acknowledge_target(
        database,
        events=events,
        linear=linear,
        assignments=crashing,
        assignment_id=assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )
    duplicate = await acknowledge_target(
        database,
        events=events,
        linear=linear,
        assignments=crashing,
        assignment_id=assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )

    assert retry.activated is True
    assert duplicate.activated is False
    assert _issue_state(database, "INFRA-9") == "in_development"
    assert _event_count(database, "issue.started", "INFRA-9") == 1
    assert _effect_count(database, "INFRA-9") == 1
    assert _consumed_count(database) == 1
    assert _assignment_count(database) == 1
    assert _event_count(database, "assignment.acknowledged", assignment_id) == 1
    assert linear.projected == ["INFRA-9"]


# ---------------------------------------------------------------------------
# INFRA-294 -- a queued/blocked issue's packet may only transition on a
# packet naming its exact worktree lease.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ack_refuses_a_package_bearing_packet_with_no_lease_with_zero_writes(
    database: Database, assignments: LeadAssignments, events: EventStore
) -> None:
    """A packet published directly through ``LeadAssignments.publish_in``
    with a package but no ``worktree_lease_id`` -- the legacy, lease-
    less shape ``compose_issue_target`` exists to replace -- must never
    activate a queued issue. The refusal writes nothing and leaves the
    packet published and retryable."""

    _seed_admitted(database, issue_id="INFRA-9")
    _seed_cell(database)
    with database.transaction() as connection:
        published = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id="INFRA-9",
            cell_id=CELL_ID,
            session_id=SESSION_ID,
            profile_alias="max-c",
            instruction_id="instr-INFRA-9",
            queue_transition="queued->in_development",
            package_hash=PACKAGE,
            instruction_body="a lease-less packet",
        )
    assert published is not None
    assert published.worktree_lease_id is None
    linear = _RecordingLinear()
    writes_before = _write_counts(database)

    result = await acknowledge_target(
        database,
        events=events,
        linear=linear,
        assignments=assignments,
        assignment_id=published.assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )

    assert result.activated is False
    assert _issue_state(database, "INFRA-9") == "queued"
    assert _assignment_row(database, published.assignment_id) == ("published", None)
    assert linear.projected == []
    assert _write_counts(database) == writes_before


# ---------------------------------------------------------------------------
# INFRA-215 -- a harness-bound lead receiving one admitted, dependency-ready
# project follow-up through a durable, lane-preserving transition.
# ---------------------------------------------------------------------------

HARNESS_CELL_ID = "cell-harness-bound"


def _seed_harness_cell(
    database: Database,
    *,
    cell_id: str = HARNESS_CELL_ID,
    project_key: str = "demo",
    session_id: str = SESSION_ID,
    profile_alias: str = "max-harness",
    state: str = "active",
    lease: bool = True,
) -> None:
    _seed_cell(
        database,
        cell_id=cell_id,
        project_key=project_key,
        session_id=session_id,
        profile_alias=profile_alias,
        state=state,
        lane_role=HARNESS_LANE,
        lease=lease,
    )


def test_harness_lead_receives_one_admitted_followup_lane_preserving(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    roles: DesiredTopology,
) -> None:
    """A harness cell durably bound to its primary (INFRA-198-shaped)
    assignment can receive exactly one admitted, dependency-ready
    project issue as a follow-up -- without a second seat, without
    touching ``project_cells``, and without disturbing the cell's
    session/profile binding."""

    _seed_harness_cell(database)
    _seed_admitted(database, issue_id="INFRA-205")
    cells_before = _project_cells_count(database)

    result = target_harness_followup(
        database,
        assignments=assignments,
        events=events,
        issue_id="INFRA-205",
        project_key="demo",
        cell_id=HARNESS_CELL_ID,
        session_id=SESSION_ID,
        instruction="pick up INFRA-205 as a harness follow-up",
        known_projects={"demo"},
        roles=roles,
        assignment_kind=HARNESS_VALIDATION,
        slot_limit=6,
    )

    assert result.idempotent is False
    assert result.assignment.issue_id == "INFRA-205"
    assert result.assignment.cell_id == HARNESS_CELL_ID
    assert result.assignment.session_id == SESSION_ID
    assert result.assignment.profile_alias == "max-harness"
    assert result.assignment.state == "published"
    assert _assignment_count(database) == 1
    assert _project_cells_count(database) == cells_before
    assert _issue_state(database, "INFRA-205") == "in_development"
    assert _event_count(database, "issue.targeted", "INFRA-205") == 1
    # The harness cell's own binding is untouched -- same session, same
    # profile, still the lane it was.
    row = database.execute(
        "SELECT session_id, profile_alias, lane_role FROM project_cells "
        "WHERE cell_id = ?",
        (HARNESS_CELL_ID,),
    ).fetchone()
    assert str(row["session_id"]) == SESSION_ID
    assert str(row["profile_alias"]) == "max-harness"
    assert str(row["lane_role"]) == HARNESS_LANE
    # INFRA-222: the follow-up's harness work claim opens in the same
    # transaction as the packet publish and the issue's transition.
    claim = WorkClaims(database, events=events).current_for_cell(
        HARNESS_CELL_ID, role="harness"
    )
    assert claim is not None
    assert claim.issue_id == "INFRA-205"
    assert claim.state == "active"


def test_harness_followup_persists_the_same_instruction_body_as_the_event(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    roles: DesiredTopology,
) -> None:
    """INFRA-252: same guarantee as the development lane's
    ``target_issue`` -- the durable row's ``instruction_body`` equals
    the ``instruction`` argument and the journaled
    ``operator_instruction``."""

    _seed_harness_cell(database)
    _seed_admitted(database, issue_id="INFRA-205")

    result = target_harness_followup(
        database,
        assignments=assignments,
        events=events,
        issue_id="INFRA-205",
        project_key="demo",
        cell_id=HARNESS_CELL_ID,
        session_id=SESSION_ID,
        instruction="pick up INFRA-205 as a harness follow-up",
        known_projects={"demo"},
        roles=roles,
        assignment_kind=HARNESS_VALIDATION,
        slot_limit=6,
    )

    assert result.assignment.instruction_body == (
        "pick up INFRA-205 as a harness follow-up"
    )
    payload = _event_payload(
        database, "issue_targeting.instruction", result.assignment.assignment_id
    )
    assert payload["operator_instruction"] == result.assignment.instruction_body
    stored = assignments.get(result.assignment.assignment_id)
    assert stored.instruction_body == result.assignment.instruction_body
    # INFRA-327 (Sol correction C04): a harness follow-up is itself an
    # agent lead action -- operator-looking free text is never
    # classified "human" from its shape; with no override it reads
    # "unknown".
    assert stored.instruction_provenance == "unknown"


def test_harness_followup_with_an_automatic_dispatch_body_records_generated(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    roles: DesiredTopology,
) -> None:
    """INFRA-327: the deterministic automatic-dispatch body records
    ``generated`` through the harness lane too."""

    _seed_harness_cell(database)
    _seed_admitted(database, issue_id="INFRA-205")

    result = target_harness_followup(
        database,
        assignments=assignments,
        events=events,
        issue_id="INFRA-205",
        project_key="demo",
        cell_id=HARNESS_CELL_ID,
        session_id=SESSION_ID,
        instruction=(AUTOMATIC_INSTRUCTION_PREFIX + "INFRA-205 (project demo, chat-1)"),
        known_projects={"demo"},
        roles=roles,
        assignment_kind=HARNESS_VALIDATION,
        slot_limit=6,
    )

    stored = assignments.get(result.assignment.assignment_id)
    assert stored.instruction_provenance == "generated"


def test_harness_followup_explicit_unknown_wins_over_automatic_body(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    roles: DesiredTopology,
) -> None:
    """INFRA-327: an explicit ``instruction_provenance="unknown"`` is
    trusted verbatim through the harness lane too, even over a body
    that would otherwise classify ``generated``."""

    _seed_harness_cell(database)
    _seed_admitted(database, issue_id="INFRA-205")

    result = target_harness_followup(
        database,
        assignments=assignments,
        events=events,
        issue_id="INFRA-205",
        project_key="demo",
        cell_id=HARNESS_CELL_ID,
        session_id=SESSION_ID,
        instruction=(AUTOMATIC_INSTRUCTION_PREFIX + "INFRA-205 (project demo, chat-1)"),
        known_projects={"demo"},
        roles=roles,
        assignment_kind=HARNESS_VALIDATION,
        instruction_provenance="unknown",
        slot_limit=6,
    )

    stored = assignments.get(result.assignment.assignment_id)
    assert stored.instruction_provenance == "unknown"


def test_harness_followup_explicit_human_raises_before_any_write(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    roles: DesiredTopology,
) -> None:
    """INFRA-327 (Sol correction C04): a harness follow-up is itself an
    agent lead action -- a caller asserting ``human`` provenance is
    refused outright, with zero durable writes."""

    _seed_harness_cell(database)
    _seed_admitted(database, issue_id="INFRA-205")

    with pytest.raises(ValueError, match="never records human provenance"):
        target_harness_followup(
            database,
            assignments=assignments,
            events=events,
            issue_id="INFRA-205",
            project_key="demo",
            cell_id=HARNESS_CELL_ID,
            session_id=SESSION_ID,
            instruction="pick up INFRA-205 as a harness follow-up",
            known_projects={"demo"},
            roles=roles,
            assignment_kind=HARNESS_VALIDATION,
            instruction_provenance="human",
            slot_limit=6,
        )

    assert _issue_state(database, "INFRA-205") == "queued"
    assert _assignment_count(database) == 0
    assert _work_claims_count(database) == 0
    assert _event_count(database, "issue.targeted", "INFRA-205") == 0
    assert _event_count(database, "issue_targeting.instruction", "INFRA-205") == 0


def test_harness_followup_provenance_is_readable_after_reopen(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    roles: DesiredTopology,
) -> None:
    """The classified provenance is durable, not an in-memory artifact
    of the composing connection: it reads back identically through a
    fresh ``Database.open`` on the same path."""

    _seed_harness_cell(database)
    _seed_admitted(database, issue_id="INFRA-205")

    result = target_harness_followup(
        database,
        assignments=assignments,
        events=events,
        issue_id="INFRA-205",
        project_key="demo",
        cell_id=HARNESS_CELL_ID,
        session_id=SESSION_ID,
        instruction=(AUTOMATIC_INSTRUCTION_PREFIX + "INFRA-205 (project demo, chat-1)"),
        known_projects={"demo"},
        roles=roles,
        assignment_kind=HARNESS_VALIDATION,
        slot_limit=6,
    )

    reopened = Database.open(database.path)
    try:
        row = reopened.execute(
            "SELECT instruction_provenance FROM lead_assignments "
            "WHERE assignment_id = ?",
            (result.assignment.assignment_id,),
        ).fetchone()
        assert str(row["instruction_provenance"]) == "generated"
    finally:
        reopened.close()


def test_harness_followup_refuses_terminal_linear_status_with_zero_writes(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    roles: DesiredTopology,
) -> None:
    """INFRA-230 on the harness-followup path: the Linear-closed check
    runs before ANY local predicate, including the admission-state
    check -- so it refuses closed even for a row sitting in the
    INFRA-184/200 ``review`` shape, which ``target_harness_followup``
    would otherwise refuse for an entirely different reason. Zero
    writes either way; the local row is left exactly as it was."""

    _seed_harness_cell(database)
    _seed_admitted(database, issue_id="INFRA-205", state="review")
    before_touch = _admitted_state_and_touch(database, "INFRA-205")
    linear = _FakeLinearReads(status="Done")

    with pytest.raises(IssueTargetingRefused, match="Done"):
        target_harness_followup(
            database,
            assignments=assignments,
            events=events,
            issue_id="INFRA-205",
            project_key="demo",
            cell_id=HARNESS_CELL_ID,
            session_id=SESSION_ID,
            instruction="pick up INFRA-205 as a harness follow-up",
            known_projects={"demo"},
            linear_reads=linear,
            roles=roles,
            assignment_kind=HARNESS_VALIDATION,
            slot_limit=6,
        )

    assert linear.calls == ["INFRA-205"]
    assert _assignment_count(database) == 0
    assert _admitted_state_and_touch(database, "INFRA-205") == before_touch
    assert _issue_state(database, "INFRA-205") == "review"


def test_second_followup_refused_while_one_is_live(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    roles: DesiredTopology,
) -> None:
    """Exactly one follow-up at a time: a second explicit target while
    the first is still live (published/acknowledged) refuses closed."""

    _seed_harness_cell(database)
    _seed_admitted(database, issue_id="INFRA-205")
    _seed_admitted(database, issue_id="INFRA-206")

    first = target_harness_followup(
        database,
        assignments=assignments,
        events=events,
        issue_id="INFRA-205",
        project_key="demo",
        cell_id=HARNESS_CELL_ID,
        session_id=SESSION_ID,
        instruction="pick up INFRA-205",
        known_projects={"demo"},
        roles=roles,
        assignment_kind=HARNESS_VALIDATION,
        slot_limit=6,
    )
    assert first.assignment.issue_id == "INFRA-205"

    with pytest.raises(IssueTargetingRefused):
        target_harness_followup(
            database,
            assignments=assignments,
            events=events,
            issue_id="INFRA-206",
            project_key="demo",
            cell_id=HARNESS_CELL_ID,
            session_id=SESSION_ID,
            instruction="pick up INFRA-206 too",
            known_projects={"demo"},
            roles=roles,
            assignment_kind=HARNESS_VALIDATION,
            slot_limit=6,
        )

    assert _assignment_count(database) == 1
    assert _issue_state(database, "INFRA-206") == "queued"
    assert _issue_state(database, "INFRA-205") == "in_development"


def test_followup_refuses_not_ready_or_cross_project_or_pending_decision(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    roles: DesiredTopology,
) -> None:
    """Three independent predicate misses, each a fail-closed refusal
    with zero durable writes: dependency not ready, the issue admitted
    for a different project, and a pending operator decision.

    INFRA-280 correction 042423cd: "not dependency-ready" is proven
    with a genuine unmet ``work_edges`` prerequisite, never the
    persisted ``dependency_ready`` column (set here to its normal
    ready default and left untouched) -- the graph is the sole
    readiness authority for this predicate too."""

    from hermes_orchestrator.project_work_graph import WorkGraphStore, issue_node_id

    _seed_harness_cell(database)

    # Not dependency-ready: a real, unmet issue-to-issue prerequisite.
    _seed_admitted(database, issue_id="INFRA-300")
    _seed_admitted(
        database, issue_id="INFRA-300-PREREQ", state="in_development"
    )
    WorkGraphStore(
        database, events=events, now=lambda: datetime.now(UTC)
    ).upsert_edge(
        from_node=issue_node_id("INFRA-300-PREREQ"),
        to_node=issue_node_id("INFRA-300"),
        project_key="demo",
    )
    with pytest.raises(IssueTargetingRefused):
        target_harness_followup(
            database,
            assignments=assignments,
            events=events,
            issue_id="INFRA-300",
            project_key="demo",
            cell_id=HARNESS_CELL_ID,
            session_id=SESSION_ID,
            instruction="not ready",
            known_projects={"demo"},
            roles=roles,
            assignment_kind=HARNESS_VALIDATION,
            slot_limit=6,
        )
    assert _issue_state(database, "INFRA-300") == "queued"
    assert _assignment_count(database) == 0

    # Admitted for a different project than the harness cell's own.
    _seed_admitted(database, issue_id="INFRA-301", project_key="other")
    with pytest.raises(IssueTargetingRefused):
        target_harness_followup(
            database,
            assignments=assignments,
            events=events,
            issue_id="INFRA-301",
            project_key="demo",
            cell_id=HARNESS_CELL_ID,
            session_id=SESSION_ID,
            instruction="cross project",
            known_projects={"demo", "other"},
            roles=roles,
            assignment_kind=HARNESS_VALIDATION,
            slot_limit=6,
        )
    assert _issue_state(database, "INFRA-301") == "queued"
    assert _assignment_count(database) == 0

    # A pending operator decision blocks the follow-up exactly as it
    # blocks development-lane targeting.
    _seed_admitted(database, issue_id="INFRA-302")
    _seed_pending_decision(database, issue_id="INFRA-302")
    with pytest.raises(IssueTargetingRefused):
        target_harness_followup(
            database,
            assignments=assignments,
            events=events,
            issue_id="INFRA-302",
            project_key="demo",
            cell_id=HARNESS_CELL_ID,
            session_id=SESSION_ID,
            instruction="pending decision",
            known_projects={"demo"},
            roles=roles,
            assignment_kind=HARNESS_VALIDATION,
            slot_limit=6,
        )
    assert _issue_state(database, "INFRA-302") == "queued"
    assert _assignment_count(database) == 0


def test_followup_refuses_dead_or_development_cell_through_harness_path(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    roles: DesiredTopology,
) -> None:
    """The harness follow-up path requires the exact named cell to be a
    LIVE HARNESS-lane cell -- a development-lane cell of the same id
    (impossible in practice, but the predicate must still be a query
    filter) or a dead harness cell must both refuse."""

    _seed_admitted(database, issue_id="INFRA-205")

    # A development-lane cell is never an eligible harness target, even
    # by the same cell_id/session_id.
    _seed_cell(
        database,
        cell_id=HARNESS_CELL_ID,
        session_id=SESSION_ID,
        profile_alias="max-c",
        state="active",
        lane_role=DEVELOPMENT_LANE,
    )
    with pytest.raises(IssueTargetingRefused):
        target_harness_followup(
            database,
            assignments=assignments,
            events=events,
            issue_id="INFRA-205",
            project_key="demo",
            cell_id=HARNESS_CELL_ID,
            session_id=SESSION_ID,
            instruction="wrong lane",
            known_projects={"demo"},
            roles=roles,
            assignment_kind=HARNESS_VALIDATION,
            slot_limit=6,
        )
    assert _assignment_count(database) == 0
    assert _issue_state(database, "INFRA-205") == "queued"

    # A dead (failed) harness cell is not live either.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET lane_role = ?, state = 'failed' "
            "WHERE cell_id = ?",
            (HARNESS_LANE, HARNESS_CELL_ID),
        )
    with pytest.raises(IssueTargetingRefused):
        target_harness_followup(
            database,
            assignments=assignments,
            events=events,
            issue_id="INFRA-205",
            project_key="demo",
            cell_id=HARNESS_CELL_ID,
            session_id=SESSION_ID,
            instruction="dead cell",
            known_projects={"demo"},
            roles=roles,
            assignment_kind=HARNESS_VALIDATION,
            slot_limit=6,
        )
    assert _assignment_count(database) == 0
    assert _issue_state(database, "INFRA-205") == "queued"


# ---------------------------------------------------------------------
# INFRA-270: harness-lane role packages must be refused a product-
# implementation follow-up they were never authorized for.
# ---------------------------------------------------------------------


class _ForbiddenLinearReads:
    """A ``LinearReadPort`` double that fails the test if it is ever
    called -- proves the assignment-kind gate precedes the Linear read
    entirely, not merely the transaction (INFRA-270)."""

    def get_issue(self, issue_id: str) -> object:  # pragma: no cover
        raise AssertionError(
            f"linear_reads.get_issue({issue_id!r}) must never be called "
            "when the assignment-kind gate refuses first"
        )


def test_harness_followup_refuses_product_implementation_before_any_mutation(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    roles: DesiredTopology,
) -> None:
    """The harness cell's role package (``harness-lead-v1``) authorizes
    only ``harness_validation`` work. Calling with the default kind
    (``product_implementation``) must refuse BEFORE the Linear read and
    BEFORE any transaction -- zero writes, and the forbidden reads
    double proves ``get_issue`` was never even called."""

    _seed_harness_cell(database)
    _seed_admitted(database, issue_id="INFRA-205")
    before_admitted = _admitted_state_and_touch(database, "INFRA-205")

    with pytest.raises(IssueTargetingRefused, match="assignment_kind_not_authorized"):
        target_harness_followup(
            database,
            assignments=assignments,
            events=events,
            issue_id="INFRA-205",
            project_key="demo",
            cell_id=HARNESS_CELL_ID,
            session_id=SESSION_ID,
            instruction="pick up INFRA-205 as a harness follow-up",
            known_projects={"demo"},
            roles=roles,
            linear_reads=_ForbiddenLinearReads(),
            slot_limit=6,
        )

    assert _admitted_state_and_touch(database, "INFRA-205") == before_admitted
    assert _issue_state(database, "INFRA-205") == "queued"
    assert _assignment_count(database) == 0
    assert _work_claims_count(database) == 0
    assert _event_count(database, "issue.targeted", "INFRA-205") == 0
    assert _event_count(database, "issue_targeting.instruction", "INFRA-205") == 0


def test_harness_followup_publishes_a_harness_validation_kind(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    roles: DesiredTopology,
) -> None:
    """The exact same setup, with the authorized kind named explicitly,
    succeeds -- the durable row and the ``issue.targeted`` payload both
    carry ``harness_validation``."""

    _seed_harness_cell(database)
    _seed_admitted(database, issue_id="INFRA-205")

    result = target_harness_followup(
        database,
        assignments=assignments,
        events=events,
        issue_id="INFRA-205",
        project_key="demo",
        cell_id=HARNESS_CELL_ID,
        session_id=SESSION_ID,
        instruction="pick up INFRA-205 as a harness follow-up",
        known_projects={"demo"},
        roles=roles,
        assignment_kind=HARNESS_VALIDATION,
        slot_limit=6,
    )

    assert result.assignment.assignment_kind == HARNESS_VALIDATION
    row = database.execute(
        "SELECT assignment_kind FROM lead_assignments WHERE assignment_id = ?",
        (result.assignment.assignment_id,),
    ).fetchone()
    assert str(row["assignment_kind"]) == HARNESS_VALIDATION
    payload = _event_payload(database, "issue.targeted", "INFRA-205")
    assert payload["assignment_kind"] == HARNESS_VALIDATION


def test_harness_followup_refuses_an_unknown_kind(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    roles: DesiredTopology,
) -> None:
    _seed_harness_cell(database)
    _seed_admitted(database, issue_id="INFRA-205")

    with pytest.raises(IssueTargetingRefused):
        target_harness_followup(
            database,
            assignments=assignments,
            events=events,
            issue_id="INFRA-205",
            project_key="demo",
            cell_id=HARNESS_CELL_ID,
            session_id=SESSION_ID,
            instruction="pick up INFRA-205 as a harness follow-up",
            known_projects={"demo"},
            roles=roles,
            assignment_kind="not_a_real_kind",
            slot_limit=6,
        )

    assert _issue_state(database, "INFRA-205") == "queued"
    assert _assignment_count(database) == 0
    assert _work_claims_count(database) == 0
    assert _event_count(database, "issue.targeted", "INFRA-205") == 0


# ---------------------------------------------------------------------------
# INFRA-367 -- the composed target's missing-producing-claim repair: the
# exact 1ALL-3356/3357 shape (admission, graph binding, and an active
# Fable worktree lease published with no producing ``work_claim`` at all)
# self-heals inside the SAME "existing session" composition
# (``compose_issue_target``/``compose_issue_target_in``) a normal
# ``target-issue --lane development`` re-admission already calls, rather
# than refusing an otherwise-live, package/lease/generation-complete
# target forever.
# ---------------------------------------------------------------------------


def _seed_missing_claim_target(
    database: Database,
    assignments: LeadAssignments,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
    *,
    issue_id: str = "INFRA-9",
    project_key: str = "demo",
    cell_id: str = CELL_ID,
    session_id: str = SESSION_ID,
    issue_state: str = "in_development",
    acknowledge: bool = True,
    lease_writer_role: str = "fable",
) -> tuple[str, str]:
    """The exact live 1ALL-3356/3357 shape: an admitted issue, its
    graph-bound live development cell/binding, and an active worktree
    lease, published through the SAME ``LeadAssignments.publish_in``
    ``compose_issue_target_in``'s own fresh-compose branch calls --
    package hash, worktree lease id and seat generation all set -- but
    with NO ``work_claims`` row ever opened for it. ``compose_issue_
    target_in``'s own fresh-compose branch always opens the claim
    before it publishes (INFRA-294); this reproduces the legacy/
    external-write shape that gap left behind, exactly the one
    ``LiveAttributionSource.implementer_seat`` could never resolve.
    Returns ``(lease_id, assignment_id)``.
    """

    _seed_target(
        database,
        issue_id=issue_id,
        project_key=project_key,
        state=issue_state,
        cell_id=cell_id,
        session_id=session_id,
    )
    branch = f"feature/{issue_id.lower()}"
    path = dedicated_issue_path(repo, issue_id)
    path.mkdir(parents=True, exist_ok=True)
    git.registered.append(str(path.resolve()))
    git.branches[str(path.resolve())] = branch
    lease = leases.register(
        WorktreeLeaseInput(
            project_key=project_key,
            issue_id=issue_id,
            repo_path=str(repo),
            path=str(path),
            branch=branch,
            remote="origin",
        )
    )
    if lease_writer_role == "sol":
        leases.transfer_writer(
            lease.lease_id,
            expected_writer_role="fable",
            expected_writer_ref=None,
            to_writer_role="sol",
            to_writer_ref="thr_legacy:1",
            observed_head="d" * 40,
            tree_clean=True,
            submitted_candidate_sha="d" * 40,
        )

    with database.transaction() as connection:
        published = assignments.publish_in(
            connection,
            project_key=project_key,
            issue_id=issue_id,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias="max-c",
            instruction_id=f"instr-{issue_id}",
            queue_transition="queued->in_development",
            package_hash=PACKAGE,
            instruction_body=f"work on {issue_id}",
            worktree_lease_id=lease.lease_id,
            seat_generation=1,
        )
    assert published is not None
    assignment_id = published.assignment_id
    if acknowledge:
        with database.transaction() as connection:
            ok = assignments.acknowledge_in(
                connection, assignment_id, session_id=session_id
            )
        assert ok is True
    return lease.lease_id, assignment_id


def _attribution_source(database: Database, tmp_path: Path) -> LiveAttributionSource:
    settings = Settings(
        repo_root=tmp_path,
        state_dir=tmp_path / "state",
        projects={},
        policy=PolicyConfig(
            throughput=ThroughputPolicy.model_validate({}),
            experiments={},
        ),
    )
    return LiveAttributionSource(database, settings)


def test_missing_producing_claim_is_repaired_and_attribution_resolves(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
    tmp_path: Path,
) -> None:
    """The reachable 1ALL-3356/3357 shape: already ``acknowledged`` and
    ``in_development`` -- Fable is already running the lane -- but no
    producing claim was ever opened. A re-admission of this exact
    existing session (``compose_issue_target``, the same composition
    ``target-issue --lane development`` calls) must open exactly one
    producing claim bound to the right cell/session, and
    ``LiveAttributionSource.implementer_seat`` -- driven over the SAME
    database, exactly as ``merge_flow`` wires it -- must then resolve
    (INFRA-367 test 1 and test 6: the production-path provenance
    resolver)."""

    _, assignment_id = _seed_missing_claim_target(
        database, assignments, leases, git, repo
    )
    assert _work_claims_count(database) == 0

    result = _compose(database, assignments, events, leases, git, repo)

    assert result.idempotent is False
    assert result.assignment.assignment_id == assignment_id
    assert _work_claims_count(database) == 1
    claim_row = database.execute(
        "SELECT project_key, issue_id, cell_id, role, state FROM work_claims "
        "WHERE claim_id = ?",
        (result.claim_id,),
    ).fetchone()
    assert claim_row is not None
    assert claim_row["project_key"] == "demo"
    assert claim_row["issue_id"] == "INFRA-9"
    assert claim_row["cell_id"] == CELL_ID
    assert claim_row["role"] == DEVELOPMENT_LANE
    assert claim_row["state"] == "active"
    # No fresh assignment packet was published or superseded -- the
    # existing epoch is exactly what was returned.
    assert _assignment_count(database) == 1

    binding = WorkerBindings(database, events=events).active_for_cell(CELL_ID)
    assert binding is not None
    source = _attribution_source(database, tmp_path)
    assert source.implementer_seat("demo", "INFRA-9") == (
        CELL_ID,
        binding.generation,
    )


@pytest.mark.asyncio
async def test_missing_producing_claim_refuses_a_published_not_yet_acked_target(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """Pre-submission critique (f6e375e): a still-``published``,
    not-yet-acknowledged composed target for an issue still admitted,
    with no producing claim, must REFUSE rather than be repaired --
    opening a claim here without also writing this row's own
    ``work_claim_id`` (outside this module's claimed surface) would
    leave a live claim the row never records, so the next ACK would
    refuse "names no work claim" forever: a half-bound lane strictly
    worse than the prior honest refusal. Zero writes on refusal, and
    ``acknowledge_target`` (the real successor entry point) behaves
    exactly as it did before this diff -- it still refuses the same
    "names no work claim" reason, never a different one introduced by
    this change."""

    _, assignment_id = _seed_missing_claim_target(
        database,
        assignments,
        leases,
        git,
        repo,
        issue_state="queued",
        acknowledge=False,
    )
    assert _work_claims_count(database) == 0
    writes_before = _write_counts(database)

    with pytest.raises(
        IssueTargetingRefused, match="producing_claim_link_unsupported"
    ):
        _compose(database, assignments, events, leases, git, repo)

    assert _write_counts(database) == writes_before
    assert _work_claims_count(database) == 0

    result = await acknowledge_target(
        database,
        events=events,
        linear=_RecordingLinear(),
        assignments=assignments,
        assignment_id=assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )

    assert result.activated is False
    assert _write_counts(database) == writes_before
    assert _work_claims_count(database) == 0
    assert _assignment_row(database, assignment_id)[0] == "published"


def test_missing_producing_claim_refuses_the_same_scope_replay_disjunct(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """The INFRA-343 same-scope-repair replay disjunct (a still-
    ``published`` packet for an issue already ``in_development``) is
    ALSO a ``published`` shape, not an ``acknowledged`` one -- the same
    ``producing_claim_link_unsupported`` refusal applies, with zero
    writes, rather than the repair opening an orphaned claim there."""

    _seed_missing_claim_target(
        database,
        assignments,
        leases,
        git,
        repo,
        issue_state="in_development",
        acknowledge=False,
    )
    assert _work_claims_count(database) == 0
    writes_before = _write_counts(database)

    with pytest.raises(
        IssueTargetingRefused, match="producing_claim_link_unsupported"
    ):
        _compose(database, assignments, events, leases, git, repo)

    assert _write_counts(database) == writes_before
    assert _work_claims_count(database) == 0


def test_missing_producing_claim_repair_replays_with_zero_writes(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    _seed_missing_claim_target(database, assignments, leases, git, repo)

    first = _compose(database, assignments, events, leases, git, repo)
    assert first.idempotent is False

    writes_before = _write_counts(database)

    replay = _compose(database, assignments, events, leases, git, repo)

    assert replay.idempotent is True
    assert replay.claim_id == first.claim_id
    assert _write_counts(database) == writes_before


def test_missing_producing_claim_repair_rolls_back_with_nothing_durable(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """A crash between the claim open and the composing transaction's
    own commit must leave NOTHING durable -- the claim open is inside
    the SAME ``BEGIN IMMEDIATE`` as the rest of the composition, not a
    side commit of its own."""

    _, assignment_id = _seed_missing_claim_target(
        database, assignments, leases, git, repo
    )
    work_claims = WorkClaims(database, events=events)
    lane_branch = "feature/infra-9"

    class _Boom(RuntimeError):
        pass

    with pytest.raises(_Boom), database.transaction() as connection:
        compose_issue_target_in(
            connection,
            events=events,
            assignments=assignments,
            leases=leases,
            git=git,
            issue_id="INFRA-9",
            project_key="demo",
            cell_id=CELL_ID,
            session_id=SESSION_ID,
            instruction="focus on INFRA-9",
            repo_path=repo,
            lane_branch=lane_branch,
            pre_lease=None,
            work_claims=work_claims,
            slot_limit=6,
        )
        raise _Boom("simulated crash after the claim open")

    assert _work_claims_count(database) == 0
    state, _ = _assignment_row(database, assignment_id)
    assert state == "acknowledged"
    row = database.execute(
        "SELECT work_claim_id FROM lead_assignments WHERE assignment_id = ?",
        (assignment_id,),
    ).fetchone()
    assert row["work_claim_id"] is None


def test_missing_producing_claim_repair_two_connections_race_to_one_claim(
    tmp_path: Path, repo: Path
) -> None:
    """Two real connections composing the SAME existing session
    concurrently must open exactly one claim and never duplicate the
    assignment -- ``BEGIN IMMEDIATE`` serializes the racing writers and
    ``WorkClaims.open_in``'s unique-key SELECT-then-insert (backed by
    the ``work_claims_active`` partial unique index) makes the loser's
    call a zero-write adoption of the winner's claim."""

    database_path = tmp_path / "state.db"
    setup_database = Database.open(database_path)
    try:
        setup_events = EventStore(setup_database)
        setup_assignments = LeadAssignments(setup_database, events=setup_events)
        setup_leases = WorktreeLeases(setup_database, setup_events)
        setup_git = _FakeGit()
        _seed_missing_claim_target(
            setup_database, setup_assignments, setup_leases, setup_git, repo
        )
    finally:
        setup_database.close()

    barrier = Barrier(2)
    lease_path = dedicated_issue_path(repo, "INFRA-9")
    lease_branch = "feature/infra-9"

    def compose_once() -> None:
        database = Database.open(database_path)
        try:
            events = EventStore(database)
            assignments = LeadAssignments(database, events=events)
            leases = WorktreeLeases(database, events)
            git = _FakeGit()
            # The dedicated checkout was already materialized by the
            # setup connection above; each thread's own git double must
            # see it as a registered worktree on the right branch too,
            # exactly as a fresh process reconnecting to the real repo
            # would find it on disk.
            git.registered.append(str(lease_path.resolve()))
            git.branches[str(lease_path.resolve())] = lease_branch
            barrier.wait(timeout=5)
            compose_issue_target(
                database,
                events=events,
                assignments=assignments,
                leases=leases,
                git=git,
                issue_id="INFRA-9",
                project_key="demo",
                cell_id=CELL_ID,
                session_id=SESSION_ID,
                instruction="focus on INFRA-9",
                known_projects=frozenset({"demo"}),
                repo_path=repo,
                slot_limit=6,
            )
        finally:
            database.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(lambda _: compose_once(), range(2)))

    verify = Database.open(database_path)
    try:
        assert _work_claims_count(verify) == 1
        assert _assignment_count(verify) == 1
        claim_row = verify.execute(
            "SELECT cell_id, role, state FROM work_claims"
        ).fetchone()
        assert claim_row["cell_id"] == CELL_ID
        assert claim_row["role"] == DEVELOPMENT_LANE
        assert claim_row["state"] == "active"
    finally:
        verify.close()


def test_missing_producing_claim_repair_refuses_a_sol_owned_lease(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    _seed_missing_claim_target(
        database, assignments, leases, git, repo, lease_writer_role="sol"
    )
    writes_before = _write_counts(database)

    with pytest.raises(IssueTargetingRefused, match="not fable"):
        _compose(database, assignments, events, leases, git, repo)

    assert _write_counts(database) == writes_before


def test_missing_producing_claim_repair_refuses_a_foreign_producing_claim(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """A producing claim already open for the SAME issue on a
    DIFFERENT cell -- the genuine reassigned-target shape -- must never
    be silently duplicated or reinterpreted; the repair refuses closed
    with a typed reason and zero writes.

    ``project_cells`` allows at most one ACTIVE development-lane cell
    per project (``one_active_cell_per_project_lane``), so the
    "foreign" cell here is simply not one -- exactly the shape a
    retired/rotated-away cell id or a cross-project data error would
    leave in ``work_claims`` with no live ``project_cells`` row of its
    own; ``WorkClaims.open_in`` never requires one."""

    _seed_missing_claim_target(database, assignments, leases, git, repo)
    other_cell = "cell-other"
    work_claims = WorkClaims(database, events=events)
    work_claims.open(
        project_key="demo",
        issue_id="INFRA-9",
        cell_id=other_cell,
        role=DEVELOPMENT_LANE,
    )
    writes_before = _write_counts(database)

    with pytest.raises(IssueTargetingRefused, match="producing_claim_foreign"):
        _compose(database, assignments, events, leases, git, repo)

    assert _write_counts(database) == writes_before
    assert _work_claims_count(database) == 1


def test_missing_producing_claim_repair_refuses_a_role_conflicting_claim(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """An active HARNESS producing claim already open for this exact
    issue on THIS SAME cell is still an ambiguous producer set for
    ``LiveAttributionSource.implementer_seat`` -- opening a second,
    development-role claim alongside it would leave the issue with TWO
    active producing claims, never resolving. Refuse closed instead."""

    _seed_missing_claim_target(database, assignments, leases, git, repo)
    work_claims = WorkClaims(database, events=events)
    work_claims.open(
        project_key="demo",
        issue_id="INFRA-9",
        cell_id=CELL_ID,
        role=HARNESS_LANE,
    )
    writes_before = _write_counts(database)

    with pytest.raises(
        IssueTargetingRefused, match="producing_claim_role_conflict"
    ):
        _compose(database, assignments, events, leases, git, repo)

    assert _write_counts(database) == writes_before
    assert _work_claims_count(database) == 1


def test_missing_producing_claim_repair_refuses_a_same_cell_child_lane_claim(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
) -> None:
    """Merger correction 680eb37e: an active SAME-CELL development
    claim with a non-empty ``child_lane`` is a producer
    ``LiveAttributionSource.implementer_seat`` already counts (it never
    filters by ``child_lane``), but is NOT the root claim
    (``child_lane == ''``) this repair ever adopts. Before the fix,
    this exact row's ``cell_id`` matched, its ``role`` was
    ``development``, and there was exactly one of it -- passing the
    foreign/role-conflict/ambiguous guards untouched -- so
    ``WorkClaims.open_in`` (whose key includes ``child_lane``) opened a
    SECOND active development claim (``child_lane == ''``) for the same
    issue/cell, leaving TWO active producing claims and
    ``implementer_seat`` permanently unresolvable. It must now refuse
    with a typed, zero-write reason instead: one unchanged claim, one
    unchanged assignment, no new event."""

    _seed_missing_claim_target(database, assignments, leases, git, repo)
    work_claims = WorkClaims(database, events=events)
    work_claims.open(
        project_key="demo",
        issue_id="INFRA-9",
        cell_id=CELL_ID,
        role=DEVELOPMENT_LANE,
        child_lane="sub-agent-1",
    )
    writes_before = _write_counts(database)
    claims_before = database.execute(
        "SELECT claim_id, state, child_lane FROM work_claims ORDER BY claim_id"
    ).fetchall()
    assignment_before = database.execute(
        "SELECT * FROM lead_assignments"
    ).fetchall()

    with pytest.raises(
        IssueTargetingRefused, match="producing_claim_child_lane_conflict"
    ):
        _compose(database, assignments, events, leases, git, repo)

    assert _write_counts(database) == writes_before
    assert _work_claims_count(database) == 1
    claims_after = database.execute(
        "SELECT claim_id, state, child_lane FROM work_claims ORDER BY claim_id"
    ).fetchall()
    assert [tuple(row) for row in claims_after] == [
        tuple(row) for row in claims_before
    ]
    assignment_after = database.execute("SELECT * FROM lead_assignments").fetchall()
    assert len(assignment_after) == 1
    assert [tuple(row) for row in assignment_after] == [
        tuple(row) for row in assignment_before
    ]


@pytest.mark.asyncio
async def test_missing_producing_claim_repair_captures_provenance_across_reopen(
    tmp_path: Path, repo: Path
) -> None:
    """Acceptance-required production-path regression (Merger
    correction 680eb37e): ``implementer_seat`` resolving in-process
    against the same open connection is not itself proof the repair
    works for a real successor submission. This drives the ACTUAL
    ``CandidateEmitter``/candidate-submission machinery, wired with
    ``LiveAttributionSource`` and ``RolePackageStore`` exactly as
    production wires them, across a genuine close/reopen process
    boundary, and proves TWO things together:

    1. Before the repair, an EARLIER candidate submission captures
       only PARTIAL provenance -- no producing claim exists yet --
       exactly the live 1ALL-3356/3357 defect.
    2. After the repair -- performed through ``compose_issue_target``,
       the real ``target-issue --lane development`` entry point -- a
       REAL SUCCESSOR candidate submission, through a brand-new
       connection opened after the first is closed, captures COMPLETE
       provenance naming the exact repaired cell/generation/package,
       delivers its wake exactly once, and the EARLIER candidate's own
       partial provenance row (and its append-only capture-attempt
       row) are BYTE-FOR-BYTE unchanged -- a repair is never a rewrite
       of history."""

    database_path = tmp_path / "state.db"
    database = Database.open(database_path)
    events = EventStore(database)
    assignments = LeadAssignments(database, events=events, now=lambda: NOW)
    leases = WorktreeLeases(database, events, now=lambda: NOW)
    git = _FakeGit()

    _seed_missing_claim_target(database, assignments, leases, git, repo)
    assert _work_claims_count(database) == 0

    provenance_store = RolePackageStore(database)
    merger_snapshot = resolve_snapshot(
        RolePackageSource(
            package_id="merger-v1",
            role="merger",
            instructions="review the work",
            required_skills=(),
            optional_skills=(),
            goal="review it",
            policy={},
            binding={},
        )
    )
    provenance_store.bind("thr_sol", 1, merger_snapshot)

    def _context(_project_key: str) -> AttributionContext:
        return AttributionContext(
            software_revision="a1b2c3d",
            policy={"max_slices": 6},
            experiment_id="exp-1",
            variant_id="variant-a",
        )

    project_config = {
        "demo": ProjectConfig(
            linear_team="infrastructure",
            repo_path=repo,
            integration_branch="main",
            github_repo="j-paterson/demo",
        )
    }
    manifest_root = tmp_path / "manifests"
    manifest_root.mkdir()
    deliverer = FakeDeliverer()
    partial_head = EMISSION_HEAD

    # --- Step 1: BEFORE the repair, an earlier candidate submission
    # captures only PARTIAL provenance -- the live defect.
    source_before = _attribution_source(database, tmp_path)
    emitter_before = CandidateEmitter(
        projects=project_config,
        git=clean_git(head=partial_head, branch="feature/infra-9"),
        manifest_root=manifest_root,
        delivery=deliverer,
        now=lambda: EMISSION_NOW,
        provenance_store=provenance_store,
        implementer_seat=source_before.implementer_seat,
        reviewer_ref=lambda project_key: "thr_sol:1",
        attribution_context=_context,
    )
    partial_result = await emitter_before.emit(
        "demo", "INFRA-9", verification=(("pytest", "ok"),)
    )
    # The live consequence of the missing producing claim: emission's
    # own boundary blocks delivery outright when implementer provenance
    # cannot be captured complete (``implementer_provenance_blocker_in``,
    # ``require_row=True``) -- the wake is never admitted at all, not
    # merely captured with a hole in it.
    assert partial_result.delivery.delivered is False
    assert partial_result.delivery.reason == "provenance_partial"

    partial_row = provenance_store.provenance(partial_head, "demo", "INFRA-9")
    assert partial_row is not None
    assert partial_row.capture_state != "captured"
    assert partial_row.implementer_seat_id is None
    assert partial_row.implementer_generation is None
    assert partial_row.implementer_package_hash is None
    partial_attempts_before = provenance_store.attempts(
        partial_head, "demo", "INFRA-9"
    )
    assert len(partial_attempts_before) == 1

    # --- Step 2: perform the repair through the real "existing
    # session" entry point.
    repaired = _compose(database, assignments, events, leases, git, repo)
    assert repaired.idempotent is False
    claim_id = repaired.claim_id

    # --- Step 3: a genuine fresh-process boundary -- close this
    # connection entirely and open a brand-new one, exactly what a
    # real successor candidate-submission process does.
    database.close()
    reopened = Database.open(database_path)
    try:
        claim_row = reopened.execute(
            "SELECT state, cell_id, role, child_lane FROM work_claims "
            "WHERE claim_id = ?",
            (claim_id,),
        ).fetchone()
        assert claim_row is not None
        assert claim_row["state"] == "active"
        assert claim_row["cell_id"] == CELL_ID
        assert claim_row["role"] == DEVELOPMENT_LANE
        assert claim_row["child_lane"] == ""

        reopened_provenance_store = RolePackageStore(reopened)
        source_after = _attribution_source(reopened, tmp_path)
        complete_head = "2" * 40
        emitter_after = CandidateEmitter(
            projects=project_config,
            git=clean_git(head=complete_head, branch="feature/infra-9"),
            manifest_root=manifest_root,
            delivery=deliverer,
            now=lambda: EMISSION_NOW,
            provenance_store=reopened_provenance_store,
            implementer_seat=source_after.implementer_seat,
            reviewer_ref=lambda project_key: "thr_sol:1",
            attribution_context=_context,
        )

        complete_result = await emitter_after.emit(
            "demo", "INFRA-9", verification=(("pytest", "ok"),)
        )
        assert complete_result.delivery.delivered is True

        complete_row = reopened_provenance_store.provenance(
            complete_head, "demo", "INFRA-9"
        )
        assert complete_row is not None
        assert complete_row.capture_state == "captured"
        assert complete_row.implementer_seat_id == CELL_ID
        assert complete_row.implementer_generation == 1
        assert complete_row.implementer_package_hash == PACKAGE
        assert complete_row.merger_thread_id == "thr_sol"
        assert complete_row.merger_generation == 1
        assert complete_row.merger_package_hash == merger_snapshot.content_hash
        assert complete_row.software_revision == "a1b2c3d"
        assert complete_row.policy_hash == policy_hash({"max_slices": 6})
        assert complete_row.experiment_id == "exp-1"
        assert complete_row.variant_id == "variant-a"

        # --- Step 4: the wake was admitted/delivered exactly once,
        # for THIS successor submission -- the earlier partial one was
        # blocked outright (Step 1) and never reached delivery at all.
        assert len(deliverer.events) == 1
        delivered_project_key, delivered_event = deliverer.events[0]
        assert delivered_project_key == "demo"
        assert delivered_event.issue_id == "INFRA-9"
        assert delivered_event.candidate_sha == complete_head

        # --- Step 5: the EARLIER candidate's own partial provenance
        # row, and its append-only capture-attempt row, are
        # byte-for-byte unchanged by either the repair or the
        # successor's complete capture -- a repair never rewrites
        # history.
        partial_row_after = reopened_provenance_store.provenance(
            partial_head, "demo", "INFRA-9"
        )
        assert partial_row_after == partial_row
        partial_attempts_after = reopened_provenance_store.attempts(
            partial_head, "demo", "INFRA-9"
        )
        assert partial_attempts_after == partial_attempts_before
    finally:
        reopened.close()


# --- INFRA-402: informational decisions never hold targeting ---------------

_INFRA_402_GATING_CATEGORIES = [
    None,
    "authority",
    "coordinator_action",
    "response_watchdog_login_expired",
    "response_watchdog_destination_refused",
    "response_watchdog_identity_unverified",
]


def _infra_402_development_run(path: Path, *, category: object) -> dict[str, object]:
    from tests.decision_gate_support import seed_decision, write_shape

    path.mkdir()
    repo = path / "project"
    repo.mkdir()
    value = Database.open(path / "state.db")
    try:
        events = EventStore(value)
        _seed_target(value)
        if category != "absent":
            seed_decision(
                value,
                issue_id="INFRA-9",
                category=category,  # type: ignore[arg-type]
                cell_id=CELL_ID,
                session_id=SESSION_ID,
            )
        result = _compose(
            value,
            LeadAssignments(value, events=events, now=lambda: NOW),
            events,
            WorktreeLeases(value, events, now=lambda: NOW),
            _FakeGit(),
            repo,
        )
        assert result.idempotent is False
        assert result.assignment.issue_id == "INFRA-9"
        assert result.assignment.state == "published"
        return write_shape(value)
    finally:
        value.close()


def test_infra_402_watchdog_uncertain_decision_never_holds_development_targeting(
    tmp_path: Path,
) -> None:
    """Through the real ``compose_issue_target`` entry point (which
    runs ``_prove_development_target`` and then the commit-time
    activation re-check): the informational decision changes nothing
    about what targeting writes."""

    from tests.decision_gate_support import WATCHDOG_UNCERTAIN

    baseline = _infra_402_development_run(tmp_path / "a", category="absent")
    informed = _infra_402_development_run(
        tmp_path / "b", category=WATCHDOG_UNCERTAIN
    )

    assert informed == baseline


@pytest.mark.parametrize("category", _INFRA_402_GATING_CATEGORIES)
def test_infra_402_every_other_pending_decision_still_holds_development_targeting(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: _FakeGit,
    repo: Path,
    category: str | None,
) -> None:
    from tests.decision_gate_support import full_dump, seed_decision

    _seed_target(database)
    seed_decision(
        database,
        issue_id="INFRA-9",
        category=category,
        cell_id=CELL_ID,
        session_id=SESSION_ID,
    )
    before = full_dump(database)

    with pytest.raises(
        IssueTargetingRefused, match="has a pending operator decision"
    ):
        _compose(database, assignments, events, leases, git, repo)

    assert full_dump(database) == before


def _infra_402_followup_run(
    path: Path, roles: DesiredTopology, *, category: object
) -> dict[str, object]:
    from tests.decision_gate_support import seed_decision, write_shape

    path.mkdir()
    value = Database.open(path / "state.db")
    try:
        events = EventStore(value)
        _seed_harness_cell(value)
        _seed_admitted(value, issue_id="INFRA-205")
        if category != "absent":
            seed_decision(
                value,
                issue_id="INFRA-205",
                category=category,  # type: ignore[arg-type]
                cell_id=HARNESS_CELL_ID,
                session_id=SESSION_ID,
            )
        result = target_harness_followup(
            value,
            assignments=LeadAssignments(value, events=events, now=lambda: NOW),
            events=events,
            issue_id="INFRA-205",
            project_key="demo",
            cell_id=HARNESS_CELL_ID,
            session_id=SESSION_ID,
            instruction="pick up INFRA-205 as a harness follow-up",
            known_projects={"demo"},
            roles=roles,
            assignment_kind=HARNESS_VALIDATION,
            slot_limit=6,
        )
        assert result.idempotent is False
        assert result.assignment.state == "published"
        assert _issue_state(value, "INFRA-205") == "in_development"
        return write_shape(value)
    finally:
        value.close()


def test_infra_402_watchdog_uncertain_decision_never_holds_a_harness_followup(
    tmp_path: Path, roles: DesiredTopology
) -> None:
    from tests.decision_gate_support import WATCHDOG_UNCERTAIN

    baseline = _infra_402_followup_run(tmp_path / "a", roles, category="absent")
    informed = _infra_402_followup_run(
        tmp_path / "b", roles, category=WATCHDOG_UNCERTAIN
    )

    assert informed == baseline


@pytest.mark.parametrize("category", _INFRA_402_GATING_CATEGORIES)
def test_infra_402_every_other_pending_decision_still_holds_a_harness_followup(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    roles: DesiredTopology,
    category: str | None,
) -> None:
    from tests.decision_gate_support import full_dump, seed_decision

    _seed_harness_cell(database)
    _seed_admitted(database, issue_id="INFRA-205")
    seed_decision(
        database,
        issue_id="INFRA-205",
        category=category,
        cell_id=HARNESS_CELL_ID,
        session_id=SESSION_ID,
    )
    before = full_dump(database)

    with pytest.raises(
        IssueTargetingRefused, match="has a pending operator decision"
    ):
        target_harness_followup(
            database,
            assignments=assignments,
            events=events,
            issue_id="INFRA-205",
            project_key="demo",
            cell_id=HARNESS_CELL_ID,
            session_id=SESSION_ID,
            instruction="pending decision",
            known_projects={"demo"},
            roles=roles,
            assignment_kind=HARNESS_VALIDATION,
            slot_limit=6,
        )

    assert full_dump(database) == before
