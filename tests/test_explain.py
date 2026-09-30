"""INFRA-543: ``explain issue`` and ``board`` against a real migrated schema.

One fixture database holds one issue per lifecycle stage and per stuck
shape, each with its own distinct linked identities (claim, cell/seat,
lease, wake, candidate sha, review, settlement, PR, CI ledger row). Rows
are seeded with plain SQL on a ``Database.open``-migrated file, exactly
like ``tests/test_terminal_ownership.py``; the commands are driven
through the real CLI entry point.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hermes_orchestrator.cli import (
    _daemon_launchd_status as _REAL_DAEMON_LAUNCHD_STATUS,
)
from hermes_orchestrator.cli import main
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.explain import NO_COMMAND
from hermes_orchestrator.refusals import render_clear

PROJECT = "demo"
NOW = datetime.now(UTC)
STAMP = NOW.isoformat()
OLD = (NOW - timedelta(days=3)).isoformat()

SHA_REVIEW = "c4" * 20
SHA_MERGED = "c5" * 20
MERGE_5 = "d5" * 20
SHA_RESIDUAL = "c8" * 20
MERGE_8 = "d8" * 20
SHA_FAILED = "c9" * 20
SHA_APPROVED = "ca" * 20
SWITCH_ID = "5" * 64
SHA_CORRECTED = "cc" * 20
CORRECTION_ID = "eebec598" + "0" * 24
CORRECTION_A = "a1" * 16
CORRECTION_B = "b2" * 16
SHA_OLD_A = "a0" * 20
SHA_NEW_B = "b0" * 20
SHA_DONE_RESOLVED = "d4" * 20
MERGE_596 = "d1" * 20


def _admit(db: Database, issue_id: str, state: str, priority: int = 2) -> None:
    db.execute(
        "INSERT INTO admitted_issues(issue_id, project_key, priority, state, "
        "instruction_id, dependency_ready, overlap_risk, admitted_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, 1, 0, ?, ?)",
        (issue_id, PROJECT, priority, state, f"instr-{issue_id}", STAMP, STAMP),
    )


def _cell(
    db: Database,
    cell_id: str,
    alias: str,
    lane: str = "development",
    state: str = "active",
) -> None:
    db.execute(
        "INSERT INTO project_cells(cell_id, project_key, state, profile_alias, "
        "session_id, created_at, updated_at, lane_role) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (cell_id, PROJECT, state, alias, f"session-{cell_id}", STAMP, STAMP, lane),
    )


def _claim(db: Database, claim_id: str, issue_id: str, cell_id: str, role: str):
    db.execute(
        "INSERT INTO work_claims(claim_id, project_key, issue_id, cell_id, role, "
        "state, opened_at, updated_at) VALUES (?, ?, ?, ?, ?, 'active', ?, ?)",
        (claim_id, PROJECT, issue_id, cell_id, role, STAMP, STAMP),
    )


def _lease(db: Database, issue_id: str, submitted: str | None = None) -> None:
    db.execute(
        "INSERT INTO worktree_leases(lease_id, project_key, issue_id, repo_path, "
        "path, branch, remote, state, acquired_at, updated_at, "
        "submitted_candidate_sha) VALUES (?, ?, ?, '/repo', ?, ?, 'origin', "
        "'active', ?, ?, ?)",
        (
            f"lease-{issue_id}",
            PROJECT,
            issue_id,
            f"/wt/{issue_id}",
            f"feature/{issue_id.lower()}",
            STAMP,
            STAMP,
            submitted,
        ),
    )


def _wake(db: Database, issue_id: str, sha: str, state: str = "pending") -> None:
    db.execute(
        "INSERT INTO wake_deliveries(project_key, event_id, status, issue_id, "
        "candidate_sha, base_sha, branch, manifest_path, manifest_digest, "
        "manifest_device, manifest_inode, manifest_size, manifest_mtime_ns, "
        "manifest_mode, state, attempts, created_at, updated_at) VALUES "
        "(?, ?, 'CANDIDATE_READY', ?, ?, ?, ?, '/m.json', 'digest', 0, 0, 0, 0, "
        "0, ?, 0, ?, ?)",
        (
            PROJECT,
            f"event-{issue_id}",
            issue_id,
            sha,
            "b" * 40,
            f"feature/{issue_id.lower()}",
            state,
            STAMP,
            STAMP,
        ),
    )


def _review(
    db: Database,
    issue_id: str,
    sha: str,
    state: str,
    *,
    merge_sha: str | None = None,
    reason: str | None = None,
    updated_at: str = STAMP,
    review_id: str | None = None,
    pr_number: int | None = None,
    created_at: str = STAMP,
) -> str:
    review_id = review_id or f"review-{issue_id}"
    db.execute(
        "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
        "repository, branch, pr_number, reviewed_sha, state, merge_sha, reason, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, 'owner/demo', ?, ?, ?, ?, "
        "?, ?, ?, ?)",
        (
            review_id,
            PROJECT,
            issue_id,
            f"event-{issue_id}",
            f"feature/{issue_id.lower()}",
            pr_number if pr_number is not None else int(issue_id.split("-")[1]) + 100,
            sha,
            state,
            merge_sha,
            reason,
            created_at,
            updated_at,
        ),
    )
    return review_id


def _settlement(
    db: Database,
    issue_id: str,
    sha: str,
    state: str,
    *,
    merge_sha: str | None = None,
    reason: str | None = None,
) -> None:
    db.execute(
        "INSERT INTO merge_settlements(settlement_id, project_key, issue_id, "
        "event_id, repository, branch, pr_number, base_sha, candidate_sha, "
        "thread_id, thread_generation, manifest_version, path, state, merge_sha, "
        "reason, created_at, updated_at) VALUES (?, ?, ?, ?, 'owner/demo', ?, ?, "
        "?, ?, 'thread-1', 1, 1, 'guarded', ?, ?, ?, ?, ?)",
        (
            f"review-{issue_id}",
            PROJECT,
            issue_id,
            f"event-{issue_id}",
            f"feature/{issue_id.lower()}",
            int(issue_id.split("-")[1]) + 100,
            "b" * 40,
            sha,
            state,
            merge_sha,
            reason,
            STAMP,
            STAMP,
        ),
    )


def _disposition(
    db: Database,
    issue_id: str,
    kind: str,
    *,
    decided_by: str = "operator",
    covered_residuals_json: str = "[]",
) -> None:
    """A real, schema-shaped ``residual_dispositions`` row, seeded like
    every other row in this fixture -- exercised only by
    :func:`~hermes_orchestrator.completion_barrier.evaluate_barrier_in`
    (via :meth:`~hermes_orchestrator.residual_dispositions.
    ResidualDispositionStore.latest_applied`), never mocked."""

    db.execute(
        "INSERT INTO residual_dispositions(disposition_id, idempotency_key, "
        "project_key, issue_id, disposition, decided_by, evidence_json, "
        "follow_up_issue_id, follow_up_node_id, assignment_id, state, reason, "
        "covered_residuals_json, inventory_fingerprint, request_fingerprint, "
        "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, '{}', NULL, NULL, "
        "NULL, 'applied', NULL, ?, 'fp', 'fp', ?, ?)",
        (
            f"disp-{issue_id}",
            f"idem-{issue_id}",
            PROJECT,
            issue_id,
            kind,
            decided_by,
            covered_residuals_json,
            STAMP,
            STAMP,
        ),
    )


def _correction(
    db: Database, correction_id: str, issue_id: str, state: str, branch: str
) -> None:
    db.execute(
        "INSERT INTO lead_corrections(correction_id, project_key, issue_id, "
        "source, repository, branch, pr_number, reviewed_sha, packets_json, "
        "state, created_at, acknowledged_at) VALUES (?, ?, ?, 'merger', "
        "'owner/demo', ?, 112, ?, '[]', ?, ?, ?)",
        (
            correction_id,
            PROJECT,
            issue_id,
            branch,
            SHA_CORRECTED,
            state,
            STAMP,
            STAMP if state != "pending" else None,
        ),
    )


def _decision(
    db: Database,
    decision_id: str,
    issue_id: str,
    *,
    category: str | None = "coordinator_action",
    question: str = "Coordinator blocked: graph_blocked -- coordinator action required",
    status: str = "pending",
) -> None:
    db.execute(
        "INSERT INTO operator_decisions(decision_id, issue_id, project_key, "
        "cell_id, session_id, actor, choice, status, recorded_at, category, "
        "question) VALUES (?, ?, ?, 'cell-dev', 'session-cell-dev', "
        "'Coordinator', 'pending', ?, ?, ?, ?)",
        (decision_id, issue_id, PROJECT, status, STAMP, category, question),
    )


def _seed(db: Database) -> None:
    _cell(db, "cell-dev", "max-a")
    _cell(db, "cell-harness", "max-b", lane="harness")
    # One active cell per (project, lane): the switching cell is a retired
    # development cell whose claim and open switch outlived it.
    _cell(db, "cell-switch", "max-c", state="stopped")

    # queued, ready
    _admit(db, "DEMO-1", "queued", priority=1)
    # queued, not ready: waits on DEMO-1
    _admit(db, "DEMO-2", "queued")
    db.execute(
        "INSERT INTO work_edges(from_node, to_node, project_key, kind, "
        "created_at) VALUES ('issue:DEMO-1', 'issue:DEMO-2', ?, "
        "'prerequisite', ?)",
        (PROJECT, STAMP),
    )
    # claimed / in development
    _admit(db, "DEMO-3", "in_development")
    _claim(db, "claim-3", "DEMO-3", "cell-dev", "development")
    _lease(db, "DEMO-3")
    # candidate submitted, in review, with a harness-owned PR
    _admit(db, "DEMO-4", "review")
    _lease(db, "DEMO-4", submitted=SHA_REVIEW)
    _wake(db, "DEMO-4", SHA_REVIEW)
    db.execute(
        "INSERT INTO candidate_pull_requests(publication_id, project_key, "
        "repository, head_ref, head_sha, base_ref, first_event_id, state, "
        "pr_number, request_json, created_at, updated_at) VALUES "
        "('pub-4', ?, 'owner/demo', 'feature/demo-4', ?, 'main', 'event-DEMO-4', "
        "'published', 44, '{}', ?, ?)",
        (PROJECT, SHA_REVIEW, STAMP, STAMP),
    )
    # merged in the last 24h, CI resolved
    _admit(db, "DEMO-5", "done")
    _review(db, "DEMO-5", SHA_MERGED, "merged", merge_sha=MERGE_5)
    _settlement(db, "DEMO-5", SHA_MERGED, "settled", merge_sha=MERGE_5)
    db.execute(
        "INSERT INTO ci_merge_ledger(project_key, merge_sha, repository, "
        "pr_number, integration_branch, candidate_sha, candidate_branch, state, "
        "recorded_at, updated_at) VALUES (?, ?, 'owner/demo', 105, 'main', ?, "
        "'feature/demo-5', 'resolved', ?, ?)",
        (PROJECT, MERGE_5, SHA_MERGED, STAMP, STAMP),
    )
    # blocked by admission
    _admit(db, "DEMO-6", "blocked")
    # stuck: open account-switch fence on the claiming cell
    _admit(db, "DEMO-7", "in_development")
    _claim(db, "claim-7", "DEMO-7", "cell-switch", "development")
    events = EventStore(db)
    with db.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type="account_switch.begun",
                aggregate_type="account_switch",
                aggregate_id=SWITCH_ID,
                payload={
                    "cell_id": "cell-switch",
                    "session_id": "session-cell-switch",
                    "worker_generation": 1,
                    "source_alias": "max-c",
                    "destination_alias": "max-d",
                    "nonce": "n",
                },
            ),
        )
    # stuck: merged, but an open claim is an undispositioned residual
    _admit(db, "DEMO-8", "review")
    _review(db, "DEMO-8", SHA_RESIDUAL, "merged", merge_sha=MERGE_8)
    _settlement(db, "DEMO-8", SHA_RESIDUAL, "settled", merge_sha=MERGE_8)
    _claim(db, "claim-8", "DEMO-8", "cell-harness", "harness")
    # stuck: settlement failed after the merge attempt
    _admit(db, "DEMO-9", "review")
    _review(
        db,
        "DEMO-9",
        SHA_FAILED,
        "reconciliation_required",
        reason="merge outcome unknown",
    )
    _settlement(db, "DEMO-9", SHA_FAILED, "failed", reason="post-merge proof failed")
    # approved, awaiting merge
    _admit(db, "DEMO-10", "review")
    _review(db, "DEMO-10", SHA_APPROVED, "approved")
    _settlement(db, "DEMO-10", SHA_APPROVED, "recorded")
    # claimed rework: corrections_required review plus one acked (still
    # unresolved) correction on the lease branch. A resolved correction
    # and one on a foreign branch are not what ``candidate submit`` binds.
    _cell(db, "cell-fix", "max-e", state="stopped")
    _admit(db, "DEMO-12", "in_development")
    _claim(db, "claim-12", "DEMO-12", "cell-fix", "development")
    _lease(db, "DEMO-12")
    _review(db, "DEMO-12", SHA_CORRECTED, "corrections_required")
    _correction(db, CORRECTION_ID, "DEMO-12", "acknowledged", "feature/demo-12")
    _correction(db, "ee" * 16, "DEMO-12", "resolved", "feature/demo-12")
    _correction(db, "ff" * 16, "DEMO-12", "pending", "feature/other")
    # two unresolved corrections: the lead must name one
    _cell(db, "cell-fix2", "max-f", state="stopped")
    _admit(db, "DEMO-13", "in_development")
    _claim(db, "claim-13", "DEMO-13", "cell-fix2", "development")
    _lease(db, "DEMO-13")
    _correction(db, CORRECTION_A, "DEMO-13", "pending", "feature/demo-13")
    _correction(db, CORRECTION_B, "DEMO-13", "acknowledged", "feature/demo-13")
    # a verdict on an OLDER sha is history: corrections_required on A,
    # then a newer candidate B with a delivered wake, correction resolved
    _cell(db, "cell-fix3", "max-g", state="stopped")
    _admit(db, "DEMO-14", "in_development")
    _claim(db, "claim-14", "DEMO-14", "cell-fix3", "development")
    _lease(db, "DEMO-14", submitted=SHA_NEW_B)
    _review(db, "DEMO-14", SHA_OLD_A, "corrections_required")
    _correction(db, "c3" * 16, "DEMO-14", "resolved", "feature/demo-14")
    _wake(db, "DEMO-14", SHA_NEW_B, state="delivered")
    # INFRA-596: done long ago (out of the board's 24h merged window,
    # like DEMO-11), and its only remaining record a correction the done
    # transition already resolved (``resolution_reason="issue_terminal"``)
    # -- explain lists none of it.
    _admit(db, "DEMO-596", "done")
    _review(
        db, "DEMO-596", SHA_DONE_RESOLVED, "merged", merge_sha=MERGE_596, updated_at=OLD
    )
    db.execute(
        "UPDATE admitted_issues SET updated_at = ? WHERE issue_id = 'DEMO-596'",
        (OLD,),
    )
    _correction(db, "d4" * 16, "DEMO-596", "resolved", "feature/demo-596")

    # done long ago: not on the board
    _admit(db, "DEMO-11", "done")
    _review(db, "DEMO-11", "cb" * 20, "merged", merge_sha="db" * 20, updated_at=OLD)
    db.execute(
        "UPDATE admitted_issues SET updated_at = ? WHERE issue_id = 'DEMO-11'",
        (OLD,),
    )


@pytest.fixture
def state(configured_repo: tuple[Path, Path]) -> Iterator[tuple[Path, Path]]:
    repo, state_dir = configured_repo
    database = Database.open(state_dir / "state.db")
    try:
        _seed(database)
    finally:
        database.close()
    yield repo, state_dir


def _run(state: tuple[Path, Path], capsys, *argv: str) -> tuple[int, str, str]:
    repo, state_dir = state
    code = main(["--repo-root", str(repo), "--state-dir", str(state_dir), *argv])
    out, err = capsys.readouterr()
    return code, out, err


def _explain(state, capsys, issue_id: str) -> dict:
    code, out, err = _run(state, capsys, "explain", "issue", issue_id, "--json")
    assert code == 0, err
    return json.loads(out)


LAUNCHER = "hermes-orchestrator"


def test_queued_ready(state, capsys) -> None:
    _daemon_startup(state)
    payload = _explain(state, capsys, "DEMO-1")
    assert payload["admission"]["state"] == "queued"
    assert payload["admission"]["priority"] == 1
    assert payload["graph"]["node_id"] == "issue:DEMO-1"
    assert payload["next"]["stage"] == "queued_ready"
    assert payload["next"]["command"] is None


def test_queued_not_ready_names_the_prerequisite(state, capsys) -> None:
    payload = _explain(state, capsys, "DEMO-2")
    assert payload["graph"]["prerequisites"] == ["issue:DEMO-1"]
    assert payload["graph"]["dependency_ready"] is False
    assert payload["next"]["stage"] == "queued_not_ready"
    assert "waiting on" in payload["next"]["reason"]
    assert payload["next"]["command"] == f"{LAUNCHER} explain issue DEMO-1"


def test_claimed_in_development(state, capsys) -> None:
    payload = _explain(state, capsys, "DEMO-3")
    [claim] = payload["claims"]
    assert claim["claim_id"] == "claim-3"
    assert claim["cell_id"] == "cell-dev"
    assert claim["seat"]["account"] == "max-a"
    assert claim["seat"]["session_id"] == "session-cell-dev"
    assert payload["lease"]["branch"] == "feature/demo-3"
    assert payload["next"]["stage"] == "claimed"
    assert payload["next"]["command"] == f"{LAUNCHER} candidate submit DEMO-3"


def test_candidate_submitted_in_review(state, capsys) -> None:
    payload = _explain(state, capsys, "DEMO-4")
    assert payload["candidate_shas"] == [SHA_REVIEW]
    [wake] = payload["wakes"]
    assert wake["event_id"] == "event-DEMO-4"
    assert wake["state"] == "pending"
    [pr] = payload["pull_requests"]
    assert pr["pr_number"] == 44 and pr["state"] == "published"
    assert payload["next"]["stage"] == "in_review"
    assert payload["next"]["command"] is None
    assert payload["next"]["line"] == "no supported command; ask the Coordinator"


def test_approved_names_merge_settle_for_that_review(state, capsys) -> None:
    """Reviewer correction (never print a merge-performing command):
    ``merge-settle`` executes the merge, and the Merger is the sole
    merge authority -- ``explain`` never hands an operator a command
    that performs one; it names the review id in the reason instead."""

    payload = _explain(state, capsys, "DEMO-10")
    assert payload["next"]["stage"] == "in_review"
    assert payload["next"]["command"] is None
    assert "review-DEMO-10" in payload["next"]["reason"]
    assert "Merger-only" in payload["next"]["reason"]


def test_merged(state, capsys) -> None:
    payload = _explain(state, capsys, "DEMO-5")
    [review] = payload["reviews"]
    assert review["merge_sha"] == MERGE_5
    [ci] = payload["ci"]
    assert ci["merge_sha"] == MERGE_5 and ci["state"] == "resolved"
    assert payload["settlements"][0]["state"] == "settled"
    assert payload["next"]["stage"] == "done"


def test_an_ambiguous_merge_activation_shows_in_explain_and_status(
    state, capsys
) -> None:
    """INFRA-613: the merged issue whose ``activate:<merge_sha>`` intent
    settled ambiguous is blocked on the operator-only re-attempt, and
    ``status`` lists it with its one notice."""

    from hermes_orchestrator.activation_notice import raise_ambiguous_activation_in
    from hermes_orchestrator.operator_decisions import OperatorDecisions

    database = Database.open(state[1] / "state.db")
    try:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO activation_applies(apply_id, target_checkout, "
                "prior_generation, target_generation, state, reason, "
                "created_at, updated_at) VALUES (?, '/checkouts/x', 1, NULL, "
                "'ambiguous', 'applier claim never completed', ?, ?)",
                (f"activate:{MERGE_5}", STAMP, STAMP),
            )
            decision_id = raise_ambiguous_activation_in(
                connection,
                OperatorDecisions(database),
                EventStore(database),
                merge_sha=MERGE_5,
                reason="applier claim never completed",
            )
        project = database.scalar(
            "SELECT project_key FROM operator_decisions WHERE decision_id = ?",
            (decision_id,),
        )
    finally:
        database.close()
    assert project == PROJECT  # from the merge's own review

    payload = _explain(state, capsys, "DEMO-5")
    assert payload["next"]["stage"] == "blocked"
    assert payload["next"]["code"] == "activation_ambiguous"
    reason = payload["next"]["reason"]
    assert f"merged {MERGE_5[:12]}, but its runtime activation is ambiguous" in reason
    assert "applier claim never completed" in reason
    assert f"runtime-activate --apply --merge-sha {MERGE_5}" in reason

    code, out, err = _run(state, capsys, "status", "--json")
    assert code == 0, err
    [item] = json.loads(out)["activation_ambiguous"]
    assert item["merge_sha"] == MERGE_5
    assert item["decision_id"] == decision_id
    code, out, err = _run(state, capsys, "status")
    assert code == 0, err
    assert f"RUNTIME ACTIVATION AMBIGUOUS: merge {MERGE_5[:12]}" in out
    assert f"notice {decision_id}" in out


def test_done_issue_lists_no_correction(state, capsys) -> None:
    """INFRA-596 acceptance: a done issue's correction -- resolved by the
    done transition with a recorded reason (``issue_terminal``) -- never
    appears in ``explain issue``, driven through the real CLI entry
    point against the real migrated schema. DEMO-596 carries exactly one
    ``lead_corrections`` row, already ``resolved``: the shape the done
    transition's own resolution (proven directly against
    ``resolve_corrections_for_issue_done_in`` and
    ``settle_terminal_issue_in`` in ``tests/test_lead_outbox.py`` and
    ``tests/test_terminal_issue_settle.py``) leaves behind."""

    payload = _explain(state, capsys, "DEMO-596")
    assert payload["admission"]["state"] == "done"
    assert payload["corrections"] == []
    assert payload["next"]["stage"] == "done"


def test_terminal_states_print_merge_facts_not_ask_the_coordinator(
    state, capsys
) -> None:
    """INFRA-567 snapshot: a terminal issue reports how and when it
    finished -- one status line, never "done -- done" and never the
    "ask the Coordinator" fallback reserved for genuinely stuck states.

    Linear's own "Canceled"/"Duplicate" statuses collapse into this same
    ``done`` admission row (``queue.TERMINAL_ISSUE_STATES`` has no
    separate cancelled/obsolete member -- confirmed via
    ``linear_reconcile.py``), so DEMO-5 and DEMO-11 -- one merge fully
    reconciled through CI, one with neither a CI ledger row nor a
    settlement record -- are the only two terminal shapes this schema can
    produce; there is no third fixture to add for "cancelled"/"obsolete".

    The work-graph node state ``'cancelled'`` (``ROADMAP_STATES`` in
    ``project_work_graph.py``) is a SEPARATE concept explain cannot
    reach for an issue, by construction, not merely by this fixture's
    choice:

    * ``explain`` only ever explains an issue (or a job) --
      ``cli.py``'s ``explain_parser.add_argument("subject",
      choices=("issue", "job"))`` accepts no packet/roadmap node id,
      so there is no way to point it at a roadmap node directly.
    * an issue's own admission state (``domain.IssueState``: queued,
      in_development, review, qa, post_merge_acceptance, done, paused,
      blocked) has no cancelled member, and ``derive_next`` switches
      only on ``admission.state``.
    * ``project_work_graph._ISSUE_STATE_MAP`` -- the table that turns an
      issue's admission state into its OWN derived graph node's raw
      state -- maps only to ``{planned, running, review, blocked,
      done}``; ``"cancelled"`` appears solely in
      ``_PACKET_STATE_MAP`` (for a packet's own ``failed``/``rejected``
      raw state), a different node kind explain never surfaces as the
      issue's own ``graph`` fact. The console board's "cancelled" task
      cards (INFRA-565) are packet-kind or unbound-roadmap-kind nodes
      grouped under a *different* ``task_id`` than the issue -- not
      something ``explain issue <id>`` ever renders for that issue.
    """

    today = NOW.date().isoformat()
    code, out, err = _run(state, capsys, "explain", "issue", "DEMO-5")
    assert code == 0, err
    lines = out.rstrip("\n").splitlines()
    assert (
        f"stage: done -- merged #105 as {MERGE_5[:8]} on {today} (CI resolved)" in lines
    )
    assert "Next: nothing to do" in lines
    assert "ask the Coordinator" not in out
    assert "stage: done -- done" not in out

    old = (NOW - timedelta(days=3)).date().isoformat()
    merge_11 = "db" * 20
    code, out, err = _run(state, capsys, "explain", "issue", "DEMO-11")
    assert code == 0, err
    lines = out.rstrip("\n").splitlines()
    assert (
        f"stage: done -- merged #111 as {merge_11[:8]} on {old} "
        "(no settlement record)" in lines
    )
    assert "Next: nothing to do" in lines
    assert "ask the Coordinator" not in out
    assert "stage: done -- done" not in out


def test_no_terminal_issue_ever_asks_the_coordinator(state, capsys) -> None:
    """Acceptance: across every lifecycle and stuck shape this fixture
    carries, only a non-terminal issue with no nameable command (DEMO-4,
    ``in_review``, awaiting the Merger-only merge decision) may still say
    "ask the Coordinator"; no ``done`` issue ever does."""

    seen_done = 0
    for issue_id in [f"DEMO-{n}" for n in range(1, 15)]:
        payload = _explain(state, capsys, issue_id)
        if payload["next"]["stage"] != "done":
            continue
        seen_done += 1
        assert NO_COMMAND not in payload["next"]["line"]
        assert payload["next"]["line"] == "nothing to do"
    assert seen_done == 2  # DEMO-5, DEMO-11


def test_in_review_snapshot_names_the_merger_as_owner_not_a_command(
    state, capsys
) -> None:
    """INFRA-567 snapshot: DEMO-4's candidate is published and awaiting
    verdict -- the stage, the owning party, and a ``Next:`` that
    deliberately names no CLI command.

    There is no active *development* claim to report as owner once an
    issue reaches ``review`` -- ``derive_next``'s ``active_claims =
    [claim for claim in facts.claims if claim.role != "review"]``
    (explain.py, the ``admission.state == "review"`` branch) filters
    exactly that out, and this fixture seeds DEMO-4 with no claim row at
    all. Ownership has passed to the Merger: the reason line ``_wake_reason``
    produces says so explicitly ("awaiting merger verdict"), and
    ``command`` is unconditionally ``None`` on every ``in_review``
    ``NextAction`` in explain.py (lines ~675, ~704) -- the Merger is the
    sole merge authority (see ``test_approved_names_merge_settle_for_
    that_review``), so there is no operator command to name.
    """

    payload = _explain(state, capsys, "DEMO-4")
    assert payload["claims"] == []
    assert payload["next"]["stage"] == "in_review"
    assert f"{SHA_REVIEW[:12]} awaiting merger verdict" in payload["next"]["reason"]
    assert payload["next"]["command"] is None

    code, out, err = _run(state, capsys, "explain", "issue", "DEMO-4")
    assert code == 0, err
    lines = out.rstrip("\n").splitlines()
    assert any(line.startswith("stage: in_review --") for line in lines)
    assert any("awaiting merger verdict" in line for line in lines)


def test_rework_snapshot_names_the_claiming_cell_and_the_resubmit_command(
    state, capsys
) -> None:
    """INFRA-567 snapshot: DEMO-12 is back with the reviewer, one
    correction acknowledged and unresolved -- rework is claimed work
    (owner = the claiming cell), and ``Next:`` names the real
    ``candidate submit --correction`` command that carries it forward."""

    payload = _explain(state, capsys, "DEMO-12")
    [claim] = payload["claims"]
    assert claim["cell_id"] == "cell-fix"
    assert payload["next"]["stage"] == "claimed"
    assert "corrections required" in payload["next"]["reason"]
    command = payload["next"]["command"]
    assert command == (
        f"{LAUNCHER} candidate submit DEMO-12 --correction {CORRECTION_ID}"
    )

    code, out, err = _run(state, capsys, "explain", "issue", "DEMO-12")
    assert code == 0, err
    lines = out.rstrip("\n").splitlines()
    assert any(line.startswith("stage: claimed --") for line in lines)
    assert any(line == f"Next: {command}" for line in lines)


def test_stuck_snapshot_names_the_fence_and_the_resume_command(state, capsys) -> None:
    """INFRA-567 snapshot: DEMO-7 is stuck behind an open account-switch
    fence -- owner = the fence's switch identity, and ``Next:`` names the
    real ``account-switch resume`` command that clears it."""

    payload = _explain(state, capsys, "DEMO-7")
    [fence] = payload["fences"]
    assert fence["kind"] == "account_switch"
    assert fence["identity"] == SWITCH_ID
    assert payload["next"]["stage"] == "blocked"
    command = payload["next"]["command"]
    assert command == f"{LAUNCHER} account-switch resume --switch-id {SWITCH_ID}"

    code, out, err = _run(state, capsys, "explain", "issue", "DEMO-7")
    assert code == 0, err
    lines = out.rstrip("\n").splitlines()
    assert any(line.startswith("stage: blocked --") for line in lines)
    assert any(SWITCH_ID in line for line in lines)
    assert any(line == f"Next: {command}" for line in lines)


def test_blocked_admission(state, capsys) -> None:
    payload = _explain(state, capsys, "DEMO-6")
    assert payload["next"]["stage"] == "blocked"
    assert payload["next"]["command"] is None


def test_stuck_open_account_switch_fence(state, capsys) -> None:
    payload = _explain(state, capsys, "DEMO-7")
    [fence] = payload["fences"]
    assert fence["kind"] == "account_switch"
    assert fence["identity"] == SWITCH_ID
    assert payload["next"]["stage"] == "blocked"
    assert payload["next"]["command"] == (
        f"{LAUNCHER} account-switch resume --switch-id {SWITCH_ID}"
    )


def test_stuck_undispositioned_residuals(state, capsys) -> None:
    payload = _explain(state, capsys, "DEMO-8")
    residuals = payload["residuals"]
    assert residuals["disposition"] is None
    assert residuals["reason"] == "undispositioned_residuals"
    assert any(item.startswith("claim:") for item in residuals["blocking"])
    assert payload["next"]["stage"] == "blocked"
    assert payload["next"]["command"].startswith(
        f"{LAUNCHER} completion-dispose DEMO-8 --project demo --disposition "
    )


def test_stuck_settlement_failed_after_merge(state, capsys) -> None:
    payload = _explain(state, capsys, "DEMO-9")
    assert payload["settlements"][0]["state"] == "failed"
    assert payload["next"]["stage"] == "blocked"
    assert "post-merge proof failed" in payload["next"]["reason"]
    assert payload["next"]["command"] == (
        f"{LAUNCHER} merge-reconcile --project demo --issue DEMO-9 "
        "--event event-DEMO-9 --pr 109 --resolve"
    )


def test_unknown_issue_says_so(state, capsys) -> None:
    payload = _explain(state, capsys, "NOPE-1")
    assert payload["admission"] is None
    assert payload["next"]["stage"] == "not_admitted"
    assert payload["next"]["line"] == "no supported command; ask the Coordinator"


def test_text_render_is_compact_and_ends_with_next(state, capsys) -> None:
    for issue_id in [f"DEMO-{n}" for n in range(1, 15)]:
        code, out, err = _run(state, capsys, "explain", "issue", issue_id)
        assert code == 0, err
        lines = out.rstrip("\n").splitlines()
        assert len(lines) < 40
        assert lines[-1].startswith("Next: ")


def test_board_sections_cover_every_stage(state, capsys) -> None:
    code, out, err = _run(state, capsys, "board", "--project", "demo", "--json")
    assert code == 0, err
    [board] = json.loads(out)
    sections = {
        stage: [entry["issue_id"] for entry in entries]
        for stage, entries in board["sections"].items()
    }
    assert sections["queued_ready"] == ["DEMO-1"]
    assert sections["queued_not_ready"] == ["DEMO-2"]
    assert sorted(sections["claimed"]) == ["DEMO-12", "DEMO-13", "DEMO-3"]
    claimed = {e["issue_id"]: e for e in board["sections"]["claimed"]}
    assert CORRECTION_ID in claimed["DEMO-12"]["reason"]
    assert claimed["DEMO-12"]["next"].endswith(f"--correction {CORRECTION_ID}")
    assert sorted(sections["in_review"]) == ["DEMO-10", "DEMO-14", "DEMO-4"]
    assert sections["merged"] == ["DEMO-5"]
    assert sorted(sections["blocked"]) == ["DEMO-6", "DEMO-7", "DEMO-8", "DEMO-9"]
    blocked = {e["issue_id"]: e for e in board["sections"]["blocked"]}
    assert blocked["DEMO-7"]["next"].startswith(f"{LAUNCHER} account-switch resume")
    assert blocked["DEMO-9"]["next"].startswith(f"{LAUNCHER} merge-reconcile")
    seats = {seat["cell_id"]: seat for seat in board["seats"]}
    assert seats["cell-dev"]["busy"] is True
    assert seats["cell-dev"]["account"] == "max-a"
    assert [f["identity"] for f in board["fences"]] == [SWITCH_ID]


def test_board_text_and_all_projects(state, capsys) -> None:
    code, out, err = _run(state, capsys, "board")
    assert code == 0, err
    assert out.startswith("== demo ==")
    assert "Blocked (4)" in out
    assert "Seats: " in out


def test_board_and_explain_never_write(state, capsys) -> None:
    _repo, state_dir = state
    db_path = state_dir / "state.db"

    def snapshot() -> tuple[dict[str, int], dict[str, str]]:
        database = Database.open(db_path)
        try:
            tables = [
                str(row["name"])
                for row in database.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            ]
            counts = {
                table: int(
                    database.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
                )
                for table in tables
            }
        finally:
            database.close()
        files = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(state_dir.glob("state.db*"))
        }
        return counts, files

    before_counts, before_files = snapshot()
    for argv in (
        ("board",),
        ("board", "--json"),
        ("explain", "issue", "DEMO-8", "--json"),
        ("explain", "issue", "DEMO-2"),
    ):
        code, _out, err = _run(state, capsys, *argv)
        assert code == 0, err
    after_counts, after_files = snapshot()
    assert after_counts == before_counts
    assert after_files == before_files


def test_board_is_a_fixed_number_of_queries(state, capsys) -> None:
    """No N+1: adding queued issues does not add queries."""

    import sqlite3

    from hermes_orchestrator import explain

    _repo, state_dir = state

    def count_queries() -> int:
        connection = sqlite3.connect(f"file:{state_dir / 'state.db'}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        statements: list[str] = []
        connection.set_trace_callback(statements.append)
        try:
            explain.build_board(connection, PROJECT, now=NOW, slot_limit=6)
        finally:
            connection.close()
        return len(statements)

    baseline = count_queries()
    database = Database.open(state_dir / "state.db")
    try:
        for n in range(20, 40):
            _admit(database, f"DEMO-{n}", "queued")
    finally:
        database.close()
    assert count_queries() == baseline


def test_board_lists_the_blocking_decision_at_the_top_with_its_answer_command(
    state, capsys
) -> None:
    """INFRA-563: a pending graph_blocked Coordinator decision (1ALL-3025's
    750c6845) is a board blocker, at the top of the project, with the exact
    operator answer command -- never a bare "ask the Coordinator"."""

    _daemon_startup(state)
    decision_id = "750c6845" + "0" * 24
    database = Database.open(state[1] / "state.db")
    try:
        _admit(database, "DEMO-19", "in_development")
        _claim(database, "claim-19", "DEMO-19", "cell-dev", "development")
        _lease(database, "DEMO-19")
        _decision(
            database,
            decision_id,
            "DEMO-19",
            category="coordinator_action",
            question="Coordinator blocked on DEMO-19: graph_blocked -- "
            "coordinator action required",
        )
    finally:
        database.close()

    code, out, err = _run(state, capsys, "board", "--project", "demo", "--json")
    assert code == 0, err
    [board] = json.loads(out)
    assert board["decisions"], "board should list the pending decision"
    listed = board["decisions"][0]
    assert listed["decision_id"] == decision_id
    assert listed["issue_id"] == "DEMO-19"
    answer = render_clear("operator_decision_pending", decision_id=decision_id)
    assert answer is not None
    assert answer.startswith(f"{LAUNCHER} hermes-command --json ")
    assert f'"decision_id": "{decision_id}"' in answer
    assert listed["answer_command"] == answer
    # Critique S3: the answer command is flagged operator-only, as in
    # ``stuck``/``derive_next``.
    assert listed["operator_only"] is True

    blocked = {e["issue_id"]: e for e in board["sections"]["blocked"]}
    assert "DEMO-19" in blocked
    # Correction e8be1591 packet 2: the Next line names the decision and
    # the apply_operator_decision command, operator-only, never NO_COMMAND.
    operator_line = f"operator decision: answer only on operator instruction ({answer})"
    assert blocked["DEMO-19"]["next"] == operator_line
    assert blocked["DEMO-19"]["next"] != NO_COMMAND
    assert decision_id[:12] in blocked["DEMO-19"]["reason"]
    assert "graph_blocked" in blocked["DEMO-19"]["reason"]
    assert answer in blocked["DEMO-19"]["reason"]

    text_code, text_out, text_err = _run(state, capsys, "board", "--project", "demo")
    assert text_code == 0, text_err
    lines = text_out.splitlines()
    assert lines[0] == "== demo =="
    assert lines[1].startswith("DECISION DEMO-19 750c6845")
    assert lines[1].endswith(
        f"-> operator decision: answer only on operator instruction ({answer})"
    )
    decision_index = next(
        i for i, line in enumerate(lines) if line.startswith("DECISION")
    )
    section_prefixes = ("FENCE", "Queued", "Blocked")
    other_indexes = [
        i for i, line in enumerate(lines) if line.startswith(section_prefixes)
    ]
    assert other_indexes and decision_index < min(other_indexes)


def test_board_decisions_are_truncated_and_ordered_by_urgency_then_age(
    state, capsys
) -> None:
    """Correction e8be1591 packet 4(2,3): the board question is cut to 100
    characters and decisions are listed most urgent, then oldest, first."""

    database = Database.open(state[1] / "state.db")
    try:
        for issue, decision_id in (("DEMO-23", "31" * 16), ("DEMO-24", "32" * 16)):
            _admit(database, issue, "in_development")
            _decision(database, decision_id, issue, question="q" * 300)
        _admit(database, "DEMO-25", "in_development")
        _decision(database, "33" * 16, "DEMO-25", question="urgent")
        database.execute(
            "UPDATE operator_decisions SET urgency = 0 WHERE decision_id = ?",
            ("33" * 16,),
        )
        database.execute(
            "UPDATE operator_decisions SET recorded_at = '2026-01-01T00:00:00+00:00' "
            "WHERE decision_id = ?",
            ("32" * 16,),
        )
    finally:
        database.close()

    code, out, err = _run(state, capsys, "board", "--project", "demo", "--json")
    assert code == 0, err
    [board] = json.loads(out)
    assert [d["decision_id"] for d in board["decisions"]] == [
        "33" * 16,
        "32" * 16,
        "31" * 16,
    ]
    code, text, err = _run(state, capsys, "board", "--project", "demo")
    assert code == 0, err
    [line] = [x for x in text.splitlines() if x.startswith("DECISION DEMO-23")]
    assert "q" * 300 not in line
    assert f" {'q' * 97}... -> " in line


def test_non_gating_decision_is_not_listed_as_a_blocker(state, capsys) -> None:
    """A non-gating category (``operator_decisions.NON_GATING_DECISION_
    CATEGORIES``) never blocks the issue or appears on the board."""

    from hermes_orchestrator.operator_decisions import NON_GATING_DECISION_CATEGORIES

    non_gating_category = sorted(NON_GATING_DECISION_CATEGORIES)[0]
    decision_id = "88" * 16
    database = Database.open(state[1] / "state.db")
    try:
        _admit(database, "DEMO-20", "in_development")
        _claim(database, "claim-20", "DEMO-20", "cell-dev", "development")
        _lease(database, "DEMO-20")
        _decision(
            database,
            decision_id,
            "DEMO-20",
            category=non_gating_category,
            question="not a blocker",
        )
    finally:
        database.close()

    code, out, err = _run(state, capsys, "board", "--project", "demo", "--json")
    assert code == 0, err
    [board] = json.loads(out)
    assert decision_id not in [d["decision_id"] for d in board["decisions"]]
    blocked_ids = {e["issue_id"] for e in board["sections"]["blocked"]}
    assert "DEMO-20" not in blocked_ids
    claimed = {e["issue_id"]: e for e in board["sections"]["claimed"]}
    assert "DEMO-20" in claimed
    # Claimed, no correction: derive_next's normal "candidate submit"
    # command, never the operator-only decision path.
    assert claimed["DEMO-20"]["next"] == f"{LAUNCHER} candidate submit DEMO-20"

    payload = _explain(state, capsys, "DEMO-20")
    assert payload["next"]["code"] != "operator_decision_pending"
    assert payload["next"]["decision_id"] is None
    assert payload["decisions"] == []


def test_seat_scoped_watchdog_decision_is_on_the_seat_not_the_issue(
    state, capsys
) -> None:
    """Critique S5: a ``login_expired`` decision is about the seat; the
    issue it carries is only the seat's newest assignment. It shows on
    the seat line and never blocks that issue. A done issue is shown
    done even while a gating decision names it."""

    login_id = "10" * 16
    done_id = "20" * 16
    database = Database.open(state[1] / "state.db")
    try:
        _admit(database, "DEMO-21", "in_development")
        _claim(database, "claim-21", "DEMO-21", "cell-dev", "development")
        _lease(database, "DEMO-21")
        _decision(
            database,
            login_id,
            "DEMO-21",
            category="response_watchdog_login_expired",
            question="seat logged out",
        )
        _admit(database, "DEMO-22", "done")
        _decision(database, done_id, "DEMO-22")
    finally:
        database.close()

    code, out, err = _run(state, capsys, "board", "--project", "demo", "--json")
    assert code == 0, err
    [board] = json.loads(out)
    assert login_id not in [d["decision_id"] for d in board["decisions"]]
    assert "DEMO-21" not in {e["issue_id"] for e in board["sections"]["blocked"]}
    assert "DEMO-21" in {e["issue_id"] for e in board["sections"]["claimed"]}
    [seat] = [s for s in board["seats"] if s["cell_id"] == "cell-dev"]
    assert [d["decision_id"] for d in seat["decisions"]] == [login_id]
    assert seat["decisions"][0]["operator_only"] is True

    code, text, err = _run(state, capsys, "board", "--project", "demo")
    assert code == 0, err
    [seats_line] = [line for line in text.splitlines() if line.startswith("Seats:")]
    assert f"[decision {login_id[:12]} response_watchdog_login_expired" in seats_line

    # Correction e8be1591 packet 4(1): a Done issue's decision is not on
    # the board at all.
    assert done_id not in [d["decision_id"] for d in board["decisions"]]
    assert not [x for x in text.splitlines() if x.startswith("DECISION DEMO-22")]

    assert _explain(state, capsys, "DEMO-21")["next"]["code"] != (
        "operator_decision_pending"
    )
    done = _explain(state, capsys, "DEMO-22")
    assert done["next"]["stage"] == "done"


def test_explain_names_the_pending_decision_id_and_command(state, capsys) -> None:
    """``explain issue`` names the pending decision (id, category, question)
    and the exact operator answer command, instead of ``NO_COMMAND``."""

    decision_id = "750c6845" + "0" * 24
    database = Database.open(state[1] / "state.db")
    try:
        _admit(database, "DEMO-19", "in_development")
        _claim(database, "claim-19", "DEMO-19", "cell-dev", "development")
        _lease(database, "DEMO-19")
        _decision(
            database,
            decision_id,
            "DEMO-19",
            category="coordinator_action",
            question="Coordinator blocked on DEMO-19: graph_blocked -- "
            "coordinator action required",
        )
    finally:
        database.close()

    payload = _explain(state, capsys, "DEMO-19")
    assert payload["next"]["stage"] == "blocked"
    assert payload["next"]["code"] == "operator_decision_pending"
    assert payload["next"]["decision_id"] == decision_id
    assert payload["next"]["command"] is None
    line = payload["next"]["line"]
    assert line != NO_COMMAND
    assert decision_id in line
    assert "apply_operator_decision" in line
    assert line.startswith("operator decision: answer only on operator instruction")
    assert decision_id[:12] in payload["next"]["reason"]
    assert "coordinator_action" in payload["next"]["reason"]
    assert "graph_blocked" in payload["next"]["reason"]
    assert "operator decision:" in payload["next"]["reason"]
    assert "answer only on operator instruction" in payload["next"]["reason"]
    answer = render_clear("operator_decision_pending", decision_id=decision_id)
    assert answer is not None
    assert answer in payload["next"]["reason"]
    assert payload["decisions"][0]["decision_id"] == decision_id
    assert payload["decisions"][0]["answer_command"] == answer


def test_every_next_command_parses_against_the_real_cli(state, capsys) -> None:
    """Next: never invents a command: each one parses with today's argparse.

    Placeholder values (``<same_scope|...>``) are swapped for a real choice
    so the parse also checks the flag set, not just the subcommand name.
    """

    import shlex

    import hermes_orchestrator.cli as cli_module
    from hermes_orchestrator import account_switch

    _daemon_startup(state)
    commands: set[str] = set()
    for issue_id in [f"DEMO-{n}" for n in range(1, 15)]:
        command = _explain(state, capsys, issue_id)["next"]["command"]
        if command is not None:
            commands.add(command)
    assert len(commands) >= 5
    for command in sorted(commands):
        words = shlex.split(
            command.replace("<same_scope|new_scope|obsolete>", "obsolete")
            .replace("<name>", "operator")
            .replace("<correction_id>", CORRECTION_A)
        )
        assert words[0] == LAUNCHER
        if words[1] == "account-switch":
            account_switch._build_arg_parser().parse_args(words[2:])
        else:
            parsed = cli_module._parser().parse_args(words[1:])
            assert parsed.command == words[1]


def test_unresolved_correction_is_named_in_candidate_submit(state, capsys) -> None:
    """``candidate submit`` refuses ``correction_binding_required`` unless
    the unresolved correction is named, so Next: names it."""

    import shlex

    import hermes_orchestrator.cli as cli_module

    payload = _explain(state, capsys, "DEMO-12")
    assert [c["correction_id"] for c in payload["corrections"]] == [CORRECTION_ID]
    assert payload["next"]["stage"] == "claimed"
    assert "corrections required" in payload["next"]["reason"]
    assert CORRECTION_ID in payload["next"]["reason"]
    command = payload["next"]["command"]
    assert command == (
        f"{LAUNCHER} candidate submit DEMO-12 --correction {CORRECTION_ID}"
    )
    parsed = cli_module._parser().parse_args(shlex.split(command)[1:])
    assert parsed.command == "candidate"
    assert parsed.issue_id == "DEMO-12"
    assert parsed.correction == CORRECTION_ID

    code, out, err = _run(state, capsys, "explain", "issue", "DEMO-12")
    assert code == 0, err
    assert f"correction: {CORRECTION_ID} acknowledged" in out
    assert out.rstrip().endswith(f"--correction {CORRECTION_ID}")


def test_several_unresolved_corrections_are_listed_not_picked(state, capsys) -> None:
    payload = _explain(state, capsys, "DEMO-13")
    assert CORRECTION_A in payload["next"]["reason"]
    assert CORRECTION_B in payload["next"]["reason"]
    assert payload["next"]["command"] == (
        f"{LAUNCHER} candidate submit DEMO-13 --correction <correction_id>"
    )


def test_verdict_on_an_older_sha_is_history(state, capsys) -> None:
    payload = _explain(state, capsys, "DEMO-14")
    assert payload["reviews"][0]["reviewed_sha"] == SHA_OLD_A
    assert payload["corrections"] == []
    assert payload["next"]["stage"] == "in_review"
    assert SHA_NEW_B[:12] in payload["next"]["reason"]
    assert "corrections required" not in payload["next"]["reason"]
    assert payload["next"]["command"] is None

    code, out, err = _run(state, capsys, "board", "--project", "demo", "--json")
    assert code == 0, err
    [board] = json.loads(out)
    in_review = {e["issue_id"]: e for e in board["sections"]["in_review"]}
    assert SHA_NEW_B[:12] in in_review["DEMO-14"]["reason"]
    assert "DEMO-14" not in {e["issue_id"] for e in board["sections"]["claimed"]}


def test_failed_settlement_of_an_unmerged_stale_verdict_is_not_blocked(
    state, capsys
) -> None:
    """A stale verdict's settlement is marked failed without any merge;
    the newer candidate is in review, not a merge-reconcile case."""

    database = Database.open(state[1] / "state.db")
    try:
        _cell(database, "cell-fix4", "max-h", state="stopped")
        _admit(database, "DEMO-15", "in_development")
        _claim(database, "claim-15", "DEMO-15", "cell-fix4", "development")
        _lease(database, "DEMO-15", submitted="b1" * 20)
        _review(database, "DEMO-15", "a1" * 20, "stale")
        _settlement(database, "DEMO-15", "a1" * 20, "failed", reason="stale")
        _wake(database, "DEMO-15", "b1" * 20, state="delivered")
    finally:
        database.close()

    payload = _explain(state, capsys, "DEMO-15")
    assert payload["next"]["stage"] == "in_review"
    assert payload["next"]["command"] is None


def _barrier(database: Database):
    from hermes_orchestrator.completion_barrier import CompletionBarrier
    from hermes_orchestrator.project_work_graph import WorkGraphStore
    from hermes_orchestrator.queue import QueueService
    from hermes_orchestrator.residual_dispositions import ResidualDispositionStore

    events = EventStore(database)
    queue = QueueService(database, events, registered_projects={PROJECT})
    work_graph = WorkGraphStore(database, events=events)
    dispositions = ResidualDispositionStore(
        database, events=events, queue=queue, work_graph=work_graph
    )
    return CompletionBarrier(database, events=events, dispositions=dispositions)


def test_uncovered_residual_after_obsolete_matches_check_in(state, capsys) -> None:
    """Reviewer correction, Packet 1 (one shared Done/residual decision):
    an ``obsolete`` disposition applied against an OLDER inventory never
    silently waives a residual that appeared afterward -- ``explain``
    reports the SAME ``scope_required``/``uncovered_residuals`` verdict
    :meth:`CompletionBarrier.check_in` computes, because both call the
    identical :func:`~hermes_orchestrator.completion_barrier.
    evaluate_barrier_in`."""

    database = Database.open(state[1] / "state.db")
    try:
        _admit(database, "DEMO-16", "review")
        _review(database, "DEMO-16", "d1" * 20, "merged", merge_sha="e1" * 20)
        _settlement(database, "DEMO-16", "d1" * 20, "settled", merge_sha="e1" * 20)
        _cell(database, "cell-16", "max-i", state="stopped")
        _claim(database, "claim-16", "DEMO-16", "cell-16", "harness")
        _disposition(
            database,
            "DEMO-16",
            "obsolete",
            covered_residuals_json=(
                '[{"kind": "claim", "identity": "claim-16", "state": '
                '"active", "revision": "orig"}]'
            ),
        )
        # R1 (claim-16) resolves exactly as the disposition described;
        # a brand-new, unrelated blocking claim (R2) appears afterward.
        database.execute(
            "UPDATE work_claims SET state = 'closed' WHERE claim_id = 'claim-16'"
        )
        _claim(database, "claim-16b", "DEMO-16", "cell-16", "harness")

        barrier = _barrier(database)
        with database.transaction() as connection:
            verdict = barrier.check_in(
                connection, project_key=PROJECT, issue_id="DEMO-16"
            )
    finally:
        database.close()

    assert verdict.result == "scope_required"
    assert verdict.reason == "uncovered_residuals"
    assert [r.identity for r in verdict.inventory.blocking] == ["claim-16b"]

    payload = _explain(state, capsys, "DEMO-16")
    residuals = payload["residuals"]
    assert residuals["disposition"] == "obsolete"
    assert residuals["reason"] == verdict.reason
    assert residuals["blocking"] == ["claim:claim-16b"]
    assert payload["next"]["stage"] == "blocked"


def test_same_scope_resolution_matches_check_in_not_done(state, capsys) -> None:
    """Reviewer correction, Packet 1: ``same_scope`` is exempt from the
    coverage-binding check (see :func:`evaluate_barrier_in`), so an
    applied ``same_scope`` disposition that covers nothing still
    resolves as ``same_scope`` -- never ``scope_required`` (silently
    re-blocking it) and never ``done`` (silently dropping the residual
    entirely). ``explain`` must report the exact same thing
    :meth:`CompletionBarrier.check_in` does."""

    database = Database.open(state[1] / "state.db")
    try:
        _admit(database, "DEMO-17", "review")
        _review(database, "DEMO-17", "d2" * 20, "merged", merge_sha="e2" * 20)
        _settlement(database, "DEMO-17", "d2" * 20, "settled", merge_sha="e2" * 20)
        _cell(database, "cell-17", "max-j", state="stopped")
        _claim(database, "claim-17", "DEMO-17", "cell-17", "harness")
        _disposition(database, "DEMO-17", "same_scope", covered_residuals_json="[]")

        barrier = _barrier(database)
        with database.transaction() as connection:
            verdict = barrier.check_in(
                connection, project_key=PROJECT, issue_id="DEMO-17"
            )
    finally:
        database.close()

    assert verdict.result == "same_scope"

    payload = _explain(state, capsys, "DEMO-17")
    residuals = payload["residuals"]
    assert residuals["disposition"] == "same_scope"
    assert residuals["blocking"] == []
    assert payload["next"]["stage"] != "done"
    assert payload["next"]["stage"] == "merged"


def test_publication_refused_wake_names_its_own_state(state, capsys) -> None:
    """Reviewer correction, Packet 2 (one definition of a pending
    candidate wake): a wake in a non-pending-candidate, non-terminal
    state (``publication_refused``) is named by its own state, never
    folded into "awaiting merger verdict"."""

    database = Database.open(state[1] / "state.db")
    try:
        _cell(database, "cell-18", "max-k", state="stopped")
        _admit(database, "DEMO-18", "review")
        _lease(database, "DEMO-18", submitted="d3" * 20)
        _wake(database, "DEMO-18", "d3" * 20, state="publication_refused")
    finally:
        database.close()

    payload = _explain(state, capsys, "DEMO-18")
    assert payload["next"]["stage"] == "in_review"
    assert payload["next"]["reason"] == "wake publication_refused"
    assert payload["next"]["command"] is None

    code, out, err = _run(state, capsys, "board", "--project", "demo", "--json")
    assert code == 0, err
    [board] = json.loads(out)
    in_review = {e["issue_id"]: e for e in board["sections"]["in_review"]}
    assert in_review["DEMO-18"]["reason"] == "wake publication_refused"


_RED_CI_BRANCH = "release/postmerge-red"


def _postmerge_red_ci_issue(
    db: Database,
    issue_id: str,
    merge_sha: str,
    *,
    packet_json: str | None,
    recorded_at: str,
) -> int:
    """INFRA-578 fixture: ``issue_id`` merged (a ``reviews`` row that
    actually settled), then a NEWER, unmerged review row was opened for
    the post-merge CI fix -- exactly the shape a real rework-after-merge
    leaves: ``facts.latest_review`` is the newer, unmerged one, while an
    OLDER row in ``facts.reviews`` is the actual merge. No active claim
    and no lease exist yet (the fix is unclaimed), and one unresolved
    correction carries it -- the pre-fix code path that misread this as
    plain rework."""

    pr_number = int(issue_id.split("-")[1]) + 100
    candidate_sha = f"c{issue_id[-2:]}" + "1" * 34
    rework_sha = f"c{issue_id[-2:]}" + "2" * 34
    _admit(db, issue_id, "in_development", priority=2)
    _review(
        db,
        issue_id,
        candidate_sha,
        "merged",
        merge_sha=merge_sha,
        review_id=f"review-{issue_id}-merged",
        pr_number=pr_number,
    )
    _settlement(db, issue_id, candidate_sha, "settled", merge_sha=merge_sha)
    _review(
        db,
        issue_id,
        rework_sha,
        "corrections_required",
        review_id=f"review-{issue_id}-rework",
        pr_number=pr_number,
    )
    _correction(db, f"corr-{issue_id.lower()}", issue_id, "acknowledged", "unused")
    db.execute(
        "INSERT INTO ci_merge_ledger(project_key, merge_sha, repository, "
        "pr_number, integration_branch, candidate_sha, candidate_branch, state, "
        "packet_json, recorded_at, updated_at) VALUES (?, ?, 'owner/demo', ?, ?, "
        "?, ?, 'failed', ?, ?, ?)",
        (
            PROJECT,
            merge_sha,
            pr_number,
            _RED_CI_BRANCH,
            candidate_sha,
            f"feature/{issue_id.lower()}",
            packet_json,
            recorded_at,
            recorded_at,
        ),
    )
    return pr_number


def test_merged_candidates_with_red_integration_ci_are_merged_not_rework(
    state, capsys
) -> None:
    """INFRA-578: a merged candidate whose post-merge integration CI is
    red is ``merged`` -- carrying the failing jobs and the sha the branch
    FIRST went red at -- never ``rework``, even though a later, unmerged
    review row opened to carry the fix reads as the issue's newest
    review. Four issues merge onto the same integration branch; the
    first one's own CI failure is the root cause every later merge
    (still red, its own row carries no failure of its own) inherits."""

    issues = ["DEMO-30", "DEMO-31", "DEMO-32", "DEMO-33"]
    merge_shas = [f"f{n}" * 20 for n in range(4)]
    root_packet = json.dumps(
        {
            "failure_groups": [
                {
                    "group_key": "g-unit",
                    "failure_signature": {
                        "authority": "circleci",
                        "job": "unit-tests",
                        "test_module": None,
                        "error_class": None,
                    },
                },
                {
                    "group_key": "g-lint",
                    "failure_signature": {
                        "authority": "circleci",
                        "job": "lint",
                        "test_module": None,
                        "error_class": None,
                    },
                },
            ]
        }
    )

    database = Database.open(state[1] / "state.db")
    try:
        pr_numbers = []
        for index, (issue_id, merge_sha) in enumerate(
            zip(issues, merge_shas, strict=True)
        ):
            recorded_at = (NOW + timedelta(minutes=index)).isoformat()
            pr_numbers.append(
                _postmerge_red_ci_issue(
                    database,
                    issue_id,
                    merge_sha,
                    packet_json=root_packet if index == 0 else None,
                    recorded_at=recorded_at,
                )
            )
    finally:
        database.close()

    root_since = merge_shas[0][:12]
    for issue_id, pr_number in zip(issues, pr_numbers, strict=True):
        payload = _explain(state, capsys, issue_id)
        next_ = payload["next"]
        assert next_["stage"] == "merged", (issue_id, next_)
        assert f"merged #{pr_number}" in next_["reason"]
        assert f"integration CI red since {root_since}" in next_["reason"]
        assert "unit-tests" in next_["reason"]
        assert "lint" in next_["reason"]
        assert "rework" not in next_["reason"]

        code, out, err = _run(state, capsys, "explain", "issue", issue_id)
        assert code == 0, err
        assert f"stage: merged -- merged #{pr_number}" in out
        assert "integration CI red since" in out

    code, out, err = _run(state, capsys, "board", "--project", "demo", "--json")
    assert code == 0, err
    [board] = json.loads(out)
    merged = {e["issue_id"]: e for e in board["sections"]["merged"]}
    claimed_ids = {e["issue_id"] for e in board["sections"]["claimed"]}
    blocked_ids = {e["issue_id"] for e in board["sections"]["blocked"]}
    for issue_id, pr_number in zip(issues, pr_numbers, strict=True):
        assert issue_id in merged, board["sections"]["merged"]
        assert f"merged #{pr_number}" in merged[issue_id]["reason"]
        assert "integration CI red since" in merged[issue_id]["reason"]
        assert issue_id not in claimed_ids
        assert issue_id not in blocked_ids
    assert len(merged) >= len(issues)

    # A genuinely-in-rework, unmerged candidate (DEMO-12, seeded by
    # ``_seed``: a ``corrections_required`` review with no merge_sha at
    # all) is unaffected and still reads as claimed/rework.
    assert "DEMO-12" in claimed_ids
    assert "DEMO-12" not in merged
    demo_12 = next(
        e for e in board["sections"]["claimed"] if e["issue_id"] == "DEMO-12"
    )
    assert CORRECTION_ID in demo_12["reason"]


_RED_BASE_BRANCH = "release/postmerge-red-base"


def test_board_names_the_true_root_when_it_left_the_failed_state(state, capsys) -> None:
    """INFRA-578 critique finding 6: the true root of a red run can leave
    ``state = 'failed'`` (superseded/repaired in place, e.g. ``corrected``)
    while a LATER merge on the same integration branch -- still ``failed``
    -- carries a ``red_base`` packet in ``ci_window.cover_by_red_base``'s
    real write shape (``base_merge_sha`` naming the earlier merge, plus
    ``covered``/``original``) because it only ever failed the base's own
    jobs. The old first-``failed``-row-wins scan never sees the root (it
    is not ``failed`` when scanned) and reports the later row as its own
    root, with only its own narrow job list -- "red since itself". The fix
    follows ``red_base.base_merge_sha`` back to the true root and unions
    ``red_base.original`` with the row's own group for the job list.
    """

    root_issue = "DEMO-40"
    root_sha = "e0" * 20
    later_issue = "DEMO-41"
    later_sha = "e1" * 20

    root_packet = {
        "failure_groups": [
            {
                "group_key": "g-unit",
                "failure_signature": {
                    "authority": "circleci",
                    "job": "unit-tests",
                    "test_module": None,
                    "error_class": None,
                },
            },
            {
                "group_key": "g-lint",
                "failure_signature": {
                    "authority": "circleci",
                    "job": "lint",
                    "test_module": None,
                    "error_class": None,
                },
            },
            {
                "group_key": "g-flaky",
                "failure_signature": {
                    "authority": "circleci",
                    "job": "flaky-e2e",
                    "test_module": None,
                    "error_class": None,
                },
            },
        ]
    }
    # The shape ``cover_by_red_base`` writes when two of a row's three
    # groups are covered by the base's own (still active) correction: the
    # top-level packet is the single remaining uncovered group, and the
    # full three-group failure survives under ``red_base.original``.
    later_packet = {
        "group_key": "g-flaky",
        "failure_signature": {
            "authority": "circleci",
            "job": "flaky-e2e",
            "test_module": None,
            "error_class": None,
        },
        "red_base": {
            "base_merge_sha": root_sha,
            "covered": {
                "g-unit": {"merge_sha": root_sha, "correction_id": "corr-demo-40"},
                "g-lint": {"merge_sha": root_sha, "correction_id": "corr-demo-40"},
            },
            "original": root_packet,
        },
    }

    database = Database.open(state[1] / "state.db")
    try:
        root_recorded = NOW.isoformat()
        later_recorded = (NOW + timedelta(minutes=5)).isoformat()

        root_candidate = "d0" * 20
        _admit(database, root_issue, "in_development", priority=2)
        _review(
            database,
            root_issue,
            root_candidate,
            "merged",
            merge_sha=root_sha,
            review_id=f"review-{root_issue}-merged",
            pr_number=540,
        )
        _settlement(database, root_issue, root_candidate, "settled", merge_sha=root_sha)
        # The root's own ledger row is no longer 'failed' -- it was
        # repaired/superseded in place -- but it is still the true root a
        # later merge's ``red_base`` points back to.
        database.execute(
            "INSERT INTO ci_merge_ledger(project_key, merge_sha, repository, "
            "pr_number, integration_branch, candidate_sha, candidate_branch, "
            "state, packet_json, recorded_at, updated_at) VALUES (?, ?, "
            "'owner/demo', ?, ?, ?, ?, 'corrected', ?, ?, ?)",
            (
                PROJECT,
                root_sha,
                540,
                _RED_BASE_BRANCH,
                root_candidate,
                f"feature/{root_issue.lower()}",
                json.dumps(root_packet),
                root_recorded,
                later_recorded,
            ),
        )

        later_candidate = "d1" * 20
        _admit(database, later_issue, "in_development", priority=2)
        _review(
            database,
            later_issue,
            later_candidate,
            "merged",
            merge_sha=later_sha,
            review_id=f"review-{later_issue}-merged",
            pr_number=541,
        )
        _settlement(
            database, later_issue, later_candidate, "settled", merge_sha=later_sha
        )
        database.execute(
            "INSERT INTO ci_merge_ledger(project_key, merge_sha, repository, "
            "pr_number, integration_branch, candidate_sha, candidate_branch, "
            "state, packet_json, recorded_at, updated_at) VALUES (?, ?, "
            "'owner/demo', ?, ?, ?, ?, 'failed', ?, ?, ?)",
            (
                PROJECT,
                later_sha,
                541,
                _RED_BASE_BRANCH,
                later_candidate,
                f"feature/{later_issue.lower()}",
                json.dumps(later_packet),
                later_recorded,
                later_recorded,
            ),
        )
    finally:
        database.close()

    root_since = root_sha[:12]
    payload = _explain(state, capsys, later_issue)
    next_ = payload["next"]
    assert next_["stage"] == "merged", (later_issue, next_)
    assert "merged #541" in next_["reason"]
    assert f"integration CI red since {root_since}" in next_["reason"], next_
    assert later_sha[:12] not in next_["reason"]
    assert "unit-tests" in next_["reason"]
    assert "lint" in next_["reason"]
    assert "flaky-e2e" in next_["reason"]

    code, out, err = _run(state, capsys, "board", "--project", "demo", "--json")
    assert code == 0, err
    [board] = json.loads(out)
    merged = {e["issue_id"]: e for e in board["sections"]["merged"]}
    assert later_issue in merged, board["sections"]["merged"]
    assert f"integration CI red since {root_since}" in merged[later_issue]["reason"]
    assert "flaky-e2e" in merged[later_issue]["reason"]


_RESOLVED_LINEAGE_BRANCH = "release/postmerge-resolved-lineage"


def test_lineage_clears_once_branch_head_resolves(state, capsys) -> None:
    """INFRA-578: a branch's red lineage is only open while its newest
    ``ci_merge_ledger`` row is ``'failed'`` or ``'corrected'`` with no
    ``'resolved'`` row after it. ``_ci_red_chain`` uses the "branch head
    still failed" rule -- ``ci_window`` only ever writes ``'resolved'``
    directly onto a merge sha whose OWN CI check came back green, never
    as a transition away from ``'corrected'``, so a fresh ``'resolved'``
    row is the one reliable signal a real repair landed (a snapshot read
    of a lone ``'corrected'`` row cannot tell a repair from a mere
    supersession). A merge recorded on the branch BEFORE that
    ``'resolved'`` row keeps its historical "integration CI red since"
    text -- the run was genuinely open when it landed, exactly like root
    A's own rendering is left alone in
    ``test_overnight_red_base_covers_three_later_merges``. A later merge,
    recorded AFTER the branch's head resolved, reads today's ordinary
    rendering instead -- the lineage is closed for it.
    """

    root_issue = "DEMO-60"
    root_sha = "f0" * 20
    mid_issue = "DEMO-61"
    mid_sha = "f1" * 20
    fix_sha = "f2" * 20
    later_issue = "DEMO-62"
    later_sha = "f3" * 20

    root_packet = json.dumps(
        {
            "failure_groups": [
                {
                    "group_key": "g-unit",
                    "failure_signature": {
                        "authority": "circleci",
                        "job": "unit-tests",
                        "test_module": None,
                        "error_class": None,
                    },
                }
            ]
        }
    )

    database = Database.open(state[1] / "state.db")
    try:
        root_recorded = NOW.isoformat()
        mid_recorded = (NOW + timedelta(minutes=1)).isoformat()
        fix_recorded = (NOW + timedelta(minutes=2)).isoformat()
        later_recorded = (NOW + timedelta(minutes=3)).isoformat()

        root_candidate = "d6" * 20
        _admit(database, root_issue, "in_development", priority=2)
        _review(
            database,
            root_issue,
            root_candidate,
            "merged",
            merge_sha=root_sha,
            review_id=f"review-{root_issue}-merged",
            pr_number=560,
        )
        _settlement(database, root_issue, root_candidate, "settled", merge_sha=root_sha)
        database.execute(
            "INSERT INTO ci_merge_ledger(project_key, merge_sha, repository, "
            "pr_number, integration_branch, candidate_sha, candidate_branch, "
            "state, packet_json, recorded_at, updated_at) VALUES (?, ?, "
            "'owner/demo', ?, ?, ?, ?, 'failed', ?, ?, ?)",
            (
                PROJECT,
                root_sha,
                560,
                _RESOLVED_LINEAGE_BRANCH,
                root_candidate,
                f"feature/{root_issue.lower()}",
                root_packet,
                root_recorded,
                root_recorded,
            ),
        )

        mid_candidate = "d7" * 20
        _admit(database, mid_issue, "in_development", priority=2)
        _review(
            database,
            mid_issue,
            mid_candidate,
            "merged",
            merge_sha=mid_sha,
            review_id=f"review-{mid_issue}-merged",
            pr_number=561,
        )
        _settlement(database, mid_issue, mid_candidate, "settled", merge_sha=mid_sha)
        # Superseded in place by the fix landing next -- 'corrected', not
        # its own failure -- while the branch's run is still open.
        database.execute(
            "INSERT INTO ci_merge_ledger(project_key, merge_sha, repository, "
            "pr_number, integration_branch, candidate_sha, candidate_branch, "
            "state, packet_json, recorded_at, updated_at) VALUES (?, ?, "
            "'owner/demo', ?, ?, ?, ?, 'corrected', NULL, ?, ?)",
            (
                PROJECT,
                mid_sha,
                561,
                _RESOLVED_LINEAGE_BRANCH,
                mid_candidate,
                f"feature/{mid_issue.lower()}",
                mid_recorded,
                fix_recorded,
            ),
        )

        # The actual repair: a fresh merge on the same branch whose OWN CI
        # came back green -- the only row ``ci_window`` ever writes
        # 'resolved' onto directly. This closes the branch's run.
        database.execute(
            "INSERT INTO ci_merge_ledger(project_key, merge_sha, repository, "
            "pr_number, integration_branch, candidate_sha, candidate_branch, "
            "state, packet_json, recorded_at, updated_at) VALUES (?, ?, "
            "'owner/demo', ?, ?, 'feature/fix-demo-60', ?, 'resolved', NULL, "
            "?, ?)",
            (
                PROJECT,
                fix_sha,
                562,
                _RESOLVED_LINEAGE_BRANCH,
                "d8" * 20,
                fix_recorded,
                fix_recorded,
            ),
        )

        later_candidate = "d9" * 20
        _admit(database, later_issue, "in_development", priority=2)
        _review(
            database,
            later_issue,
            later_candidate,
            "merged",
            merge_sha=later_sha,
            review_id=f"review-{later_issue}-merged",
            pr_number=563,
        )
        _settlement(
            database, later_issue, later_candidate, "settled", merge_sha=later_sha
        )
        # A perfectly ordinary merge after the branch's head resolved --
        # its own CI passed, no lineage left to inherit.
        database.execute(
            "INSERT INTO ci_merge_ledger(project_key, merge_sha, repository, "
            "pr_number, integration_branch, candidate_sha, candidate_branch, "
            "state, packet_json, recorded_at, updated_at) VALUES (?, ?, "
            "'owner/demo', ?, ?, ?, ?, 'resolved', NULL, ?, ?)",
            (
                PROJECT,
                later_sha,
                563,
                _RESOLVED_LINEAGE_BRANCH,
                later_candidate,
                f"feature/{later_issue.lower()}",
                later_recorded,
                later_recorded,
            ),
        )
    finally:
        database.close()

    mid_payload = _explain(state, capsys, mid_issue)
    mid_next = mid_payload["next"]
    assert mid_next["stage"] == "merged", (mid_issue, mid_next)
    # The branch went green at the repair merge, so the superseded mid
    # merge no longer reads integration-red either.
    assert "integration CI red since" not in mid_next["reason"], mid_next

    later_payload = _explain(state, capsys, later_issue)
    later_next = later_payload["next"]
    assert later_next["stage"] == "merged", (later_issue, later_next)
    assert later_next["reason"] == "merged", later_next
    assert "integration CI red since" not in later_next["reason"]

    code, out, err = _run(state, capsys, "board", "--project", "demo", "--json")
    assert code == 0, err
    [board] = json.loads(out)
    merged = {e["issue_id"]: e for e in board["sections"]["merged"]}
    assert mid_issue in merged, board["sections"]["merged"]
    assert "integration CI red since" not in merged[mid_issue]["reason"]
    assert later_issue in merged, board["sections"]["merged"]
    assert "integration CI red since" not in merged[later_issue]["reason"]
    assert merged[later_issue]["reason"] == "merged"


def _job_group(job: str) -> dict[str, object]:
    return {
        "group_key": f"g-{job.lower().replace(' ', '-')}",
        "failure_signature": {
            "authority": "circleci",
            "job": job,
            "test_module": None,
            "error_class": None,
        },
    }


def _jobs_packet(*jobs: str) -> str:
    return json.dumps({"failure_groups": [_job_group(job) for job in jobs]})


_PREVIEW = "Update Platform Preview Deployment"
_LIVE_JOBS = ("Integration Tests", "Lender Portal Browser Suite", "Unit Tests")


def test_red_chain_roots_each_row_at_the_first_row_failing_its_own_jobs() -> None:
    """INFRA-578 critique finding 2, the live pr2-reboot shape: two merges
    failed only the preview-deploy job, then later merges failed three
    different jobs. Each row reports its OWN jobs, and is red since the
    earliest row in the open run that failed any of them -- never frozen
    at the run's first row. A row failing both sets roots at the earliest
    overlap; a ``red_base`` row roots at its base; a row with no failure
    of its own inherits the run's first row.

    INFRA-578 packet 6: ``_ci_red_chain`` takes exactly the rows
    ``red_run.open_red_rows`` returns (which rows are open, and when a
    green merge clears them, is that helper's rule alone -- see
    ``test_board_red_run_goes_through_the_shared_rule_per_repository``)
    and keys each run by repository AND branch."""

    from hermes_orchestrator.explain import _ci_red_chain

    branch = "polysizer-refactor-2"

    def row(
        sha: str, state: str, packet: str | None, repository: str = "owner/demo"
    ) -> dict[str, object]:
        return {
            "repository": repository,
            "integration_branch": branch,
            "merge_sha": sha,
            "state": state,
            "packet_json": packet,
        }

    rows = [
        row("3839", "corrected", _jobs_packet(_PREVIEW)),
        row("3845", "corrected", _jobs_packet(_PREVIEW)),
        row("3849", "corrected", _jobs_packet(*_LIVE_JOBS)),
        row("3851", "corrected", _jobs_packet(*_LIVE_JOBS)),
        row("3853", "corrected", _jobs_packet(*_LIVE_JOBS)),
        row("3854", "failed", _jobs_packet(*_LIVE_JOBS)),
        row("mixed", "failed", _jobs_packet("Unit Tests", _PREVIEW)),
        row(
            "covered",
            "failed",
            json.dumps(
                {
                    **_job_group("Lint"),
                    "red_base": {
                        "base_merge_sha": "3849",
                        "covered": {},
                        "original": json.loads(_jobs_packet("Unit Tests", "Lint")),
                    },
                }
            ),
        ),
        row("bare", "failed", None),
        # Another REPOSITORY on the same branch name never mixes into this
        # run: it is its own run, rooted at its own first row.
        row("other", "failed", _jobs_packet("Unit Tests"), repository="owner/lib"),
    ]
    chain = _ci_red_chain(rows)

    assert chain["3839"] == ("3839", (_PREVIEW,))
    assert chain["3845"] == ("3839", (_PREVIEW,))
    for sha in ("3849", "3851", "3853", "3854"):
        assert chain[sha] == ("3849", _LIVE_JOBS), sha
    assert chain["mixed"] == ("3839", ("Unit Tests", _PREVIEW))
    assert chain["covered"] == ("3849", ("Unit Tests", "Lint"))
    assert chain["bare"] == ("3839", (_PREVIEW,))
    assert chain["other"] == ("other", ("Unit Tests",))


def test_board_red_run_goes_through_the_shared_rule_per_repository(
    state, capsys
) -> None:
    """INFRA-578 packet 6, through the real ``board`` against a
    schema-shaped db: two repositories red on the SAME branch name are
    two runs, each red since its own root. A later green merge on one
    repository closes that repository's corrected rows only
    (``red_run.open_red_rows``, the one rule the merge hold and the stall
    surface use too); the other repository's run stays red."""

    branch = "release/two-repos"
    rows = [
        # (issue, merge sha, repository, state, packet)
        ("DEMO-90", "90" * 20, "owner/demo", "corrected", _jobs_packet("Unit Tests")),
        ("DEMO-91", "91" * 20, "owner/lib", "failed", _jobs_packet("Lint")),
        ("DEMO-92", "92" * 20, "owner/demo", "resolved", None),
        ("DEMO-93", "93" * 20, "owner/lib", "failed", _jobs_packet("Lint")),
    ]
    database = Database.open(state[1] / "state.db")
    try:
        for index, (issue_id, merge_sha, repository, ci_state, packet) in enumerate(
            rows
        ):
            candidate = f"d{index}" * 20
            recorded = (NOW + timedelta(minutes=index)).isoformat()
            pr_number = 900 + index
            _admit(database, issue_id, "done", priority=2)
            _review(
                database,
                issue_id,
                candidate,
                "merged",
                merge_sha=merge_sha,
                review_id=f"review-{issue_id}-merged",
                pr_number=pr_number,
            )
            database.execute(
                "INSERT INTO ci_merge_ledger(project_key, merge_sha, repository, "
                "pr_number, integration_branch, candidate_sha, candidate_branch, "
                "state, packet_json, recorded_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    PROJECT,
                    merge_sha,
                    repository,
                    pr_number,
                    branch,
                    candidate,
                    f"feature/{issue_id.lower()}",
                    ci_state,
                    packet,
                    recorded,
                    recorded,
                ),
            )
    finally:
        database.close()

    code, out, err = _run(state, capsys, "board", "--project", "demo", "--json")
    assert code == 0, err
    [board] = json.loads(out)
    merged = {e["issue_id"]: e["reason"] for e in board["sections"]["merged"]}
    lib_root = rows[1][1][:12]
    # owner/demo's corrected row is closed by owner/demo's later green
    # merge; owner/lib's failures are not, and never read as owner/demo's.
    assert "integration CI red" not in merged["DEMO-90"]
    assert "integration CI red" not in merged["DEMO-92"]
    for issue_id, pr_number in (("DEMO-91", 901), ("DEMO-93", 903)):
        assert merged[issue_id] == (
            f"merged #{pr_number}, integration CI red since {lib_root} (Lint)"
        )


