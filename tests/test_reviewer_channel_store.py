"""INFRA-393 Slice 3 (S3): :class:`SeatReviewerChannels`.

Drives the real class against a real, migrated :class:`Database` --
never a mock -- and proves the design's section (c) O4 contract cases
plus the exhaustive "no ``self._rpc`` reachable" guard the binding
design requires of this subclass (section (a) item 4, "Open risks"
item 1).
"""

from __future__ import annotations

import inspect
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.agent_seat_port import SeatRef
from hermes_orchestrator.codex_merger import (
    ChannelRecoveryRefused,
    MergerThread,
    MergerThreadUncertain,
    StaleChannelError,
)
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.reviewer_channel_store import (
    CLAUDE_SEAT_PROVIDER,
    BoundSeat,
    SeatReviewerChannels,
    SeatRuntimeUnsupported,
    SelfReviewRefused,
)
from hermes_orchestrator.role_packages import (
    RolePackageSource,
    RolePackageStore,
    resolve_snapshot,
)
from hermes_orchestrator.role_runtime_adapters import RoleRuntimeUnsupported

NOW = datetime(2026, 9, 20, 12, 0, tzinfo=UTC)
PROJECT = "demo"


# -- fixtures -------------------------------------------------------------


class _ClaudeBinding:
    """A duck-typed stand-in for ``role_bindings.RoleBinding`` -- only
    the attributes ``SeatReviewerChannels`` actually reads."""

    def __init__(
        self,
        *,
        runtime: str = "claude-code",
        model: str = "claude-fable-5-1",
        provider: str | None = None,
    ) -> None:
        self.runtime = runtime
        self.model = model
        self.provider = provider


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    db = Database.open(tmp_path / "state.db")
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def project_config() -> ProjectConfig:
    return ProjectConfig(
        linear_team="ENG",
        repo_path=Path("/tmp/demo-repo"),
        integration_branch="main",
        github_repo="owner/demo",
    )


def _store(
    database: Database,
    project_config: ProjectConfig,
    *,
    binding: _ClaudeBinding | None = None,
    package_store: RolePackageStore | None = None,
) -> SeatReviewerChannels:
    resolved_binding = binding or _ClaudeBinding()
    return SeatReviewerChannels(
        database=database,
        projects={PROJECT: project_config},
        now=lambda: NOW,
        merger_binding=lambda project_key: resolved_binding,
        package_store=package_store,
    )


