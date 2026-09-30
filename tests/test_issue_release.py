"""INFRA-594: ``issue-release`` through ``cli.main``, against a migrated
state database seeded like a live idle-dispatch seat (``tests.test_cli``'s
Stop-hook idle-boundary fixture): the composed target is a real
``compose_issue_target`` claim + lease + package-bearing assignment, and
the acknowledgement is the real exact-session ``intake-ack``."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest

import hermes_orchestrator.cli as cli_module
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.git import WorktreeGit
from hermes_orchestrator.work_claims import ClaimRefused, WorkClaims
from hermes_orchestrator.worktrees import WorktreeCustodian, WorktreeLeases
from tests.test_cli import (
    _ack_idle_dispatch,
    _extract_offer,
    _IdleLinear,
    _patch_idle_linear,
    _poll_at_idle_boundary,
    _seed_idle_dispatch,
    base_arguments,
    invoke,
)
from tests.test_work_park import (
    ISSUE,
    _assignments,
    _dump,
    _events,
    _insert,
    _issue_state,
    _open_review,
    _rows,
    _started_child,
)

REASON = "idle since 26 Sep 16:17Z; blocks 1ALL-3665"


def _release(
    configured: tuple[Path, Path], issue: str = ISSUE, reason: str = REASON
) -> tuple[int, dict[str, Any]]:
    """``issue-release`` through ``cli.main`` with the REAL ``WorktreeGit``
    (the idle-boundary poll installs the targeting fake), so the
    unworked-checkout probe runs real git against the lease path."""

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cli_module, "WorktreeGit", WorktreeGit)
        return _invoke_release(configured, issue, reason)


def _invoke_release(
    configured: tuple[Path, Path], issue: str, reason: str
) -> tuple[int, dict[str, Any]]:
    result = invoke(
        [
            *base_arguments(configured),
            "issue",
            "release",
            "--project",
            "demo",
            "--issue",
            issue,
            "--reason",
            reason,
            "--json",
        ]
    )
    return result.exit_code, json.loads(result.stdout)


def _leases(state_dir: Path) -> list[tuple[Any, ...]]:
    return _rows(
        state_dir,
        "SELECT lease_id, state, cleanup_requested_at IS NOT NULL, path "
        "FROM worktree_leases WHERE issue_id = ? ORDER BY acquired_at, rowid",
        ISSUE,
    )


def _claims(state_dir: Path) -> list[tuple[Any, ...]]:
    return _rows(
        state_dir,
        "SELECT claim_id, state FROM work_claims WHERE issue_id = ? "
        "ORDER BY opened_at, rowid",
        ISSUE,
    )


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


def _checkout(state_dir: Path) -> Path:
    """Make the live lease's (fixture) directory a REAL git checkout whose
    clean HEAD is exactly the fetched ``<remote>/main``: the shape a
    freshly composed lane leaves, cut from the integration branch and
    never worked."""

    [(raw, remote)] = _rows(
        state_dir,
        "SELECT path, remote FROM worktree_leases WHERE issue_id = ? "
        "AND state != 'reclaimed'",
        ISSUE,
    )
    path = Path(str(raw))
    _git(path, "init", "-q")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "--allow-empty", "-m", "base")
    _git(path, "update-ref", f"refs/remotes/{remote}/main", "HEAD")
    return path


def _acked(seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> str:
    poll = _poll_at_idle_boundary(seat, monkeypatch)
    packet_id, token = _extract_offer(json.loads(poll.stdout)["reason"])
    assert _ack_idle_dispatch(seat, packet_id, token).exit_code == 0
    assert _issue_state(seat[1]) == "in_development"
    _checkout(seat[1])
    return packet_id


class _CustodianGit(WorktreeGit):
    """The custodian's git port: real git evidence (status, HEAD, remote
    ancestry) against the fixture checkout, which is a plain repository
    rather than a registered linked worktree, so only the port's
    worktree-registry calls are faked -- no fetch (the tracking ref is
    already set), and ``worktree remove`` removes the directory."""

    def __init__(self, repo: Path, checkout: Path) -> None:
        super().__init__()
        self.repo = repo
        self.checkout = checkout
        self.removed: list[Path] = []

    def fetch(self, path: Path, remote: str, branch: str) -> None:
        return None

    def worktree_list(self, repo_path: Path) -> tuple[str, ...]:
        paths = [str(self.repo)]
        if self.checkout.exists():
            paths.append(str(self.checkout))
        return tuple(paths)

    def worktree_remove(self, repo_path: Path, path: Path) -> None:
        self.removed.append(path)
        shutil.rmtree(path)

    def worktree_remove_force(self, repo_path: Path, path: Path) -> None:
        raise AssertionError("a clean, retained checkout is never forced")

    def worktree_prune(self, repo_path: Path) -> None:
        return None


class _NoProcesses:
    def active(self, project_key: str | None = None) -> tuple[Any, ...]:
        return ()

    def request_stop(self, lease_id: str, checkpoint_id: str) -> Any:
        raise AssertionError("the reclaim never stops a process")


def _custodian_tick(seat: tuple[Path, Path], checkout: Path) -> dict[str, Any]:
    """The production reclaim entry point the daemon's maintenance tick
    runs: ``WorktreeCustodian.reclaim_requested`` over the real state
    database, with a git port whose only fakes are worktree registration."""

    database = Database.open(seat[1] / "state.db")
    try:
        git = _CustodianGit(seat[0], checkout)
        custodian = WorktreeCustodian(
            WorktreeLeases(database, EventStore(database)),
            _NoProcesses(),
            git,
            processes=lambda: (),
            sleep=lambda seconds: None,
        )
        result = custodian.reclaim_requested("demo", integration_branch="main")
    finally:
        database.close()
    assert git.removed == [checkout]
    return result


@pytest.fixture
def seat(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    _seed_idle_dispatch(configured_repo[1])
    _patch_idle_linear(monkeypatch, _IdleLinear())
    return configured_repo


def test_release_of_an_idle_acknowledged_issue_requeues_and_it_dispatches_again(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = seat[1]
    packet_id = _acked(seat, monkeypatch)
    [(assignment_id, prior)] = _assignments(state_dir)
    assert (assignment_id, prior) == (packet_id, "acknowledged")
    [(claim_id, claim_state)] = _claims(state_dir)
    assert claim_state == "active"
    [(lease_id, lease_state, requested, lease_path)] = _leases(state_dir)
    assert (lease_state, requested) == ("active", 0)
    # the documented deadlock: issue-requeue refuses the idle holders
    requeue = invoke(
        [
            *base_arguments(seat),
            "issue-requeue",
            "--project",
            "demo",
            "--issue",
            ISSUE,
            "--json",
        ]
    )
    assert requeue.exit_code == 1
    refused = json.loads(requeue.stdout)
    assert refused["refused"] == "requeue_live_claim"
    assert (
        "issue release --project demo --issue INFRA-9" in (refused["refusal"]["clear"])
    )

    code, released = _release(seat)
    assert code == 0, released
    assert released == {
        "issue_id": ISSUE,
        "project_key": "demo",
        "state": "queued",
        "previous_state": "in_development",
        "reason": REASON,
        "superseded_assignments": [
            {"assignment_id": assignment_id, "prior_state": "acknowledged"}
        ],
        "closed_claims": [claim_id],
        "leases_cleanup_requested": [lease_id],
        "leases_already_released": [],
        "event_id": released["event_id"],
        "replayed": False,
    }
    assert _issue_state(state_dir) == "queued"
    assert _assignments(state_dir) == [(assignment_id, "superseded")]
    assert _claims(state_dir) == [(claim_id, "closed")]
    assert _leases(state_dir) == [(lease_id, "active", 1, lease_path)]
    # Journaled by each owning writer, plus the one receipt.
    cause = f"issue-release: {REASON}"
    assert _events(state_dir, "assignment.superseded")[-1]["reason"] == cause
    assert _events(state_dir, "work_claim.closed")[-1] == {"reason": cause}
    assert _events(state_dir, "worktree.cleanup_requested")[-1]["reason"] == cause
    assert _events(state_dir, "issue.transitioned")[-1] == {
        "from": "in_development",
        "to": "queued",
        "reason": cause,
    }
    [receipt] = _events(state_dir, "issue.released")
    assert receipt["closed_claims"] == [claim_id]
    [(actor,)] = _rows(
        state_dir,
        "SELECT actor FROM events WHERE event_id = ?",
        released["event_id"],
    )
    assert actor == "issue-release"

    # Until the custodian reclaims the lease the graph still parks the
    # issue ("already leased"): nothing is dispatched.
    parked = _poll_at_idle_boundary(seat, monkeypatch)
    assert "HERMES_ASSIGNMENT_READY" not in parked.stdout
    assert _assignments(state_dir) == [(assignment_id, "superseded")]

    # The custodian's own reclaim tick re-proves no obligation holds the
    # lease, finds the clean HEAD retained on origin/main, removes the
    # checkout and records the lease reclaimed.
    reclaimed = _custodian_tick(seat, Path(lease_path))
    assert [item["lease_id"] for item in reclaimed["reclaimed"]] == [lease_id]
    assert reclaimed["deferred"] == []
    assert _leases(state_dir)[0][1] == "reclaimed"
    assert not Path(lease_path).exists()

    # Follow-on: the issue dispatches again, on a fresh claim and lease,
    # and the new target is acknowledged like any other.
    resumed = _poll_at_idle_boundary(seat, monkeypatch)
    reason = json.loads(resumed.stdout)["reason"]
    assert "HERMES_ASSIGNMENT_READY" in reason
    rows = _assignments(state_dir)
    assert rows[0] == (assignment_id, "superseded")
    [(new_assignment, new_state)] = rows[1:]
    assert new_state == "published"
    assert new_assignment in reason
    new_packet, token = _extract_offer(reason)
    assert _ack_idle_dispatch(seat, new_packet, token).exit_code == 0
    assert _issue_state(state_dir) == "in_development"
    claims = _claims(state_dir)
    assert claims[0] == (claim_id, "closed") and claims[1][1] == "active"
    leases = _leases(state_dir)
    assert leases[0][:2] == (lease_id, "reclaimed")
    assert leases[1][0] != lease_id and leases[1][1:3] == ("active", 0)


def test_release_of_a_published_unacknowledged_target(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = seat[1]
    poll = _poll_at_idle_boundary(seat, monkeypatch)
    packet_id, token = _extract_offer(json.loads(poll.stdout)["reason"])
    assert _issue_state(state_dir) == "queued"
    [(claim_id, _)] = _claims(state_dir)
    _checkout(state_dir)

    code, released = _release(seat)
    assert code == 0, released
    assert released["previous_state"] == "queued"
    assert released["superseded_assignments"] == [
        {"assignment_id": packet_id, "prior_state": "published"}
    ]
    assert released["closed_claims"] == [claim_id]
    # Queued already: no transition is written.
    assert _events(state_dir, "issue.transitioned") == []
    assert _issue_state(state_dir) == "queued"

    # A late ACK of the superseded packet loses: intake-ack answers from
    # its delivery ledger but no lifecycle row moves -- the assignment
    # stays superseded, the claim closed, the issue queued.
    after = _dump(state_dir)
    _ack_idle_dispatch(seat, packet_id, token)
    assert _assignments(state_dir) == [(packet_id, "superseded")]
    assert _claims(state_dir) == [(claim_id, "closed")]
    assert _issue_state(state_dir) == "queued"
    assert all(
        "lead_intake_deliveries" in line for line in set(_dump(state_dir)) - set(after)
    )


def test_replay_returns_the_same_receipt_and_writes_nothing(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = seat[1]
    _acked(seat, monkeypatch)
    _, released = _release(seat)
    before = _dump(state_dir)
    code, replay = _release(seat)
    assert code == 0
    assert replay == {**released, "replayed": True}
    code, again = _release(seat, reason="a different reason")
    assert code == 0 and again == {**released, "replayed": True}
    assert _dump(state_dir) == before
    assert len(_events(state_dir, "issue.released")) == 1


def test_releasing_a_never_held_queued_issue_writes_nothing(
    seat: tuple[Path, Path],
) -> None:
    state_dir = seat[1]
    before = _dump(state_dir)
    code, payload = _release(seat)
    assert code == 0, payload
    assert payload["replayed"] is True
    assert payload["event_id"] is None
    assert payload["superseded_assignments"] == []
    assert _dump(state_dir) == before


@pytest.mark.parametrize(
    ("seed", "code", "held_by"),
    [
        (_started_child, "issue_release_live_execution", "requeue_live_child"),
        (_open_review, "issue_release_live_work", "requeue_review_open"),
    ],
)
def test_refuses_while_the_issue_is_not_idle_with_zero_writes(
    seat: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    seed: Any,
    code: str,
    held_by: str,
) -> None:
    state_dir = seat[1]
    _acked(seat, monkeypatch)
    seed(state_dir)
    before = _dump(state_dir)
    exit_code, payload = _release(seat)
    assert exit_code == 1, payload
    assert payload["refused"] == code
    assert payload["refusal"]["code"] == code
    assert payload["held_by"] == held_by
    assert payload["clear"]
    assert _dump(state_dir) == before
    assert _issue_state(state_dir) == "in_development"


@pytest.mark.parametrize(
    ("issue", "prepare", "code"),
    [
        (ISSUE, "review", "issue_release_not_releasable"),
        (ISSUE, "paused", "issue_release_not_releasable"),
        ("INFRA-404", None, "settle_unknown_issue"),
    ],
)
def test_other_refusals_are_typed_and_write_nothing(
    configured_repo: tuple[Path, Path], issue: str, prepare: str | None, code: str
) -> None:
    state_dir = configured_repo[1]
    _seed_idle_dispatch(state_dir, issue_state=prepare or "queued")
    before = _dump(state_dir)
    exit_code, payload = _release(configured_repo, issue=issue)
    assert exit_code == 1
    assert payload["refused"] == code
    assert payload["refusal"]["clear"]
    assert _dump(state_dir) == before


def test_blank_reason_is_an_argument_error(seat: tuple[Path, Path]) -> None:
    before = _dump(seat[1])
    result = invoke(
        [
            *base_arguments(seat),
            "issue",
            "release",
            "--project",
            "demo",
            "--issue",
            ISSUE,
            "--reason",
            "  ",
        ]
    )
    assert result.exit_code == 2
    assert _dump(seat[1]) == before


def test_a_child_launch_committed_first_wins_and_the_release_writes_nothing(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two connections: the child launch holds the write lock while the
    release starts; the release serializes behind it, sees the committed
    child, and refuses with nothing written."""

    state_dir = seat[1]
    _acked(seat, monkeypatch)
    before = _dump(state_dir)
    outcome: dict[str, Any] = {}
    competitor = Database.open(state_dir / "state.db")
    try:
        with competitor.transaction() as connection:
            thread = threading.Thread(
                target=lambda: outcome.update(result=_release(seat))
            )
            thread.start()
            thread.join(timeout=1.0)
            # still waiting on the competitor's write lock
            assert thread.is_alive()
            connection.execute(
                "INSERT INTO subagent_packets(packet_id, issue_id, project_key, "
                "cell_id, session_id, generation, model_tier, effort, "
                "allowed_files_json, worktree, depends_on_json, red_test, "
                "verification_json, invariants, resource_note, state, "
                "tool_use_id, created_at, updated_at) SELECT 'packet-race', "
                "issue_id, 'demo', 'cell-demo', session_id, 1, 'sonnet', "
                "'medium', '[]', '/tmp/w', '[]', 't', '[]', 'i', 'r', "
                "'reserved', 'tu-race', created_at, created_at "
                "FROM lead_assignments WHERE issue_id = ?",
                (ISSUE,),
            )
            connection.execute(
                "INSERT INTO lead_children(session_id, child_id, state, "
                "started_at, tool_use_id) SELECT session_id, 'child-race', "
                "'started', created_at, 'tu-race' FROM lead_assignments "
                "WHERE issue_id = ?",
                (ISSUE,),
            )
        thread.join(timeout=60)
        assert not thread.is_alive()
    finally:
        competitor.close()
    exit_code, payload = outcome["result"]
    assert exit_code == 1, payload
    assert payload["refused"] == "issue_release_live_execution"
    assert payload["held_by"] == "requeue_live_child"
    changed = set(_dump(state_dir)) - set(before)
    assert changed and all(
        "subagent_packets" in line or "lead_children" in line for line in changed
    )
    assert _issue_state(state_dir) == "in_development"


