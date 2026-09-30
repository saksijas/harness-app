"""INFRA-593: a composed target never acknowledged is expired by the daemon
maintenance tick, against a migrated state database seeded like a live
idle-dispatch seat (``tests.test_cli``'s Stop-hook idle-boundary fixture,
the same one ``tests/test_work_park.py`` drives)."""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.git import WorktreeGit
from hermes_orchestrator.graph_lifecycle import bind_node_in
from hermes_orchestrator.issue_targeting import (
    TargetActivationRefused,
    acknowledge_target_in,
)
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.project_pauses import ProjectPauses
from hermes_orchestrator.project_work_graph import WorkGraphStore, roadmap_node_id
from hermes_orchestrator.target_expiry import (
    TARGET_EXPIRED_EVENT,
    expire_target,
    expire_unacknowledged_targets,
    expiry_blocker_in,
)
from hermes_orchestrator.worktrees import OBLIGATION_QUERIES
from tests.test_cli import (
    _ack_idle_dispatch,
    _extract_offer,
    _FakeTargetWorktreeGit,
    _IdleLinear,
    _patch_idle_linear,
    _poll_at_idle_boundary,
    _seed_idle_dispatch,
    base_arguments,
    invoke,
)
from tests.test_explain import _claim, _wake
from tests.test_lead_intake import SESSION
from tests.test_supervisor import FakeService

ISSUE = "INFRA-9"
TIMEOUT_MINUTES = 30


@pytest.fixture
def seat(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    _seed_idle_dispatch(configured_repo[1])
    _patch_idle_linear(monkeypatch, _IdleLinear())
    return configured_repo


def _rows(state_dir: Path, sql: str, *params: object) -> list[tuple[Any, ...]]:
    database = Database.open(state_dir / "state.db")
    try:
        return [tuple(row) for row in database.execute(sql, params).fetchall()]
    finally:
        database.close()


def _dump(state_dir: Path) -> list[str]:
    connection = sqlite3.connect(state_dir / "state.db")
    try:
        return list(connection.iterdump())
    finally:
        connection.close()


def _events(state_dir: Path, event_type: str) -> list[dict[str, Any]]:
    return [
        json.loads(str(row[0]))
        for row in _rows(
            state_dir,
            "SELECT payload_json FROM events WHERE event_type = ? ORDER BY sequence",
            event_type,
        )
    ]


def _target(state_dir: Path) -> dict[str, str]:
    [row] = _rows(
        state_dir,
        "SELECT assignment_id, state, work_claim_id, worktree_lease_id, "
        "created_at FROM lead_assignments WHERE issue_id = ? "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        ISSUE,
    )
    keys = ("assignment_id", "state", "claim_id", "lease_id", "created_at")
    return dict(zip(keys, (str(value) for value in row), strict=True))


def _age(state_dir: Path, assignment_id: str, minutes: int) -> str:
    """Backdate one composed target's publication to ``minutes`` ago."""

    stamp = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat()
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE lead_assignments SET created_at = ? WHERE assignment_id = ?",
                (stamp, assignment_id),
            )
    finally:
        database.close()
    return stamp


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _checkout(state_dir: Path, lease_id: str) -> Path:
    """Make the lease's (fixture) directory a REAL git checkout whose clean
    HEAD is exactly the fetched ``<remote>/main`` -- the shape a freshly
    composed target leaves: cut from the integration branch, never worked."""

    [(raw, remote)] = _rows(
        state_dir,
        "SELECT path, remote FROM worktree_leases WHERE lease_id = ?",
        lease_id,
    )
    path = Path(str(raw))
    _git(path, "init", "-q")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "--allow-empty", "-m", "base")
    _git(path, "update-ref", f"refs/remotes/{remote}/main", "HEAD")
    return path


