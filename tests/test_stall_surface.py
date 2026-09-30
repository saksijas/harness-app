"""INFRA-578 item 3: the stall-surface daemon job.

Each trigger test drives the job's real run entry point
(``run_stall_surface``) against a real ``Database.open``-migrated disposable
file with schema-shaped fixture rows, covering just-below and just-above
its threshold. The board tests drive the job through the same
``background_jobs`` registry every other job uses (INFRA-559), exactly
mirroring ``tests/test_background_jobs.py``'s own board test.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.background_jobs import (
    BackgroundJobConfig,
    JobRunner,
    JobsConfig,
)
from hermes_orchestrator.cli import main
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.stall_surface import (
    CI_RED_STALL_MINUTES,
    LEAD_IDLE_STALL_MINUTES,
    REVIEW_WAIT_STALL_MINUTES,
    STALL_SUMMARY_RELATIVE_PATH,
    STALL_SURFACE_JOB_NAME,
    run_stall_surface,
)

NOW = datetime(2026, 9, 26, 12, 0, tzinfo=UTC)


@pytest.fixture
def state_db(tmp_path: Path) -> Iterator[Database]:
    database = Database.open(tmp_path / "state.db")
    try:
        yield database
    finally:
        database.close()


def _insert_wake_delivery(
    database: Database,
    *,
    project_key: str,
    event_id: str,
    issue_id: str,
    state: str,
    updated_at: datetime,
    created_at: datetime | None = None,
) -> None:
    stamp = updated_at.isoformat()
    created = (created_at or updated_at).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO wake_deliveries ("
            "project_key, event_id, status, issue_id, candidate_sha, "
            "base_sha, branch, manifest_path, manifest_digest, "
            "manifest_device, manifest_inode, manifest_size, "
            "manifest_mtime_ns, manifest_mode, state, created_at, "
            "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                project_key,
                event_id,
                "queued",
                issue_id,
                f"candidate-{event_id}",
                "base-sha",
                "feature-branch",
                "/tmp/manifest.json",
                "digest",
                0,
                0,
                0,
                0,
                0,
                state,
                created,
                stamp,
            ),
        )


def _insert_ci_merge_ledger(
    database: Database,
    *,
    project_key: str,
    merge_sha: str,
    state: str,
    updated_at: datetime,
    recorded_at: datetime | None = None,
    reason: str | None = "circleci workflow failed",
    packet: dict[str, object] | None = None,
    integration_branch: str = "main",
    repository: str = "owner/demo",
    correction: dict[str, object] | None = None,
) -> None:
    recorded_stamp = (recorded_at or updated_at).isoformat()
    updated_stamp = updated_at.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_merge_ledger (project_key, merge_sha, repository, "
            "pr_number, integration_branch, candidate_sha, candidate_branch, "
            "state, reason, recorded_at, updated_at, packet_json, "
            "correction_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                project_key,
                merge_sha,
                repository,
                7,
                integration_branch,
                f"candidate-{merge_sha}",
                "feature-branch",
                state,
                reason,
                recorded_stamp,
                updated_stamp,
                None if packet is None else json.dumps(packet),
                None if correction is None else json.dumps(correction),
            ),
        )


def _insert_repair_wake(
    database: Database, *, project_key: str, merge_sha: str, state: str = "pending"
) -> None:
    stamp = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO ci_repair_wakes (project_key, merge_sha, repository, "
            "pr_number, candidate_branch, candidate_sha, packet_json, state, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                project_key,
                merge_sha,
                "owner/demo",
                7,
                "feature-branch",
                f"candidate-{merge_sha}",
                "{}",
                state,
                stamp,
                stamp,
            ),
        )


def _insert_correction(
    database: Database,
    *,
    project_key: str,
    correction_id: str,
    issue_id: str,
    state: str = "pending",
) -> None:
    stamp = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_corrections (correction_id, project_key, issue_id, "
            "source, repository, branch, pr_number, reviewed_sha, packets_json, "
            "state, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                correction_id,
                project_key,
                issue_id,
                "ci_failure",
                "owner/demo",
                f"feature/{issue_id.lower()}",
                7,
                "e" * 40,
                "[]",
                state,
                stamp,
            ),
        )


def _insert_merged_review(
    database: Database, *, project_key: str, issue_id: str, merge_sha: str
) -> None:
    stamp = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviews (review_id, project_key, issue_id, event_id, "
            "repository, branch, pr_number, reviewed_sha, state, merge_sha, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                f"review-{issue_id}",
                project_key,
                issue_id,
                f"event-{issue_id}",
                "owner/demo",
                f"feature/{issue_id.lower()}",
                7,
                f"candidate-{merge_sha}",
                "merged",
                merge_sha,
                stamp,
                stamp,
            ),
        )


def _insert_live_cell(
    database: Database, *, project_key: str, cell_id: str, state: str = "active"
) -> str:
    session_id = f"session-{cell_id}"
    stamp = (NOW - timedelta(days=1)).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells (cell_id, project_key, state, "
            "session_id, created_at, updated_at) VALUES (?,?,?,?,?,?)",
            (cell_id, project_key, state, session_id, stamp, stamp),
        )
    return session_id


def _journal_lead(
    database: Database, *, session_id: str, event_type: str, at: datetime
) -> None:
    """A seat's own durable turn record, exactly as the hooks journal it:
    ``lead_turn.stopped`` (Stop) or ``lead_prompt.submitted`` (a turn
    start), aggregated on the lead session."""

    events = EventStore(database)
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type=event_type,
                aggregate_type="lead_session",
                aggregate_id=session_id,
                payload={},
                actor="lead",
                occurred_at=at.isoformat(),
            ),
        )


def _insert_decision(
    database: Database,
    *,
    project_key: str,
    cell_id: str,
    issue_id: str,
    decision_id: str,
    recorded_at: datetime,
    status: str = "pending",
    category: str | None = "coordinator_action",
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO operator_decisions (decision_id, issue_id, "
            "project_key, cell_id, session_id, actor, choice, status, "
            "recorded_at, category) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                decision_id,
                issue_id,
                project_key,
                cell_id,
                f"session-{cell_id}",
                "lead",
                "confirm rollout plan?",
                status,
                recorded_at.isoformat(),
                category,
            ),
        )


def _insert_terminal_wake(
    database: Database,
    *,
    project_key: str,
    cell_id: str,
    issue_id: str,
    wake_id: str,
    kind: str,
    created_at: datetime,
    reason: str = "waiting on a Coordinator confirm of the rollout plan",
) -> None:
    stamp = created_at.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO lead_terminal_wakes (wake_id, schema_version, "
            "project_key, issue_id, cell_id, session_id, profile_alias, "
            "turn_key, kind, reason, reset_at, state, created_at, "
            "delivered_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                wake_id,
                1,
                project_key,
                issue_id,
                cell_id,
                f"session-{cell_id}",
                "builder",
                f"turn-{wake_id}",
                kind,
                reason,
                None,
                "delivered",
                stamp,
                stamp,
            ),
        )


def _insert_held_settlement(
    database: Database,
    *,
    project_key: str,
    issue_id: str,
    repository: str,
    created_at: datetime,
    release_reason: str | None,
) -> str:
    """An approved review whose ``recorded`` settlement's newest
    ``settlement.released`` event carries ``release_reason`` -- exactly
    what ``ReviewService`` journals on a pre-merge-hold deferral."""

    review_id = f"review-{issue_id}"
    stamp = created_at.isoformat()
    events = EventStore(database)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviews (review_id, project_key, issue_id, event_id, "
            "repository, branch, pr_number, reviewed_sha, state, "
            "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                review_id,
                project_key,
                issue_id,
                f"event-{issue_id}",
                repository,
                f"feature/{issue_id.lower()}",
                17,
                "f" * 40,
                "approved",
                stamp,
                stamp,
            ),
        )
        connection.execute(
            "INSERT INTO merge_settlements (settlement_id, project_key, "
            "issue_id, event_id, repository, branch, pr_number, base_sha, "
            "candidate_sha, thread_id, thread_generation, manifest_version, "
            "path, state, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                review_id,
                project_key,
                issue_id,
                f"event-{issue_id}",
                repository,
                f"feature/{issue_id.lower()}",
                17,
                "0" * 40,
                "f" * 40,
                "thread-merger",
                1,
                1,
                "guarded",
                "recorded",
                stamp,
                stamp,
            ),
        )
        events.append(
            connection,
            EventInput(
                event_type="settlement.released",
                aggregate_type="merge_settlement",
                aggregate_id=review_id,
                payload={} if release_reason is None else {"reason": release_reason},
                occurred_at=stamp,
            ),
        )
    return review_id


# --------------------------------------------------------------------
# trigger 1: review_wait
# --------------------------------------------------------------------


def test_review_wait_stall_just_below_and_above_threshold(
    state_db: Database, tmp_path: Path
) -> None:
    below = NOW - timedelta(minutes=REVIEW_WAIT_STALL_MINUTES) + timedelta(seconds=1)
    above = NOW - timedelta(minutes=REVIEW_WAIT_STALL_MINUTES) - timedelta(seconds=1)
    _insert_wake_delivery(
        state_db,
        project_key="demo",
        event_id="wake-fresh",
        issue_id="ENG-100",
        state="delivered",
        updated_at=below,
    )
    _insert_wake_delivery(
        state_db,
        project_key="demo",
        event_id="wake-stale",
        issue_id="ENG-101",
        state="delivered",
        updated_at=above,
    )
    # A completed row, however old, is not waiting on the Reviewer.
    _insert_wake_delivery(
        state_db,
        project_key="demo",
        event_id="wake-done",
        issue_id="ENG-102",
        state="completed",
        updated_at=NOW - timedelta(days=1),
    )

    summary = run_stall_surface(
        db_path=state_db.path, out_path=tmp_path / "summary.json", now=NOW
    )

    stalls = [s for s in summary.stalls if s.trigger == "review_wait"]
    assert len(stalls) == 1
    assert "wake-stale" in stalls[0].identity
    assert "ENG-101" in stalls[0].identity
    assert "wake-fresh" not in json.dumps([s.as_dict() for s in stalls])
    assert "wake-done" not in json.dumps([s.as_dict() for s in stalls])


# --------------------------------------------------------------------
# trigger 2: ci_red
# --------------------------------------------------------------------


def test_ci_red_stall_just_below_and_above_threshold(
    state_db: Database, tmp_path: Path
) -> None:
    below = NOW - timedelta(minutes=CI_RED_STALL_MINUTES) + timedelta(seconds=1)
    above = NOW - timedelta(minutes=CI_RED_STALL_MINUTES) - timedelta(seconds=1)
    # Distinct branches: two independent heads, each the only (and so the
    # latest) row of its own run. On one shared branch a real ``CiWindow``
    # never holds two simultaneous ``failed`` rows -- the fresher one
    # would supersede the other -- so ``_ci_red_stalls`` reports only the
    # latest row per (project, repository, branch) run; putting these on
    # one branch would make the fresh row hide the stale one instead of
    # exercising the threshold boundary this test is about.
    _insert_ci_merge_ledger(
        state_db,
        project_key="demo",
        merge_sha="a1a1a1a1freshhead",
        state="failed",
        updated_at=below,
        integration_branch="branch-fresh",
    )
    _insert_ci_merge_ledger(
        state_db,
        project_key="demo",
        merge_sha="b2b2b2b2stalehead",
        state="failed",
        updated_at=above,
        integration_branch="branch-stale",
    )
    # An undelivered repair wake and no open correction: escalation is
    # the one next step that can succeed.
    _insert_repair_wake(state_db, project_key="demo", merge_sha="b2b2b2b2stalehead")
    # A resolved row, however old, is not a red head any more.
    _insert_ci_merge_ledger(
        state_db,
        project_key="demo",
        merge_sha="c3c3c3c3resolved",
        state="resolved",
        updated_at=NOW - timedelta(days=1),
        integration_branch="branch-resolved",
    )

    summary = run_stall_surface(
        db_path=state_db.path, out_path=tmp_path / "summary.json", now=NOW
    )

    stalls = [s for s in summary.stalls if s.trigger == "ci_red"]
    assert len(stalls) == 1
    assert "b2b2b2b2" in stalls[0].identity
    assert "ci-repair-escalate --project demo --merge-sha b2b2b2b2stalehead" in (
        stalls[0].hint
    )
    payload = json.dumps([s.as_dict() for s in stalls])
    assert "a1a1a1a1" not in payload
    assert "c3c3c3c3" not in payload


def test_ci_red_stall_ages_from_recorded_at_not_updated_at(
    state_db: Database, tmp_path: Path
) -> None:
    """INFRA-578 finding 7: ``cover_by_red_base``/``regroup_failure_in``
    both bump ``updated_at`` on a row that stays ``failed`` (a
    ``packet_json`` rewrite, not a fresh failure). Aging off
    ``updated_at`` would make this long-red row look freshly touched;
    the immutable ``recorded_at`` is what proves it has been red for
    well over the threshold."""

    old_recorded = NOW - timedelta(minutes=CI_RED_STALL_MINUTES + 30)
    just_regrouped = NOW - timedelta(seconds=5)
    _insert_ci_merge_ledger(
        state_db,
        project_key="demo",
        merge_sha="d0d0d0d0longredhead",
        state="failed",
        recorded_at=old_recorded,
        updated_at=just_regrouped,
    )

    summary = run_stall_surface(
        db_path=state_db.path, out_path=tmp_path / "summary.json", now=NOW
    )

    stalls = [s for s in summary.stalls if s.trigger == "ci_red"]
    assert len(stalls) == 1
    assert stalls[0].since == old_recorded.isoformat()
    assert stalls[0].age_seconds >= (CI_RED_STALL_MINUTES + 30) * 60 - 1


def test_ci_red_stall_includes_a_corrected_row_with_no_later_resolved_row(
    state_db: Database, tmp_path: Path
) -> None:
    """INFRA-578 critique: ``corrected`` only closes a row for its repair
    (a rework admitted, a successor or corrective merge bound) -- it does
    not itself prove the branch head green again, so a ``corrected`` row
    with no later ``resolved`` row on the same repository/branch is still
    red, exactly like ``CiWindow.red_run_items`` treats it. A ``corrected``
    row that a later ``resolved`` row on the same repository/branch
    supersedes is not stalled any more, even though it too is old enough
    to clear the threshold."""

    corrected_then_green = NOW - timedelta(minutes=CI_RED_STALL_MINUTES + 30)
    resolved_between = NOW - timedelta(minutes=CI_RED_STALL_MINUTES + 20)
    still_open = NOW - timedelta(minutes=CI_RED_STALL_MINUTES + 5)
    _insert_ci_merge_ledger(
        state_db,
        project_key="demo",
        merge_sha="a5a5a5a5correctedthengreen",
        state="corrected",
        recorded_at=corrected_then_green,
        updated_at=corrected_then_green,
    )
    _insert_ci_merge_ledger(
        state_db,
        project_key="demo",
        merge_sha="b6b6b6b6resolvedbetween",
        state="resolved",
        recorded_at=resolved_between,
        updated_at=resolved_between,
    )
    _insert_ci_merge_ledger(
        state_db,
        project_key="demo",
        merge_sha="c7c7c7c7stillcorrected",
        state="corrected",
        recorded_at=still_open,
        updated_at=NOW - timedelta(seconds=5),
    )

    summary = run_stall_surface(
        db_path=state_db.path, out_path=tmp_path / "summary.json", now=NOW
    )

    stalls = [s for s in summary.stalls if s.trigger == "ci_red"]
    assert len(stalls) == 1
    assert "c7c7c7c7" in stalls[0].identity
    payload = json.dumps([s.as_dict() for s in stalls])
    assert "a5a5a5a5" not in payload


def test_ci_red_stall_ages_an_open_run_from_its_root_not_its_latest_merge(
    state_db: Database, tmp_path: Path
) -> None:
    """INFRA-578: a branch that keeps taking merges while red is one
    stall aged from the run's first red row. Aging from the latest merge
    would reset the clock on every further merge, so a busy red branch
    would never surface."""

    root = NOW - timedelta(minutes=CI_RED_STALL_MINUTES + 40)
    latest = NOW - timedelta(minutes=1)
    _insert_ci_merge_ledger(
        state_db,
        project_key="demo",
        merge_sha="d8d8d8d8runroot",
        state="failed",
        recorded_at=root,
        updated_at=root,
    )
    _insert_ci_merge_ledger(
        state_db,
        project_key="demo",
        merge_sha="e9e9e9e9latestmerge",
        state="failed",
        recorded_at=latest,
        updated_at=latest,
    )

    summary = run_stall_surface(
        db_path=state_db.path, out_path=tmp_path / "summary.json", now=NOW
    )

    stalls = [s for s in summary.stalls if s.trigger == "ci_red"]
    assert len(stalls) == 1
    assert "e9e9e9e9" in stalls[0].identity
    assert stalls[0].since == root.isoformat()
    assert stalls[0].age_seconds > CI_RED_STALL_MINUTES * 60


def test_ci_red_hint_names_the_open_correction_or_the_read_never_a_refused_escalate(
    state_db: Database, tmp_path: Path
) -> None:
    """INFRA-578: ``ci-repair-escalate`` is hinted only where it can
    succeed. A red base whose repair is already an open correction names
    that correction (escalating again would append a duplicate finding),
    even with a repair wake left; a head covered by that base has no
    repair wake (``ci-repair-escalate`` refuses ``missing_wake``) and
    names the same correction; a failed head with neither names the
    supported read, ``explain issue <issue>``."""

    above = NOW - timedelta(minutes=CI_RED_STALL_MINUTES + 5)
    base_sha, covered_sha, lone_sha = "ba5e" * 10, "c0e7" * 10, "10e1" * 10
    _insert_correction(
        state_db, project_key="demo", correction_id="corr-base", issue_id="ENG-300"
    )
    _insert_merged_review(
        state_db, project_key="demo", issue_id="ENG-300", merge_sha=base_sha
    )
    _insert_merged_review(
        state_db, project_key="demo", issue_id="ENG-301", merge_sha=covered_sha
    )
    _insert_merged_review(
        state_db, project_key="demo", issue_id="ENG-302", merge_sha=lone_sha
    )
    # Three independent runs, one per branch: the repair-owner lookups
    # (``red_run.open_repair_owners``) key on ``merge_sha`` alone (not
    # branch), so this still exercises all three hint paths, while keeping each
    # row the sole (and so the latest) row of its own run -- a real
    # ``CiWindow`` never holds three simultaneous ``failed`` rows on one
    # branch, and ``_ci_red_stalls`` reports only the latest row per run.
    _insert_ci_merge_ledger(
        state_db,
        project_key="demo",
        merge_sha=base_sha,
        state="failed",
        updated_at=above,
        packet={"group_key": "g-unit", "correction_id": "corr-base"},
        integration_branch="branch-base",
    )
    _insert_repair_wake(
        state_db, project_key="demo", merge_sha=base_sha, state="delivered"
    )
    _insert_ci_merge_ledger(
        state_db,
        project_key="demo",
        merge_sha=covered_sha,
        state="failed",
        updated_at=above + timedelta(minutes=1),
        # Schema-shaped: ``CiWindow.cover_by_red_base`` records the owning
        # base and its correction per covered job group.
        packet={
            "red_base": {
                "base_merge_sha": base_sha,
                "covered": {
                    "g-unit": {"merge_sha": base_sha, "correction_id": "corr-base"}
                },
            }
        },
        integration_branch="branch-covered",
    )
    _insert_ci_merge_ledger(
        state_db,
        project_key="demo",
        merge_sha=lone_sha,
        state="failed",
        updated_at=above + timedelta(minutes=2),
        integration_branch="branch-lone",
    )

    summary = run_stall_surface(
        db_path=state_db.path, out_path=tmp_path / "summary.json", now=NOW
    )

    hints = {
        stall.identity.split()[3]: stall.hint
        for stall in summary.stalls
        if stall.trigger == "ci_red"
    }
    assert hints == {
        base_sha[:8]: "repair owned by open correction corr-base (ENG-300); "
        "explain issue ENG-300",
        covered_sha[:8]: "repair owned by open correction corr-base (ENG-300); "
        "explain issue ENG-301",
        lone_sha[:8]: "explain issue ENG-302",
    }
    assert not any("ci-repair-escalate" in hint for hint in hints.values())


def test_ci_red_hint_ignores_a_resolved_correction(
    state_db: Database, tmp_path: Path
) -> None:
    """A correction that is no longer open does not own the repair: with a
    repair wake still undelivered, escalation is hinted again."""

    above = NOW - timedelta(minutes=CI_RED_STALL_MINUTES + 5)
    sha = "5e7f" * 10
    _insert_correction(
        state_db,
        project_key="demo",
        correction_id="corr-done",
        issue_id="ENG-310",
        state="resolved",
    )
    _insert_ci_merge_ledger(
        state_db,
        project_key="demo",
        merge_sha=sha,
        state="failed",
        updated_at=above,
        packet={"group_key": "g-unit", "correction_id": "corr-done"},
    )
    _insert_repair_wake(state_db, project_key="demo", merge_sha=sha)

    summary = run_stall_surface(
        db_path=state_db.path, out_path=tmp_path / "summary.json", now=NOW
    )

    [stall] = [s for s in summary.stalls if s.trigger == "ci_red"]
    assert stall.hint.startswith(f"ci-repair-escalate --project demo --merge-sha {sha}")


# --------------------------------------------------------------------
# trigger 3: lead_idle -- a seat idle (its last Stop newer than any turn
# start) past the threshold, with an outstanding ask for the Coordinator
# --------------------------------------------------------------------


def _lead_idle(summary: Any) -> list[Any]:
    return [s for s in summary.stalls if s.trigger == "lead_idle"]


def test_lead_idle_stall_just_below_and_above_threshold(
    state_db: Database, tmp_path: Path
) -> None:
    below = NOW - timedelta(minutes=LEAD_IDLE_STALL_MINUTES) + timedelta(seconds=1)
    above = NOW - timedelta(minutes=LEAD_IDLE_STALL_MINUTES) - timedelta(seconds=1)
    for project_key, cell_id, stopped in (
        ("demo", "cell-fresh", below),
        ("jo-loans", "cell-stale", above),
    ):
        session_id = _insert_live_cell(
            state_db, project_key=project_key, cell_id=cell_id
        )
        _insert_decision(
            state_db,
            project_key=project_key,
            cell_id=cell_id,
            issue_id=f"ENG-{cell_id}",
            decision_id=f"decision-{cell_id}",
            recorded_at=stopped - timedelta(minutes=1),
        )
        _journal_lead(
            state_db, session_id=session_id, event_type="lead_turn.stopped", at=stopped
        )

    summary = run_stall_surface(
        db_path=state_db.path, out_path=tmp_path / "summary.json", now=NOW
    )

    [stall] = _lead_idle(summary)
    assert "decision decision-cell-stale" in stall.identity
    assert "cell-stale" in stall.identity
    assert stall.since == above.isoformat()
    assert stall.hint == "resolve pending operator decision decision-cell-stale"


def test_lead_idle_lists_a_seat_idle_31_minutes_after_a_coordinator_request(
    state_db: Database, tmp_path: Path
) -> None:
    """INFRA-578 packet 5: the incident shape. A Builder's last turn ended
    on a Coordinator-addressed ``blocked`` terminal wake and it has been
    idle 31 minutes: listed, with no ``operator_decisions`` row at all.
    The same shape with newer activity -- a turn in progress, or a later
    turn that moved past the ask -- is not."""

    shapes = {
        "idle": [("lead_turn.stopped", 31)],
        "busy": [("lead_turn.stopped", 31), ("lead_prompt.submitted", 5)],
        "moved-on": [
            ("lead_turn.stopped", 31),
            ("lead_prompt.submitted", 20),
            ("lead_turn.stopped", 10),
        ],
    }
    for name, turns in shapes.items():
        cell_id = f"cell-{name}"
        session_id = _insert_live_cell(
            state_db, project_key=f"proj-{name}", cell_id=cell_id
        )
        _journal_lead(
            state_db,
            session_id=session_id,
            event_type="lead_prompt.submitted",
            at=NOW - timedelta(minutes=45),
        )
        _insert_terminal_wake(
            state_db,
            project_key=f"proj-{name}",
            cell_id=cell_id,
            issue_id=f"ENG-{name}",
            wake_id=f"wake-{name}",
            kind="blocked",
            created_at=NOW - timedelta(minutes=32),
        )
        for event_type, minutes_ago in turns:
            _journal_lead(
                state_db,
                session_id=session_id,
                event_type=event_type,
                at=NOW - timedelta(minutes=minutes_ago),
            )

    summary = run_stall_surface(
        db_path=state_db.path, out_path=tmp_path / "summary.json", now=NOW
    )

    [stall] = _lead_idle(summary)
    assert stall.identity == (
        "proj-idle/ENG-idle lead cell cell-idle idle on blocked wake wake-idle"
    )
    assert stall.since == (NOW - timedelta(minutes=31)).isoformat()
    assert "waiting on a Coordinator confirm" in stall.hint
    assert "explain issue ENG-idle" in stall.hint


def test_lead_idle_ignores_a_pending_decision_on_a_busy_lead(
    state_db: Database, tmp_path: Path
) -> None:
    session_id = _insert_live_cell(state_db, project_key="demo", cell_id="cell-busy")
    _insert_decision(
        state_db,
        project_key="demo",
        cell_id="cell-busy",
        issue_id="ENG-410",
        decision_id="decision-busy",
        recorded_at=NOW - timedelta(hours=2),
    )
    _journal_lead(
        state_db,
        session_id=session_id,
        event_type="lead_turn.stopped",
        at=NOW - timedelta(hours=1),
    )
    _journal_lead(
        state_db,
        session_id=session_id,
        event_type="lead_prompt.submitted",
        at=NOW - timedelta(minutes=50),
    )

    summary = run_stall_surface(
        db_path=state_db.path, out_path=tmp_path / "summary.json", now=NOW
    )

    assert _lead_idle(summary) == []


def test_lead_idle_ignores_a_seat_that_never_stopped(
    state_db: Database, tmp_path: Path
) -> None:
    """No durable Stop means no proof the seat is idle
    (``lead_wakes.seat_is_idle`` fails closed)."""

    _insert_live_cell(state_db, project_key="demo", cell_id="cell-unstopped")
    _insert_decision(
        state_db,
        project_key="demo",
        cell_id="cell-unstopped",
        issue_id="ENG-411",
        decision_id="decision-unstopped",
        recorded_at=NOW - timedelta(hours=2),
    )

    summary = run_stall_surface(
        db_path=state_db.path, out_path=tmp_path / "summary.json", now=NOW
    )

    assert _lead_idle(summary) == []


def test_lead_idle_ages_from_the_later_of_the_stop_and_the_ask(
    state_db: Database, tmp_path: Path
) -> None:
    """A decision raised a minute ago on a seat stopped two hours ago is a
    one-minute wait, not a 120-minute stall."""

    session_id = _insert_live_cell(
        state_db, project_key="demo", cell_id="cell-fresh-ask"
    )
    _journal_lead(
        state_db,
        session_id=session_id,
        event_type="lead_turn.stopped",
        at=NOW - timedelta(hours=2),
    )
    _insert_decision(
        state_db,
        project_key="demo",
        cell_id="cell-fresh-ask",
        issue_id="ENG-400",
        decision_id="decision-fresh-ask",
        recorded_at=NOW - timedelta(minutes=1),
    )

    summary = run_stall_surface(
        db_path=state_db.path, out_path=tmp_path / "summary.json", now=NOW
    )

    assert _lead_idle(summary) == []


@pytest.mark.parametrize(
    ("cell_state", "status", "category"),
    [
        ("failed", "pending", "coordinator_action"),
        ("active", "approved", "coordinator_action"),
        ("active", "pending", "stray_report"),
    ],
    ids=["non-live-cell", "resolved-decision", "non-gating-category"],
)
def test_lead_idle_ignores_a_decision_that_is_not_an_open_ask(
    state_db: Database,
    tmp_path: Path,
    cell_state: str,
    status: str,
    category: str,
) -> None:
    stale = NOW - timedelta(minutes=LEAD_IDLE_STALL_MINUTES + 10)
    session_id = _insert_live_cell(
        state_db, project_key="demo", cell_id="cell-x", state=cell_state
    )
    _insert_decision(
        state_db,
        project_key="demo",
        cell_id="cell-x",
        issue_id="ENG-401",
        decision_id="decision-x",
        recorded_at=stale,
        status=status,
        category=category,
    )
    _journal_lead(
        state_db, session_id=session_id, event_type="lead_turn.stopped", at=stale
    )

    summary = run_stall_surface(
        db_path=state_db.path, out_path=tmp_path / "summary.json", now=NOW
    )

    assert _lead_idle(summary) == []


# --------------------------------------------------------------------
# trigger 4: held_merge -- an approved review the pre-merge hold defers
# --------------------------------------------------------------------


def test_held_merge_lists_an_approved_review_held_past_the_threshold(
    state_db: Database, tmp_path: Path
) -> None:
    above = NOW - timedelta(minutes=REVIEW_WAIT_STALL_MINUTES, seconds=30)
    below = NOW - timedelta(minutes=REVIEW_WAIT_STALL_MINUTES) + timedelta(seconds=30)
    red_sha = "4ed0" * 10
    _insert_ci_merge_ledger(
        state_db,
        project_key="demo",
        merge_sha=red_sha,
        state="failed",
        updated_at=above,
    )
    hold = (
        "pull_request_merge_gate: integration_head evidence "
        f"integration_head_red (merge {red_sha} of pull request 7 on main)"
    )
    held = _insert_held_settlement(
        state_db,
        project_key="demo",
        issue_id="ENG-500",
        repository="owner/demo",
        created_at=above,
        release_reason=hold,
    )
    # Too fresh; another repository's hold with no red run of its own;
    # and a release that carried no hold reason: none are listed.
    _insert_held_settlement(
        state_db,
        project_key="demo",
        issue_id="ENG-501",
        repository="owner/demo",
        created_at=below,
        release_reason=hold,
    )
    _insert_held_settlement(
        state_db,
        project_key="demo",
        issue_id="ENG-502",
        repository="owner/other",
        created_at=above,
        release_reason=hold,
    )
    _insert_held_settlement(
        state_db,
        project_key="demo",
        issue_id="ENG-503",
        repository="owner/demo",
        created_at=above,
        release_reason=None,
    )

    summary = run_stall_surface(
        db_path=state_db.path, out_path=tmp_path / "summary.json", now=NOW
    )

    [stall] = [s for s in summary.stalls if s.trigger == "held_merge"]
    assert stall.identity == (
        f"demo/ENG-500 approved review {held} held: integration_head_red "
        f"(merge {red_sha[:8]} on owner/demo main)"
    )
    assert stall.since == above.isoformat()
    assert stall.hint == "hermes-orchestrator ci-settle --project demo --recheck-head"


# --------------------------------------------------------------------
# the job's file output: written, and a replay is byte-identical
# --------------------------------------------------------------------


def test_run_writes_the_summary_file_atomically_and_idempotently(
    state_db: Database, tmp_path: Path
) -> None:
    above = NOW - timedelta(minutes=CI_RED_STALL_MINUTES, seconds=30)
    _insert_ci_merge_ledger(
        state_db,
        project_key="demo",
        merge_sha="deadbeefdeadbeef",
        state="failed",
        updated_at=above,
    )
    out_path = tmp_path / "state" / STALL_SUMMARY_RELATIVE_PATH

    first = run_stall_surface(db_path=state_db.path, out_path=out_path, now=NOW)
    assert out_path.exists()
    assert not out_path.with_suffix(out_path.suffix + ".tmp").exists()
    first_bytes = out_path.read_bytes()
    document = json.loads(first_bytes)
    assert document["stalls"][0]["trigger"] == "ci_red"

    second = run_stall_surface(db_path=state_db.path, out_path=out_path, now=NOW)
    assert out_path.read_bytes() == first_bytes
    assert second.as_dict() == first.as_dict()


# --------------------------------------------------------------------
# board: the job appears in Jobs, and board renders the Stalls section
# --------------------------------------------------------------------


def test_board_shows_the_job_and_the_stalls_section(
    configured_repo: tuple[Path, Path], capsys
) -> None:
    repo, state_dir = configured_repo
    above = NOW - timedelta(minutes=CI_RED_STALL_MINUTES, seconds=45)

    database = Database.open(state_dir / "state.db")
    try:
        _insert_ci_merge_ledger(
            database,
            project_key="demo",
            merge_sha="c0ffeec0ffeec0ff",
            state="failed",
            updated_at=above,
        )
        job = BackgroundJobConfig(
            name=STALL_SURFACE_JOB_NAME,
            command=(sys.executable, "-c", "pass"),
            interval_seconds=300,
            timeout_seconds=60,
        )
        runner = JobRunner(
            database, config=JobsConfig(jobs=(job,)), state_dir=state_dir
        )
        runner.tick(now=NOW)
        runner.live[STALL_SURFACE_JOB_NAME].popen.wait(timeout=20)
        runner.tick(now=NOW + timedelta(seconds=1))
    finally:
        database.close()

    (repo / "config" / "jobs.yaml").write_text(
        "jobs:\n  - name: stall-surface\n    command: [/bin/true]\n"
        "    interval_seconds: 300\n    timeout_seconds: 60\n"
    )

    base = ["--repo-root", str(repo), "--state-dir", str(state_dir)]
    assert main([*base, "board"]) == 0
    out = capsys.readouterr().out

    assert "Jobs (1)" in out
    job_line = next(line for line in out.splitlines() if "stall-surface" in line)
    assert "status=exited 0" in job_line

    assert "Stalls (1)" in out
    stall_line = next(line for line in out.splitlines() if "ci_red" in line)
    assert "c0ffeec0" in stall_line
    # No repair wake, no open correction, no review naming the merge:
    # the supported read, never an escalate that would refuse.
    assert "board --project demo" in stall_line
    assert "ci-repair-escalate" not in stall_line


def test_board_renders_an_empty_stalls_section_when_nothing_is_stalled(
    configured_repo: tuple[Path, Path], capsys
) -> None:
    repo, state_dir = configured_repo
    Database.open(state_dir / "state.db").close()

    base = ["--repo-root", str(repo), "--state-dir", str(state_dir)]
    assert main([*base, "board"]) == 0
    out = capsys.readouterr().out
    assert "Stalls (0)" in out


# --------------------------------------------------------------------
# INFRA-578 packet 5/6 regressions
# --------------------------------------------------------------------


def test_review_wait_ages_from_created_at_not_a_fresh_redelivery(
    state_db: Database, tmp_path: Path
) -> None:
    """A wake created 30 hours ago and re-delivered a second ago has been
    waiting 30 hours: ``updated_at`` moves on every claim, delivery or
    requeue, so it never ages a wait."""

    created = NOW - timedelta(hours=30)
    _insert_wake_delivery(
        state_db,
        project_key="demo",
        event_id="wake-redelivered",
        issue_id="ENG-120",
        state="delivered",
        created_at=created,
        updated_at=NOW - timedelta(seconds=1),
    )

    summary = run_stall_surface(
        db_path=state_db.path, out_path=tmp_path / "summary.json", now=NOW
    )

    [stall] = [s for s in summary.stalls if s.trigger == "review_wait"]
    assert "wake-redelivered" in stall.identity
    assert stall.since == created.isoformat()
    assert stall.age_seconds == 30 * 3600


def test_ci_red_hint_names_a_correction_recorded_only_in_correction_json(
    state_db: Database, tmp_path: Path
) -> None:
    """INFRA-578 packet 5: ``close_failure_for_rework`` records a
    corrected row's correction in ``correction_json`` only. With that
    correction open and a repair wake still live, the hint names the
    correction -- never ``ci-repair-escalate``, which would append a
    duplicate."""

    above = NOW - timedelta(minutes=CI_RED_STALL_MINUTES + 5)
    sha = "c0ab" * 10
    _insert_correction(
        state_db, project_key="demo", correction_id="corr-rework", issue_id="ENG-320"
    )
    _insert_merged_review(
        state_db, project_key="demo", issue_id="ENG-320", merge_sha=sha
    )
    _insert_ci_merge_ledger(
        state_db,
        project_key="demo",
        merge_sha=sha,
        state="corrected",
        updated_at=above,
        packet={"group_key": "g-unit"},
        correction={
            "event_id": "evt-rework-eng-320",
            "rework_sha": "e" * 40,
            "correction_id": "corr-rework",
            "issues": ["ENG-320"],
        },
    )
    _insert_repair_wake(state_db, project_key="demo", merge_sha=sha)

    summary = run_stall_surface(
        db_path=state_db.path, out_path=tmp_path / "summary.json", now=NOW
    )

    [stall] = [s for s in summary.stalls if s.trigger == "ci_red"]
    assert stall.hint == (
        "repair owned by open correction corr-rework (ENG-320); explain issue ENG-320"
    )
    assert "ci-repair-escalate" not in stall.hint


def test_ci_red_keeps_two_repositories_on_one_branch_name_apart(
    state_db: Database, tmp_path: Path
) -> None:
    """INFRA-578 packet 6: a run is keyed by repository AND branch. Two
    repositories red on ``main`` are two runs, each aged from its own
    root, and a green merge on one never closes the other."""

    root_a = NOW - timedelta(minutes=CI_RED_STALL_MINUTES + 40)
    root_b = NOW - timedelta(minutes=CI_RED_STALL_MINUTES + 20)
    _insert_ci_merge_ledger(
        state_db,
        project_key="demo",
        merge_sha="aaaa0001redA",
        state="corrected",
        updated_at=root_a,
        repository="owner/app",
    )
    _insert_ci_merge_ledger(
        state_db,
        project_key="demo",
        merge_sha="bbbb0001redB",
        state="failed",
        updated_at=root_b,
        repository="owner/lib",
    )
    # A green merge on owner/lib only: it cannot close owner/app's run.
    _insert_ci_merge_ledger(
        state_db,
        project_key="demo",
        merge_sha="bbbb0002green",
        state="resolved",
        updated_at=NOW - timedelta(minutes=2),
        repository="owner/lib",
    )

    summary = run_stall_surface(
        db_path=state_db.path, out_path=tmp_path / "summary.json", now=NOW
    )

    stalls = {s.identity: s.since for s in summary.stalls if s.trigger == "ci_red"}
    assert stalls == {
        "demo integration head aaaa0001 (owner/app main) red": root_a.isoformat(),
        # owner/lib's failed row stays open (a failed row is red until its
        # own repair), aged from its own root, not owner/app's.
        "demo integration head bbbb0001 (owner/lib main) red": root_b.isoformat(),
    }


def test_stall_surface_defaults_its_paths_from_the_state_dir(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """INFRA-578 packet 5: with no ``--db``/``--out``, both the launcher
    subcommand and the standalone module read ``<state dir>/state.db``
    and write ``<state dir>/stalls/stall-summary.json`` -- never the
    live db or the current directory."""

    from hermes_orchestrator import stall_surface

    for index, entry in enumerate(("launcher", "module")):
        state_dir = tmp_path / f"state-{entry}"
        database = Database.open(state_dir / "state.db")
        try:
            _insert_ci_merge_ledger(
                database,
                project_key="demo",
                merge_sha=f"5ade{index}" * 8,
                state="failed",
                updated_at=datetime.now(UTC) - timedelta(hours=1),
            )
        finally:
            database.close()
        if entry == "launcher":
            code = main(
                [
                    "--repo-root", str(tmp_path), "--state-dir", str(state_dir),
                    "stall-surface",
                ]
            )  # fmt: skip
        else:
            code = stall_surface.main(["--state-dir", str(state_dir)])
        assert code == 0
        written = state_dir / STALL_SUMMARY_RELATIVE_PATH
        document = json.loads(written.read_text())
        assert [row["trigger"] for row in document["stalls"]] == ["ci_red"]
        sha = f"5ade{index}" * 8
        assert sha[:8] in document["stalls"][0]["identity"]
        assert "Stalls (1)" in capsys.readouterr().out


# --------------------------------------------------------------------
# INFRA-616: integrity_check_failed
# --------------------------------------------------------------------


def _run_integrity_job(database: Database, state_dir: Path, *, code: int) -> None:
    """One real ``JobRunner`` run of an ``integrity-check`` job that exits
    ``code`` -- the row settles exactly as the job's own run does."""

    from hermes_orchestrator.integrity_check import INTEGRITY_CHECK_JOB_NAME

    job = BackgroundJobConfig(
        name=INTEGRITY_CHECK_JOB_NAME,
        command=(sys.executable, "-c", f"import sys; sys.exit({code})"),
        interval_seconds=300,
        timeout_seconds=60,
    )
    runner = JobRunner(database, config=JobsConfig(jobs=(job,)), state_dir=state_dir)
    next_run_at = database.scalar(
        "SELECT next_run_at FROM background_jobs WHERE name = ?",
        (INTEGRITY_CHECK_JOB_NAME,),
    )
    start = NOW if next_run_at is None else datetime.fromisoformat(str(next_run_at))
    runner.tick(now=start)
    runner.live[INTEGRITY_CHECK_JOB_NAME].popen.wait(timeout=20)
    runner.tick(now=start + timedelta(seconds=1))


