"""INFRA-569: ``work park`` / ``work unpark`` through the CLI entry point,
against a migrated state database seeded like a live idle-dispatch seat
(``tests.test_cli``'s Stop-hook idle-boundary fixture)."""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.db import Database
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
from tests.test_lead_intake import SESSION

ISSUE = "INFRA-9"
REASON = "operator hold: waiting on INFRA-547 design review"


def _work(configured: tuple[Path, Path], *argv: str) -> tuple[int, dict[str, Any]]:
    result = invoke([*base_arguments(configured), "work", *argv, "--json"])
    return result.exit_code, json.loads(result.stdout)


def _dump(state_dir: Path) -> list[str]:
    connection = sqlite3.connect(state_dir / "state.db")
    try:
        return list(connection.iterdump())
    finally:
        connection.close()


def _rows(state_dir: Path, sql: str, *params: object) -> list[tuple[Any, ...]]:
    database = Database.open(state_dir / "state.db")
    try:
        return [tuple(row) for row in database.execute(sql, params).fetchall()]
    finally:
        database.close()


def _issue_state(state_dir: Path) -> str:
    return str(
        _rows(state_dir, "SELECT state FROM admitted_issues WHERE issue_id = ?", ISSUE)[
            0
        ][0]
    )


def _assignments(state_dir: Path) -> list[tuple[Any, ...]]:
    return _rows(
        state_dir,
        "SELECT assignment_id, state FROM lead_assignments WHERE issue_id = ? "
        "ORDER BY created_at, rowid",
        ISSUE,
    )


def _events(state_dir: Path, event_type: str) -> list[dict[str, Any]]:
    return [
        json.loads(str(row[0]))
        for row in _rows(
            state_dir,
            "SELECT payload_json FROM events WHERE event_type = ? ORDER BY sequence",
            event_type,
        )
    ]


def _fake_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unpark composes through ``compose_issue_target``; fake its git."""

    import hermes_orchestrator.cli as cli_module

    monkeypatch.setattr(cli_module, "WorktreeGit", _FakeTargetWorktreeGit)


def _explain(configured: tuple[Path, Path]) -> str:
    result = invoke([*base_arguments(configured), "explain", "issue", ISSUE, "--json"])
    assert result.exit_code == 0, result.output
    return result.stdout


def _rotate_seat(state_dir: Path, session_id: str | None) -> None:
    """Rotate cell-demo's seat: the cell, its binding and its channel."""

    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE project_cells SET session_id = ? WHERE cell_id = ?",
                (session_id, "cell-demo"),
            )
            if session_id is None:
                return
            connection.execute(
                "UPDATE worker_bindings SET session_id = ? WHERE cell_id = ?",
                (session_id, "cell-demo"),
            )
            connection.execute(
                "UPDATE channel_registrations SET session_id = ? WHERE cell_id = ?",
                (session_id, "cell-demo"),
            )
    finally:
        database.close()