def _compose(seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> dict:
    poll = _poll_at_idle_boundary(seat, monkeypatch)
    assert "HERMES_ASSIGNMENT_READY" in json.loads(poll.stdout)["reason"], poll
    target = _target(seat[1])
    assert target["state"] == "published"
    return {**target, "poll": poll, "path": _checkout(seat[1], target["lease_id"])}


def _expire(state_dir: Path, assignment_id: str) -> Any:
    """``expire_target`` on its own connection with the real ``WorktreeGit``."""

    database = Database.open(state_dir / "state.db")
    try:
        return expire_target(
            database,
            events=EventStore(database),
            assignment_id=assignment_id,
            timeout=timedelta(minutes=TIMEOUT_MINUTES),
            now=lambda: datetime.now(UTC),
            git=WorktreeGit(),
            integration_branch="main",
        )
    finally:
        database.close()


class _Custodian:
    """Stands in for ``WorktreeCustodian.reclaim_requested`` (the real one
    needs a git checkout): it re-runs the custodian's own
    ``assignment_live``/``claim_active`` obligation queries -- the two a
    composed target holds -- and reclaims each requested lease only when
    both are clear, the way the real custodian would."""

    def __init__(self) -> None:
        self.reclaimed: list[str] = []
        self.deferred: list[str] = []

    def reclaim_requested(
        self, project_key: str, *, limit: int, integration_branch: str
    ) -> dict[str, list[object]]:
        del limit, integration_branch
        database = Database.open(self.state_dir / "state.db")
        try:
            with database.transaction() as connection:
                rows = connection.execute(
                    "SELECT lease_id, issue_id, path FROM worktree_leases "
                    "WHERE project_key = ? AND cleanup_requested_at IS NOT NULL "
                    "AND state IN ('active', 'checkpointed')",
                    (project_key,),
                ).fetchall()
                for row in rows:
                    held = (
                        connection.execute(
                            OBLIGATION_QUERIES["assignment_live"],
                            (row["lease_id"], project_key, row["issue_id"]),
                        ).fetchall()
                        + connection.execute(
                            OBLIGATION_QUERIES["claim_active"],
                            (project_key, row["issue_id"]),
                        ).fetchall()
                    )
                    if held:
                        self.deferred.append(str(row["lease_id"]))
                        continue
                    connection.execute(
                        "UPDATE worktree_leases SET state = 'reclaimed' "
                        "WHERE lease_id = ?",
                        (row["lease_id"],),
                    )
                    shutil.rmtree(row["path"], ignore_errors=True)
                    self.reclaimed.append(str(row["lease_id"]))
        finally:
            database.close()
        return {"reclaimed": self.reclaimed, "deferred": [], "archived": []}

    state_dir: Path


async def _tick(
    state_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    custodian: _Custodian | None = None,
) -> None:
    """One real daemon maintenance tick (``cli._run_daemon(once=True)``)."""

    import hermes_orchestrator.cli as cli_module

    monkeypatch.setattr(
        cli_module,
        "_reclaim_untracked_worktrees",
        lambda **_: {"reclaimed": [], "deferred": [], "archived": []},
    )
    # The expiry's checkout probe runs real git against the lease path.
    monkeypatch.setattr(cli_module, "WorktreeGit", WorktreeGit)
    custodian = custodian or _Custodian()
    custodian.state_dir = state_dir
    project = SimpleNamespace(
        repo_path=state_dir / "repo",
        integration_branch="main",
        lead_cwd=state_dir / "lead",
        review_lane_cwd=state_dir / "review",
    )
    database = Database.open(state_dir / "state.db")
    try:
        await cli_module._run_daemon(
            FakeService(),
            once=True,
            interval=60,
            database=database,
            projects=("demo",),
            target_ack_timeout_minutes=TIMEOUT_MINUTES,
            worktree_custodian=custodian,  # type: ignore[arg-type]
            worktree_projects={"demo": project},  # type: ignore[dict-item]
            worktree_state_dir=state_dir / "runtime",
        )
    finally:
        database.close()


def _explain(seat: tuple[Path, Path]) -> dict[str, Any]:
    result = invoke([*base_arguments(seat), "explain", "issue", ISSUE, "--json"])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _state(state_dir: Path, table: str, key: str, value: str) -> str:
    [(state,)] = _rows(state_dir, f"SELECT state FROM {table} WHERE {key} = ?", value)
    return str(state)


# -- normal success, replay, follow-on ----------------------------------------


@pytest.mark.asyncio
async def test_expired_target_is_unwound_journaled_and_dispatched_again(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = seat[1]
    target = _compose(seat, monkeypatch)
    published_at = _age(state_dir, target["assignment_id"], TIMEOUT_MINUTES + 15)

    # explain names the unacknowledged target, its age and the ACK.
    explained = _explain(seat)
    fact = explained["unacknowledged_target"]
    assert fact["assignment_id"] == target["assignment_id"]
    assert fact["session_id"] == SESSION
    assert fact["timeout_minutes"] == TIMEOUT_MINUTES
    assert fact["age_seconds"] >= (TIMEOUT_MINUTES + 15) * 60
    assert fact["expired"] is True
    assert explained["next"]["stage"] == "queued_ready"
    # Past the timeout the daemon owns the next step (N5).
    assert explained["next"]["command"] is None
    assert "past the 30m ack timeout" in explained["next"]["reason"]
    human = invoke([*base_arguments(seat), "explain", "issue", ISSUE])
    assert f"unacknowledged target: {target['assignment_id']}" in human.stdout
    assert "expired" in human.stdout

    custodian = _Custodian()
    await _tick(state_dir, monkeypatch, custodian)

    assert _state(
        state_dir, "lead_assignments", "assignment_id", target["assignment_id"]
    ) == ("superseded")
    assert _state(state_dir, "work_claims", "claim_id", target["claim_id"]) == (
        "closed"
    )
    # The same tick's custodian found nothing holding the lease any more.
    assert custodian.reclaimed == [target["lease_id"]]
    assert custodian.deferred == []
    assert _state(state_dir, "admitted_issues", "issue_id", ISSUE) == "queued"

    [expired] = _events(state_dir, TARGET_EXPIRED_EVENT)
    assert expired["assignment_id"] == target["assignment_id"]
    assert expired["work_claim_id"] == target["claim_id"]
    assert expired["worktree_lease_id"] == target["lease_id"]
    assert expired["session_id"] == SESSION
    assert expired["cell_id"] == "cell-demo"
    assert expired["published_at"] == published_at
    assert expired["timeout_minutes"] == TIMEOUT_MINUTES
    assert expired["age_seconds"] >= (TIMEOUT_MINUTES + 15) * 60
    assert expired["issue_state"] == "queued"
    assert expired["lease_cleanup_requested"] is True
    assert "was not acknowledged within 30 minutes" in expired["reason"]
    [superseded] = _events(state_dir, "assignment.superseded")
    assert superseded["reason"].startswith("INFRA-593: ")
    [cleanup] = _events(state_dir, "worktree.cleanup_requested")
    assert cleanup["reason"].startswith("INFRA-593: ")
    assert len(_events(state_dir, "work_claim.closed")) == 1
    assert _explain(seat)["unacknowledged_target"] is None

    # Replay: a second tick finds nothing published and writes nothing
    # to the lifecycle rows or the journal of this issue.
    before = _dump(state_dir)
    await _tick(state_dir, monkeypatch)
    after = set(_dump(state_dir)) - set(before)
    assert not any(
        table in line
        for line in after
        for table in ("lead_assignments", "work_claims", "worktree_leases")
    ), after
    assert len(_events(state_dir, TARGET_EXPIRED_EVENT)) == 1

    # Follow-on: the idle boundary dispatches the requeued issue again,
    # on a fresh claim and lease, and its ACK activates it.
    again = _compose(seat, monkeypatch)
    assert again["assignment_id"] != target["assignment_id"]
    assert again["claim_id"] != target["claim_id"]
    assert again["lease_id"] != target["lease_id"]
    packet_id, token = _extract_offer(json.loads(again["poll"].stdout)["reason"])
    assert packet_id == again["assignment_id"]
    assert _ack_idle_dispatch(seat, packet_id, token).exit_code == 0
    assert _state(state_dir, "admitted_issues", "issue_id", ISSUE) == ("in_development")


def test_expired_issue_can_be_targeted_again_through_target_issue(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = seat[1]
    target = _compose(seat, monkeypatch)
    _age(state_dir, target["assignment_id"], TIMEOUT_MINUTES + 1)
    result = _expire(state_dir, target["assignment_id"])
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE worktree_leases SET state = 'reclaimed' WHERE lease_id = ?",
                (target["lease_id"],),
            )
    finally:
        database.close()
    assert result.outcome == "expired"
    shutil.rmtree(
        _rows(
            state_dir,
            "SELECT path FROM worktree_leases WHERE lease_id = ?",
            target["lease_id"],
        )[0][0],
        ignore_errors=True,
    )

    import hermes_orchestrator.cli as cli_module

    monkeypatch.setattr(cli_module, "WorktreeGit", _FakeTargetWorktreeGit)
    monkeypatch.setattr(
        cli_module,
        "_LazyLinearReads",
        lambda keychain: SimpleNamespace(
            get_issue=lambda issue_id: SimpleNamespace(status="Todo")
        ),
    )
    targeted = invoke(
        [
            *base_arguments(seat),
            "target-issue",
            ISSUE,
            "--project",
            "demo",
            "--cell",
            "cell-demo",
            "--session",
            SESSION,
            "--instruction",
            "retarget INFRA-9 after its expired target",
            "--json",
        ]
    )
    assert targeted.exit_code == 0, targeted.output
    fresh = _target(state_dir)
    assert fresh["state"] == "published"
    assert fresh["assignment_id"] != target["assignment_id"]


# -- untouched cases ----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_target_inside_its_timeout_is_untouched(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = seat[1]
    target = _compose(seat, monkeypatch)
    _age(state_dir, target["assignment_id"], TIMEOUT_MINUTES - 5)
    explained = _explain(seat)
    fact = explained["unacknowledged_target"]
    assert fact["expired"] is False
    assert fact["expires_at"]
    assert explained["next"]["command"] == (
        f"hermes-orchestrator target-issue-ack {target['assignment_id']} "
        f"--session {SESSION}"
    )

    before = _dump(state_dir)
    await _tick(state_dir, monkeypatch)
    assert _events(state_dir, TARGET_EXPIRED_EVENT) == []
    assert _target(state_dir)["state"] == "published"
    assert _state(state_dir, "work_claims", "claim_id", target["claim_id"]) == (
        "active"
    )
    assert not any(
        "lead_assignments" in line or "worktree_leases" in line
        for line in set(_dump(state_dir)) - set(before)
    )


@pytest.mark.asyncio
async def test_an_acknowledged_target_is_untouched(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = seat[1]
    target = _compose(seat, monkeypatch)
    packet_id, token = _extract_offer(json.loads(target["poll"].stdout)["reason"])
    assert _ack_idle_dispatch(seat, packet_id, token).exit_code == 0
    _age(state_dir, target["assignment_id"], TIMEOUT_MINUTES + 60)

    await _tick(state_dir, monkeypatch)
    assert _events(state_dir, TARGET_EXPIRED_EVENT) == []
    assert _target(state_dir)["state"] == "acknowledged"
    assert _state(state_dir, "work_claims", "claim_id", target["claim_id"]) == (
        "active"
    )
    assert _state(state_dir, "admitted_issues", "issue_id", ISSUE) == ("in_development")
    assert _explain(seat)["unacknowledged_target"] is None


# -- competing mutation: ACK against expiry -----------------------------------


def _expire_on_own_connection(
    state_dir: Path, assignment_id: str, outcome: dict[str, Any]
) -> None:
    """One expiry on a connection this thread opens (SQLite connections
    are per thread), exactly as the daemon's own tick runs it."""

    outcome["expiry"] = _expire(state_dir, assignment_id)


def _ack_on_own_connection(
    state_dir: Path, assignment_id: str, outcome: dict[str, Any]
) -> None:
    """The strict ACK (``acknowledge_target_in``, the one every ACK path
    runs) in its own ``BEGIN IMMEDIATE`` on its own connection."""

    database = Database.open(state_dir / "state.db")
    try:
        events = EventStore(database)
        with database.transaction() as connection:
            acknowledge_target_in(
                connection,
                database=database,
                events=events,
                assignments=LeadAssignments(database, events=events),
                assignment_id=assignment_id,
                session_id=SESSION,
                slot_limit=6,
            )
    except TargetActivationRefused as error:
        outcome["ack"] = str(error)
    else:
        outcome["ack"] = "acknowledged"
    finally:
        database.close()


def test_ack_holding_the_write_lock_wins_and_the_expiry_is_a_noop(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = seat[1]
    target = _compose(seat, monkeypatch)
    _age(state_dir, target["assignment_id"], TIMEOUT_MINUTES + 10)
    inside = threading.Event()
    release = threading.Event()
    outcome: dict[str, Any] = {}
    real_acknowledge_in = LeadAssignments.acknowledge_in

    def held_acknowledge_in(self: LeadAssignments, *args: Any, **kwargs: Any) -> Any:
        # Park the ACK INSIDE its transaction, after it consumed the
        # packet, so the expiry provably contends with an uncommitted ACK.
        result = real_acknowledge_in(self, *args, **kwargs)
        inside.set()
        release.wait(timeout=30)
        return result

    monkeypatch.setattr(LeadAssignments, "acknowledge_in", held_acknowledge_in)
    acker = threading.Thread(
        target=_ack_on_own_connection,
        args=(state_dir, target["assignment_id"], outcome),
    )
    expirer = threading.Thread(
        target=_expire_on_own_connection,
        args=(state_dir, target["assignment_id"], outcome),
    )
    try:
        acker.start()
        assert inside.wait(timeout=30)
        expirer.start()
        time.sleep(0.5)
        # Waiting on BEGIN IMMEDIATE behind the ACK's write lock.
        assert expirer.is_alive()
        release.set()
        acker.join(timeout=30)
        expirer.join(timeout=30)
    finally:
        release.set()

    assert outcome["ack"] == "acknowledged"
    assert outcome["expiry"].outcome == "not_published"
    assert outcome["expiry"].detail == "acknowledged"
    assert _target(state_dir)["state"] == "acknowledged"
    assert _events(state_dir, TARGET_EXPIRED_EVENT) == []
    assert _state(state_dir, "work_claims", "claim_id", target["claim_id"]) == (
        "active"
    )
    assert _state(state_dir, "admitted_issues", "issue_id", ISSUE) == ("in_development")


def test_expiry_holding_the_write_lock_wins_and_the_ack_is_refused(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = seat[1]
    target = _compose(seat, monkeypatch)
    _age(state_dir, target["assignment_id"], TIMEOUT_MINUTES + 10)
    inside = threading.Event()
    release = threading.Event()
    outcome: dict[str, Any] = {}
    real_append = EventStore.append

    def held_append(self: EventStore, connection: Any, event: Any) -> Any:
        # Park the expiry INSIDE its transaction, after its last write,
        # so the ACK provably contends with an uncommitted expiry.
        record = real_append(self, connection, event)
        if event.event_type == TARGET_EXPIRED_EVENT:
            inside.set()
            release.wait(timeout=30)
        return record

    monkeypatch.setattr(EventStore, "append", held_append)
    expirer = threading.Thread(
        target=_expire_on_own_connection,
        args=(state_dir, target["assignment_id"], outcome),
    )
    acker = threading.Thread(
        target=_ack_on_own_connection,
        args=(state_dir, target["assignment_id"], outcome),
    )
    try:
        expirer.start()
        assert inside.wait(timeout=30)
        acker.start()
        time.sleep(0.5)
        assert acker.is_alive()
        release.set()
        expirer.join(timeout=30)
        acker.join(timeout=30)
    finally:
        release.set()

    assert outcome["expiry"].outcome == "expired"
    assert outcome["ack"] == (
        f"assignment {target['assignment_id']!r} is superseded, not published; "
        "only a published packet is acknowledged"
    )
    assert _target(state_dir)["state"] == "superseded"
    assert _state(state_dir, "admitted_issues", "issue_id", ISSUE) == "queued"
    assert len(_events(state_dir, TARGET_EXPIRED_EVENT)) == 1


def test_target_issue_ack_after_expiry_names_the_failed_predicate(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = seat[1]
    target = _compose(seat, monkeypatch)
    _age(state_dir, target["assignment_id"], TIMEOUT_MINUTES + 10)
    assert _expire(state_dir, target["assignment_id"]).outcome == "expired"

    before = _dump(state_dir)
    refused = invoke(
        [
            *base_arguments(seat),
            "target-issue-ack",
            target["assignment_id"],
            "--session",
            SESSION,
        ]
    )
    assert refused.exit_code == 1
    assert "was not acknowledged or could not be activated: " in refused.stderr
    assert "is superseded, not published" in refused.stderr
    assert f"next: hermes-orchestrator explain issue {ISSUE}" in refused.stderr
    assert _dump(state_dir) == before


# -- live work: the target is never the only holder ---------------------------


def _insert(state_dir: Path, seed: Any) -> None:
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction():
            seed(database)
    finally:
        database.close()


def _live_packet(database: Database) -> None:
    database.execute(
        "INSERT INTO subagent_packets(packet_id, issue_id, project_key, "
        "cell_id, session_id, generation, model_tier, effort, "
        "allowed_files_json, worktree, depends_on_json, red_test, "
        "verification_json, invariants, resource_note, state, created_at, "
        "updated_at) VALUES ('pkt-593', ?, 'demo', 'cell-demo', ?, 1, "
        "'sonnet', 'medium', '[]', '/wt', '[]', 't', '[]', 'i', 'r', "
        "'reserved', ?, ?)",
        (ISSUE, SESSION, datetime.now(UTC).isoformat(), datetime.now(UTC).isoformat()),
    )


def _dirty(path: Path) -> None:
    (path / "work.txt").write_text("uncommitted work\n")


def _advanced(path: Path) -> None:
    _git(path, "commit", "-q", "--allow-empty", "-m", "local work")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("seed_db", "seed_checkout", "detail"),
    [
        (
            lambda db: _wake(db, ISSUE, "d9" * 20),
            None,
            "requeue_candidate_wake_pending",
        ),
        (_live_packet, None, "requeue_live_packet"),
        (
            lambda db: _claim(db, "claim-other", ISSUE, "cell-demo", "review"),
            None,
            "requeue_live_claim",
        ),
        (None, _dirty, "checkout_modified"),
        (None, _advanced, "checkout_modified"),
    ],
    ids=["candidate_wake", "packet", "second_claim", "dirty", "advanced"],
)
async def test_a_due_target_with_other_live_work_is_never_expired(
    seat: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    seed_db: Any,
    seed_checkout: Any,
    detail: str,
) -> None:
    state_dir = seat[1]
    target = _compose(seat, monkeypatch)
    _age(state_dir, target["assignment_id"], TIMEOUT_MINUTES + 30)
    if seed_db is not None:
        _insert(state_dir, seed_db)
    if seed_checkout is not None:
        seed_checkout(target["path"])

    result = _expire(state_dir, target["assignment_id"])
    assert (result.outcome, result.detail) == ("live_work", detail)

    # The real daemon tick writes nothing to the target either.
    before = _dump(state_dir)
    await _tick(state_dir, monkeypatch)
    assert _events(state_dir, TARGET_EXPIRED_EVENT) == []
    assert _target(state_dir)["state"] == "published"
    assert _state(state_dir, "work_claims", "claim_id", target["claim_id"]) == (
        "active"
    )
    assert not any(
        "lead_assignments" in line or "worktree_leases" in line
        for line in set(_dump(state_dir)) - set(before)
    )


def test_the_tick_limit_counts_expiries_not_noops(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """N4: an older due target that stays a no-op must not use up the
    per-tick limit and starve an expirable one."""

    state_dir = seat[1]
    target = _compose(seat, monkeypatch)
    _age(state_dir, target["assignment_id"], TIMEOUT_MINUTES + 5)
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            # An older published target of another queued issue whose
            # claim is gone: due, listed first, and a no-op.
            for table, key, old, new in (
                ("admitted_issues", "issue_id", ISSUE, "INFRA-8"),
                (
                    "lead_assignments",
                    "assignment_id",
                    target["assignment_id"],
                    "asg-old",
                ),
            ):
                row = dict(
                    connection.execute(
                        f"SELECT * FROM {table} WHERE {key} = ?", (old,)
                    ).fetchone()
                )
                row[key] = new
                row["issue_id"] = "INFRA-8"
                # Every other uniquely keyed identity gets its own copy.
                for unique in ("instruction_id", "linear_issue_id", "identifier"):
                    if row.get(unique) is not None:
                        row[unique] = f"{row[unique]}-old"
                if table == "lead_assignments":
                    row["work_claim_id"] = "claim-gone"
                    row["worktree_lease_id"] = "lease-gone"
                    row["created_at"] = (
                        datetime.now(UTC) - timedelta(minutes=TIMEOUT_MINUTES + 90)
                    ).isoformat()
                    for unique in ("activation_key", "delivery_key"):
                        if unique in row and row[unique] is not None:
                            row[unique] = f"{row[unique]}-old"
                columns = ", ".join(row)
                connection.execute(
                    f"INSERT INTO {table}({columns}) VALUES "
                    f"({', '.join('?' for _ in row)})",
                    tuple(row.values()),
                )
        results = expire_unacknowledged_targets(
            database,
            events=EventStore(database),
            projects=("demo",),
            timeout_minutes=TIMEOUT_MINUTES,
            git=WorktreeGit(),
            integration_branches={"demo": "main"},
            limit=1,
        )
    finally:
        database.close()
    assert [(r.assignment_id, r.outcome) for r in results] == [
        ("asg-old", "claim_changed"),
        (target["assignment_id"], "expired"),
    ]


def test_explain_shows_the_unreclaimed_lease_cleanup_reason_after_expiry(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """N3: after the expiry, while the custodian defers the lease, explain
    names the lease and its ``cleanup_last_reason``."""

    state_dir = seat[1]
    target = _compose(seat, monkeypatch)
    _age(state_dir, target["assignment_id"], TIMEOUT_MINUTES + 5)
    assert _expire(state_dir, target["assignment_id"]).outcome == "expired"
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE worktree_leases SET cleanup_attempts = 1, "
                "cleanup_last_reason = 'process_running:proc-7' "
                "WHERE lease_id = ?",
                (target["lease_id"],),
            )
    finally:
        database.close()

    fact = _explain(seat)["expired_target"]
    assert fact["assignment_id"] == target["assignment_id"]
    assert fact["lease_id"] == target["lease_id"]
    assert fact["cleanup_last_reason"] == "process_running:proc-7"
    human = invoke([*base_arguments(seat), "explain", "issue", ISSUE]).stdout
    assert (
        f"expired target: {target['assignment_id']}" in human
        and "last cleanup reason: process_running:proc-7" in human
    ), human


# -- correction 983676cf: explain and activation judge the same node ---------


def _bind_roadmap_alias(state_dir: Path, *, prerequisite: str | None = None) -> str:
    """Bind a roadmap node to the admitted issue -- the ``queue-add
    --roadmap-node`` shape (``tests/test_development_cap_hold.py``'s
    ``_bind_planned_node``): the issue node is then parked "execution
    represented by roadmap:..." and the ALIAS is the node the graph
    dispatches. ``prerequisite`` adds an unfinished roadmap node the
    alias waits on."""

    node_id = roadmap_node_id(ISSUE.lower())
    database = Database.open(state_dir / "state.db")
    now = datetime.now(UTC)
    try:
        store = WorkGraphStore(database, events=EventStore(database), now=lambda: now)
        store.upsert_node(
            node_id=node_id, project_key="demo", title="roadmap", issue_id=ISSUE
        )
        with database.transaction() as connection:
            bind_node_in(
                connection,
                node_id=node_id,
                execution_node=f"issue:{ISSUE}",
                completion={"kind": "manual"},
                expected_revision=0,
                now=now,
            )
        if prerequisite is not None:
            store.upsert_node(node_id=prerequisite, project_key="demo", title="first")
            # ``from_node`` must be resolved before ``to_node``.
            store.upsert_edge(
                from_node=prerequisite, to_node=node_id, project_key="demo"
            )
    finally:
        database.close()
    return node_id


def _ack(seat: tuple[Path, Path], assignment_id: str) -> Any:
    return invoke(
        [*base_arguments(seat), "target-issue-ack", assignment_id, "--session", SESSION]
    )


def _pause(state_dir: Path) -> str:
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            pause = ProjectPauses(database, events=EventStore(database)).pause_in(
                connection, "demo", reason="freeze for the audit", actor="operator"
            )
    finally:
        database.close()
    return pause.describe()


def test_bound_issue_pending_target_explains_the_ack_that_activates_it(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The issue node is parked "execution represented by roadmap:..."
    while its alias is eligible: explain judges the alias, exactly as the
    ACK's commit-time recheck does, and recommends the ACK."""

    target = _compose(seat, monkeypatch)
    _bind_roadmap_alias(seat[1])

    explained = _explain(seat)
    assert explained["graph"]["parked_reason"].startswith(
        "execution represented by roadmap:"
    )
    assert explained["unacknowledged_target"]["ack_refusal"] is None
    nxt = explained["next"]
    assert nxt["stage"] == "queued_ready"
    assert nxt["command"] == (
        f"hermes-orchestrator target-issue-ack {target['assignment_id']} "
        f"--session {SESSION}"
    )
    assert "activation would refuse" not in str(explained)

    ack = _ack(seat, target["assignment_id"])
    assert ack.exit_code == 0, ack.output
    assert _state(seat[1], "admitted_issues", "issue_id", ISSUE) == "in_development"


def test_bound_issue_whose_alias_waits_is_refused_by_explain_and_ack_alike(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _compose(seat, monkeypatch)
    _bind_roadmap_alias(seat[1], prerequisite="roadmap:first-step")

    explained = _explain(seat)
    refusal = explained["unacknowledged_target"]["ack_refusal"]
    assert refusal == "waiting on roadmap:first-step"
    nxt = explained["next"]
    assert nxt["stage"] == "queued_not_ready"
    assert nxt["command"] is None
    assert f"activation would refuse: {refusal}" in nxt["reason"]

    before = _dump(seat[1])
    ack = _ack(seat, target["assignment_id"])
    assert ack.exit_code == 1
    assert f"the work graph parks it: {refusal}" in ack.stderr
    assert _dump(seat[1]) == before


def test_paused_project_ack_refusal_names_the_pause(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _compose(seat, monkeypatch)
    described = _pause(seat[1])

    # The pause's own project fence owns explain's next step; the pending
    # target still carries the ACK's refusal, in the pause's own words.
    explained = _explain(seat)
    assert explained["unacknowledged_target"]["ack_refusal"] == described
    ack = _ack(seat, target["assignment_id"])
    assert ack.exit_code == 1
    assert described in ack.stderr


def test_every_activation_refusal_site_names_its_predicate() -> None:
    """A message-less ``_ActivationRefused`` would print an empty tail
    after "not activatable for cell ...: "."""

    import ast
    import inspect

    import hermes_orchestrator.cells as cells_module

    tree = ast.parse(inspect.getsource(cells_module))
    bare = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Raise)
        and (
            (isinstance(node.exc, ast.Name) and node.exc.id == "_ActivationRefused")
            or (
                isinstance(node.exc, ast.Call)
                and isinstance(node.exc.func, ast.Name)
                and node.exc.func.id == "_ActivationRefused"
                and not node.exc.args
            )
        )
    ]
    assert bare == []


# -- correction 983676cf: a due target the daemon cannot expire ---------------


async def _noop_tick(
    seat: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    target: dict[str, Any],
) -> str:
    """One real daemon tick on a due, unexpirable target: nothing is
    written to the target, and stderr says why."""

    state_dir = seat[1]
    capsys.readouterr()
    before = _dump(state_dir)
    await _tick(state_dir, monkeypatch)
    err = capsys.readouterr().err
    assert _events(state_dir, TARGET_EXPIRED_EVENT) == []
    assert _target(state_dir)["state"] == "published"
    assert _state(state_dir, "work_claims", "claim_id", target["claim_id"]) == (
        "active"
    )
    assert not any(
        table in line
        for line in set(_dump(state_dir)) - set(before)
        for table in ("lead_assignments", "work_claims", "worktree_leases", "events")
    )
    return err


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("seed_db", "seed_checkout", "detail"),
    [
        (None, _dirty, "checkout_modified"),
        (_live_packet, None, "requeue_live_packet"),
        (
            lambda db: _claim(db, "claim-other", ISSUE, "cell-demo", "review"),
            None,
            "requeue_live_claim",
        ),
    ],
    ids=["dirty", "packet", "second_claim"],
)
async def test_unexpirable_due_target_is_reported_by_daemon_and_explain(
    seat: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    seed_db: Any,
    seed_checkout: Any,
    detail: str,
) -> None:
    state_dir = seat[1]
    target = _compose(seat, monkeypatch)
    _age(state_dir, target["assignment_id"], TIMEOUT_MINUTES + 30)
    if seed_db is not None:
        _insert(state_dir, seed_db)
    if seed_checkout is not None:
        seed_checkout(target["path"])

    for _ in range(2):
        err = await _noop_tick(seat, monkeypatch, capsys, target)
        assert (
            f"target not expired: {ISSUE} {target['assignment_id']}: "
            f"live_work: {detail}"
        ) in err, err

    # explain never promises the expiry: it names the blocking predicate
    # and, since activation would accept, the ACK that clears it.
    explained = _explain(seat)
    fact = explained["unacknowledged_target"]
    assert (fact["expiry_outcome"], fact["expiry_detail"]) == ("live_work", detail)
    nxt = explained["next"]
    assert "the daemon expires it" not in nxt["reason"]
    assert f"cannot be expired: live_work: {detail}" in nxt["reason"]
    assert nxt["stage"] == "queued_ready"
    assert nxt["command"] == (
        f"hermes-orchestrator target-issue-ack {target['assignment_id']} "
        f"--session {SESSION}"
    )


@pytest.mark.asyncio
async def test_unexpirable_due_target_activation_refuses_names_work_park(
    seat: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A worked checkout (never expired) of a bound issue whose alias
    waits on a prerequisite (the ACK refuses): the clearing command is
    ``work park``, and it clears it."""

    state_dir = seat[1]
    target = _compose(seat, monkeypatch)
    _age(state_dir, target["assignment_id"], TIMEOUT_MINUTES + 30)
    _dirty(target["path"])
    _bind_roadmap_alias(state_dir, prerequisite="roadmap:first-step")
    described = "waiting on roadmap:first-step"

    err = await _noop_tick(seat, monkeypatch, capsys, target)
    assert (
        f"target not expired: {ISSUE} {target['assignment_id']}: "
        "live_work: checkout_modified"
    ) in err, err

    nxt = _explain(seat)["next"]
    assert nxt["stage"] == "queued_not_ready"
    assert "cannot be expired: live_work: checkout_modified" in nxt["reason"]
    assert f"activation would refuse: {described}" in nxt["reason"]
    assert nxt["command"] == (
        f"hermes-orchestrator work park {ISSUE} --reason <reason>"
    )

    parked = invoke(
        [*base_arguments(seat), "work", "park", ISSUE, "--reason", "stale target"]
    )
    assert parked.exit_code == 0, parked.output
    assert _target(state_dir)["state"] == "superseded"


def test_explain_with_no_integration_branch_reports_the_checkout_unprovable(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The daemon never expires a project with no integration branch; the
    read-only predicate says so rather than promising an expiry."""

    state_dir = seat[1]
    target = _compose(seat, monkeypatch)
    _age(state_dir, target["assignment_id"], TIMEOUT_MINUTES + 30)
    connection = sqlite3.connect(state_dir / "state.db")
    connection.row_factory = sqlite3.Row
    try:
        blocker = expiry_blocker_in(
            connection,
            assignment_id=target["assignment_id"],
            now=datetime.now(UTC),
            timeout_minutes=TIMEOUT_MINUTES,
            git=WorktreeGit(),
            integration_branch=None,
        )
        clean = expiry_blocker_in(
            connection,
            assignment_id=target["assignment_id"],
            now=datetime.now(UTC),
            timeout_minutes=TIMEOUT_MINUTES,
            git=WorktreeGit(),
            integration_branch="main",
        )
    finally:
        connection.close()
    assert blocker is not None
    assert (blocker.issue_id, blocker.outcome, blocker.detail) == (
        ISSUE,
        "live_work",
        "checkout_unprovable",
    )
    # A clean checkout with a known branch is expirable: no blocker.
    assert clean is None