def test_a_failed_integrity_check_run_is_a_stall_on_board_until_a_run_passes(
    configured_repo: tuple[Path, Path], capsys
) -> None:
    repo, state_dir = configured_repo
    (repo / "config" / "jobs.yaml").write_text(
        "jobs:\n  - name: integrity-check\n    command: [/bin/true]\n"
        "    daily_at: '04:30'\n    timeout_seconds: 60\n"
    )
    base = ["--repo-root", str(repo), "--state-dir", str(state_dir)]

    database = Database.open(state_dir / "state.db")
    try:
        _run_integrity_job(database, state_dir, code=1)
        summary = run_stall_surface(
            db_path=state_dir / "state.db",
            out_path=state_dir / STALL_SUMMARY_RELATIVE_PATH,
            now=NOW + timedelta(minutes=5),
        )
    finally:
        database.close()

    [stall] = summary.stalls
    assert stall.trigger == "integrity_check_failed"
    assert "integrity-check run 1 exited 1" in stall.identity
    assert "explain job integrity-check" in stall.hint

    assert main([*base, "board"]) == 0
    out = capsys.readouterr().out
    line = next(
        line for line in out.splitlines() if "[integrity_check_failed]" in line
    )
    assert "integrity-check run 1 exited 1" in line

    database = Database.open(state_dir / "state.db")
    try:
        _run_integrity_job(database, state_dir, code=0)
    finally:
        database.close()
    assert main([*base, "board"]) == 0
    out = capsys.readouterr().out
    assert "integrity_check_failed" not in out
    assert "Stalls (0)" in out
