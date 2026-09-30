"""INFRA-294: the composed, replayable target transition
(``issue_targeting.compose_issue_target``) and its regressions --
ACK-before-lease, commit-before-publish replay, concurrent retry, stale
binding/package, and duplicate channel replay."""

from __future__ import annotations

import asyncio
import tempfile
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hermes_orchestrator.channel_hub import ChannelCapabilities, ChannelHub
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.issue_targeting import (
    TARGET_COMPOSED_EVENT,
    ComposedTarget,
    IssueTargetingRefused,
    acknowledge_target,
    compose_issue_target,
)
from hermes_orchestrator.lead_assignments import ASSIGNMENT_READY, LeadAssignments
from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases

NOW = datetime(2026, 9, 8, 12, tzinfo=UTC)
CELL_ID = "cell-demo"
SESSION_ID = "11111111-2222-4333-8444-555555555555"
OTHER_SESSION_ID = "66666666-7777-4888-9999-aaaaaaaaaaaa"
PACKAGE = "de188bf33145fa8f7b33c3c1187c0af6ef444bb8f85eb1eac7292a71cd2ca018"
OTHER_PACKAGE = "65e102ab6fe366a089a6bbca014971a7f7569452d78b4596b234392f9f0c6438"
ISSUE = "INFRA-9"


class _RecordingLinear:
    async def project(self, issue_id: str, target: object, effect_id: str) -> object:
        return object()


class _FakeGit:
    """The worktree primitives ``prepare_issue_worktree`` and
    ``validate_issue_worktree_lease`` need. Registration is kept ON
    DISK (a ``.lane-branch`` marker in the checkout) so that separate
    instances -- like separate git processes -- agree about which
    checkouts exist and on which branch, exactly as real git would."""

    def __init__(self) -> None:
        self.created: list[tuple[Path, str, str]] = []

    def worktree_list(self, repo_path: Path) -> tuple[str, ...]:
        return tuple(
            str(entry.resolve())
            for entry in repo_path.parent.iterdir()
            if entry.is_dir() and (entry / ".lane-branch").exists()
        )

    def branch(self, path: Path) -> str | None:
        marker = path / ".lane-branch"
        return marker.read_text() if marker.exists() else None

    def local_branch_exists(self, repo_path: Path, branch: str) -> bool:
        return False

    def fetch(self, repo_path: Path, remote: str, branch: str) -> None:
        pass

    def worktree_add_new_branch(
        self, repo_path: Path, path: Path, branch: str, start_point: str
    ) -> None:
        self.created.append((path, branch, start_point))
        path.mkdir(parents=True, exist_ok=True)
        (path / ".lane-branch").write_text(branch)

    def worktree_add_branch(self, repo_path: Path, path: Path, branch: str) -> None:
        raise AssertionError("no local branch exists in these tests")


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


def _seed_admitted(database: Database, *, issue_id: str = ISSUE) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO admitted_issues("
            "issue_id, project_key, priority, state, instruction_id, "
            "dependency_ready, overlap_risk, admitted_at, updated_at) "
            "VALUES (?, 'demo', 2, 'queued', ?, 1, 0, ?, ?)",
            (issue_id, f"instr-{issue_id}", NOW.isoformat(), NOW.isoformat()),
        )