_MIXED_JOBS_BRANCH = "release/postmerge-mixed-jobs"


def test_board_reports_each_merge_red_since_its_own_jobs_root(state, capsys) -> None:
    """INFRA-578 critique finding 2, end to end through ``board``: the
    later merges failing Integration/Lender Portal/Unit Tests read red
    since the first merge that failed THOSE jobs, not since the earlier
    merge that failed only the preview-deploy job."""

    rows = [
        ("DEMO-70", "70" * 20, "corrected", _jobs_packet(_PREVIEW)),
        ("DEMO-71", "71" * 20, "corrected", _jobs_packet(_PREVIEW)),
        ("DEMO-72", "72" * 20, "corrected", _jobs_packet(*_LIVE_JOBS)),
        ("DEMO-73", "73" * 20, "failed", _jobs_packet(*_LIVE_JOBS)),
    ]
    database = Database.open(state[1] / "state.db")
    try:
        for index, (issue_id, merge_sha, ci_state, packet) in enumerate(rows):
            candidate = f"e{index}" * 20
            recorded = (NOW + timedelta(minutes=index)).isoformat()
            pr_number = 700 + index
            _admit(database, issue_id, "done", priority=2)
            _review(
                database,
                issue_id,
                candidate,
                "merged",
                merge_sha=merge_sha,
                review_id=f"review-{issue_id}-merged",
                pr_number=pr_number,
            )
            database.execute(
                "INSERT INTO ci_merge_ledger(project_key, merge_sha, repository, "
                "pr_number, integration_branch, candidate_sha, candidate_branch, "
                "state, packet_json, recorded_at, updated_at) VALUES (?, ?, "
                "'owner/demo', ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    PROJECT,
                    merge_sha,
                    pr_number,
                    _MIXED_JOBS_BRANCH,
                    candidate,
                    f"feature/{issue_id.lower()}",
                    ci_state,
                    packet,
                    recorded,
                    recorded,
                ),
            )
    finally:
        database.close()

    code, out, err = _run(state, capsys, "board", "--project", "demo", "--json")
    assert code == 0, err
    [board] = json.loads(out)
    merged = {e["issue_id"]: e["reason"] for e in board["sections"]["merged"]}
    preview_root = rows[0][1][:12]
    jobs_root = rows[2][1][:12]
    for issue_id, pr_number in (("DEMO-70", 700), ("DEMO-71", 701)):
        assert merged[issue_id] == (
            f"merged #{pr_number}, integration CI red since {preview_root} ({_PREVIEW})"
        )
    for issue_id, pr_number in (("DEMO-72", 702), ("DEMO-73", 703)):
        assert merged[issue_id] == (
            f"merged #{pr_number}, integration CI red since {jobs_root} "
            f"({', '.join(_LIVE_JOBS)})"
        )