def _insert(state_dir: Path, sql: str, *params: object) -> None:
    database = Database.open(state_dir / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(sql, params)
    finally:
        database.close()


def _board_reason(configured: tuple[Path, Path]) -> str:
    result = invoke(
        [*base_arguments(configured), "board", "--project", "demo", "--json"]
    )
    assert result.exit_code == 0, result.output
    text = result.stdout
    payload = json.loads(text)
    boards = (
        payload if isinstance(payload, list) else payload.get("projects", [payload])
    )
    for board in boards:
        for entry in board["sections"]["blocked"]:
            if entry["issue_id"] == ISSUE:
                return str(entry["reason"])
    raise AssertionError(text)


@pytest.fixture
def seat(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    _seed_idle_dispatch(configured_repo[1])
    _patch_idle_linear(monkeypatch, _IdleLinear())
    return configured_repo


def test_park_stops_dispatch_and_reoffer_and_unpark_requeues(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = seat[1]
    first = _poll_at_idle_boundary(seat, monkeypatch)
    assert "HERMES_ASSIGNMENT_READY" in json.loads(first.stdout)["reason"]
    [(assignment_id, prior)] = _assignments(state_dir)
    assert prior == "published"
    leases = _rows(state_dir, "SELECT lease_id, state FROM worktree_leases")
    claims = _rows(state_dir, "SELECT claim_id, state FROM work_claims")
    assert len(leases) == 1 and len(claims) == 1

    code, parked = _work(seat, "park", ISSUE, "--reason", REASON)
    assert code == 0, parked
    assert parked["state"] == "paused"
    assert parked["previous_state"] == "queued"
    assert parked["reason"] == REASON
    assert parked["superseded_assignments"] == [
        {"assignment_id": assignment_id, "prior_state": "published"}
    ]
    assert parked["worktree_leases_kept"] == [leases[0][0]]
    assert parked["work_claims_kept"] == [claims[0][0]]
    assert parked["replayed"] is False
    assert _issue_state(state_dir) == "paused"
    assert _assignments(state_dir) == [(assignment_id, "superseded")]
    # The lease and the claim are untouched.
    assert _rows(state_dir, "SELECT lease_id, state FROM worktree_leases") == leases
    assert _rows(state_dir, "SELECT claim_id, state FROM work_claims") == claims
    # Journaled: the shared transition, the packet supersede, the receipt.
    assert _events(state_dir, "issue.transitioned")[-1] == {
        "from": "queued",
        "to": "paused",
        "reason": REASON,
    }
    assert _events(state_dir, "assignment.superseded")[-1]["reason"] == (
        f"work park: {REASON}"
    )
    [receipt] = _events(state_dir, "issue.parked")
    assert receipt["reason"] == REASON

    # The Stop hook neither dispatches nor re-offers the parked issue.
    before = _dump(state_dir)
    again = _poll_at_idle_boundary(seat, monkeypatch)
    assert again.exit_code == 0
    assert "HERMES_ASSIGNMENT_READY" not in again.stdout
    assert _assignments(state_dir) == [(assignment_id, "superseded")]
    assert _issue_state(state_dir) == "paused"
    assert not any(
        "lead_assignments" in line or "admitted_issues" in line
        for line in set(_dump(state_dir)) - set(before)
    )

    assert "parked: " + REASON in _board_reason(seat)
    assert f"issue unpark {ISSUE}" in _explain(seat)

    _fake_git(monkeypatch)
    code, released = _work(seat, "unpark", ISSUE)
    assert code == 0, released
    assert released["state"] == "queued"
    assert released["previous_state"] == "paused"
    assert released["park_event_id"] == parked["event_id"]
    assert released["park_reason"] == REASON
    assert _issue_state(state_dir) == "queued"
    assert _events(state_dir, "issue.transitioned")[-1]["to"] == "queued"
    assert len(_events(state_dir, "issue.unparked")) == 1

    # The kept lease parks idle dispatch ("already leased"), so unpark
    # composes the fresh assignment itself, on that same lease.
    redispatch = released["redispatch"]
    assert redispatch["status"] == "published", redispatch
    assert redispatch["session_id"] == SESSION
    assert redispatch["cell_id"] == "cell-demo"
    assert redispatch["lease_id"] == leases[0][0]
    assert _rows(state_dir, "SELECT lease_id, state FROM worktree_leases") == leases
    rows = _assignments(state_dir)
    assert rows[0] == (assignment_id, "superseded")
    assert rows[1:] == [(redispatch["assignment_id"], "published")]
    resumed = _poll_at_idle_boundary(seat, monkeypatch)
    reason = json.loads(resumed.stdout)["reason"]
    assert "HERMES_ASSIGNMENT_READY" in reason
    assert redispatch["assignment_id"] in reason


def test_unpark_redispatches_to_the_rotated_seat_on_the_kept_lease(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = seat[1]
    _poll_at_idle_boundary(seat, monkeypatch)
    [(lease_id, _)] = _rows(state_dir, "SELECT lease_id, state FROM worktree_leases")
    code, parked = _work(seat, "park", ISSUE, "--reason", REASON)
    assert code == 0, parked

    rotated = str(uuid.uuid4())
    _rotate_seat(state_dir, rotated)
    _fake_git(monkeypatch)
    code, released = _work(seat, "unpark", ISSUE)
    assert code == 0, released
    redispatch = released["redispatch"]
    assert redispatch["status"] == "published", redispatch
    assert redispatch["session_id"] == rotated
    assert redispatch["lease_id"] == lease_id
    [(session_id, lease)] = _rows(
        state_dir,
        "SELECT session_id, worktree_lease_id FROM lead_assignments "
        "WHERE assignment_id = ?",
        redispatch["assignment_id"],
    )
    assert (session_id, lease) == (rotated, lease_id)


def test_refused_redispatch_still_requeues_and_names_its_clear(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = seat[1]
    _poll_at_idle_boundary(seat, monkeypatch)
    _work(seat, "park", ISSUE, "--reason", REASON)
    _rotate_seat(state_dir, None)
    code, released = _work(seat, "unpark", ISSUE)
    assert code == 0, released
    assert _issue_state(state_dir) == "queued"
    redispatch = released["redispatch"]
    assert redispatch["status"] == "refused"
    assert redispatch["refused"] == "work_unpark_redispatch_refused"
    assert redispatch["cause"] == "no_current_session"
    assert (
        f"target-issue {ISSUE} --project demo --cell cell-demo" in (redispatch["clear"])
    )


def test_park_supersedes_a_running_assignment(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = seat[1]
    poll = _poll_at_idle_boundary(seat, monkeypatch)
    packet_id, token = _extract_offer(json.loads(poll.stdout)["reason"])
    assert _ack_idle_dispatch(seat, packet_id, token).exit_code == 0
    assert _issue_state(state_dir) == "in_development"
    [(assignment_id, prior)] = _assignments(state_dir)
    assert prior == "acknowledged"

    code, parked = _work(seat, "park", ISSUE, "--reason", REASON)
    assert code == 0, parked
    assert parked["previous_state"] == "in_development"
    assert parked["superseded_assignments"] == [
        {"assignment_id": assignment_id, "prior_state": "acknowledged"}
    ]
    assert _assignments(state_dir) == [(assignment_id, "superseded")]

    _fake_git(monkeypatch)
    code, released = _work(seat, "unpark", ISSUE)
    assert code == 0 and released["state"] == "queued"
    assert released["redispatch"]["status"] == "published"


def _ack(seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    poll = _poll_at_idle_boundary(seat, monkeypatch)
    packet_id, token = _extract_offer(json.loads(poll.stdout)["reason"])
    assert _ack_idle_dispatch(seat, packet_id, token).exit_code == 0
    assert _issue_state(seat[1]) == "in_development"


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _open_review(state_dir: Path) -> None:
    _insert(
        state_dir,
        "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
        "repository, branch, pr_number, reviewed_sha, state, created_at, "
        "updated_at) VALUES ('review-1', 'demo', ?, 'event-1', 'o/r', "
        "'feature/infra-9', 7, ?, 'pending', ?, ?)",
        ISSUE,
        "a" * 40,
        _now(),
        _now(),
    )


def _started_child(state_dir: Path) -> None:
    _insert(
        state_dir,
        "INSERT INTO subagent_packets(packet_id, issue_id, project_key, "
        "cell_id, session_id, generation, model_tier, effort, "
        "allowed_files_json, worktree, depends_on_json, red_test, "
        "verification_json, invariants, resource_note, state, tool_use_id, "
        "created_at, updated_at) VALUES ('packet-1', ?, 'demo', 'cell-demo', "
        "?, 1, 'sonnet', 'medium', '[]', '/tmp/w', '[]', 't', '[]', 'i', "
        "'r', 'reserved', 'tu-1', ?, ?)",
        ISSUE,
        SESSION,
        _now(),
        _now(),
    )
    _insert(
        state_dir,
        "INSERT INTO lead_children(session_id, child_id, state, started_at, "
        "tool_use_id) VALUES (?, 'child-1', 'started', ?, 'tu-1')",
        SESSION,
        _now(),
    )


@pytest.mark.parametrize(
    ("seed", "held_by"),
    [(_open_review, "requeue_review_open"), (_started_child, "requeue_live_child")],
)
def test_park_refuses_while_live_work_exists(
    seat: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    seed: Any,
    held_by: str,
) -> None:
    state_dir = seat[1]
    _ack(seat, monkeypatch)
    seed(state_dir)
    before = _dump(state_dir)
    code, payload = _work(seat, "park", ISSUE, "--reason", REASON)
    assert code == 1, payload
    assert payload["refused"] == "work_park_live_work"
    assert payload["held_by"] == held_by
    assert payload["refusal"]["code"] == "work_park_live_work"
    assert payload["clear"]
    assert _dump(state_dir) == before
    assert _issue_state(state_dir) == "in_development"


def test_replay_returns_the_same_result_and_writes_nothing(
    seat: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    state_dir = seat[1]
    _poll_at_idle_boundary(seat, monkeypatch)
    _, parked = _work(seat, "park", ISSUE, "--reason", REASON)

    before = _dump(state_dir)
    code, replay = _work(seat, "park", ISSUE, "--reason", "a different reason")
    assert code == 0
    assert replay == {
        **parked,
        "replayed": True,
        "requested_reason": "a different reason",
        "reason_kept": True,
    }
    assert _dump(state_dir) == before
    code, same = _work(seat, "park", ISSUE, "--reason", REASON)
    assert code == 0 and same == {**parked, "replayed": True}

    _fake_git(monkeypatch)
    _, released = _work(seat, "unpark", ISSUE)
    before = _dump(state_dir)
    code, replay = _work(seat, "unpark", ISSUE)
    assert code == 0
    assert replay == {**released, "replayed": True}
    assert _dump(state_dir) == before

    # A second hold after release is a new park, not a replay of the first.
    code, second = _work(seat, "park", ISSUE, "--reason", "second hold")
    assert code == 0 and second["replayed"] is False
    assert second["event_id"] != parked["event_id"]
    # ...and it supersedes the assignment unpark re-dispatched.
    assert second["superseded_assignments"] == [
        {
            "assignment_id": released["redispatch"]["assignment_id"],
            "prior_state": "published",
        }
    ]
    assert "parked: second hold" in _board_reason(seat)
    assert f"issue unpark {ISSUE}" in _explain(seat)


def test_park_adopts_a_paused_issue_without_a_receipt(
    configured_repo: tuple[Path, Path],
) -> None:
    state_dir = configured_repo[1]
    _seed_idle_dispatch(state_dir, issue_state="paused")
    assert "parked:" not in _board_reason(configured_repo)
    assert "issue unpark" not in _explain(configured_repo)
    code, parked = _work(configured_repo, "park", ISSUE, "--reason", REASON)
    assert code == 0, parked
    assert parked["previous_state"] == "paused"
    assert parked["replayed"] is False
    assert _events(state_dir, "issue.transitioned") == []
    assert "parked: " + REASON in _board_reason(configured_repo)
    assert f"issue unpark {ISSUE}" in _explain(configured_repo)


@pytest.mark.parametrize(
    ("issue_state", "argv", "code"),
    [
        ("review", ("park", ISSUE, "--reason", REASON), "work_park_not_parkable"),
        ("blocked", ("park", ISSUE, "--reason", REASON), "work_park_not_parkable"),
        (
            "queued",
            ("park", "INFRA-404", "--reason", REASON),
            "settle_unknown_issue",
        ),
        ("queued", ("unpark", ISSUE), "work_unpark_not_parked"),
        ("in_development", ("unpark", ISSUE), "work_unpark_not_parked"),
        ("queued", ("unpark", "INFRA-404"), "settle_unknown_issue"),
    ],
)
def test_refusal_is_typed_names_its_clear_and_writes_nothing(
    configured_repo: tuple[Path, Path],
    issue_state: str,
    argv: tuple[str, ...],
    code: str,
) -> None:
    state_dir = configured_repo[1]
    _seed_idle_dispatch(state_dir, issue_state=issue_state)
    before = _dump(state_dir)
    exit_code, payload = _work(configured_repo, *argv)
    assert exit_code == 1
    assert payload["refused"] == code
    assert payload["refusal"]["code"] == code
    assert payload["refusal"]["clear"]
    assert _dump(state_dir) == before


def test_blank_reason_is_an_argument_error_and_writes_nothing(
    configured_repo: tuple[Path, Path],
) -> None:
    state_dir = configured_repo[1]
    _seed_idle_dispatch(state_dir)
    before = _dump(state_dir)
    result = invoke(
        [*base_arguments(configured_repo), "work", "park", ISSUE, "--reason", "  "]
    )
    assert result.exit_code == 2
    assert _dump(state_dir) == before