def _seed_cell(database: Database, *, session_id: str = SESSION_ID) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells("
            "cell_id, project_key, state, profile_alias, session_id, "
            "lane_role, created_at, updated_at) "
            "VALUES (?, 'demo', 'active', 'max-a', ?, 'development', ?, ?)",
            (CELL_ID, session_id, NOW.isoformat(), NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO profile_leases("
            "profile_alias, project_key, state, lane_role, acquired_at) "
            "VALUES ('max-a', 'demo', 'active', 'development', ?)",
            (NOW.isoformat(),),
        )


def _seed_binding(
    database: Database,
    *,
    session_id: str = SESSION_ID,
    package_hash: str | None = PACKAGE,
    generation: int = 1,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, profile_alias, "
            "state, bound_at) VALUES (?, ?, ?, ?, 'max-a', 'active', ?)",
            (f"binding-{generation}", CELL_ID, generation, session_id,
             NOW.isoformat()),
        )
        if package_hash is not None:
            connection.execute(
                "INSERT OR IGNORE INTO role_package_snapshots("
                "content_hash, package_id, role, canonical_json, created_at) "
                "VALUES (?, 'project-implementer-v1', 'implementer', '{}', ?)",
                (package_hash, NOW.isoformat()),
            )
            connection.execute(
                "INSERT INTO seat_package_bindings("
                "seat_id, generation, content_hash, bound_at) VALUES (?, ?, ?, ?)",
                (CELL_ID, generation, package_hash, NOW.isoformat()),
            )


def _seed_all(database: Database) -> None:
    _seed_admitted(database)
    _seed_cell(database)
    _seed_binding(database)


def _compose(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    git: object,
    repo: Path,
    *,
    session_id: str = SESSION_ID,
    instruction: str = "compose INFRA-9",
) -> ComposedTarget:
    return compose_issue_target(
        database,
        events=events,
        assignments=assignments,
        leases=leases,
        git=git,
        issue_id=ISSUE,
        project_key="demo",
        cell_id=CELL_ID,
        session_id=session_id,
        instruction=instruction,
        known_projects={"demo"},
        repo_path=repo,
        slot_limit=6,
    )


def _count(database: Database, sql: str, *parameters: object) -> int:
    return int(database.scalar(sql, parameters))  # type: ignore[arg-type]


def _counts(database: Database) -> dict[str, int]:
    return {
        "assignments": _count(database, "SELECT COUNT(*) FROM lead_assignments"),
        "leases": _count(
            database, "SELECT COUNT(*) FROM worktree_leases WHERE state != 'reclaimed'"
        ),
        "claims": _count(
            database, "SELECT COUNT(*) FROM work_claims WHERE state = 'active'"
        ),
        "events": _count(database, "SELECT COUNT(*) FROM events"),
    }


def _event_payloads(database: Database, event_type: str) -> list[dict]:
    import json

    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? ORDER BY rowid",
        (event_type,),
    ).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


def test_one_commit_composes_claim_lease_and_package_bearing_assignment(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
) -> None:
    _seed_all(database)
    git = _FakeGit()

    result = _compose(database, assignments, events, leases, git, repo)

    assert result.idempotent is False
    assert result.package_hash == PACKAGE
    assert result.assignment.package_hash == PACKAGE
    assert result.assignment.instruction_body == "compose INFRA-9"
    assert result.assignment.worktree_lease_id == result.lease.lease_id
    assert result.lease.issue_id == ISSUE
    assert result.lease.branch == "feature/infra-9"
    assert result.lease.path == str(repo.parent / "project-issue-INFRA-9")
    assert leases.get(result.lease.lease_id).state == "active"
    assert git.created == [
        (repo.parent / "project-issue-INFRA-9", "feature/infra-9", "origin/main")
    ]
    assert _counts(database)["claims"] == 1
    composed = _event_payloads(database, TARGET_COMPOSED_EVENT)
    assert len(composed) == 1
    assert composed[0]["lease_id"] == result.lease.lease_id
    assert composed[0]["claim_id"] == result.claim_id
    assert composed[0]["package_hash"] == PACKAGE
    assert composed[0]["session_id"] == SESSION_ID
    assert composed[0]["generation"] == 1
    # Publication is not the transition: the issue is still queued until
    # the exact-session ACK consumes the packet.
    assert database.scalar(
        "SELECT state FROM admitted_issues WHERE issue_id = ?", (ISSUE,)
    ) == "queued"


def test_a_failed_lease_registration_rolls_back_claim_and_assignment(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
) -> None:
    """There is no state in which the assignment is durable and its
    lease is not: the whole composition rolls back together."""

    _seed_all(database)
    git = _FakeGit()
    # Another issue already holds a LIVE lease at INFRA-9's derived
    # path, so ``register_in`` hits the unique live-path index.
    leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="INFRA-8",
            repo_path=str(repo),
            path=str(repo.parent / "project-issue-INFRA-9"),
            branch="feature/infra-8",
            remote="origin",
        )
    )
    before = _counts(database)

    with pytest.raises(IssueTargetingRefused, match="could not be registered"):
        _compose(database, assignments, events, leases, git, repo)

    assert _counts(database) == before
    assert _event_payloads(database, TARGET_COMPOSED_EVENT) == []


def test_retry_returns_the_existing_composed_target_with_zero_writes(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
) -> None:
    _seed_all(database)
    git = _FakeGit()
    first = _compose(database, assignments, events, leases, git, repo)
    after_first = _counts(database)

    again = _compose(database, assignments, events, leases, git, repo)

    assert again.idempotent is True
    assert again.assignment.assignment_id == first.assignment.assignment_id
    assert again.lease.lease_id == first.lease.lease_id
    assert again.claim_id == first.claim_id
    assert _counts(database) == after_first
    assert len(git.created) == 1


def test_concurrent_retries_compose_exactly_one_target(
    tmp_path: Path, repo: Path
) -> None:
    """Two callers racing on separate connections serialize on ``BEGIN
    IMMEDIATE``: one composes, the other returns the same target."""

    path = tmp_path / "state.db"
    seed = Database.open(path)
    try:
        _seed_all(seed)
    finally:
        seed.close()
    git = _FakeGit()
    gate = threading.Barrier(2)
    results: list[ComposedTarget] = []
    errors: list[BaseException] = []

    def run() -> None:
        database = Database.open(path)
        try:
            events = EventStore(database)
            gate.wait()
            results.append(
                _compose(
                    database,
                    LeadAssignments(database, events=events, now=lambda: NOW),
                    events,
                    WorktreeLeases(database, events, now=lambda: NOW),
                    git,
                    repo,
                )
            )
        except BaseException as error:  # surfaced below
            errors.append(error)
        finally:
            database.close()

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len(results) == 2
    assert {r.assignment.assignment_id for r in results} == {
        results[0].assignment.assignment_id
    }
    assert {r.lease.lease_id for r in results} == {results[0].lease.lease_id}
    assert sorted(r.idempotent for r in results) == [False, True]
    check = Database.open(path)
    try:
        counts = _counts(check)
    finally:
        check.close()
    assert counts["assignments"] == 1
    assert counts["leases"] == 1
    assert counts["claims"] == 1


def test_a_stale_worker_binding_refuses_with_zero_writes(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
) -> None:
    _seed_admitted(database)
    _seed_cell(database)
    _seed_binding(database, session_id=OTHER_SESSION_ID)
    before = _counts(database)

    with pytest.raises(IssueTargetingRefused, match="stale binding"):
        _compose(database, assignments, events, leases, _FakeGit(), repo)

    assert _counts(database) == before


def test_a_seat_without_a_bound_package_refuses_with_zero_writes(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
) -> None:
    _seed_admitted(database)
    _seed_cell(database)
    _seed_binding(database, package_hash=None)
    before = _counts(database)

    with pytest.raises(IssueTargetingRefused, match="no immutable role package"):
        _compose(database, assignments, events, leases, _FakeGit(), repo)

    assert _counts(database) == before