def test_red_base_merge_moved_to_qa_rejected_is_merged_with_its_repair(
    state, capsys
) -> None:
    """INFRA-578 critique finding 1: once CI escalation opens the repair,
    the red base's merged review reads ``qa_rejected`` -- yet it merged,
    and its ledger row is in the still-red lineage. It is listed merged
    with CI red (never "rework with no work claim"), naming its open
    repair correction and that correction's ``candidate submit``."""

    issue_id, merge_sha, candidate = "DEMO-80", "80" * 20, "e8" * 20
    correction_id = "c80" + "0" * 29
    database = Database.open(state[1] / "state.db")
    try:
        _admit(database, issue_id, "in_development", priority=2)
        _lease(database, issue_id, submitted=candidate)
        _review(
            database,
            issue_id,
            candidate,
            "qa_rejected",
            merge_sha=merge_sha,
            review_id=f"review-{issue_id}-merged",
            pr_number=800,
        )
        _correction(
            database, correction_id, issue_id, "pending", f"feature/{issue_id.lower()}"
        )
        database.execute(
            "INSERT INTO ci_merge_ledger(project_key, merge_sha, repository, "
            "pr_number, integration_branch, candidate_sha, candidate_branch, "
            "state, packet_json, recorded_at, updated_at) VALUES (?, ?, "
            "'owner/demo', 800, 'release/qa-rejected-base', ?, ?, 'failed', ?, "
            "?, ?)",
            (
                PROJECT,
                merge_sha,
                candidate,
                f"feature/{issue_id.lower()}",
                _jobs_packet("Unit Tests"),
                STAMP,
                STAMP,
            ),
        )
    finally:
        database.close()

    code, out, err = _run(state, capsys, "board", "--project", "demo", "--json")
    assert code == 0, err
    [board] = json.loads(out)
    merged = {e["issue_id"]: e for e in board["sections"]["merged"]}
    claimed = {e["issue_id"] for e in board["sections"]["claimed"]}
    assert issue_id not in claimed
    assert merged[issue_id]["reason"] == (
        f"merged #800, integration CI red since {merge_sha[:12]} (Unit Tests); "
        f"repair: correction {correction_id}"
    )
    assert merged[issue_id]["next"].endswith(
        f"candidate submit {issue_id} --correction {correction_id}"
    )