def _seed_worker_binding(
    database: Database,
    *,
    cell_id: str,
    generation: int,
    session_id: str,
    state: str = "active",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO worker_bindings("
            "binding_id, cell_id, generation, session_id, profile_alias, "
            "state, bound_at) VALUES (?, ?, ?, ?, 'max-a', ?, ?)",
            (
                f"wb-{cell_id}-{generation}",
                cell_id,
                generation,
                session_id,
                state,
                NOW.isoformat(),
            ),
        )


def _seed_candidate_provenance(
    database: Database,
    *,
    project_key: str = PROJECT,
    implementer_seat_id: str,
    implementer_generation: int,
    issue_id: str = "INFRA-1",
    candidate_sha: str = "c" * 40,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO candidate_provenance("
            "project_key, issue_id, candidate_sha, event_id, "
            "implementer_seat_id, implementer_generation, capture_state, "
            "captured_at) VALUES (?, ?, ?, ?, ?, ?, 'partial', ?)",
            (
                project_key,
                issue_id,
                candidate_sha,
                f"event-{candidate_sha[:8]}",
                implementer_seat_id,
                implementer_generation,
                NOW.isoformat(),
            ),
        )


def _bind_matching_package(
    database: Database,
    *,
    seat_id: str,
    generation: int,
    model: str,
    runtime: str = "claude-code",
) -> RolePackageStore:
    store = RolePackageStore(database, now=lambda: NOW)
    snapshot = resolve_snapshot(
        RolePackageSource(
            package_id="bounded-merger-v1",
            role="merger",
            instructions="Review exactly one candidate at a time.",
            required_skills=(),
            optional_skills=(),
            goal="Review the queued candidate.",
            policy={},
            binding={"runtime": runtime, "model": model},
        )
    )
    store.bind(seat_id, generation, snapshot)
    return store


def _row(database: Database, project_key: str = PROJECT) -> Any:
    return database.execute(
        "SELECT * FROM reviewer_channels WHERE project_key = ?", (project_key,)
    ).fetchone()


def _dump(database: Database, table: str) -> list[tuple[Any, ...]]:
    """Every row of ``table`` -- the whole-table half of a zero-write
    proof (docs/review-contract.md section 1)."""

    return [
        tuple(row)
        for row in database.execute(f"SELECT * FROM {table} ORDER BY rowid")
    ]


def _durable_state(database: Database) -> dict[str, Any]:
    """Every table a bind or a rotation may write, plus the journal's
    total -- a refusal must leave ALL of it byte-identical."""

    return {
        "reviewer_channels": _dump(database, "reviewer_channels"),
        "wake_deliveries": _dump(database, "wake_deliveries"),
        "events": int(database.scalar("SELECT count(*) FROM events")),
    }


def _seed_development_cell(
    database: Database,
    *,
    cell_id: str = "cell-builder",
    session_id: str = "sess-builder",
    generation: int = 1,
) -> None:
    """The project's ACTIVE development (Builder) cell and its live
    worker binding -- the identity M3's self-review check compares
    against."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, lane_role, created_at, updated_at) "
            "VALUES (?, ?, 'active', 'max-b', ?, 'development', ?, ?)",
            (cell_id, PROJECT, session_id, NOW.isoformat(), NOW.isoformat()),
        )
    _seed_worker_binding(
        database, cell_id=cell_id, generation=generation, session_id=session_id
    )


def _seed_delivered_wake(
    database: Database,
    *,
    event_id: str,
    thread_id: str,
    generation: int,
    state: str = "delivered",
    candidate_sha: str = "d" * 40,
) -> None:
    """One ``wake_deliveries`` row a proven delivery left behind: bound
    to ``(thread_id, generation)``, carrying a receipt and a proof."""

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
            "?, 'digest', 0, 0, 0, 0, 0, ?, ?, ?, ?, ?, ?, ?, 'in-digest', "
            "'channel_receipt', '{}', ?, ?, ?)",
            (
                PROJECT,
                event_id,
                candidate_sha,
                "2" * 40,
                f"{event_id}.json",
                state,
                thread_id,
                generation,
                f"{event_id}-key".ljust(64, "0"),
                thread_id,
                generation,
                NOW.isoformat(),
                NOW.isoformat(),
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def _rotate_a3_to_b1(
    database: Database, project_config: ProjectConfig
) -> SeatReviewerChannels:
    """The critique's I2a probe shape: the channel is bound to cell-A
    at worker generation 3 (so the channel generation is 3 too), and
    cell-B's ACTIVE worker binding is at generation 1."""

    store = _store(database, project_config)
    _seed_worker_binding(database, cell_id="cell-a", generation=3, session_id="sess-a")
    _seed_worker_binding(database, cell_id="cell-b", generation=1, session_id="sess-b")
    _run(
        store.ensure_thread(
            PROJECT,
            seat_ref=SeatRef("claude-code", PROJECT, "merger", "cell-a", 3, "sess-a"),
        )
    )
    return store


CELL_B = SeatRef("claude-code", PROJECT, "merger", "cell-b", 1, "sess-b")


# -- _configured_identity ---------------------------------------------------


def test_configured_identity_reads_the_bound_runtime_no_pin(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _store(database, project_config, binding=_ClaudeBinding(model="opus"))
    assert store._configured_identity(PROJECT) == ("opus", CLAUDE_SEAT_PROVIDER)


def test_configured_identity_honors_an_explicit_provider_override(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _store(
        database,
        project_config,
        binding=_ClaudeBinding(model="opus", provider="anthropic-eu"),
    )
    assert store._configured_identity(PROJECT) == ("opus", "anthropic-eu")


def test_construction_fails_closed_for_an_unenabled_runtime(
    database: Database, project_config: ProjectConfig
) -> None:
    with pytest.raises(RoleRuntimeUnsupported):
        _store(database, project_config, binding=_ClaudeBinding(runtime="hermes"))
    # Zero writes: no channel row for a project whose binding never
    # resolved.
    assert _row(database) is None


# -- ensure_thread (bind) ---------------------------------------------------


def test_ensure_thread_binds_a_fresh_channel(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _store(database, project_config)
    seat_ref = SeatRef(
        runtime="claude-code",
        project_key=PROJECT,
        role="merger",
        seat_id="cell-reviewer",
        generation=1,
        session_id="sess-1",
    )

    result = _run(store.ensure_thread(PROJECT, seat_ref=seat_ref))

    assert result == MergerThread(project_key=PROJECT, thread_id="cell-reviewer")
    row = _row(database)
    assert row is not None
    assert row["thread_id"] == "cell-reviewer"
    assert row["generation"] == 1
    assert row["state"] == "ready"
    assert row["model"] == "claude-fable-5-1"
    assert row["provider"] == CLAUDE_SEAT_PROVIDER
    assert row["model_verified_at"] is None
    assert row["integration_branch"] == "main"


def test_ensure_thread_is_idempotent_for_the_same_seat(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _store(database, project_config)
    seat_ref = SeatRef("claude-code", PROJECT, "merger", "cell-reviewer", 1, "sess-1")
    _run(store.ensure_thread(PROJECT, seat_ref=seat_ref))
    before = dict(_row(database))

    result = _run(store.ensure_thread(PROJECT, seat_ref=seat_ref))

    assert result == MergerThread(project_key=PROJECT, thread_id="cell-reviewer")
    assert dict(_row(database)) == before


def test_ensure_thread_refuses_a_different_bound_seat_with_zero_writes(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _store(database, project_config)
    first = SeatRef("claude-code", PROJECT, "merger", "cell-a", 1, "sess-a")
    _run(store.ensure_thread(PROJECT, seat_ref=first))
    before = dict(_row(database))

    other = SeatRef("claude-code", PROJECT, "merger", "cell-b", 1, "sess-b")
    with pytest.raises(StaleChannelError):
        _run(store.ensure_thread(PROJECT, seat_ref=other))

    assert dict(_row(database)) == before


def test_ensure_thread_refuses_self_review_by_cell_with_zero_writes(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _store(database, project_config)
    _seed_candidate_provenance(
        database, implementer_seat_id="cell-reviewer", implementer_generation=1
    )
    seat_ref = SeatRef("claude-code", PROJECT, "merger", "cell-reviewer", 1, "sess-1")

    with pytest.raises(SelfReviewRefused) as excinfo:
        _run(store.ensure_thread(PROJECT, seat_ref=seat_ref))

    assert excinfo.value.reason == "self_review_refused"
    assert _row(database) is None


def test_ensure_thread_refuses_self_review_by_session_with_zero_writes(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _store(database, project_config)
    _seed_worker_binding(
        database, cell_id="cell-implementer", generation=3, session_id="sess-shared"
    )
    _seed_candidate_provenance(
        database, implementer_seat_id="cell-implementer", implementer_generation=3
    )
    # A DIFFERENT cell, but the exact same live session -- still refused.
    seat_ref = SeatRef(
        "claude-code", PROJECT, "merger", "cell-reviewer", 1, "sess-shared"
    )

    with pytest.raises(SelfReviewRefused):
        _run(store.ensure_thread(PROJECT, seat_ref=seat_ref))

    assert _row(database) is None


def test_ensure_thread_does_not_refuse_an_unrelated_candidate(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _store(database, project_config)
    _seed_candidate_provenance(
        database, implementer_seat_id="cell-someone-else", implementer_generation=1
    )
    seat_ref = SeatRef("claude-code", PROJECT, "merger", "cell-reviewer", 1, "sess-1")

    result = _run(store.ensure_thread(PROJECT, seat_ref=seat_ref))

    assert result.thread_id == "cell-reviewer"


# -- ensure_thread_owner_aware -----------------------------------------------


def test_ensure_thread_owner_aware_requires_an_already_bound_ready_channel(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _store(database, project_config)

    with pytest.raises(MergerThreadUncertain):
        _run(store.ensure_thread_owner_aware(PROJECT))


def test_ensure_thread_owner_aware_returns_the_bound_channel(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _store(database, project_config)
    seat_ref = SeatRef("claude-code", PROJECT, "merger", "cell-a", 1, "sess-a")
    _run(store.ensure_thread(PROJECT, seat_ref=seat_ref))

    result = _run(store.ensure_thread_owner_aware(PROJECT, owner_probe=object()))

    assert result == MergerThread(project_key=PROJECT, thread_id="cell-a")


# -- model_verified_at / model_proven (package hash proof) ------------------


def test_model_verified_at_stays_null_with_no_package_binding(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _store(database, project_config)
    seat_ref = SeatRef("claude-code", PROJECT, "merger", "cell-reviewer", 1, "sess-1")

    _run(store.ensure_thread(PROJECT, seat_ref=seat_ref))

    assert _row(database)["model_verified_at"] is None
    assert store.model_proven(PROJECT) is False


def test_model_verified_at_stamped_when_the_package_binding_matches(
    database: Database, project_config: ProjectConfig
) -> None:
    package_store = _bind_matching_package(
        database, seat_id="cell-reviewer", generation=1, model="claude-fable-5-1"
    )
    store = _store(database, project_config, package_store=package_store)
    seat_ref = SeatRef("claude-code", PROJECT, "merger", "cell-reviewer", 1, "sess-1")

    _run(store.ensure_thread(PROJECT, seat_ref=seat_ref))

    assert _row(database)["model_verified_at"] == NOW.isoformat()
    assert store.model_proven(PROJECT) is True


def test_model_proven_false_when_the_bound_package_names_a_different_model(
    database: Database, project_config: ProjectConfig
) -> None:
    # The bound package names a DIFFERENT model than the currently
    # configured binding -- never stamped, never proven, even though a
    # seat_package_bindings row exists.
    package_store = _bind_matching_package(
        database, seat_id="cell-reviewer", generation=1, model="claude-opus"
    )
    store = _store(
        database,
        project_config,
        binding=_ClaudeBinding(model="claude-fable-5-1"),
        package_store=package_store,
    )
    seat_ref = SeatRef("claude-code", PROJECT, "merger", "cell-reviewer", 1, "sess-1")

    _run(store.ensure_thread(PROJECT, seat_ref=seat_ref))

    assert _row(database)["model_verified_at"] is None
    assert store.model_proven(PROJECT) is False


# -- begin_replacement / complete_replacement (rotation) ---------------------


def test_rotate_to_another_cell_never_assumes_the_generations_are_equal(
    database: Database, project_config: ProjectConfig
) -> None:
    """I2a: cell-A at channel generation 3 -> cell-B at WORKER
    generation 1 is channel ``(cell-B, 4)``, bound to the exact seat
    ``(cell-B, worker 1, sess-b)`` -- resolvable, not a dead end."""

    store = _rotate_a3_to_b1(database, project_config)
    assert store.bound_seat(PROJECT) == BoundSeat(PROJECT, "cell-a", 3, 3, "sess-a")

    channel = store.rotate_seat(
        PROJECT, expected_thread_id="cell-a", expected_generation=3, seat_ref=CELL_B
    )

    assert (channel.thread_id, channel.generation, channel.state) == (
        "cell-b",
        4,
        "ready",
    )
    assert channel.prior_thread_id == "cell-a"
    assert channel.replacement_reason == "reviewer_seat_rotate"
    assert store.bound_seat(PROJECT) == BoundSeat(PROJECT, "cell-b", 4, 1, "sess-b")
    rotated = database.execute(
        "SELECT payload_json FROM events WHERE event_type = 'reviewer_seat.rotated'"
    ).fetchall()
    assert len(rotated) == 1
    assert '"worker_generation":1' in rotated[0]["payload_json"].replace(" ", "")
    assert '"channel_generation":4' in rotated[0]["payload_json"].replace(" ", "")


def test_rotate_replay_of_the_committed_rotation_writes_nothing(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _rotate_a3_to_b1(database, project_config)
    first = store.rotate_seat(
        PROJECT, expected_thread_id="cell-a", expected_generation=3, seat_ref=CELL_B
    )
    before = _durable_state(database)

    replay = store.rotate_seat(
        PROJECT, expected_thread_id="cell-a", expected_generation=3, seat_ref=CELL_B
    )

    assert replay == first
    assert _durable_state(database) == before


def test_rotate_refuses_self_review_before_any_write_and_leaves_the_channel_ready(
    database: Database, project_config: ProjectConfig
) -> None:
    """I2b: the self-review check runs BEFORE the channel is touched --
    a refused rotate leaves the row dump and the journal total
    unchanged, and the channel is still ``ready`` (never ``replacing``)
    so the corrected rotate simply succeeds."""

    store = _rotate_a3_to_b1(database, project_config)
    _seed_candidate_provenance(
        database, implementer_seat_id="cell-b", implementer_generation=1
    )
    before = _durable_state(database)

    with pytest.raises(SelfReviewRefused) as excinfo:
        store.rotate_seat(
            PROJECT,
            expected_thread_id="cell-a",
            expected_generation=3,
            seat_ref=CELL_B,
        )

    assert excinfo.value.reason == "self_review_refused"
    assert _durable_state(database) == before
    assert _row(database)["state"] == "ready"

    _seed_worker_binding(database, cell_id="cell-c", generation=7, session_id="sess-c")
    channel = store.rotate_seat(
        PROJECT,
        expected_thread_id="cell-a",
        expected_generation=3,
        seat_ref=SeatRef("claude-code", PROJECT, "merger", "cell-c", 7, "sess-c"),
    )
    assert (channel.thread_id, channel.generation) == ("cell-c", 4)


def test_rotate_refuses_the_active_development_cell_and_its_session(
    database: Database, project_config: ProjectConfig
) -> None:
    """M3: the Builder itself is refused -- by cell, and by session from
    another cell -- with no provenance row at all to name it."""

    store = _rotate_a3_to_b1(database, project_config)
    _seed_development_cell(database)
    _seed_worker_binding(
        database, cell_id="cell-shadow", generation=1, session_id="sess-builder",
        state="retired",
    )
    before = _durable_state(database)

    for seat_ref in (
        SeatRef("claude-code", PROJECT, "merger", "cell-builder", 1, "sess-builder"),
        SeatRef("claude-code", PROJECT, "merger", "cell-shadow", 1, "sess-builder"),
    ):
        with pytest.raises(SelfReviewRefused):
            store.rotate_seat(
                PROJECT,
                expected_thread_id="cell-a",
                expected_generation=3,
                seat_ref=seat_ref,
            )

    assert _durable_state(database) == before


def test_ensure_thread_refuses_the_active_development_cell_with_zero_writes(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _store(database, project_config)
    _seed_development_cell(database)
    before = _durable_state(database)

    with pytest.raises(SelfReviewRefused):
        _run(
            store.ensure_thread(
                PROJECT,
                seat_ref=SeatRef(
                    "claude-code", PROJECT, "merger", "cell-builder", 1, "sess-builder"
                ),
            )
        )

    assert _durable_state(database) == before
    assert _row(database) is None


def test_ensure_thread_refuses_the_implementer_of_a_queued_candidate(
    database: Database, project_config: ProjectConfig
) -> None:
    """M3: not merely the LATEST provenance row -- the implementer of
    any candidate still in the review queue is refused, even when a
    newer, unrelated candidate was captured after it."""

    store = _store(database, project_config)
    _seed_candidate_provenance(
        database,
        implementer_seat_id="cell-reviewer",
        implementer_generation=1,
        candidate_sha="d" * 40,
        issue_id="ENG-9",
    )
    _seed_delivered_wake(
        database, event_id="evt-queued", thread_id="cell-x", generation=1,
        state="pending",
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO candidate_provenance(project_key, issue_id, "
            "candidate_sha, event_id, implementer_seat_id, "
            "implementer_generation, capture_state, captured_at) "
            "VALUES (?, 'ENG-10', ?, 'evt-later', 'cell-someone-else', 1, "
            "'partial', '2026-09-20T13:00:00+00:00')",
            (PROJECT, "e" * 40),
        )
    before = _durable_state(database)

    with pytest.raises(SelfReviewRefused):
        _run(
            store.ensure_thread(
                PROJECT,
                seat_ref=SeatRef(
                    "claude-code", PROJECT, "merger", "cell-reviewer", 1, "sess-1"
                ),
            )
        )

    assert _durable_state(database) == before


def test_rotate_refuses_a_seat_that_is_not_the_active_binding_with_zero_writes(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _rotate_a3_to_b1(database, project_config)
    before = _durable_state(database)

    with pytest.raises(StaleChannelError):
        store.rotate_seat(
            PROJECT,
            expected_thread_id="cell-a",
            expected_generation=3,
            seat_ref=SeatRef("claude-code", PROJECT, "merger", "cell-b", 2, "sess-b"),
        )

    assert _durable_state(database) == before


def test_rotate_resumes_a_channel_left_replacing_by_a_crashed_rotation(
    database: Database, project_config: ProjectConfig
) -> None:
    """I2b: ``replacing`` under the same ``(thread, generation)`` is
    recoverable -- by the fenced second phase and by ``rotate_seat``
    alike -- never the dead end the original slice enshrined."""

    store = _rotate_a3_to_b1(database, project_config)
    store.begin_replacement(
        PROJECT, expected_thread_id="cell-a", expected_generation=3, reason="rotate"
    )
    assert _row(database)["state"] == "replacing"
    # The process died here. A second ``begin`` is refused (it is
    # already fenced) -- but the rotation itself is not:
    with pytest.raises(StaleChannelError):
        store.begin_replacement(
            PROJECT, expected_thread_id="cell-a", expected_generation=3, reason="again"
        )

    channel = store.rotate_seat(
        PROJECT, expected_thread_id="cell-a", expected_generation=3, seat_ref=CELL_B
    )

    assert (channel.thread_id, channel.generation, channel.state) == (
        "cell-b",
        4,
        "ready",
    )
    assert store.bound_seat(PROJECT) == BoundSeat(PROJECT, "cell-b", 4, 1, "sess-b")


def test_complete_replacement_is_the_fenced_second_phase_of_the_same_rotation(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _rotate_a3_to_b1(database, project_config)
    before = _durable_state(database)
    # Not fenced yet: the second phase alone refuses, writing nothing.
    with pytest.raises(StaleChannelError):
        store.complete_replacement(
            PROJECT,
            expected_thread_id="cell-a",
            expected_generation=3,
            new_thread_id="cell-b",
            new_session_id="sess-b",
        )
    assert _durable_state(database) == before

    store.begin_replacement(
        PROJECT, expected_thread_id="cell-a", expected_generation=3, reason="rotate"
    )
    channel = store.complete_replacement(
        PROJECT,
        expected_thread_id="cell-a",
        expected_generation=3,
        new_thread_id="cell-b",
        new_session_id="sess-b",
    )

    assert (channel.thread_id, channel.generation, channel.state) == (
        "cell-b",
        4,
        "ready",
    )
    assert store.bound_seat(PROJECT) == BoundSeat(PROJECT, "cell-b", 4, 1, "sess-b")


def test_complete_replacement_refuses_self_review_with_zero_writes(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _rotate_a3_to_b1(database, project_config)
    store.begin_replacement(
        PROJECT, expected_thread_id="cell-a", expected_generation=3, reason="rotate"
    )
    _seed_candidate_provenance(
        database, implementer_seat_id="cell-b", implementer_generation=1
    )
    before = _durable_state(database)

    with pytest.raises(SelfReviewRefused):
        store.complete_replacement(
            PROJECT,
            expected_thread_id="cell-a",
            expected_generation=3,
            new_thread_id="cell-b",
            new_session_id="sess-b",
        )

    assert _durable_state(database) == before


def test_two_connections_rotating_from_the_same_channel_let_exactly_one_win(
    tmp_path: Path, project_config: ProjectConfig
) -> None:
    """Competing mutation: both rotations read channel ``(cell-A, 3)``;
    the write lock serializes them and the second finds neither its
    expectation nor its own result -- refused, zero writes."""

    path = tmp_path / "state.db"
    first_db = Database.open(path)
    second_db = Database.open(path)
    try:
        first = _rotate_a3_to_b1(first_db, project_config)
        _seed_worker_binding(
            first_db, cell_id="cell-c", generation=5, session_id="sess-c"
        )
        second = _store(second_db, project_config)

        won = first.rotate_seat(
            PROJECT,
            expected_thread_id="cell-a",
            expected_generation=3,
            seat_ref=CELL_B,
        )
        before = _durable_state(second_db)
        with pytest.raises(StaleChannelError):
            second.rotate_seat(
                PROJECT,
                expected_thread_id="cell-a",
                expected_generation=3,
                seat_ref=SeatRef(
                    "claude-code", PROJECT, "merger", "cell-c", 5, "sess-c"
                ),
            )

        assert _durable_state(second_db) == before
        assert (won.thread_id, won.generation) == ("cell-b", 4)
        assert second.bound_seat(PROJECT) == BoundSeat(
            PROJECT, "cell-b", 4, 1, "sess-b"
        )
        assert (
            second_db.scalar(
                "SELECT count(*) FROM events "
                "WHERE event_type = 'reviewer_seat.rotated'"
            )
            == 1
        )
    finally:
        first_db.close()
        second_db.close()


def test_rotate_requeues_only_the_unreviewed_wake_the_retired_seat_held(
    database: Database, project_config: ProjectConfig
) -> None:
    """I2b, outstanding wakes: a wake ``delivered`` to the retired
    ``(thread, generation)`` that nobody reviewed goes back to
    ``pending`` with its binding, receipt and proof cleared, in the
    rotation's own transaction. A wake whose verdict is settled, an
    ``admitted`` wake, and another project's wake are all left alone."""

    store = _rotate_a3_to_b1(database, project_config)
    _seed_delivered_wake(
        database, event_id="evt-held", thread_id="cell-a", generation=3
    )
    _seed_delivered_wake(
        database, event_id="evt-verdicted", thread_id="cell-a", generation=3,
        candidate_sha="a" * 40,
    )
    _seed_delivered_wake(
        database, event_id="evt-admitted", thread_id="cell-a", generation=3,
        state="admitted", candidate_sha="b" * 40,
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO submitted_verdicts(event_id, project_key, issue_id, "
            "candidate_sha, reviewed_thread_id, reviewed_generation, "
            "verdict_json, state, created_at, updated_at) VALUES "
            "('evt-verdicted', ?, 'ENG-9', ?, 'cell-a', 3, '{}', 'settled', ?, ?)",
            (PROJECT, "a" * 40, NOW.isoformat(), NOW.isoformat()),
        )
    untouched_before = [
        tuple(row)
        for row in database.execute(
            "SELECT * FROM wake_deliveries WHERE event_id != 'evt-held' "
            "ORDER BY rowid"
        )
    ]

    store.rotate_seat(
        PROJECT, expected_thread_id="cell-a", expected_generation=3, seat_ref=CELL_B
    )

    held = database.execute(
        "SELECT * FROM wake_deliveries WHERE event_id = 'evt-held'"
    ).fetchone()
    assert held["state"] == "pending"
    for field in (
        "thread_id", "generation", "claim_token", "dispatch_key",
        "dispatch_thread_id", "dispatch_generation", "dispatched_at",
        "input_digest", "admission_kind", "admission_proof_json", "admitted_at",
    ):
        assert held[field] is None, field
    assert [
        tuple(row)
        for row in database.execute(
            "SELECT * FROM wake_deliveries WHERE event_id != 'evt-held' "
            "ORDER BY rowid"
        )
    ] == untouched_before
    requeued = database.execute(
        "SELECT aggregate_id FROM events "
        "WHERE event_type = 'wake.requeued_for_seat_rotation'"
    ).fetchall()
    assert [row["aggregate_id"] for row in requeued] == [f"wake:{PROJECT}:evt-held"]
    # The pending wake re-enables the heartbeat, in the same transaction.
    assert _row(database)["heartbeat_enabled"] == 1


CODEX_THREAD = "019f-codex-thread"


def _seed_codex_channel(database: Database, *, generation: int = 5) -> None:
    """The state every live project is in before its flip: a ``ready``
    reviewer channel that belongs to a Codex App-Server thread."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels(project_key, thread_id, generation, "
            "state, integration_branch, model, provider, model_verified_at, "
            "heartbeat_enabled, created_at, updated_at) "
            "VALUES (?, ?, ?, 'ready', 'main', 'gpt-5.6-sol', 'openai', ?, 0, ?, ?)",
            (
                PROJECT,
                CODEX_THREAD,
                generation,
                NOW.isoformat(),
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )


def _reshape_wake(database: Database, event_id: str, **columns: Any) -> None:
    assignments = ", ".join(f"{name} = ?" for name in columns)
    with database.transaction() as connection:
        connection.execute(
            f"UPDATE wake_deliveries SET {assignments} WHERE event_id = ?",
            (*columns.values(), event_id),
        )


def test_rotate_from_a_codex_thread_requeues_every_wake_the_old_binding_held(
    database: Database, project_config: ProjectConfig
) -> None:
    """The flip, with nothing Codex reachable (this store has no RPC at
    all): a wake ``delivered`` to the Codex thread, one ``claimed`` by a
    Codex delivery in flight, and one ``pending`` under a Codex dispatch
    receipt all come back as clean ``pending`` rows in the rotation's
    own transaction. ``admitted``, settled-verdict, never-dispatched and
    another project's wakes are untouched, whole row."""

    _seed_codex_channel(database, generation=5)
    _seed_worker_binding(database, cell_id="cell-b", generation=1, session_id="sess-b")
    store = _store(database, project_config)
    for index, event_id in enumerate(
        (
            "evt-delivered",
            "evt-claimed",
            "evt-dispatched",
            "evt-admitted",
            "evt-verdicted",
            "evt-fresh",
        )
    ):
        _seed_delivered_wake(
            database,
            event_id=event_id,
            thread_id=CODEX_THREAD,
            generation=5,
            candidate_sha=f"{index:x}" * 40,
        )
    _reshape_wake(
        database,
        "evt-claimed",
        state="claimed",
        thread_id=None,
        generation=None,
        claim_token="tok-codex",
        claim_expires_at="2099-01-01T00:00:00+00:00",
        admission_kind=None,
        admission_proof_json=None,
        admitted_at=None,
    )
    _reshape_wake(
        database,
        "evt-dispatched",
        state="pending",
        thread_id=None,
        generation=None,
        admission_kind=None,
        admission_proof_json=None,
        admitted_at=None,
    )
    _reshape_wake(database, "evt-admitted", state="admitted")
    _reshape_wake(
        database,
        "evt-fresh",
        state="pending",
        thread_id=None,
        generation=None,
        **{field: None for field in (
            "dispatch_key", "dispatch_thread_id", "dispatch_generation",
            "dispatched_at", "input_digest", "admission_kind",
            "admission_proof_json", "admitted_at",
        )},
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO submitted_verdicts(event_id, project_key, issue_id, "
            "candidate_sha, reviewed_thread_id, reviewed_generation, "
            "verdict_json, state, created_at, updated_at) VALUES "
            "('evt-verdicted', ?, 'ENG-9', ?, ?, 5, '{}', 'settled', ?, ?)",
            (PROJECT, "4" * 40, CODEX_THREAD, NOW.isoformat(), NOW.isoformat()),
        )
    requeue = ("evt-delivered", "evt-claimed", "evt-dispatched")
    untouched_before = [
        tuple(row)
        for row in database.execute(
            "SELECT * FROM wake_deliveries WHERE event_id NOT IN (?, ?, ?) "
            "ORDER BY rowid",
            requeue,
        )
    ]
    events_before = database.scalar("SELECT count(*) FROM events")

    channel = store.rotate_seat(
        PROJECT,
        expected_thread_id=CODEX_THREAD,
        expected_generation=5,
        seat_ref=CELL_B,
    )

    assert (channel.thread_id, channel.generation, channel.state) == (
        "cell-b",
        6,
        "ready",
    )
    assert (channel.model, channel.provider) == ("claude-fable-5-1", "anthropic")
    assert store.bound_seat(PROJECT) == BoundSeat(PROJECT, "cell-b", 6, 1, "sess-b")
    for event_id in requeue:
        row = database.execute(
            "SELECT * FROM wake_deliveries WHERE event_id = ?", (event_id,)
        ).fetchone()
        assert row["state"] == "pending", event_id
        for field in (
            "thread_id", "generation", "claim_token", "claim_expires_at",
            "dispatch_key", "dispatch_thread_id", "dispatch_generation",
            "dispatched_at", "input_digest", "admission_kind",
            "admission_proof_json", "admitted_at",
        ):
            assert row[field] is None, (event_id, field)
    assert [
        tuple(row)
        for row in database.execute(
            "SELECT * FROM wake_deliveries WHERE event_id NOT IN (?, ?, ?) "
            "ORDER BY rowid",
            requeue,
        )
    ] == untouched_before
    journal = [
        (row["aggregate_id"], json.loads(row["payload_json"]))
        for row in database.execute(
            "SELECT aggregate_id, payload_json FROM events "
            "WHERE event_type = 'wake.requeued_for_seat_rotation' ORDER BY sequence"
        )
    ]
    assert [aggregate for aggregate, _ in journal] == [
        f"wake:{PROJECT}:{event_id}" for event_id in requeue
    ]
    assert [
        (
            payload["prior_state"],
            payload["prior_thread_id"],
            payload["prior_generation"],
            payload["new_thread_id"],
            payload["new_generation"],
        )
        for _, payload in journal
    ] == [
        ("delivered", CODEX_THREAD, 5, "cell-b", 6),
        ("claimed", CODEX_THREAD, 5, "cell-b", 6),
        ("dispatched", CODEX_THREAD, 5, "cell-b", 6),
    ]
    # Three hand-backs plus the rotation itself: nothing else journaled.
    assert database.scalar("SELECT count(*) FROM events") == events_before + 4

    # A replay of the identical rotation writes nothing.
    before = _durable_state(database)
    replay = store.rotate_seat(
        PROJECT,
        expected_thread_id=CODEX_THREAD,
        expected_generation=5,
        seat_ref=CELL_B,
    )
    assert (replay.thread_id, replay.generation) == ("cell-b", 6)
    assert _durable_state(database) == before


def test_a_late_success_from_the_voided_codex_claim_cannot_deliver(
    database: Database, project_config: ProjectConfig
) -> None:
    """Competing mutation: the Codex deliverer whose claim the rotation
    voided reports success afterwards -- its token and its channel
    compare-and-swap both miss, and the wake stays ``pending``."""

    _seed_codex_channel(database, generation=5)
    _seed_worker_binding(database, cell_id="cell-b", generation=1, session_id="sess-b")
    store = _store(database, project_config)
    _seed_delivered_wake(
        database, event_id="evt-claimed", thread_id=CODEX_THREAD, generation=5
    )
    _reshape_wake(
        database,
        "evt-claimed",
        state="claimed",
        thread_id=None,
        generation=None,
        claim_token="tok-codex",
        claim_expires_at="2099-01-01T00:00:00+00:00",
        admission_kind=None,
        admission_proof_json=None,
        admitted_at=None,
    )
    store.rotate_seat(
        PROJECT,
        expected_thread_id=CODEX_THREAD,
        expected_generation=5,
        seat_ref=CELL_B,
    )
    before = _durable_state(database)

    late = store.record_wake_delivery_success(
        PROJECT,
        event_id="evt-claimed",
        claim_token="tok-codex",
        thread_id=CODEX_THREAD,
        generation=5,
        candidate_sha="d" * 40,
    )

    assert late is False
    assert _durable_state(database) == before


def test_model_proven_reads_the_package_at_the_channel_key_after_a_rotation(
    database: Database, project_config: ProjectConfig
) -> None:
    """The ONE merger package key is the channel's own ``(thread_id,
    generation)``: rotating ``(cell-a, 3)`` onto cell-b at worker
    generation 1 yields channel ``(cell-b, 4)``, proven by the package
    bound at ``(cell-b, 4)`` -- the key ``duo_check``, ``roles status``,
    the daemon's seat adoption and the project pair all read."""

    package_store = _bind_matching_package(
        database, seat_id="cell-b", generation=4, model="claude-fable-5-1"
    )
    store = _store(database, project_config, package_store=package_store)
    _seed_worker_binding(database, cell_id="cell-a", generation=3, session_id="sess-a")
    _seed_worker_binding(database, cell_id="cell-b", generation=1, session_id="sess-b")
    _run(
        store.ensure_thread(
            PROJECT,
            seat_ref=SeatRef("claude-code", PROJECT, "merger", "cell-a", 3, "sess-a"),
        )
    )
    assert store.model_proven(PROJECT) is False

    store.rotate_seat(
        PROJECT, expected_thread_id="cell-a", expected_generation=3, seat_ref=CELL_B
    )

    assert _row(database)["model_verified_at"] == NOW.isoformat()
    assert store.model_proven(PROJECT) is True


def test_a_package_at_the_seat_worker_generation_proves_nothing(
    database: Database, project_config: ProjectConfig
) -> None:
    """The seat's WORKER generation is never the package key: a merger
    package bound at ``(cell-b, 1)`` leaves channel ``(cell-b, 4)``
    unverified and unproven."""

    package_store = _bind_matching_package(
        database, seat_id="cell-b", generation=1, model="claude-fable-5-1"
    )
    store = _store(database, project_config, package_store=package_store)
    _seed_worker_binding(database, cell_id="cell-a", generation=3, session_id="sess-a")
    _seed_worker_binding(database, cell_id="cell-b", generation=1, session_id="sess-b")
    _run(
        store.ensure_thread(
            PROJECT,
            seat_ref=SeatRef("claude-code", PROJECT, "merger", "cell-a", 3, "sess-a"),
        )
    )

    store.rotate_seat(
        PROJECT, expected_thread_id="cell-a", expected_generation=3, seat_ref=CELL_B
    )

    assert _row(database)["model_verified_at"] is None
    assert store.model_proven(PROJECT) is False


# -- resolve_uncertain_channel ------------------------------------------------


def test_resolve_uncertain_channel_requires_the_active_worker_binding(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _store(database, project_config)
    seat_ref = SeatRef("claude-code", PROJECT, "merger", "cell-a", 1, "sess-a")
    _run(store.ensure_thread(PROJECT, seat_ref=seat_ref))
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET state = 'uncertain' WHERE project_key = ?",
            (PROJECT,),
        )
    before = dict(_row(database))
    # No active worker_bindings row at all for cell-a/generation 1.

    with pytest.raises(StaleChannelError):
        _run(
            store.resolve_uncertain_channel(
                PROJECT, expected_thread_id="cell-a", expected_generation=1
            )
        )

    assert dict(_row(database)) == before


def test_resolve_uncertain_channel_recovers_to_ready(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _store(database, project_config)
    seat_ref = SeatRef("claude-code", PROJECT, "merger", "cell-a", 1, "sess-a")
    _run(store.ensure_thread(PROJECT, seat_ref=seat_ref))
    _seed_worker_binding(database, cell_id="cell-a", generation=1, session_id="sess-a")
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET state = 'uncertain' WHERE project_key = ?",
            (PROJECT,),
        )

    channel = _run(
        store.resolve_uncertain_channel(
            PROJECT, expected_thread_id="cell-a", expected_generation=1
        )
    )

    assert channel.state == "ready"


def test_resolve_uncertain_channel_recovers_a_rotated_channel_by_cell(
    database: Database, project_config: ProjectConfig
) -> None:
    """I2a: channel ``(cell-b, 4)`` over worker generation 1 recovers;
    the SAME cell re-seated at worker generation 2 no longer matches
    the bound seat and refuses with zero writes."""

    store = _rotate_a3_to_b1(database, project_config)
    store.rotate_seat(
        PROJECT, expected_thread_id="cell-a", expected_generation=3, seat_ref=CELL_B
    )
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET state = 'uncertain' WHERE project_key = ?",
            (PROJECT,),
        )

    channel = _run(
        store.resolve_uncertain_channel(
            PROJECT, expected_thread_id="cell-b", expected_generation=4
        )
    )
    assert channel.state == "ready"

    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET state = 'uncertain' WHERE project_key = ?",
            (PROJECT,),
        )
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired' WHERE cell_id = 'cell-b'"
        )
    _seed_worker_binding(database, cell_id="cell-b", generation=2, session_id="sess-b2")
    before = _durable_state(database)

    with pytest.raises(StaleChannelError):
        _run(
            store.resolve_uncertain_channel(
                PROJECT, expected_thread_id="cell-b", expected_generation=4
            )
        )

    assert _durable_state(database) == before


def test_resolve_uncertain_channel_honors_extra_conflict_check(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _store(database, project_config)
    seat_ref = SeatRef("claude-code", PROJECT, "merger", "cell-a", 1, "sess-a")
    _run(store.ensure_thread(PROJECT, seat_ref=seat_ref))
    _seed_worker_binding(database, cell_id="cell-a", generation=1, session_id="sess-a")
    with database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET state = 'uncertain' WHERE project_key = ?",
            (PROJECT,),
        )
    before = dict(_row(database))

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        _run(
            store.resolve_uncertain_channel(
                PROJECT,
                expected_thread_id="cell-a",
                expected_generation=1,
                extra_conflict_check=lambda: "verdict_outstanding",
            )
        )

    assert excinfo.value.reason == "verdict_outstanding"
    assert dict(_row(database)) == before


# -- thread_status (activity) -------------------------------------------------


def test_thread_status_none_for_an_unknown_thread(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _store(database, project_config)
    assert _run(store.thread_status("no-such-cell")) is None


def test_thread_status_idle_with_no_outstanding_wake(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _store(database, project_config)
    seat_ref = SeatRef("claude-code", PROJECT, "merger", "cell-a", 1, "sess-a")
    _run(store.ensure_thread(PROJECT, seat_ref=seat_ref))

    assert _run(store.thread_status("cell-a")) == "idle"


def _seed_received_packet(
    database: Database, *, packet_id: str, dispatch_key: str, subject: str,
    packet_type: str = "review_wake",
) -> None:
    # ``seat_packets`` (migration 0128) is already part of the real,
    # migrated schema -- insert directly into it rather than creating a
    # second, colliding table.
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO seat_packets("
            "packet_id, packet_type, project_key, role, seat_id, "
            "seat_generation, session_id, subject_ref, dispatch_key, "
            "body, body_sha256, state, created_at) "
            "VALUES (?, ?, ?, 'merger', 'cell-a', 1, 'sess-a', ?, ?, "
            "'body', 'sha', 'received', ?)",
            (packet_id, packet_type, PROJECT, subject, dispatch_key, NOW.isoformat()),
        )


def test_thread_status_is_active_only_while_the_received_packets_wake_is_open(
    database: Database, project_config: ProjectConfig
) -> None:
    """M4: ``received`` is terminal for a packet, so the packet counts
    only while the exact wake it carries is still open -- and the seat
    is ``idle`` again once that wake settles, not ``active`` forever
    after its first fetch."""

    store = _store(database, project_config)
    seat_ref = SeatRef("claude-code", PROJECT, "merger", "cell-a", 1, "sess-a")
    _run(store.ensure_thread(PROJECT, seat_ref=seat_ref))
    _seed_delivered_wake(
        database, event_id="evt-1", thread_id="cell-a", generation=1, state="pending"
    )
    dispatch_key = "evt-1-key".ljust(64, "0")
    _seed_received_packet(
        database, packet_id="a" * 32, dispatch_key=dispatch_key,
        subject=f"wake:{PROJECT}:evt-1",
    )

    # Fetched, admission not committed yet: the seat is working on it.
    assert _run(store.thread_status("cell-a")) == "active"

    with database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET state = 'delivered' WHERE event_id = 'evt-1'"
        )
    assert _run(store.thread_status("cell-a")) == "active"

    with database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET state = 'completed' WHERE event_id = 'evt-1'"
        )
    # The packet is STILL ``received`` -- and the seat is idle.
    assert _run(store.thread_status("cell-a")) == "idle"


def test_thread_status_ignores_a_received_packet_with_no_open_work_at_all(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _store(database, project_config)
    seat_ref = SeatRef("claude-code", PROJECT, "merger", "cell-a", 1, "sess-a")
    _run(store.ensure_thread(PROJECT, seat_ref=seat_ref))
    _seed_received_packet(
        database, packet_id="b" * 32, dispatch_key="f" * 64,
        subject=f"wake:{PROJECT}:evt-gone",
    )

    assert _run(store.thread_status("cell-a")) == "idle"


# -- every other RPC-only method: typed refusal ------------------------------

_UNSUPPORTED_METHODS = (
    "_prove_adopted_identity",
    "archive_task",
    "verify_chatgpt_auth",
    "read_rate_limits",
    "interrupt",
    "_resume_thread_rpc",
    "_load_persisted_thread",
    "_read_thread",
    "discover_existing_sol_tasks",
    "_create",
    "_restore_visibility",
    "_resolve_pinned_section",
    "deliver_contract",
    "_set_goal",
)


@pytest.mark.parametrize("method_name", _UNSUPPORTED_METHODS)
def test_every_other_rpc_method_raises_typed_refusal(
    database: Database, project_config: ProjectConfig, method_name: str
) -> None:
    store = _store(database, project_config)
    method = getattr(store, method_name)
    with pytest.raises(SeatRuntimeUnsupported) as excinfo:
        _run(method())
    assert excinfo.value.method_name == method_name


def test_no_rpc_attribute_exists_at_all(
    database: Database, project_config: ProjectConfig
) -> None:
    store = _store(database, project_config)
    assert not hasattr(store, "_rpc")
    assert not hasattr(store, "_contract")
    assert not hasattr(store, "_timeout")


# -- the guard test -----------------------------------------------------------

#: Every ``ChannelStore`` protocol method (``codex_queue.py`` ~L512-613)
#: plus every method ``MergerTurnService`` calls directly on the store
#: (the binding design's exact list) -- none of these may reach
#: ``self._rpc`` through ``SeatReviewerChannels``'s MRO.
GUARD_METHOD_NAMES = (
    # ChannelStore protocol
    "read_channel",
    "record_delivery_failure",
    "register_wake",
    "record_wake_delivery_success",
    "record_wake_attempt_failed",
    "record_wake_publication_refused",
    "record_wake_dispatch",
    "wake_dispatch",
    "clear_wake_dispatch",
    "ci_repair_wake",
    "claim_ci_repair_delivery",
    "mark_ci_repair_delivered",
    "record_ci_repair_attempt_failed",
    "record_ci_repair_dispatch",
    "clear_ci_repair_dispatch",
    # MergerTurnService's own direct use of the store
    "admitted_stack_binding",
    "complete_admitted_wake",
    "complete_admitted_wake_in",
    "next_releasable_candidate",
    "releasable_exact_candidate",
    "release_delivered_wake",
    "admit_wake",
)


@pytest.mark.parametrize("method_name", GUARD_METHOD_NAMES)
def test_guard_no_channel_store_or_merger_turn_service_method_touches_rpc(
    method_name: str,
) -> None:
    method = getattr(SeatReviewerChannels, method_name)
    source = inspect.getsource(method)
    assert "self._rpc" not in source, (
        f"{method_name!r} (resolved via SeatReviewerChannels's MRO) "
        "references self._rpc, which does not exist on this class"
    )


def test_guard_covers_every_channel_lifecycle_override_too() -> None:
    """The seven explicitly-overridden channel-lifecycle methods
    (design section (a) item 4) are ALSO free of ``self._rpc`` --
    proven directly rather than only by omission from
    :data:`GUARD_METHOD_NAMES`."""

    for name in (
        "ensure_thread",
        "ensure_thread_owner_aware",
        "thread_status",
        "resolve_uncertain_channel",
        "begin_replacement",
        "complete_replacement",
        "model_proven",
    ):
        source = inspect.getsource(getattr(SeatReviewerChannels, name))
        assert "self._rpc" not in source


def _run(coro: Any) -> Any:
    import asyncio

    return asyncio.run(coro)