def test_a_package_less_epoch_is_superseded_never_backfilled(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
) -> None:
    """The INFRA-239 shape: a live ``published`` packet for this exact
    session with ``package_hash = NULL``. The composed target replaces
    it by CAS and never rewrites the historical row's provenance."""

    _seed_all(database)
    with database.transaction() as connection:
        stale = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id=ISSUE,
            cell_id=CELL_ID,
            session_id=SESSION_ID,
            profile_alias="max-a",
            instruction_id=f"instr-{ISSUE}",
            queue_transition="queued->in_development",
            instruction_body="the full body",
        )
    assert stale is not None and stale.package_hash is None

    result = _compose(database, assignments, events, leases, _FakeGit(), repo)

    assert result.idempotent is False
    assert result.superseded_assignment_id == stale.assignment_id
    old = assignments.get(stale.assignment_id)
    assert old.state == "superseded"
    assert old.package_hash is None
    assert old.instruction_body == "the full body"
    assert result.assignment.package_hash == PACKAGE
    assert result.assignment.state == "published"
    assert assignments.pending_for_session(SESSION_ID) == (
        assignments.get(result.assignment.assignment_id),
    )
    superseded = _event_payloads(database, "assignment.superseded")
    assert any("INFRA-294" in str(p.get("reason")) for p in superseded)


def test_a_foreign_package_epoch_is_superseded(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
) -> None:
    _seed_all(database)
    with database.transaction() as connection:
        stale = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id=ISSUE,
            cell_id=CELL_ID,
            session_id=SESSION_ID,
            profile_alias="max-a",
            instruction_id=f"instr-{ISSUE}",
            queue_transition="queued->in_development",
            package_hash=OTHER_PACKAGE,
        )
    assert stale is not None

    result = _compose(database, assignments, events, leases, _FakeGit(), repo)

    assert result.superseded_assignment_id == stale.assignment_id
    assert assignments.get(stale.assignment_id).package_hash == OTHER_PACKAGE
    assert result.assignment.package_hash == PACKAGE


def test_a_package_bearing_epoch_with_no_lease_is_superseded_not_reused(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
) -> None:
    """Migration 0080: ``worktree_lease_id`` NULL means UNKNOWN, never
    "this lease". A published epoch that already carries the seat's
    exact package but was published without its lease -- the legacy
    package-bearing/no-lease shape INFRA-294 exists to replace -- is
    never accepted as already composed: it is superseded, its own row
    left immutable, and a new lease-bound epoch is published."""

    _seed_all(database)
    with database.transaction() as connection:
        legacy = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id=ISSUE,
            cell_id=CELL_ID,
            session_id=SESSION_ID,
            profile_alias="max-a",
            instruction_id=f"instr-{ISSUE}",
            queue_transition="queued->in_development",
            package_hash=PACKAGE,
            instruction_body="legacy body",
        )
    assert legacy is not None
    assert legacy.package_hash == PACKAGE
    assert legacy.worktree_lease_id is None

    result = _compose(database, assignments, events, leases, _FakeGit(), repo)

    assert result.idempotent is False
    assert result.superseded_assignment_id == legacy.assignment_id
    assert result.assignment.assignment_id != legacy.assignment_id
    assert result.assignment.worktree_lease_id == result.lease.lease_id
    assert result.assignment.package_hash == PACKAGE
    old = assignments.get(legacy.assignment_id)
    assert old.state == "superseded"
    assert old.worktree_lease_id is None
    assert old.package_hash == PACKAGE
    assert old.instruction_body == "legacy body"
    assert old.created_at == legacy.created_at
    assert assignments.pending_for_session(SESSION_ID) == (
        assignments.get(result.assignment.assignment_id),
    )
    superseded = _event_payloads(database, "assignment.superseded")
    assert superseded[-1]["reason"].startswith("INFRA-294")
    assert f"lease None -> {result.lease.lease_id!r}" in superseded[-1]["reason"]
    # The retry now matches exactly: same package AND same lease id.
    again = _compose(database, assignments, events, leases, _FakeGit(), repo)
    assert again.idempotent is True
    assert again.assignment.assignment_id == result.assignment.assignment_id


def _set_lease_state(database: Database, lease_id: str, state: str) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET state = ? WHERE lease_id = ?",
            (state, lease_id),
        )


@pytest.mark.asyncio
async def test_a_reclaiming_lease_is_never_a_target_and_never_acked(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
) -> None:
    """Target/reconcile race: a lease already reserved for removal
    (``reclaiming``, i.e. ``claim_cleanup`` landed) is not attachable.
    A retry refuses with zero writes instead of composing a target
    whose checkout cleanup is about to delete, and the exact-session
    ACK refuses too, leaving the packet published and retryable. A
    ``checkpointed`` lease stays attachable."""

    _seed_all(database)
    result = _compose(database, assignments, events, leases, _FakeGit(), repo)
    _set_lease_state(database, result.lease.lease_id, "reclaiming")
    before = _counts(database)

    with pytest.raises(IssueTargetingRefused, match="reclaiming"):
        _compose(database, assignments, events, leases, _FakeGit(), repo)
    assert _counts(database) == before

    refused = await acknowledge_target(
        database,
        events=events,
        linear=_RecordingLinear(),
        assignments=assignments,
        assignment_id=result.assignment.assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )
    assert refused.activated is False
    assert assignments.get(result.assignment.assignment_id).state == "published"
    assert database.scalar(
        "SELECT state FROM admitted_issues WHERE issue_id = ?", (ISSUE,)
    ) == "queued"
    assert _counts(database) == before

    _set_lease_state(database, result.lease.lease_id, "checkpointed")
    again = _compose(database, assignments, events, leases, _FakeGit(), repo)
    assert again.idempotent is True
    assert again.lease.lease_id == result.lease.lease_id
    accepted = await acknowledge_target(
        database,
        events=events,
        linear=_RecordingLinear(),
        assignments=assignments,
        assignment_id=result.assignment.assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )
    assert accepted.activated is True