def test_a_missed_compare_and_set_rolls_the_whole_release_back(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = seat[1]
    _acked(seat, monkeypatch)
    before = _dump(state_dir)

    def lost(self: WorkClaims, connection: Any, *, claim_id: str, reason: str) -> Any:
        raise ClaimRefused(f"claim {claim_id!r} is not an active work claim")

    monkeypatch.setattr(WorkClaims, "close_in", lost)
    exit_code, payload = _release(seat)
    assert exit_code == 1, payload
    assert payload["refused"] == "issue_release_state_changed"
    # The assignment supersede that ran first was rolled back with it.
    assert _dump(state_dir) == before


def test_release_after_a_hand_seeded_second_claim_closes_both(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every active claim of the issue is released, each by exact id."""

    state_dir = seat[1]
    _acked(seat, monkeypatch)
    _insert(
        state_dir,
        "INSERT INTO work_claims(claim_id, project_key, issue_id, cell_id, "
        "role, child_lane, state, opened_at, updated_at) SELECT 'claim-harness', "
        "project_key, issue_id, cell_id, 'harness', '', 'active', opened_at, "
        "updated_at FROM work_claims WHERE issue_id = ?",
        ISSUE,
    )
    code, released = _release(seat)
    assert code == 0, released
    assert "claim-harness" in released["closed_claims"]
    assert len(released["closed_claims"]) == 2
    assert all(state == "closed" for _, state in _claims(state_dir))


def _dirty(path: Path) -> None:
    (path / "wip.txt").write_text("uncommitted work\n", encoding="utf-8")


def _unpushed_commit(path: Path) -> None:
    _git(path, "commit", "-q", "--allow-empty", "-m", "local work")


@pytest.mark.parametrize(
    ("work", "why"),
    [(_dirty, "checkout_modified"), (_unpushed_commit, "checkout_modified")],
    ids=["dirty_tree", "unpushed_commit"],
)
def test_a_worked_checkout_refuses_with_zero_writes(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, work: Any, why: str
) -> None:
    """B1: a Builder working directly in the acknowledged lease leaves no
    row behind; the git probe under the write lock is what refuses."""

    state_dir = seat[1]
    _acked(seat, monkeypatch)
    [(lease_id, _, _, lease_path)] = _leases(state_dir)
    work(Path(lease_path))
    before = _dump(state_dir)
    exit_code, payload = _release(seat)
    assert exit_code == 1, payload
    assert payload["refused"] == "issue_release_checkout_worked"
    assert payload["refusal"]["code"] == "issue_release_checkout_worked"
    assert "target-issue INFRA-9 --project demo" in payload["refusal"]["clear"]
    assert payload["why"] == why
    assert payload["worktree_lease_id"] == lease_id
    assert payload["path"] == lease_path
    assert _dump(state_dir) == before
    assert _issue_state(state_dir) == "in_development"
    assert Path(lease_path).exists()


def test_a_checkout_git_cannot_prove_refuses_with_zero_writes(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = seat[1]
    _acked(seat, monkeypatch)
    [(_, _, _, lease_path)] = _leases(state_dir)
    shutil.rmtree(Path(lease_path) / ".git")
    before = _dump(state_dir)
    exit_code, payload = _release(seat)
    assert exit_code == 1, payload
    assert payload["refused"] == "issue_release_checkout_worked"
    assert payload["why"] == "checkout_unprovable"
    assert _dump(state_dir) == before


def test_a_pushed_lane_branch_head_is_unworked_and_releases(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """HEAD ahead of the integration branch but contained in the remote
    LANE branch (committed and pushed) is not work at risk."""

    state_dir = seat[1]
    _acked(seat, monkeypatch)
    [(raw_path, branch, remote)] = _rows(
        state_dir,
        "SELECT path, branch, remote FROM worktree_leases WHERE issue_id = ?",
        ISSUE,
    )
    path = Path(str(raw_path))
    _unpushed_commit(path)
    _git(path, "update-ref", f"refs/remotes/{remote}/{branch}", "HEAD")
    code, released = _release(seat)
    assert code == 0, released
    assert released["state"] == "queued"