def test_red_run_hold_code_is_the_merge_gate_code() -> None:
    """``red_run`` imports no daemon module, so it restates the hold code;
    this pins the copy to ``merge.INTEGRATION_HEAD_RED``."""

    from hermes_orchestrator.merge import INTEGRATION_HEAD_RED
    from hermes_orchestrator.red_run import INTEGRATION_HEAD_RED_CODE

    assert INTEGRATION_HEAD_RED_CODE == INTEGRATION_HEAD_RED


# -- INFRA-595: project-wide/system-wide dispatch blocks ---------------------
#
# For two days ``explain issue`` said "eligible; the daemon dispatches it"
# for DEMO-1 (queued, dispatch-eligible) while nothing was actually
# dispatching: startup admission was closed, host pressure was red, the
# daemon was crash-looping, then it simply stopped ticking. Each of these
# reuses an existing table/source (``reconciliation_runs``,
# ``resource_samples``, launchd's own ``launchctl print``) -- no new probe,
# no new table.

KICKSTART = "hermes-orchestrator restart"


def _daemon_startup(
    state: tuple[Path, Path],
    *,
    mode: str = "active",
    schema_mismatch: bool = False,
    ordered: bool = True,
    live_worker: bool = False,
) -> None:
    """One real daemon startup (``cli._run_daemon`` on the LOOPING path)
    over the fixture database: the supervisor's startup reconcile, and
    its record of the admission decision it took, through the production
    wiring.

    Correction 158a6e2d packet 1: ``record_admission`` is only wired on
    the looping (long-running) path -- a ``--once`` pass must never
    record. This drives that exact path with a pre-set
    ``shutdown_event``, so ``supervisor.start()``'s own reconcile (which
    records) runs, but the loop's ``run_once`` never actually ticks
    (``_closing`` is already set before the loop task gets scheduled).

    ``ordered`` runs the INFRA-172 :class:`Reconciler` (``schema_mismatch``
    makes its sqlite stage fail -> a failed run with a blocking finding);
    otherwise the legacy string-findings fallback path runs
    (``live_worker`` seeds an active worker lease whose pid is alive -> one
    plain-string finding)."""

    import asyncio

    from hermes_orchestrator import cli as cli_module
    from hermes_orchestrator.config import PolicyConfig
    from hermes_orchestrator.queue import QueueService
    from hermes_orchestrator.reconcile import Reconciler
    from hermes_orchestrator.resources import PressureLevel, ResourceSnapshot
    from hermes_orchestrator.scheduler import Scheduler
    from hermes_orchestrator.service import OrchestratorService

    class _GreenSampler:
        # A fresh green sample, so the tick adds no host-pressure or
        # stale-tick block of its own.
        def sample(self) -> ResourceSnapshot:
            return ResourceSnapshot(
                sampled_at=datetime.now(UTC),
                pressure=PressureLevel.GREEN,
                can_admit=True,
                available_memory_bytes=8 * 1024**3,
                total_memory_bytes=24 * 1024**3,
                swap_used_bytes=0,
                load_one=0.5,
                logical_cpus=14,
                disk_free_bytes={PROJECT: 11 * 1024**3},
                managed_rss_bytes=0,
            )

    _repo, state_dir = state
    database = Database.open(state_dir / "state.db")
    try:
        events = EventStore(database)
        if live_worker:
            database.execute(
                "INSERT INTO worker_leases(lease_id, worker_id, project_key, "
                "kind, pid, state, acquired_at) VALUES "
                "('lease-live', 'worker-1', ?, 'claude', 4242, 'active', ?)",
                (PROJECT, STAMP),
            )
        reconciler = (
            Reconciler(
                database,
                events,
                expected_schema_version=(
                    999 if schema_mismatch else database.schema_version()
                ),
            )
            if ordered
            else None
        )
        service = OrchestratorService(
            database=database,
            events=events,
            sampler=_GreenSampler(),
            scheduler=Scheduler(QueueService(database, events, {PROJECT}), mode=mode),
            policy=PolicyConfig(mode=mode),
            pid_exists=lambda _pid: True,
            reconciler=reconciler,
        )
        # Pre-set so the loop is stopped immediately after
        # ``supervisor.start()`` reconciles and records -- the loop task
        # never gets to run its first ``run_once`` (and so never ticks).
        shutdown_event = asyncio.Event()
        shutdown_event.set()
        asyncio.run(
            cli_module._run_daemon(
                service,
                once=False,
                interval=60,
                database=database,
                shutdown_event=shutdown_event,
            )
        )
    finally:
        database.close()