@pytest.mark.asyncio
async def test_a_requeued_issue_gets_a_fresh_composed_epoch_for_the_same_session(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
) -> None:
    """An acknowledged epoch is the composed target only while its
    transition holds. Once the issue is admitted AGAIN (requeued) the
    same live session gets a FRESH composed epoch: the consumed packet
    is superseded (its own row immutable), never handed back as
    ``idempotent`` -- which would make the requeue unactionable, since
    an acknowledged packet can never be ACKed a second time."""

    _seed_all(database)
    first = _compose(database, assignments, events, leases, _FakeGit(), repo)
    accepted = await acknowledge_target(
        database,
        events=events,
        linear=_RecordingLinear(),
        assignments=assignments,
        assignment_id=first.assignment.assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )
    assert accepted.activated is True
    # Retry while the transition holds: the consumed target is the
    # composed target, zero writes.
    held = _compose(database, assignments, events, leases, _FakeGit(), repo)
    assert held.idempotent is True
    assert held.assignment.assignment_id == first.assignment.assignment_id

    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'queued' WHERE issue_id = ?",
            (ISSUE,),
        )
    second = _compose(database, assignments, events, leases, _FakeGit(), repo)

    assert second.idempotent is False
    assert second.assignment.assignment_id != first.assignment.assignment_id
    assert second.superseded_assignment_id == first.assignment.assignment_id
    assert second.lease.lease_id == first.lease.lease_id
    old = assignments.get(first.assignment.assignment_id)
    assert old.state == "superseded"
    assert old.acknowledged_at is not None
    assert old.package_hash == PACKAGE
    assert old.worktree_lease_id == first.lease.lease_id
    assert assignments.pending_for_session(SESSION_ID) == (
        assignments.get(second.assignment.assignment_id),
    )
    again = await acknowledge_target(
        database,
        events=events,
        linear=_RecordingLinear(),
        assignments=assignments,
        assignment_id=second.assignment.assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )
    assert again.activated is True


@pytest.mark.asyncio
async def test_ack_is_refused_until_the_exact_lease_is_live(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
) -> None:
    """ACK-before-lease: a Builder never consumes an actionable
    assignment whose exact worktree lease is not durable and readable.
    The refused ACK leaves the packet published and retryable."""

    _seed_all(database)
    result = _compose(database, assignments, events, leases, _FakeGit(), repo)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET state = 'reclaimed' WHERE lease_id = ?",
            (result.lease.lease_id,),
        )

    refused = await acknowledge_target(
        database,
        events=events,
        linear=_RecordingLinear(),
        assignments=assignments,
        assignment_id=result.assignment.assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )

    assert refused.activated is False
    assert assignments.get(result.assignment.assignment_id).state == "published"
    assert database.scalar(
        "SELECT state FROM admitted_issues WHERE issue_id = ?", (ISSUE,)
    ) == "queued"

    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET state = 'active' WHERE lease_id = ?",
            (result.lease.lease_id,),
        )
    accepted = await acknowledge_target(
        database,
        events=events,
        linear=_RecordingLinear(),
        assignments=assignments,
        assignment_id=result.assignment.assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )

    assert accepted.activated is True
    assert assignments.get(result.assignment.assignment_id).state == "acknowledged"
    assert database.scalar(
        "SELECT state FROM admitted_issues WHERE issue_id = ?", (ISSUE,)
    ) == "in_development"


def _hub(database: Database, tmp_path: Path, socket_dir: str) -> ChannelHub:
    return ChannelHub(
        database=database,
        bindings=CmuxSurfaceBindings(database=database, events=EventStore(database)),
        capabilities=ChannelCapabilities(database=database, state_dir=tmp_path / "s"),
        socket_path=Path(socket_dir) / "hub.sock",
    )


def _channel_events(database: Database, assignment_id: str) -> list[tuple]:
    return [
        tuple(row)
        for row in database.execute(
            "SELECT kind, packet_id, session_id, state FROM channel_events "
            "WHERE packet_id = ? ORDER BY rowid",
            (assignment_id,),
        ).fetchall()
    ]


def test_a_commit_before_publication_replays_exactly_once(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
    tmp_path: Path,
) -> None:
    """Commit-before-publish crash and duplicate channel replay: the
    composed target commits with NO hub alive; every later derivation
    pass (restart, reconnect, repair tick) publishes the same immutable
    packet exactly once, and a consumed packet is never replayed."""

    _seed_all(database)
    result = _compose(database, assignments, events, leases, _FakeGit(), repo)
    assignment_id = result.assignment.assignment_id
    assert _channel_events(database, assignment_id) == []

    with tempfile.TemporaryDirectory() as short:
        hub = _hub(database, tmp_path, short)
        asyncio.run(hub.publish_pending())
        asyncio.run(hub.publish_pending())
        restarted = _hub(database, tmp_path, short)
        asyncio.run(restarted.publish_pending())

        assert _channel_events(database, assignment_id) == [
            (ASSIGNMENT_READY, assignment_id, SESSION_ID, "pending")
        ]
        packet = assignments.get(assignment_id)
        assert packet.package_hash == PACKAGE
        assert packet.worktree_lease_id == result.lease.lease_id

        assert assignments.acknowledge(assignment_id, session_id=SESSION_ID)
        asyncio.run(restarted.publish_pending())

        assert _channel_events(database, assignment_id) == [
            (ASSIGNMENT_READY, assignment_id, SESSION_ID, "superseded")
        ]


# ---------------------------------------------------------------------------
# Reviewer correction 5f7de24f: packets 1-4 through the compose/explicit-ACK
# paths (the channel and fallback ACK paths are covered in
# tests/test_channel_hub.py and tests/test_lead_intake.py; the daemon path in
# tests/test_cells.py).
# ---------------------------------------------------------------------------

import shutil  # noqa: E402

from hermes_orchestrator.domain import IssueState  # noqa: E402
from hermes_orchestrator.queue import QueueService  # noqa: E402
from hermes_orchestrator.work_claims import WorkClaims  # noqa: E402


def _issue_state(database: Database) -> str:
    return str(
        database.scalar(
            "SELECT state FROM admitted_issues WHERE issue_id = ?", (ISSUE,)
        )
    )


def test_a_package_and_lease_bearing_epoch_with_no_body_is_superseded_not_replayed(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
) -> None:
    """Packet 1: completeness is package AND exact lease AND a non-blank
    body (``target_contract.composed_packet_complete``). A legacy row
    with the right package and lease but no body is never replayed as
    the composed target: it is superseded, its columns untouched."""

    _seed_all(database)
    first = _compose(database, assignments, events, leases, _FakeGit(), repo)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_assignments SET instruction_body = NULL "
            "WHERE assignment_id = ?",
            (first.assignment.assignment_id,),
        )

    result = _compose(database, assignments, events, leases, _FakeGit(), repo)

    assert result.idempotent is False
    assert result.superseded_assignment_id == first.assignment.assignment_id
    assert result.assignment.instruction_body == "compose INFRA-9"
    assert result.assignment.package_hash == PACKAGE
    assert result.assignment.worktree_lease_id == first.lease.lease_id
    old = assignments.get(first.assignment.assignment_id)
    assert old.state == "superseded"
    assert old.instruction_body is None
    assert old.package_hash == PACKAGE
    assert old.worktree_lease_id == first.lease.lease_id
    assert assignments.pending_for_session(SESSION_ID) == (
        assignments.get(result.assignment.assignment_id),
    )


def _remove_package(database: Database, target: ComposedTarget) -> None:
    with database.transaction() as connection:
        connection.execute(
            "DELETE FROM seat_package_bindings WHERE seat_id = ?", (CELL_ID,)
        )


def _change_package(database: Database, target: ComposedTarget) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT OR IGNORE INTO role_package_snapshots("
            "content_hash, package_id, role, canonical_json, created_at) "
            "VALUES (?, 'project-implementer-v1', 'implementer', '{}', ?)",
            (OTHER_PACKAGE, NOW.isoformat()),
        )
        connection.execute(
            "UPDATE seat_package_bindings SET content_hash = ? WHERE seat_id = ?",
            (OTHER_PACKAGE, CELL_ID),
        )


def _retire_binding(database: Database, target: ComposedTarget) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired' WHERE cell_id = ?",
            (CELL_ID,),
        )


def _rotate_binding(database: Database, target: ComposedTarget) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired' WHERE cell_id = ?",
            (CELL_ID,),
        )
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, profile_alias, "
            "state, bound_at) VALUES ('binding-2', ?, 2, ?, 'max-a', 'active', ?)",
            (CELL_ID, OTHER_SESSION_ID, NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO seat_package_bindings("
            "seat_id, generation, content_hash, bound_at) VALUES (?, 2, ?, ?)",
            (CELL_ID, PACKAGE, NOW.isoformat()),
        )


def _issue_to(state: str):
    def mutate(database: Database, target: ComposedTarget) -> None:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE admitted_issues SET state = ? WHERE issue_id = ?",
                (state, ISSUE),
            )

    return mutate


def _in_development_with_lease(state: str):
    def mutate(database: Database, target: ComposedTarget) -> None:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE admitted_issues SET state = 'in_development' "
                "WHERE issue_id = ?",
                (ISSUE,),
            )
            connection.execute(
                "UPDATE worktree_leases SET state = ? WHERE lease_id = ?",
                (state, target.lease.lease_id),
            )

    return mutate


def _second_live_lease(database: Database, target: ComposedTarget) -> None:
    WorktreeLeases(database, EventStore(database), now=lambda: NOW).register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id=ISSUE,
            repo_path=target.lease.repo_path,
            path=str(Path(target.lease.path).parent / "project-issue-INFRA-9-dup"),
            branch=target.lease.branch,
            remote="origin",
        )
    )


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(_remove_package, id="package-removed"),
        pytest.param(_change_package, id="package-changed"),
        pytest.param(_retire_binding, id="binding-retired"),
        pytest.param(_rotate_binding, id="binding-rotated-to-new-session"),
        pytest.param(_issue_to("done"), id="issue-done"),
        pytest.param(_issue_to("review"), id="issue-review"),
        pytest.param(
            _in_development_with_lease("reclaiming"),
            id="in-development-lease-reclaiming",
        ),
        pytest.param(
            _in_development_with_lease("reclaimed"),
            id="in-development-lease-reclaimed",
        ),
        pytest.param(_second_live_lease, id="two-live-leases"),
    ],
)
@pytest.mark.asyncio
async def test_explicit_ack_reproves_the_exact_composed_identity(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
    mutate,
) -> None:
    """Packet 2 (explicit ``target-issue-ack`` path): a stale composed
    packet -- changed or missing package/binding/generation, an issue
    that moved on, an unattachable or ambiguous lease -- is refused
    with zero receipt/assignment/transition writes."""

    _seed_all(database)
    target = _compose(database, assignments, events, leases, _FakeGit(), repo)
    mutate(database, target)
    issue_before = _issue_state(database)
    before = _counts(database)

    result = await acknowledge_target(
        database,
        events=events,
        linear=_RecordingLinear(),
        assignments=assignments,
        assignment_id=target.assignment.assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )

    assert result.activated is False
    assert assignments.get(target.assignment.assignment_id).state == "published"
    assert _issue_state(database) == issue_before
    assert _counts(database) == before
    assert _event_payloads(database, "issue.started") == []