def _insert_resource_sample(
    state: tuple[Path, Path], *, pressure: str, sampled_at: str
) -> None:
    _repo, state_dir = state
    database = Database.open(state_dir / "state.db")
    try:
        database.execute(
            "INSERT INTO resource_samples(sample_id, sampled_at, pressure, "
            "available_memory_bytes, total_memory_bytes, swap_used_bytes, "
            "load_one, logical_cpus, disk_json, managed_rss_bytes) VALUES "
            "(?, ?, ?, 1, 2, 0, 0.1, 1, '{}', 1)",
            ("sample-1", sampled_at, pressure),
        )
    finally:
        database.close()


def _cli_reconcile(state, capsys) -> None:
    """A real CLI ``reconcile`` pass that completes cleanly. The fixture's
    placeholder worktree leases (``/repo``) are not real checkouts the
    ordered pass can inspect, so they are dropped first -- DEMO-1 does
    not use them."""

    _repo, state_dir = state
    database = Database.open(state_dir / "state.db")
    try:
        database.execute("DELETE FROM worktree_leases")
    finally:
        database.close()
    code, out, err = _run(state, capsys, "reconcile", "--json")
    assert code == 0, err
    assert json.loads(out)["completed"] is True


def test_dispatch_block_admission_is_the_daemons_own_decision_not_the_newest_row(
    state, capsys
) -> None:
    """Correction 158a6e2d packet 1: the daemon's startup reconcile failed,
    then a CLI ``reconcile`` wrote a newer clean row without touching the
    daemon -- the block stays until the daemon's OWN next startup reopens
    admission, and its clear is the daemon restart."""

    _daemon_startup(state, schema_mismatch=True)
    _cli_reconcile(state, capsys)
    _repo, state_dir = state
    database = Database.open(state_dir / "state.db")
    try:
        newest = database.execute(
            "SELECT state, findings_json, daemon_admission_open "
            "FROM reconciliation_runs "
            "ORDER BY started_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
    finally:
        database.close()
    # The newest row is the CLI's clean pass, and it is not the daemon's.
    assert newest["state"] == "completed"
    assert not [
        finding
        for finding in json.loads(newest["findings_json"])
        if isinstance(finding, dict) and finding.get("severity") == "blocking"
    ]
    assert newest["daemon_admission_open"] is None

    payload = _explain(state, capsys, "DEMO-1")
    reason = payload["next"]["reason"]
    assert "the daemon dispatches it" not in reason
    assert "admission closed" in reason
    assert "schema_version_mismatch" in reason
    assert payload["next"]["command"] == KICKSTART
    [block] = payload["dispatch_blocks"]
    assert block["name"] == "admission"
    assert block["code"] == "admission_closed"
    assert block["clear"] == KICKSTART

    # The daemon's own restart (a clean startup reconcile) reopens it.
    _daemon_startup(state)
    reopened = _explain(state, capsys, "DEMO-1")
    assert reopened["dispatch_blocks"] == []
    assert reopened["next"]["reason"] == "eligible; the daemon dispatches it"


def test_dispatch_block_admission_observe_mode_is_closed(state, capsys) -> None:
    _daemon_startup(state, mode="observe")
    payload = _explain(state, capsys, "DEMO-1")
    [block] = payload["dispatch_blocks"]
    assert block["name"] == "admission"
    assert "policy mode is observe" in block["detail"]
    assert block["clear"] == KICKSTART


def test_dispatch_block_admission_string_finding_on_fallback_path_is_closed(
    state, capsys
) -> None:
    """The legacy fallback closes admission on ANY finding in its list of
    plain strings (service.py), not only a dict with severity blocking."""

    _daemon_startup(state, ordered=False, live_worker=True)
    payload = _explain(state, capsys, "DEMO-1")
    [block] = payload["dispatch_blocks"]
    assert block["name"] == "admission"
    assert "uncertain_live_worker:lease-live" in block["detail"]
    assert block["clear"] == KICKSTART


def test_status_reports_the_daemons_admission_open(state, capsys) -> None:
    _daemon_startup(state)
    code, out, err = _run(state, capsys, "status", "--json")
    assert code == 0, err
    payload = json.loads(out)
    assert payload["admission_open"] is True
    assert payload["admission_reason"] is None
    code, out, err = _run(state, capsys, "status")
    assert code == 0, err
    assert "admission: open" in out


def test_status_reports_the_daemons_admission_closed_with_its_finding(
    state, capsys
) -> None:
    _daemon_startup(state, schema_mismatch=True)
    # A later clean CLI pass does not reopen the daemon's admission.
    _cli_reconcile(state, capsys)
    code, out, err = _run(state, capsys, "status", "--json")
    assert code == 0, err
    payload = json.loads(out)
    assert payload["admission_open"] is False
    assert "schema_version_mismatch" in payload["admission_reason"]
    code, out, err = _run(state, capsys, "status")
    assert code == 0, err
    assert f"admission: closed ({payload['admission_reason']})" in out
    [block] = _explain(state, capsys, "DEMO-1")["dispatch_blocks"]
    assert payload["admission_reason"] in block["detail"]


def test_daemon_launchd_status_uses_a_short_timeout() -> None:
    """A read surface: ``launchctl print`` is bounded at a few seconds, and
    an expiry still reports unknown (``None``)."""

    import subprocess

    from hermes_orchestrator import cli as cli_module

    seen: list[float] = []

    def _expire(*_args, timeout: float, **_kwargs):
        seen.append(timeout)
        raise subprocess.TimeoutExpired("launchctl", timeout)

    assert cli_module._DAEMON_LAUNCHD_STATUS_TIMEOUT_SECONDS <= 5
    probe = _REAL_DAEMON_LAUNCHD_STATUS(run=_expire)
    assert probe is None
    assert seen == [cli_module._DAEMON_LAUNCHD_STATUS_TIMEOUT_SECONDS]


def test_dispatch_block_host_pressure_red_names_level_and_age(state, capsys) -> None:
    _daemon_startup(state)
    sampled_at = (NOW - timedelta(minutes=2)).isoformat()
    _insert_resource_sample(state, pressure="red", sampled_at=sampled_at)
    payload = _explain(state, capsys, "DEMO-1")
    reason = payload["next"]["reason"]
    assert "the daemon dispatches it" not in reason
    assert "host pressure red" in reason
    assert re.search(r"sample age \d+m", reason)
    assert payload["next"]["command"] == f"{LAUNCHER} host-pressure --wait"
    [block] = payload["dispatch_blocks"]
    assert block["name"] == "host_pressure"
    assert block["code"] == "host_pressure_red"


def test_dispatch_block_stale_daemon_tick_names_the_age(state, capsys) -> None:
    _daemon_startup(state)
    # Default policy: resource_sample_freshness_minutes=5, so the stale
    # threshold is 3 x 5 = 15 minutes; a green sample this old is not a
    # host-pressure condition, only a stopped-ticking one.
    sampled_at = (NOW - timedelta(minutes=30)).isoformat()
    _insert_resource_sample(state, pressure="green", sampled_at=sampled_at)
    payload = _explain(state, capsys, "DEMO-1")
    reason = payload["next"]["reason"]
    assert "the daemon dispatches it" not in reason
    assert "has not completed a tick" in reason
    assert re.search(r"tick in \d+m", reason)
    assert payload["next"]["command"] == KICKSTART
    [block] = payload["dispatch_blocks"]
    assert block["name"] == "daemon_tick"
    assert block["code"] == "daemon_tick_stale"


def test_dispatch_block_daemon_crash_loop_names_the_exit_code(
    state, capsys, monkeypatch
) -> None:
    from hermes_orchestrator import cli as cli_module
    from hermes_orchestrator import explain as explain_module

    _daemon_startup(state)
    monkeypatch.setattr(
        cli_module,
        "_daemon_launchd_status",
        lambda: explain_module.LaunchdStatus(running=False, last_exit_code=1),
    )
    payload = _explain(state, capsys, "DEMO-1")
    reason = payload["next"]["reason"]
    assert "the daemon dispatches it" not in reason
    assert "crash-looping" in reason
    assert "exit code 1" in reason
    assert payload["next"]["command"] == KICKSTART
    [block] = payload["dispatch_blocks"]
    assert block["name"] == "daemon_crash_loop"
    assert block["code"] == "daemon_crash_loop"


def test_dispatch_block_daemon_not_crash_looping_is_not_named(
    state, capsys, monkeypatch
) -> None:
    """A clean stop (exit 0) or a currently-running job is never a crash
    loop -- ``launchctl print`` proving either must not add a block."""

    from hermes_orchestrator import cli as cli_module
    from hermes_orchestrator import explain as explain_module

    _daemon_startup(state)
    monkeypatch.setattr(
        cli_module,
        "_daemon_launchd_status",
        lambda: explain_module.LaunchdStatus(running=True, last_exit_code=1),
    )
    payload = _explain(state, capsys, "DEMO-1")
    assert payload["dispatch_blocks"] == []
    assert payload["next"]["reason"] == "eligible; the daemon dispatches it"


def test_no_dispatch_blocks_keeps_the_existing_wording(state, capsys) -> None:
    _daemon_startup(state)
    payload = _explain(state, capsys, "DEMO-1")
    assert payload["dispatch_blocks"] == []
    assert payload["next"]["reason"] == "eligible; the daemon dispatches it"
    assert payload["next"]["command"] is None


def test_board_shows_the_same_dispatch_blocks_as_explain(state, capsys) -> None:
    _daemon_startup(state, schema_mismatch=True)
    explain_payload = _explain(state, capsys, "DEMO-1")
    code, out, err = _run(state, capsys, "board", "--project", "demo", "--json")
    assert code == 0, err
    [board] = json.loads(out)
    assert board["dispatch_blocks"] == explain_payload["dispatch_blocks"]
    [block] = board["dispatch_blocks"]
    assert block["name"] == "admission"
    text_code, text_out, text_err = _run(state, capsys, "board", "--project", "demo")
    assert text_code == 0, text_err
    assert "BLOCK admission" in text_out


def test_explain_text_prints_the_block_before_per_issue_state(state, capsys) -> None:
    _daemon_startup(state, schema_mismatch=True)
    code, out, err = _run(state, capsys, "explain", "issue", "DEMO-1")
    assert code == 0, err
    lines = out.splitlines()
    block_line = next(i for i, line in enumerate(lines) if line.startswith("BLOCK "))
    admission_line = next(
        i for i, line in enumerate(lines) if line.startswith("admission:")
    )
    assert block_line < admission_line
    assert lines[block_line].startswith("BLOCK admission: ")
    assert lines[block_line].endswith(f"-> {KICKSTART}")


def test_daemon_once_never_overwrites_the_looping_daemons_recorded_admission(
    state, capsys
) -> None:
    """Correction 158a6e2d packet 1: ``record_admission`` is wired only on
    the daemon's looping (long-running) path, never on ``--once`` -- a
    real ``daemon --once`` pass reconciles for its own tick but must
    never record over the running daemon's own decision. A closed
    startup, then a CLEAN ``daemon --once``, must still show the
    original closed block and status."""

    _daemon_startup(state, schema_mismatch=True)

    _repo, state_dir = state
    database = Database.open(state_dir / "state.db")
    try:
        # Same cleanup ``_cli_reconcile`` uses: the fixture's placeholder
        # worktree leases are not real checkouts the ordered pass can
        # inspect, so a genuinely clean ``--once`` pass drops them first.
        database.execute("DELETE FROM worktree_leases")
    finally:
        database.close()
    code, out, err = _run(state, capsys, "daemon", "--once", "--json")
    assert code == 0, err
    assert json.loads(out)["ticks"] == 1

    payload = _explain(state, capsys, "DEMO-1")
    # Only the admission block is asserted here: the real ``--once`` run's
    # own tick samples this host's actual resource pressure, which can
    # add its own (unrelated) block depending on the environment.
    blocks_by_name = {block["name"]: block for block in payload["dispatch_blocks"]}
    block = blocks_by_name["admission"]
    assert block["code"] == "admission_closed"
    assert "schema_version_mismatch" in block["detail"]

    code, out, err = _run(state, capsys, "status", "--json")
    assert code == 0, err
    status_payload = json.loads(out)
    assert status_payload["admission_open"] is False
    assert "schema_version_mismatch" in status_payload["admission_reason"]


def test_no_recorded_daemon_decision_closes_both_explain_and_status(
    state, capsys
) -> None:
    """Packet 2: ``explain``/``board`` and ``status`` read ONE rule for
    "no daemon has recorded a decision yet" -- both closed, both naming
    the same absent-record reason, never the previous "no block"
    disagreement."""

    payload = _explain(state, capsys, "DEMO-1")
    [block] = payload["dispatch_blocks"]
    assert block["name"] == "admission"
    assert block["code"] == "admission_closed"
    assert "no daemon startup reconciliation recorded" in block["detail"]
    assert block["clear"] == KICKSTART

    code, out, err = _run(state, capsys, "status", "--json")
    assert code == 0, err
    status_payload = json.loads(out)
    assert status_payload["admission_open"] is False
    assert status_payload["admission_reason"] == (
        "no daemon startup reconciliation recorded"
    )