def test_retry_after_completion_never_manufactures_a_claim(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
) -> None:
    """Packet 3: compose, complete the issue through the queue (which
    closes the original claim), retry: refused with no new claim,
    assignment, lease, or event -- never an ``idempotent`` success on
    a replacement claim."""

    _seed_all(database)
    claims = WorkClaims(database, events=events)
    target = _compose(database, assignments, events, leases, _FakeGit(), repo)
    queue = QueueService(database, events, registered_projects=(), claims=claims)
    queue.transition(
        ISSUE, IssueState.DONE, actor="operator", reason="finished elsewhere"
    )
    assert claims.active_for_issue(ISSUE) == []
    before = _counts(database)

    with pytest.raises(IssueTargetingRefused):
        _compose(database, assignments, events, leases, _FakeGit(), repo)

    assert _counts(database) == before
    assert claims.active_for_issue(ISSUE) == []
    assert assignments.get(target.assignment.assignment_id).state == "published"


def test_retry_after_the_original_claim_closed_is_refused_with_zero_writes(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
) -> None:
    """Packet 3: closing (or reassigning) the original development claim
    makes the unchanged retry a refusal, not a silent re-claim under
    the old assignment."""

    _seed_all(database)
    claims = WorkClaims(database, events=events)
    target = _compose(database, assignments, events, leases, _FakeGit(), repo)
    claims.close(claim_id=target.claim_id, reason="reassigned")
    before = _counts(database)

    with pytest.raises(IssueTargetingRefused, match="no longer this cell's active"):
        _compose(database, assignments, events, leases, _FakeGit(), repo)

    assert _counts(database) == before
    assert assignments.get(target.assignment.assignment_id).state == "published"
    assert claims.get(target.claim_id).state != "active"


def test_valid_retry_replays_the_original_claim_identity(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
) -> None:
    """Packet 3: an unchanged retry replays the ORIGINAL claim id, never
    a fresh one, with zero writes."""

    _seed_all(database)
    first = _compose(database, assignments, events, leases, _FakeGit(), repo)
    before = _counts(database)
    again = _compose(database, assignments, events, leases, _FakeGit(), repo)
    assert again.idempotent is True
    assert again.claim_id == first.claim_id
    assert _counts(database) == before


def _missing_checkout(target: ComposedTarget, database: Database) -> None:
    shutil.rmtree(target.lease.path)


def _foreign_repository(target: ComposedTarget, database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET repo_path = '/elsewhere/project' "
            "WHERE lease_id = ?",
            (target.lease.lease_id,),
        )


def _foreign_path(target: ComposedTarget, database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET path = ? WHERE lease_id = ?",
            (
                str(Path(target.lease.path).parent / "other-issue-X"),
                target.lease.lease_id,
            ),
        )


def _changed_branch(target: ComposedTarget, database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET branch = 'feature/other' WHERE lease_id = ?",
            (target.lease.lease_id,),
        )


def _checkout_drifted_branch(target: ComposedTarget, database: Database) -> None:
    (Path(target.lease.path) / ".lane-branch").write_text("feature/drifted")


@pytest.mark.parametrize(
    "drift",
    [
        pytest.param(_missing_checkout, id="checkout-missing"),
        pytest.param(_foreign_repository, id="foreign-repository"),
        pytest.param(_foreign_path, id="foreign-path"),
        pytest.param(_changed_branch, id="lease-branch-changed"),
        pytest.param(_checkout_drifted_branch, id="checkout-branch-drifted"),
    ],
)
def test_an_existing_lease_is_validated_like_a_prepared_one(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
    drift,
) -> None:
    """Packet 4: an existing lease is trusted for nothing -- repository,
    dedicated path, branch, and a readable registered checkout on that
    branch are all re-proven; any drift refuses with zero writes."""

    _seed_all(database)
    target = _compose(database, assignments, events, leases, _FakeGit(), repo)
    drift(target, database)
    before = _counts(database)

    with pytest.raises(IssueTargetingRefused, match="usable dedicated checkout"):
        _compose(database, assignments, events, leases, _FakeGit(), repo)

    assert _counts(database) == before


def test_two_live_leases_refuse_composition_with_zero_writes(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
) -> None:
    _seed_all(database)
    target = _compose(database, assignments, events, leases, _FakeGit(), repo)
    _second_live_lease(database, target)
    before = _counts(database)

    with pytest.raises(IssueTargetingRefused, match="2 live worktree leases"):
        _compose(database, assignments, events, leases, _FakeGit(), repo)

    assert _counts(database) == before


def test_a_forbidden_shared_checkout_is_never_an_existing_lane(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
) -> None:
    _seed_all(database)
    target = _compose(database, assignments, events, leases, _FakeGit(), repo)
    before = _counts(database)

    with pytest.raises(IssueTargetingRefused, match="never bound to an issue"):
        compose_issue_target(
            database,
            events=events,
            assignments=assignments,
            leases=leases,
            git=_FakeGit(),
            issue_id=ISSUE,
            project_key="demo",
            cell_id=CELL_ID,
            session_id=SESSION_ID,
            instruction="compose INFRA-9",
            known_projects={"demo"},
            repo_path=repo,
            forbidden=(Path(target.lease.path),),
            slot_limit=6,
        )

    assert _counts(database) == before


@pytest.mark.asyncio
async def test_explicit_ack_refuses_a_lease_less_packet_even_when_in_development(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    repo: Path,
) -> None:
    """A package-bearing, lease-less legacy packet whose issue is already
    (independently) in development is still refused: the exact lease is
    mandatory for every development-target ACK, replay included."""

    _seed_all(database)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'in_development' WHERE issue_id = ?",
            (ISSUE,),
        )
        legacy = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id=ISSUE,
            cell_id=CELL_ID,
            session_id=SESSION_ID,
            profile_alias="max-a",
            instruction_id=f"instr-{ISSUE}",
            queue_transition="queued->in_development",
            package_hash=PACKAGE,
            instruction_body="legacy body",
        )
    assert legacy is not None and legacy.worktree_lease_id is None
    before = _counts(database)

    result = await acknowledge_target(
        database,
        events=events,
        linear=_RecordingLinear(),
        assignments=assignments,
        assignment_id=legacy.assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )

    assert result.activated is False
    assert assignments.get(legacy.assignment_id).state == "published"
    assert _issue_state(database) == "in_development"
    assert _counts(database) == before


def _rotate_generation_same_session_same_package(
    database: Database, target: ComposedTarget
) -> None:
    """Generation 2 reuses the SAME session id and the SAME package."""

    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired' WHERE cell_id = ?",
            (CELL_ID,),
        )
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, profile_alias, "
            "state, bound_at) VALUES ('binding-2', ?, 2, ?, 'max-a', 'active', ?)",
            (CELL_ID, SESSION_ID, NOW.isoformat()),
        )
        connection.execute(
            "INSERT INTO seat_package_bindings("
            "seat_id, generation, content_hash, bound_at) VALUES (?, 2, ?, ?)",
            (CELL_ID, PACKAGE, NOW.isoformat()),
        )


@pytest.mark.asyncio
async def test_explicit_ack_refuses_a_target_composed_under_an_earlier_generation(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
) -> None:
    """Packet 2 (generation): a later seat generation that reuses the
    same session id and the same package hash is a DIFFERENT seat. The
    packet's immutable publication generation must equal the live
    generation; otherwise the ACK is refused with zero receipt writes."""

    _seed_all(database)
    target = _compose(database, assignments, events, leases, _FakeGit(), repo)
    assert target.assignment.seat_generation == 1
    _rotate_generation_same_session_same_package(database, target)
    before = _counts(database)

    result = await acknowledge_target(
        database,
        events=events,
        linear=_RecordingLinear(),
        assignments=assignments,
        assignment_id=target.assignment.assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )

    assert result.activated is False
    assert assignments.get(target.assignment.assignment_id).state == "published"
    assert _issue_state(database) == "queued"
    assert _counts(database) == before

    # The composed retry under generation 2 replaces the stale epoch --
    # never replays it -- and the fresh packet then ACKs exactly once.
    fresh = _compose(database, assignments, events, leases, _FakeGit(), repo)
    assert fresh.idempotent is False
    assert fresh.superseded_assignment_id == target.assignment.assignment_id
    assert fresh.assignment.seat_generation == 2
    assert assignments.get(target.assignment.assignment_id).seat_generation == 1
    accepted = await acknowledge_target(
        database,
        events=events,
        linear=_RecordingLinear(),
        assignments=assignments,
        assignment_id=fresh.assignment.assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )
    assert accepted.activated is True


@pytest.mark.asyncio
async def test_a_partial_target_with_only_a_generation_is_refused_after_moving_on(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    repo: Path,
) -> None:
    """All three identity fields are provenance: a malformed packet that
    carries only ``seat_generation`` (no package, no lease) whose issue
    moved to done is still routed through the strict gate and refused
    with zero receipt writes -- never acknowledged as a plain receipt."""

    _seed_all(database)
    with database.transaction() as connection:
        partial = assignments.publish_in(
            connection,
            project_key="demo",
            issue_id=ISSUE,
            cell_id=CELL_ID,
            session_id=SESSION_ID,
            profile_alias="max-a",
            instruction_id=f"instr-{ISSUE}",
            queue_transition="queued->in_development",
            seat_generation=1,
        )
        connection.execute(
            "UPDATE admitted_issues SET state = 'done' WHERE issue_id = ?", (ISSUE,)
        )
    assert partial is not None
    from hermes_orchestrator.issue_targeting import assignment_needs_activation

    with database.transaction() as connection:
        assert assignment_needs_activation(
            connection, assignment_id=partial.assignment_id, session_id=SESSION_ID
        )
    before = _counts(database)

    result = await acknowledge_target(
        database,
        events=events,
        linear=_RecordingLinear(),
        assignments=assignments,
        assignment_id=partial.assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )

    assert result.activated is False
    assert assignments.get(partial.assignment_id).state == "published"
    assert _issue_state(database) == "done"
    assert _counts(database) == before


def test_retry_after_claim_a_closed_and_claim_b_opened_is_refused(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
) -> None:
    """Packet 3: the ORIGINAL claim, never any active claim with the
    same (issue, cell, role) tuple. Close claim A, open replacement B
    with the same tuple: the retry refuses with zero writes rather than
    returning B under assignment A as ``idempotent``."""

    _seed_all(database)
    claims = WorkClaims(database, events=events)
    target = _compose(database, assignments, events, leases, _FakeGit(), repo)
    assert target.assignment.work_claim_id == target.claim_id
    claims.close(claim_id=target.claim_id, reason="reassigned")
    replacement = claims.open(
        project_key="demo", issue_id=ISSUE, cell_id=CELL_ID, role="development"
    )
    assert replacement.claim_id != target.claim_id
    before = _counts(database)

    with pytest.raises(IssueTargetingRefused, match="no longer this cell's active"):
        _compose(database, assignments, events, leases, _FakeGit(), repo)

    assert _counts(database) == before
    assert assignments.get(target.assignment.assignment_id).state == "published"


def _cell_paused(database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET state = 'paused' WHERE cell_id = ?", (CELL_ID,)
        )


def _profile_lease_released(database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE profile_leases SET state = 'released' WHERE profile_alias = 'max-a'"
        )


def _cell_session_rotated(database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET session_id = ? WHERE cell_id = ?",
            (OTHER_SESSION_ID, CELL_ID),
        )


def _issue_in_review(database: Database) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'review' WHERE issue_id = ?", (ISSUE,)
        )


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(_issue_in_review, id="issue-in-review-with-active-claim"),
        pytest.param(_cell_paused, id="cell-paused"),
        pytest.param(_profile_lease_released, id="profile-lease-released"),
        pytest.param(_cell_session_rotated, id="cell-session-rotated"),
    ],
)
def test_idempotent_replay_reproves_lifecycle_and_the_live_seat(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
    mutate,
) -> None:
    """Packet 3: the zero-write replay requires published+admitted (or
    acknowledged+in_development) exactly, and the live cell, current
    session, and active profile lease -- a moved-on issue with its claim
    still active, or a paused/rotated/lease-less cell, refuses without
    creating anything."""

    _seed_all(database)
    target = _compose(database, assignments, events, leases, _FakeGit(), repo)
    mutate(database)
    before = _counts(database)

    with pytest.raises(IssueTargetingRefused):
        _compose(database, assignments, events, leases, _FakeGit(), repo)

    assert _counts(database) == before
    assert assignments.get(target.assignment.assignment_id).state == "published"


def _null_claim(database: Database, target: ComposedTarget) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_assignments SET work_claim_id = NULL WHERE assignment_id = ?",
            (target.assignment.assignment_id,),
        )


def _blank_body(database: Database, target: ComposedTarget) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE lead_assignments SET instruction_body = '  ' "
            "WHERE assignment_id = ?",
            (target.assignment.assignment_id,),
        )


def _claim_closed_and_replaced(database: Database, target: ComposedTarget) -> None:
    claims = WorkClaims(database, events=EventStore(database))
    claims.close(claim_id=target.claim_id, reason="reassigned")
    claims.open(project_key="demo", issue_id=ISSUE, cell_id=CELL_ID, role="development")


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(_null_claim, id="partial-null-claim"),
        pytest.param(_blank_body, id="partial-blank-body"),
        pytest.param(_claim_closed_and_replaced, id="claim-closed-and-replaced"),
    ],
)
@pytest.mark.asyncio
async def test_explicit_ack_requires_every_contract_member_and_the_exact_claim(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
    mutate,
) -> None:
    """Packet 3 at the strict ACK: a partial row (no claim, blank body)
    or a packet whose composed claim was closed and replaced with the
    same tuple is refused with zero receipt writes -- never acknowledged
    while opening a fresh claim under the old assignment."""

    _seed_all(database)
    target = _compose(database, assignments, events, leases, _FakeGit(), repo)
    mutate(database, target)
    before = _counts(database)

    result = await acknowledge_target(
        database,
        events=events,
        linear=_RecordingLinear(),
        assignments=assignments,
        assignment_id=target.assignment.assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )

    assert result.activated is False
    assert assignments.get(target.assignment.assignment_id).state == "published"
    assert _issue_state(database) == "queued"
    assert _counts(database) == before


def _claim_rewritten_to_child_lane(database: Database, target: ComposedTarget) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE work_claims SET child_lane = 'child-1' WHERE claim_id = ?",
            (target.claim_id,),
        )


def _claim_rewritten_to_other_project(
    database: Database, target: ComposedTarget
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "UPDATE work_claims SET project_key = 'other' WHERE claim_id = ?",
            (target.claim_id,),
        )


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(_claim_rewritten_to_child_lane, id="claim-in-a-child-lane"),
        pytest.param(_claim_rewritten_to_other_project, id="claim-in-another-project"),
    ],
)
@pytest.mark.asyncio
async def test_the_composed_claim_must_be_primary_development_ownership_of_this_project(
    database: Database,
    assignments: LeadAssignments,
    events: EventStore,
    leases: WorktreeLeases,
    repo: Path,
    mutate,
) -> None:
    """Packet 3: the claim proof is exact project-scoped PRIMARY
    development ownership (``project_key``, ``role='development'``,
    ``child_lane=''``): a claim that is a child-lane claim or belongs to
    another project satisfies neither the zero-write replay nor the
    strict ACK."""

    _seed_all(database)
    target = _compose(database, assignments, events, leases, _FakeGit(), repo)
    mutate(database, target)
    before = _counts(database)

    with pytest.raises(IssueTargetingRefused):
        _compose(database, assignments, events, leases, _FakeGit(), repo)
    assert _counts(database) == before

    result = await acknowledge_target(
        database,
        events=events,
        linear=_RecordingLinear(),
        assignments=assignments,
        assignment_id=target.assignment.assignment_id,
        session_id=SESSION_ID,
        slot_limit=6,
    )
    assert result.activated is False
    assert assignments.get(target.assignment.assignment_id).state == "published"
    assert _counts(database) == before
