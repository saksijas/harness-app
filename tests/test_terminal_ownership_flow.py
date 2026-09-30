"""INFRA-322 regression suite: terminal ownership finalizer, end to end.

Drives the SAME local composition of the full merge flow every other
INFRA-322 suite reuses
(``tests.integration.test_codex_merge_acceptance.Acceptance``) so the
finalizer (``hermes_orchestrator.terminal_ownership.
settle_issue_ownership_in``) and its three composition points in
``reviews.py`` (``_completion_pre_check``,
``_reconstruct_missing_after_merge_intents``, ``reconcile_acceptance``,
and the automatic sweep ``reconcile_terminal_ownership``) are proven
against a real, migrated database and real collaborators rather than
mocked.

The default ``Acceptance`` harness composes ``ReviewService`` WITHOUT
the ``claims`` collaborator (see ``ReviewService.__init__``'s own
comment: "a composition without it ... keeps the exact prior
behavior"), so every test here wires one in with :func:`_wire_claims`
-- exactly like ``tests/test_completion_barrier.py``'s
``_wire_completion_barrier`` attaches the barrier after construction.

Scenario map (Linear INFRA-322 item 8):

    1.  test_scenario1_four_merges_share_one_lead_session
    2.  test_scenario2_unrelated_child_does_not_block_completion
    3.  test_scenario3_same_issue_packet_holds_then_resolves
    4.  test_scenario4_acceptance_gate_preserves_then_retires_ownership
    5.  test_scenario5_cas_loss_stays_consistent
    6.  test_scenario6_crash_replay_converges_without_duplication
    7.  test_scenario7_lease_refusal_then_later_reclaim
    8.  test_scenario8_resume_converges_live_residue_shape
    9.  test_scenario9_legacy_residue_settles_and_refusals_hold
    10. Skipped -- see the note at the bottom of this file.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.circleci import CiCheck
from hermes_orchestrator.completion_barrier import SCOPE_REQUIRED_EVENT
from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.subagent_packets import SubagentPackets
from hermes_orchestrator.terminal_ownership import (
    OWNED_CHILD,
    TERMINAL_SETTLED_EVENT,
)
from hermes_orchestrator.work_claims import WorkClaims
from hermes_orchestrator.worktrees import WorktreeLeaseInput, WorktreeLeases
from tests.integration.test_codex_merge_acceptance import NOW as HARNESS_NOW
from tests.integration.test_codex_merge_acceptance import Acceptance
from tests.test_completion_barrier import (
    _admit,
    _event_count,
    _seed_admitted_issue,
    _wire_completion_barrier,
)
from tests.test_lead_children import (
    _launch_result_line,
    _write_transcript,
    run_child_event,
)

STAMP = "2026-01-01T00:00:00+00:00"

# Distinct 40-character candidate shas -- never reused within a single
# test that drives more than one merge through the same harness.
SHA_1 = "1a1a1a".ljust(40, "1")
SHA_2 = "2b2b2b".ljust(40, "2")
SHA_3 = "3c3c3c".ljust(40, "3")
SHA_4 = "4d4d4d".ljust(40, "4")
SHA_5 = "5e5e5e".ljust(40, "5")
SHA_6 = "6f6f6f".ljust(40, "6")
SHA_7 = "7a7a7a".ljust(40, "7")
SHA_8 = "8b8b8b".ljust(40, "8")
SHA_9 = "9c9c9c".ljust(40, "9")
SHA_10 = "a0a0a0".ljust(40, "0")


@pytest.fixture
def acceptance(tmp_path: Path) -> Iterator[Acceptance]:
    harness = Acceptance(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


# --- collaborator wiring / durable-row helpers ------------------------


def _wire_claims(acceptance: Acceptance) -> WorkClaims:
    """Attach a real :class:`WorkClaims` after construction.

    Mirrors ``tests/test_completion_barrier.py``'s
    ``_wire_completion_barrier``: the harness's ``ReviewService`` is
    built without ``claims`` (see that constructor's own INFRA-322
    comment), so every test that needs the finalizer to actually run
    reaches into the private attribute exactly as these suites already
    reach into ``acceptance.service._get`` / ``_project_after_merge``.
    """

    claims = WorkClaims(acceptance.database, events=acceptance.events)
    acceptance.service._claims = claims
    return claims


def _publish_and_acknowledge(
    acceptance: Acceptance,
    issue_id: str,
    *,
    cell_id: str,
    session_id: str,
    instruction_id: str,
    profile_alias: str = "max-a",
) -> str:
    """Publish and acknowledge one live assignment through the real API."""

    with acceptance.database.transaction() as connection:
        assignment = acceptance.assignments.publish_in(
            connection,
            project_key="demo",
            issue_id=issue_id,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias=profile_alias,
            instruction_id=instruction_id,
            queue_transition="in_development->in_development",
        )
        assert assignment is not None
        acknowledged = acceptance.assignments.acknowledge_in(
            connection, assignment.assignment_id, session_id=session_id
        )
        assert acknowledged
    return assignment.assignment_id


def _assignment_state(database: Any, assignment_id: str) -> str:
    row = database.execute(
        "SELECT state FROM lead_assignments WHERE assignment_id = ?",
        (assignment_id,),
    ).fetchone()
    assert row is not None
    return str(row["state"])


def _claim_state(database: Any, claim_id: str) -> str:
    row = database.execute(
        "SELECT state FROM work_claims WHERE claim_id = ?", (claim_id,)
    ).fetchone()
    assert row is not None
    return str(row["state"])


def _hold_released(database: Any, assignment_id: str) -> bool:
    row = database.execute(
        "SELECT released_at FROM assignment_replay_holds "
        "WHERE assignment_id = ?",
        (assignment_id,),
    ).fetchone()
    assert row is not None
    return row["released_at"] is not None


def _terminal_settled_count(database: Any, issue_id: str) -> int:
    return int(
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = ? "
            "AND aggregate_id = ?",
            (TERMINAL_SETTLED_EVENT, issue_id),
        )
    )


def _completion_held_request(
    database: Any, issue_id: str, review_id: str
) -> dict[str, Any] | None:
    row = database.execute(
        "SELECT request_json FROM external_effects WHERE effect_id = ?",
        (f"completion_held:{issue_id}:{review_id}",),
    ).fetchone()
    if row is None:
        return None
    return json.loads(str(row["request_json"]))


def _seed_packet(
    database: Any,
    *,
    packet_id: str,
    issue_id: str,
    cell_id: str,
    session_id: str,
    state: str,
    project_key: str = "demo",
    stamp: str = STAMP,
) -> None:
    database.execute(
        "INSERT INTO subagent_packets("
        "packet_id, issue_id, project_key, cell_id, session_id, generation, "
        "model_tier, effort, allowed_files_json, worktree, depends_on_json, "
        "red_test, verification_json, invariants, resource_note, state, "
        "created_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, 1, 'sonnet', 'medium', '[]', '/tmp/wt', "
        "'[]', 'pytest -q', '[]', 'none', 'low', ?, ?, ?)",
        (packet_id, issue_id, project_key, cell_id, session_id, state, stamp, stamp),
    )


def _seed_started_child(
    database: Any, *, session_id: str, child_id: str, stamp: str = STAMP
) -> None:
    database.execute(
        "INSERT INTO lead_children(session_id, child_id, state, started_at) "
        "VALUES (?, ?, 'started', ?)",
        (session_id, child_id, stamp),
    )


def _seed_replay_hold(
    database: Any,
    *,
    assignment_id: str,
    issue_id: str,
    session_id: str,
    project_key: str = "demo",
    reason: str = "legacy-reboot-hold",
    stamp: str = STAMP,
) -> None:
    database.execute(
        "INSERT INTO assignment_replay_holds("
        "assignment_id, project_key, issue_id, session_id, reason, held_at, "
        "released_at, release_reason, successor_assignment_id"
        ") VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, NULL)",
        (assignment_id, project_key, issue_id, session_id, reason, stamp),
    )


class _WorkingCustodian:
    """A custodian whose bounded ``reclaim_requested`` drain always
    succeeds (INFRA-386).

    Standing in for the real, git-backed ``WorktreeCustodian`` (out of
    this module's scope): ``_settle_development_lane`` only ever calls
    ``WorktreeLeases.request_cleanup`` (durable, on ``self.worktrees``)
    and then this ONE method, so a minimal fake proves the finalizer's
    own composition (retire ownership, THEN request and reclaim the
    lane) without engaging git at all. Draining performs the same
    durable effect a real reclaim does -- marking every requested lease
    of ``project_key`` (up to ``limit``) ``reclaimed`` -- so a test can
    observe convergence.
    """

    def __init__(self, database: Any) -> None:
        self._database = database

    def reclaim_requested(
        self,
        project_key: str,
        *,
        limit: int = 8,
        now: Any = None,
        integration_branch: str,
    ) -> dict[str, list[dict[str, Any]]]:
        rows = self._database.execute(
            "SELECT lease_id FROM worktree_leases WHERE project_key = ? "
            "AND cleanup_requested_at IS NOT NULL "
            "AND state IN ('active', 'checkpointed') "
            "ORDER BY cleanup_requested_at ASC, rowid ASC LIMIT ?",
            (project_key, limit),
        ).fetchall()
        reclaimed: list[dict[str, Any]] = []
        with self._database.transaction() as connection:
            for row in rows:
                lease_id = str(row["lease_id"])
                connection.execute(
                    "UPDATE worktree_leases SET state = 'reclaimed', "
                    "reclaimed_at = ? WHERE lease_id = ?",
                    (STAMP, lease_id),
                )
                reclaimed.append({"lease_id": lease_id})
        return {"reclaimed": reclaimed, "deferred": [], "archived": []}


class _RefusingCustodian:
    """A custodian whose ``reclaim_requested`` step always refuses
    (dirty tree) -- INFRA-386's fail-soft ``_settle_development_lane``
    leaves the durable request queued and the lease exactly as found."""

    def __init__(self) -> None:
        self.reclaim_requested_calls = 0

    def reclaim_requested(
        self,
        project_key: str,
        *,
        limit: int = 8,
        now: Any = None,
        integration_branch: str,
    ) -> dict[str, list[dict[str, Any]]]:
        self.reclaim_requested_calls += 1
        raise RuntimeError("reclaim refused: worktree is not clean")


def _resolve_ci(acceptance: Acceptance, merge_sha: str) -> None:
    """Free one slot in the harness's 2-item CI window.

    The default ``Acceptance`` harness builds its ``CiWindow`` with
    ``max_unresolved=2`` and a ``FakeStatusPort`` that reports
    ``nonterminal`` until told otherwise, so more than two sequential
    merges in one test exhaust intake (``MergeWindowExhausted``) unless
    each prior merge's CI outcome is resolved first -- exactly the
    ``acceptance.window.reconcile_at_intake`` idiom
    ``tests/test_reviews.py`` already uses for the same reason.
    """

    acceptance.ci.results[merge_sha] = CiCheck(outcome="success", reason="ok")
    acceptance.window.reconcile_at_intake("demo")


def _register_lease(acceptance: Acceptance, issue_id: str) -> Any:
    leases = WorktreeLeases(acceptance.database, acceptance.events)
    return leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id=issue_id,
            repo_path="/repo/demo",
            path=f"/repo/demo-worktrees/{issue_id.lower()}",
            branch=f"feature/{issue_id.lower()}",
            remote="origin",
        )
    )


def _seed_merged_settled_review(
    database: Any,
    *,
    review_id: str,
    issue_id: str,
    event_id: str,
    reviewed_sha: str,
    merge_sha: str,
    pr_number: int = 900,
    project_key: str = "demo",
    stamp: str = STAMP,
    settlement_merge_sha: str | None = "__matching__",
) -> None:
    """Seed a genuinely merged, settled ``reviews``/``merge_settlements``
    pair by direct SQL -- the exact durable shape a real merge leaves,
    reproduced without driving one, for the legacy/live residue
    scenarios where the CURRENT (already-fixed) flow could no longer
    leave a live assignment/claim behind it.

    ``settlement_merge_sha`` defaults to the review's own ``merge_sha``
    (production-shaped matching evidence); pass ``None`` or a different
    sha to build a CONTRADICTORY settlement instead (INFRA-322 Sol
    508046b3 packet C01)."""

    resolved_settlement_merge_sha = (
        merge_sha
        if settlement_merge_sha == "__matching__"
        else settlement_merge_sha
    )

    branch = f"feature/{issue_id.lower()}"
    database.execute(
        "INSERT INTO reviews("
        "review_id, project_key, issue_id, event_id, repository, branch, "
        "pr_number, reviewed_sha, state, merge_sha, reason, projection_json, "
        "created_at, updated_at"
        ") VALUES (?, ?, ?, ?, 'j-paterson/demo', ?, ?, ?, 'merged', ?, NULL, "
        "?, ?, ?)",
        (
            review_id,
            project_key,
            issue_id,
            event_id,
            branch,
            pr_number,
            reviewed_sha,
            merge_sha,
            json.dumps({"status": "Done", "assignee_alias": "operator"}),
            stamp,
            stamp,
        ),
    )
    database.execute(
        "INSERT INTO merge_settlements("
        "settlement_id, project_key, issue_id, event_id, repository, branch, "
        "pr_number, base_sha, candidate_sha, thread_id, thread_generation, "
        "manifest_version, path, state, merge_sha, reason, owner_token, "
        "lease_expires_at, created_at, updated_at"
        ") VALUES (?, ?, ?, ?, 'j-paterson/demo', ?, ?, ?, ?, 'thr-demo', 1, 1, "
        "'guarded', 'settled', ?, NULL, NULL, NULL, ?, ?)",
        (
            review_id,
            project_key,
            issue_id,
            event_id,
            branch,
            pr_number,
            reviewed_sha,
            reviewed_sha,
            resolved_settlement_merge_sha,
            stamp,
            stamp,
        ),
    )


def _seed_completion_held_marker(
    database: Any, *, issue_id: str, review_id: str, stamp: str = STAMP
) -> None:
    request_json = json.dumps(
        {
            "issue_id": issue_id,
            "review_id": review_id,
            "result": "scope_required",
            "reason": "uncovered_residuals",
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    database.execute(
        "INSERT INTO external_effects("
        "effect_id, adapter, operation, target, state, request_json, "
        "response_json, created_at, updated_at"
        ") VALUES (?, 'completion_barrier', 'completion_held', ?, 'completed', "
        "?, NULL, ?, ?)",
        (
            f"completion_held:{issue_id}:{review_id}",
            issue_id,
            request_json,
            stamp,
            stamp,
        ),
    )


# =====================================================================
# Scenario 1
# =====================================================================


@pytest.mark.asyncio
async def test_scenario1_four_merges_share_one_lead_session(
    acceptance: Acceptance,
) -> None:
    claims = _wire_claims(acceptance)
    _wire_completion_barrier(acceptance)
    session_id = "session-shared-1"
    cell_id = "cell-shared-1"
    issues = ["ENG-101", "ENG-102", "ENG-103", "ENG-104"]
    shas = [SHA_1, SHA_2, SHA_3, SHA_4]

    assignment_ids: dict[str, str] = {}
    claim_ids: dict[str, str] = {}
    for issue_id in issues:
        _admit(acceptance, issue_id)
        assignment_ids[issue_id] = _publish_and_acknowledge(
            acceptance,
            issue_id,
            cell_id=cell_id,
            session_id=session_id,
            instruction_id=f"chat-{issue_id}",
        )
        claim_ids[issue_id] = claims.open(
            project_key="demo", issue_id=issue_id, cell_id=cell_id, role="development"
        ).claim_id

    for index, (issue_id, sha) in enumerate(zip(issues, shas, strict=True)):
        outcome = await acceptance.submit(issue_id, sha=sha, pr_number=200 + index)
        _resolve_ci(acceptance, outcome.merge_sha)

        assert outcome.state == "merged"
        # Reached done through the ordinary merge path alone -- no
        # queue-complete / completion-dispose ever ran.
        assert acceptance.queue.get(issue_id).state is IssueState.DONE
        assert _assignment_state(acceptance.database, assignment_ids[issue_id]) == (
            "superseded"
        )
        assert _claim_state(acceptance.database, claim_ids[issue_id]) == "closed"
        assert _terminal_settled_count(acceptance.database, issue_id) == 1
        # No scope_required for routine, issue-owned ownership.
        assert _event_count(acceptance.database, SCOPE_REQUIRED_EVENT) == 0

        for other in issues[index + 1 :]:
            assert _assignment_state(acceptance.database, assignment_ids[other]) == (
                "acknowledged"
            )
            assert _claim_state(acceptance.database, claim_ids[other]) == "active"
        for prior in issues[:index]:
            assert _assignment_state(acceptance.database, assignment_ids[prior]) == (
                "superseded"
            )
            assert _claim_state(acceptance.database, claim_ids[prior]) == "closed"


# =====================================================================
# Scenario 2
# =====================================================================


@pytest.mark.asyncio
async def test_scenario2_unrelated_child_does_not_block_completion(
    acceptance: Acceptance,
) -> None:
    claims = _wire_claims(acceptance)
    _wire_completion_barrier(acceptance)
    session_id = "session-shared-2"
    cell_id = "cell-shared-2"
    issue_id = "ENG-111"

    _admit(acceptance, issue_id)
    assignment_id = _publish_and_acknowledge(
        acceptance,
        issue_id,
        cell_id=cell_id,
        session_id=session_id,
        instruction_id="chat-111",
    )
    claim_id = claims.open(
        project_key="demo", issue_id=issue_id, cell_id=cell_id, role="development"
    ).claim_id
    # A newer, unrelated child starts on the SAME shared session -- no
    # ``subagent_packets`` row ties it to this issue at all.
    _seed_started_child(acceptance.database, session_id=session_id, child_id="child-x")

    outcome = await acceptance.submit(issue_id, sha=SHA_1)

    assert outcome.state == "merged"
    assert acceptance.queue.get(issue_id).state is IssueState.DONE
    assert _assignment_state(acceptance.database, assignment_id) == "superseded"
    assert _claim_state(acceptance.database, claim_id) == "closed"
    assert _terminal_settled_count(acceptance.database, issue_id) == 1
    assert _event_count(acceptance.database, SCOPE_REQUIRED_EVENT) == 0


# =====================================================================
# Scenario 3
# =====================================================================


@pytest.mark.asyncio
async def test_scenario3_same_issue_packet_holds_then_resolves(
    acceptance: Acceptance,
) -> None:
    claims = _wire_claims(acceptance)
    _wire_completion_barrier(acceptance)
    session_id = "session-201"
    cell_id = "cell-201"
    issue_id = "ENG-201"

    _admit(acceptance, issue_id)
    assignment_id = _publish_and_acknowledge(
        acceptance,
        issue_id,
        cell_id=cell_id,
        session_id=session_id,
        instruction_id="chat-201",
    )
    claim_id = claims.open(
        project_key="demo", issue_id=issue_id, cell_id=cell_id, role="development"
    ).claim_id
    _seed_packet(
        acceptance.database,
        packet_id="packet-201",
        issue_id=issue_id,
        cell_id=cell_id,
        session_id=session_id,
        state="reserved",
    )
    _seed_started_child(
        acceptance.database, session_id=session_id, child_id="child-201"
    )

    outcome = await acceptance.submit(issue_id, sha=SHA_1)

    assert outcome.state == "merged"
    # A true same-issue obligation holds the issue short of done.
    assert acceptance.queue.get(issue_id).state is IssueState.REVIEW
    assert _assignment_state(acceptance.database, assignment_id) == "acknowledged"
    assert _claim_state(acceptance.database, claim_id) == "active"
    held = _completion_held_request(acceptance.database, issue_id, outcome.review_id)
    assert held is not None
    assert held["reason"].startswith("ownership_held:")
    assert _event_count(acceptance.database, SCOPE_REQUIRED_EVENT) == 0

    # A replay while still held is idempotent: no duplicate marker, no
    # ownership writes, no barrier event either.
    await acceptance.service.resume_settlements("demo")
    await acceptance.service.resume_settlements("demo")
    assert (
        acceptance.database.scalar(
            "SELECT COUNT(*) FROM external_effects WHERE effect_id = ?",
            (f"completion_held:{issue_id}:{outcome.review_id}",),
        )
        == 1
    )
    assert _terminal_settled_count(acceptance.database, issue_id) == 0
    assert acceptance.queue.get(issue_id).state is IssueState.REVIEW

    # The obligation resolves: the packet is accepted/returned and the
    # child completes.
    acceptance.database.execute(
        "UPDATE subagent_packets SET state = 'accepted' WHERE packet_id = ?",
        ("packet-201",),
    )
    acceptance.database.execute(
        "UPDATE lead_children SET state = 'completed' WHERE child_id = ?",
        ("child-201",),
    )

    await acceptance.service.resume_settlements("demo")

    assert acceptance.queue.get(issue_id).state is IssueState.DONE
    assert _assignment_state(acceptance.database, assignment_id) == "superseded"
    assert _claim_state(acceptance.database, claim_id) == "closed"
    assert _terminal_settled_count(acceptance.database, issue_id) == 1


# =====================================================================
# Scenario 4
# =====================================================================


@pytest.mark.asyncio
async def test_scenario4_acceptance_gate_preserves_then_retires_ownership(
    acceptance: Acceptance,
) -> None:
    claims = _wire_claims(acceptance)
    dev_session = "session-301"
    dev_cell = "cell-301-dev"
    issue_id = "ENG-301"

    _admit(acceptance, issue_id)
    assignment_id = _publish_and_acknowledge(
        acceptance,
        issue_id,
        cell_id=dev_cell,
        session_id=dev_session,
        instruction_id="chat-301",
    )
    claim_id = claims.open(
        project_key="demo", issue_id=issue_id, cell_id=dev_cell, role="development"
    ).claim_id

    acceptance.seat_cell(cell_id="cell-demo")
    acceptance.gates.require(
        issue_id, instruction_id="chat-accept-301", predicates=("operator_signoff",)
    )

    outcome = await acceptance.submit(issue_id, sha=SHA_1)

    assert outcome.state == "merged"
    assert acceptance.queue.get(issue_id).state is IssueState.POST_MERGE_ACCEPTANCE
    # The acceptance hold never even reaches the ownership finalizer
    # (it is not a DONE transition) -- the issue's own ownership rows
    # are exactly as they were before the merge.
    assert _assignment_state(acceptance.database, assignment_id) == "acknowledged"
    assert _claim_state(acceptance.database, claim_id) == "active"
    assert _terminal_settled_count(acceptance.database, issue_id) == 0

    acceptance.gates.satisfy(issue_id, evidence={"operator_signoff": "verified"})
    await acceptance.service.reconcile_acceptance("demo")

    assert acceptance.queue.get(issue_id).state is IssueState.DONE
    assert _assignment_state(acceptance.database, assignment_id) == "superseded"
    assert _claim_state(acceptance.database, claim_id) == "closed"
    assert _terminal_settled_count(acceptance.database, issue_id) == 1
    assert [t for t in acceptance.linear.targets if t == (issue_id, "Done", "operator")]


# =====================================================================
# Scenario 5
# =====================================================================


@pytest.mark.asyncio
async def test_scenario5_cas_loss_stays_consistent(
    acceptance: Acceptance,
) -> None:
    claims = _wire_claims(acceptance)
    _wire_completion_barrier(acceptance)
    session_id = "session-401"
    cell_id = "cell-401"
    issue_id = "ENG-401"

    _admit(acceptance, issue_id)
    with acceptance.database.transaction() as connection:
        published = acceptance.assignments.publish_in(
            connection,
            project_key="demo",
            issue_id=issue_id,
            cell_id=cell_id,
            session_id=session_id,
            profile_alias="max-a",
            instruction_id="chat-401",
            queue_transition="in_development->in_development",
        )
    assert published is not None
    claim = claims.open(
        project_key="demo", issue_id=issue_id, cell_id=cell_id, role="development"
    )

    # Simulate another writer winning the race between the finalizer's
    # read and its own compare-and-set: by the time
    # ``settle_issue_ownership_in`` runs (inside the merge below), the
    # assignment is already superseded and the claim already closed --
    # exactly what a genuinely concurrent writer would leave behind,
    # since every one of the finalizer's own writes is itself a
    # compare-and-set that no-ops on a lost race.
    with acceptance.database.transaction() as connection:
        assert acceptance.assignments.supersede_published_in(
            connection, published.assignment_id, session_id=session_id, reason="race"
        )
    claims.close(claim_id=claim.claim_id, reason="race")

    outcome = await acceptance.submit(issue_id, sha=SHA_1)

    assert outcome.state == "merged"
    assert acceptance.queue.get(issue_id).state is IssueState.DONE
    assert _assignment_state(acceptance.database, published.assignment_id) == (
        "superseded"
    )
    assert _claim_state(acceptance.database, claim.claim_id) == "closed"
    # Nothing left for the finalizer to retire -- an ``already_settled``
    # outcome, never a second/duplicate journal.
    assert _terminal_settled_count(acceptance.database, issue_id) == 0
    assert _event_count(acceptance.database, SCOPE_REQUIRED_EVENT) == 0


# =====================================================================
# Scenario 6
# =====================================================================


@pytest.mark.asyncio
async def test_scenario6_crash_replay_converges_without_duplication(
    acceptance: Acceptance, monkeypatch: pytest.MonkeyPatch
) -> None:
    claims = _wire_claims(acceptance)
    _wire_completion_barrier(acceptance)
    session_id = "session-501"
    cell_id = "cell-501"
    issue_id = "ENG-501"

    _admit(acceptance, issue_id)
    assignment_id = _publish_and_acknowledge(
        acceptance,
        issue_id,
        cell_id=cell_id,
        session_id=session_id,
        instruction_id="chat-501",
    )
    claim_id = claims.open(
        project_key="demo", issue_id=issue_id, cell_id=cell_id, role="development"
    ).claim_id

    original_project = acceptance.linear.project
    state = {"failed": False}

    async def flaky_project(
        target_issue_id: str, target: Any, *, effect_id: str
    ) -> object:
        if not state["failed"] and effect_id.startswith(
            f"linear:{issue_id}:after-merge:"
        ):
            state["failed"] = True
            raise RuntimeError("simulated crash right after the transaction")
        return await original_project(target_issue_id, target, effect_id=effect_id)

    monkeypatch.setattr(acceptance.linear, "project", flaky_project)

    # The fresh merge path's post-merge projection is fail-soft: the
    # simulated outage is reported and left for the next recovery
    # boundary rather than raised out of ``submit``.
    outcome = await acceptance.submit(issue_id, sha=SHA_1)
    assert outcome.state == "merged"
    assert state["failed"]

    # The durable transaction already committed: Done and ownership
    # retirement survive even though the Linear effect never landed.
    assert acceptance.queue.get(issue_id).state is IssueState.DONE
    assert _assignment_state(acceptance.database, assignment_id) == "superseded"
    assert _claim_state(acceptance.database, claim_id) == "closed"
    assert _terminal_settled_count(acceptance.database, issue_id) == 1
    assert [
        t for t in acceptance.linear.targets if t[0] == issue_id and t[1] == "Done"
    ] == []

    await acceptance.service.resume_settlements("demo")

    done_targets = [
        t for t in acceptance.linear.targets if t[0] == issue_id and t[1] == "Done"
    ]
    assert len(done_targets) == 1
    assert acceptance.queue.get(issue_id).state is IssueState.DONE
    # No duplicated ownership settlement, assignment retirement, or
    # claim close on replay.
    assert _terminal_settled_count(acceptance.database, issue_id) == 1
    assert _assignment_state(acceptance.database, assignment_id) == "superseded"
    assert _claim_state(acceptance.database, claim_id) == "closed"

    # A further replay changes nothing at all.
    await acceptance.service.resume_settlements("demo")
    assert [
        t for t in acceptance.linear.targets if t[0] == issue_id and t[1] == "Done"
    ] == done_targets
    assert _terminal_settled_count(acceptance.database, issue_id) == 1


# =====================================================================
# Scenario 7
# =====================================================================


@pytest.mark.asyncio
async def test_scenario7_lease_refusal_then_later_reclaim(
    acceptance: Acceptance,
) -> None:
    claims = _wire_claims(acceptance)
    _wire_completion_barrier(acceptance)
    session_id = "session-601"
    cell_id = "cell-601"
    issue_id = "ENG-601"

    _admit(acceptance, issue_id)
    assignment_id = _publish_and_acknowledge(
        acceptance,
        issue_id,
        cell_id=cell_id,
        session_id=session_id,
        instruction_id="chat-601",
    )
    claim_id = claims.open(
        project_key="demo", issue_id=issue_id, cell_id=cell_id, role="development"
    ).claim_id

    leases = WorktreeLeases(acceptance.database, acceptance.events)
    lease = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id=issue_id,
            repo_path="/repo/demo",
            path="/repo/demo-worktrees/eng-601",
            branch="feature/eng-601",
            remote="origin",
        )
    )
    acceptance.service.worktrees = leases
    refusing = _RefusingCustodian()
    acceptance.service.custodian = refusing

    outcome = await acceptance.submit(issue_id, sha=SHA_1)

    assert outcome.state == "merged"
    # Ownership retirement and Done are never gated on lane cleanup.
    assert acceptance.queue.get(issue_id).state is IssueState.DONE
    assert _assignment_state(acceptance.database, assignment_id) == "superseded"
    assert _claim_state(acceptance.database, claim_id) == "closed"
    assert refusing.reclaim_requested_calls == 1
    # The refused lease is left exactly as found -- active, never
    # resurrecting the retired ownership.
    assert leases.get(lease.lease_id).state == "active"

    acceptance.service.custodian = _WorkingCustodian(acceptance.database)
    record = acceptance.service._merged_review(issue_id)
    assert record is not None
    acceptance.service._settle_development_lane(record)

    assert leases.get(lease.lease_id).state == "reclaimed"
    # Ownership itself never moved again.
    assert _terminal_settled_count(acceptance.database, issue_id) == 1


# =====================================================================
# Scenario 8
# =====================================================================


@pytest.mark.asyncio
async def test_scenario8_resume_converges_live_residue_shape(
    acceptance: Acceptance,
) -> None:
    """Reproduces the exact live INFRA-325 residue shape by direct SQL --
    the current, already-fixed flow can no longer leave a merged+settled
    review stuck in ``review`` with its own live assignment/claim (the
    finalizer now always runs, via ``ReviewService._ownership_claims``'s
    fallback to a fresh collaborator when none is injected), so this
    shape is exactly the kind ``terminal_ownership.py``'s own docstring
    calls out as pre-existing durable state, not something any current
    code path produces. ONE ``resume_settlements()`` call converges it
    without any operator command, exactly as landing this fix converged
    the live ledger."""

    _wire_completion_barrier(acceptance)
    acceptance.service.worktrees = WorktreeLeases(
        acceptance.database, acceptance.events
    )
    acceptance.service.custodian = _WorkingCustodian(acceptance.database)

    issue_id = "ENG-701"
    review_id = "review:demo:evt-701"
    merge_sha = "e701701701701701701701701701701701701701"

    _seed_admitted_issue(
        acceptance.database, issue_id=issue_id, state=IssueState.REVIEW.value
    )
    # ``settled_at`` (INFRA-349's epoch cutoff) is pinned to the SAME
    # fixed clock ``acceptance.assignments`` publishes under
    # (``HARNESS_NOW``, not this module's own unrelated ``STAMP``
    # constant) -- the assignment created just below is this
    # settlement's OWN epoch residue, never a continuation published
    # after it, so its ``created_at`` must not appear later than
    # ``settled_at`` merely because two different fixed clocks disagree.
    _seed_merged_settled_review(
        acceptance.database,
        review_id=review_id,
        issue_id=issue_id,
        event_id="evt-701",
        reviewed_sha=SHA_1,
        merge_sha=merge_sha,
        stamp=HARNESS_NOW.isoformat(),
    )
    assignment_id = _publish_and_acknowledge(
        acceptance,
        issue_id,
        cell_id="cell-701",
        session_id="session-701",
        instruction_id="chat-701",
    )
    claim_id = WorkClaims(acceptance.database, events=acceptance.events).open(
        project_key="demo", issue_id=issue_id, cell_id="cell-701", role="development"
    ).claim_id
    lease = _register_lease(acceptance, issue_id)
    _seed_completion_held_marker(
        acceptance.database, issue_id=issue_id, review_id=review_id
    )

    # The exact pre-fix residue: merged and settled, but stuck in
    # review, with the issue's own live ownership rows and a durable
    # ``scope_required`` hold marker already recorded.
    assert acceptance.queue.get(issue_id).state is IssueState.REVIEW
    assert _assignment_state(acceptance.database, assignment_id) == "acknowledged"
    assert _claim_state(acceptance.database, claim_id) == "active"
    held = _completion_held_request(acceptance.database, issue_id, review_id)
    assert held is not None
    assert held["result"] == "scope_required"
    assert _terminal_settled_count(acceptance.database, issue_id) == 0

    await acceptance.service.resume_settlements("demo")

    assert acceptance.queue.get(issue_id).state is IssueState.DONE
    assert _assignment_state(acceptance.database, assignment_id) == "superseded"
    assert _claim_state(acceptance.database, claim_id) == "closed"
    assert _terminal_settled_count(acceptance.database, issue_id) == 1
    done_targets = [
        t for t in acceptance.linear.targets if t[0] == issue_id and t[1] == "Done"
    ]
    assert len(done_targets) == 1
    leases: WorktreeLeases = acceptance.service.worktrees
    assert leases.get(lease.lease_id).state == "reclaimed"

    # A second pass changes nothing.
    await acceptance.service.resume_settlements("demo")
    assert _terminal_settled_count(acceptance.database, issue_id) == 1
    assert [
        t for t in acceptance.linear.targets if t[0] == issue_id and t[1] == "Done"
    ] == done_targets


# =====================================================================
# Scenario 9
# =====================================================================


async def _seed_legacy_done_issue(
    acceptance: Acceptance,
    issue_id: str,
    sha: str,
    *,
    with_lease: bool,
) -> tuple[str, str, Any]:
    """Drive one issue to a genuine done, THEN rewind exactly the
    columns the current (already-fixed) flow can no longer leave
    behind: a republished, unacknowledged-again live packet and an
    unreleased replay hold -- the residue every pre-fix Done issue
    (INFRA-301/303/312/314/316/317/318) carries. The review and
    settlement rows are real, produced by the real flow; only the
    ownership residue is rewound by direct SQL, since the fixed flow
    cannot otherwise produce a Done issue with a live packet."""

    session_id = f"session-{issue_id.lower()}"
    cell_id = f"cell-{issue_id.lower()}"
    claims = _wire_claims(acceptance)
    _admit(acceptance, issue_id)
    assignment_id = _publish_and_acknowledge(
        acceptance,
        issue_id,
        cell_id=cell_id,
        session_id=session_id,
        instruction_id=f"chat-{issue_id}",
    )
    claim = claims.open(
        project_key="demo", issue_id=issue_id, cell_id=cell_id, role="development"
    )

    outcome = await acceptance.submit(issue_id, sha=sha)
    _resolve_ci(acceptance, outcome.merge_sha)
    assert outcome.state == "merged"
    assert acceptance.queue.get(issue_id).state is IssueState.DONE
    assert _assignment_state(acceptance.database, assignment_id) == "superseded"
    assert _claim_state(acceptance.database, claim.claim_id) == "closed"

    acceptance.database.execute(
        "UPDATE lead_assignments SET state = 'published', acknowledged_at = NULL, "
        "updated_at = ? WHERE assignment_id = ?",
        (STAMP, assignment_id),
    )
    _seed_replay_hold(
        acceptance.database,
        assignment_id=assignment_id,
        issue_id=issue_id,
        session_id=session_id,
    )

    lease = _register_lease(acceptance, issue_id) if with_lease else None
    return assignment_id, claim.claim_id, lease


@pytest.mark.asyncio
async def test_scenario9_legacy_residue_settles_and_refusals_hold(
    acceptance: Acceptance,
) -> None:
    _wire_completion_barrier(acceptance)
    acceptance.service.worktrees = WorktreeLeases(
        acceptance.database, acceptance.events
    )
    custodian = _WorkingCustodian(acceptance.database)
    acceptance.service.custodian = custodian

    # Three legacy Done issues (mirroring INFRA-301/303/312/314/316/
    # 317/318's shape), two of them with residual fable-written leases.
    legacy = ["ENG-801", "ENG-802", "ENG-803"]
    legacy_shas = [SHA_1, SHA_2, SHA_3]
    legacy_rows: dict[str, tuple[str, str, Any]] = {}
    for issue_id, sha, with_lease in zip(
        legacy, legacy_shas, (True, True, False), strict=True
    ):
        legacy_rows[issue_id] = await _seed_legacy_done_issue(
            acceptance, issue_id, sha, with_lease=with_lease
        )

    # Refusal 1: a nonterminal issue is never selected at all --
    # ``terminal_residue_issues`` requires ``admitted_issues.state =
    # 'done'``.
    nonterminal_issue = "ENG-810"
    _seed_admitted_issue(
        acceptance.database,
        issue_id=nonterminal_issue,
        state=IssueState.IN_DEVELOPMENT.value,
    )
    nonterminal_assignment_id = "assignment-nonterminal"
    acceptance.database.execute(
        "INSERT INTO lead_assignments("
        "assignment_id, schema_version, project_key, issue_id, cell_id, "
        "session_id, profile_alias, instruction_id, queue_transition, "
        "state, created_at, updated_at"
        ") VALUES (?, 1, 'demo', ?, 'cell-810', 'session-810', 'max-a', "
        "'chat-810', 'x', 'published', ?, ?)",
        (nonterminal_assignment_id, nonterminal_issue, STAMP, STAMP),
    )
    _seed_replay_hold(
        acceptance.database,
        assignment_id=nonterminal_assignment_id,
        issue_id=nonterminal_issue,
        session_id="session-810",
    )

    # Refusal 2: an open claim on an otherwise-eligible Done issue.
    open_claim_issue = "ENG-811"
    open_claim_assignment_id, open_claim_id, _ = await _seed_legacy_done_issue(
        acceptance, open_claim_issue, SHA_4, with_lease=False
    )
    acceptance.database.execute(
        "UPDATE work_claims SET state = 'active', closed_at = NULL, "
        "closed_reason = NULL WHERE claim_id = ?",
        (open_claim_id,),
    )

    # Refusal 3: an active same-issue packet.
    active_packet_issue = "ENG-812"
    active_packet_assignment_id, active_packet_claim_id, _ = (
        await _seed_legacy_done_issue(
            acceptance, active_packet_issue, SHA_5, with_lease=False
        )
    )
    _seed_packet(
        acceptance.database,
        packet_id="packet-812",
        issue_id=active_packet_issue,
        cell_id="cell-812-fresh",
        session_id="session-812-fresh",
        state="reserved",
    )

    # Refusal 4: an ambiguous epoch -- a fresh, nonterminal review has
    # already reopened this same issue on a DIFFERENT session, even
    # though the OLD merge's legacy residue is otherwise eligible.
    ambiguous_issue = "ENG-813"
    ambiguous_assignment_id, ambiguous_claim_id, _ = await _seed_legacy_done_issue(
        acceptance, ambiguous_issue, SHA_6, with_lease=False
    )
    acceptance.database.execute(
        "INSERT INTO reviews("
        "review_id, project_key, issue_id, event_id, repository, branch, "
        "pr_number, reviewed_sha, state, merge_sha, reason, projection_json, "
        "created_at, updated_at"
        ") VALUES (?, 'demo', ?, 'evt-ambiguous', 'j-paterson/demo', "
        "'feature/ambiguous', 99, ?, 'approved', NULL, NULL, NULL, ?, ?)",
        ("review:demo:evt-ambiguous", ambiguous_issue, SHA_7, STAMP, STAMP),
    )
    acceptance.database.execute(
        "INSERT INTO lead_assignments("
        "assignment_id, schema_version, project_key, issue_id, cell_id, "
        "session_id, profile_alias, instruction_id, queue_transition, "
        "state, created_at, updated_at"
        ") VALUES ('assignment-ambiguous-epoch', 1, 'demo', ?, "
        "'cell-813-fresh', 'session-813-fresh', 'max-a', 'chat-813-fresh', "
        "'x', 'acknowledged', ?, ?)",
        (ambiguous_issue, STAMP, STAMP),
    )

    touched = await acceptance.service.reconcile_terminal_ownership("demo")

    assert set(touched) == set(legacy)
    for issue_id in legacy:
        assignment_id, claim_id, lease = legacy_rows[issue_id]
        assert _assignment_state(acceptance.database, assignment_id) == "superseded"
        assert _hold_released(acceptance.database, assignment_id)
        assert _claim_state(acceptance.database, claim_id) == "closed"
        # One event from ``_seed_legacy_done_issue``'s own real merge,
        # plus exactly one more from THIS convergence pass retiring the
        # rewound legacy residue -- never more.
        assert _terminal_settled_count(acceptance.database, issue_id) == 2
        if lease is not None:
            assert acceptance.service.worktrees.get(lease.lease_id).state == (
                "reclaimed"
            )

    # Every refusal left EXACTLY as found -- zero ADDITIONAL writes past
    # each one's own original real merge (``nonterminal_issue`` never
    # went through one at all, so its baseline is zero).
    assert _assignment_state(acceptance.database, nonterminal_assignment_id) == (
        "published"
    )
    assert not _hold_released(acceptance.database, nonterminal_assignment_id)
    assert _terminal_settled_count(acceptance.database, nonterminal_issue) == 0

    assert _assignment_state(acceptance.database, open_claim_assignment_id) == (
        "published"
    )
    assert not _hold_released(acceptance.database, open_claim_assignment_id)
    assert _claim_state(acceptance.database, open_claim_id) == "active"
    assert _terminal_settled_count(acceptance.database, open_claim_issue) == 1

    assert _assignment_state(acceptance.database, active_packet_assignment_id) == (
        "published"
    )
    assert not _hold_released(acceptance.database, active_packet_assignment_id)
    assert _claim_state(acceptance.database, active_packet_claim_id) == "closed"
    assert _terminal_settled_count(acceptance.database, active_packet_issue) == 1

    assert _assignment_state(acceptance.database, ambiguous_assignment_id) == (
        "published"
    )
    assert not _hold_released(acceptance.database, ambiguous_assignment_id)
    assert _claim_state(acceptance.database, ambiguous_claim_id) == "closed"
    assert _terminal_settled_count(acceptance.database, ambiguous_issue) == 1

    # A rerun over the already-converged legacy issues is a no-op, and
    # the refusals are still left exactly as found.
    rerun_touched = await acceptance.service.reconcile_terminal_ownership("demo")
    assert rerun_touched == ()
    for issue_id in legacy:
        assert _terminal_settled_count(acceptance.database, issue_id) == 2


# =====================================================================
# Scenario 9c -- Sol review of candidate bbea5c1 (correction 69e54e2a,
# packet 1, Critical): the exact production shape a delayed
# ``reconcile_terminal_ownership`` sweep must never settle through -- a
# legacy Done issue whose OWN retiring residue is otherwise eligible,
# but an unrelated active development claim on a DIFFERENT cell,
# opened strictly AFTER settlement and named by no assignment at all,
# cannot be associated BY IDENTITY to any live assignment.
# =====================================================================


@pytest.mark.asyncio
async def test_scenario9c_legacy_residue_holds_on_unassociated_development_claim(
    acceptance: Acceptance,
) -> None:
    """Drives Sol's exact reproduction through ``ReviewService.
    reconcile_terminal_ownership`` itself, not just the library
    function: a done issue's OWN retiring assignment/hold residue
    (``cell-820-retiring``) is otherwise the ordinary legacy-residue
    shape ``test_scenario9_legacy_residue_settles_and_refusals_hold``
    proves settles cleanly, but an UNRELATED active development claim
    on ``cell-820-other`` -- no ``lead_assignments`` row for the issue
    names it by ``work_claim_id``, and none shares its ``cell_id`` --
    opened strictly AFTER ``settled_at``. Before this correction,
    ``close_claims=False``'s bare-timestamp fallback let this settle
    silently; now the whole settlement holds ``legacy_claim_
    unassociated`` with zero writes, so the sweep must report the issue
    NOT touched, leave the retiring assignment/hold exactly as found,
    and -- critically -- never reclaim the issue's residual development
    lane through the custodian chain, since ownership was never
    actually settled."""

    acceptance.service.worktrees = WorktreeLeases(
        acceptance.database, acceptance.events
    )
    custodian = _WorkingCustodian(acceptance.database)
    acceptance.service.custodian = custodian

    issue_id = "ENG-820"
    _seed_admitted_issue(
        acceptance.database, issue_id=issue_id, state=IssueState.DONE.value
    )
    _seed_merged_settled_review(
        acceptance.database,
        review_id="review-820",
        issue_id=issue_id,
        event_id="evt-820",
        reviewed_sha=SHA_9,
        merge_sha=SHA_9,
    )
    retiring_assignment_id = "assignment-820-retiring"
    acceptance.database.execute(
        "INSERT INTO lead_assignments("
        "assignment_id, schema_version, project_key, issue_id, cell_id, "
        "session_id, profile_alias, instruction_id, queue_transition, "
        "state, created_at, updated_at"
        ") VALUES (?, 1, 'demo', ?, 'cell-820-retiring', 'session-820', "
        "'max-a', 'chat-820', 'x', 'published', ?, ?)",
        (retiring_assignment_id, issue_id, STAMP, STAMP),
    )
    _seed_replay_hold(
        acceptance.database,
        assignment_id=retiring_assignment_id,
        issue_id=issue_id,
        session_id="session-820",
    )
    # The unassociated legacy claim: a DIFFERENT cell, no assignment row
    # names it, opened strictly AFTER settlement -- Sol's exact
    # reproduction shape.
    unassociated_claim_id = "claim-820-unassociated"
    after_settlement = "2026-01-02T00:00:00+00:00"
    acceptance.database.execute(
        "INSERT INTO work_claims("
        "claim_id, project_key, issue_id, cell_id, role, child_lane, "
        "state, opened_at, updated_at"
        ") VALUES (?, 'demo', ?, 'cell-820-other', 'development', '', "
        "'active', ?, ?)",
        (unassociated_claim_id, issue_id, after_settlement, after_settlement),
    )
    lease = _register_lease(acceptance, issue_id)

    touched = await acceptance.service.reconcile_terminal_ownership("demo")

    assert issue_id not in touched
    assert _assignment_state(acceptance.database, retiring_assignment_id) == (
        "published"
    )
    assert not _hold_released(acceptance.database, retiring_assignment_id)
    assert _claim_state(acceptance.database, unassociated_claim_id) == "active"
    assert _terminal_settled_count(acceptance.database, issue_id) == 0
    # The residual development lane is never reclaimed: ownership was
    # never actually settled, so the custodian chain must never run.
    assert acceptance.service.worktrees.get(lease.lease_id).state == "active"

    # A rerun is exactly as stable -- the hold is durable, not a
    # one-shot refusal that happens to settle on replay.
    rerun_touched = await acceptance.service.reconcile_terminal_ownership("demo")
    assert issue_id not in rerun_touched
    assert acceptance.service.worktrees.get(lease.lease_id).state == "active"
    assert _terminal_settled_count(acceptance.database, issue_id) == 0


# =====================================================================
# Scenario 9b -- Sol correction 508046b3 packet C01: a settled
# settlement that CONTRADICTS its own review must fail closed, never
# retire ownership, and never let Done ever be reached.
# =====================================================================


@pytest.mark.asyncio
async def test_contradictory_settlement_holds_ownership_and_blocks_done(
    acceptance: Acceptance,
) -> None:
    """A ``merge_settlements`` row bound to this review (``settlement_id
    = review_id``) in state ``settled`` whose ``merge_sha`` does NOT
    match the review's own -- the shape ``terminal_ownership.py``'s own
    docstring calls out as pre-existing durable state (a corrupted
    settlement row), never something the current, correct settlement
    path produces. ``_reconstruct_missing_after_merge_intents`` (rides
    every ``resume_settlements()`` pass, independent of
    ``projection_drift_issues``) is the FIRST composition point that
    ever reaches this review -- no after-merge effect and no
    ``completion_held`` marker exist yet -- and the finalizer must fail
    CLOSED on it exactly as it holds on any other genuine obligation:
    zero mutation to the issue's own claim/assignment/hold, plus a
    durable ``completion_held`` marker (``ownership_held:
    contradictory_settlement:<id>``) so the ordinary hold-convergence
    pass keeps re-checking it -- and keeps holding, forever, since a
    corrupted settlement never self-heals."""

    _wire_completion_barrier(acceptance)
    acceptance.service.worktrees = WorktreeLeases(
        acceptance.database, acceptance.events
    )
    acceptance.service.custodian = _WorkingCustodian(acceptance.database)

    issue_id = "ENG-750"
    review_id = "review:demo:evt-750"
    merge_sha = "f750750750750750750750750750750750750750"
    contradictory_merge_sha = "9750750750750750750750750750750750750750"

    _seed_admitted_issue(
        acceptance.database, issue_id=issue_id, state=IssueState.REVIEW.value
    )
    _seed_merged_settled_review(
        acceptance.database,
        review_id=review_id,
        issue_id=issue_id,
        event_id="evt-750",
        reviewed_sha=SHA_1,
        merge_sha=merge_sha,
        settlement_merge_sha=contradictory_merge_sha,
    )
    assignment_id = _publish_and_acknowledge(
        acceptance,
        issue_id,
        cell_id="cell-750",
        session_id="session-750",
        instruction_id="chat-750",
    )
    _seed_replay_hold(
        acceptance.database,
        assignment_id=assignment_id,
        issue_id=issue_id,
        session_id="session-750",
    )
    claim_id = WorkClaims(acceptance.database, events=acceptance.events).open(
        project_key="demo", issue_id=issue_id, cell_id="cell-750", role="development"
    ).claim_id

    assert _completion_held_request(acceptance.database, issue_id, review_id) is None

    await acceptance.service.resume_settlements("demo")

    # Nonterminal, ownership fully intact -- ZERO mutation.
    assert acceptance.queue.get(issue_id).state is IssueState.REVIEW
    assert _assignment_state(acceptance.database, assignment_id) == "acknowledged"
    assert _claim_state(acceptance.database, claim_id) == "active"
    assert not _hold_released(acceptance.database, assignment_id)
    assert _terminal_settled_count(acceptance.database, issue_id) == 0

    held = _completion_held_request(acceptance.database, issue_id, review_id)
    assert held is not None
    assert held["reason"].startswith("ownership_held:contradictory_settlement")

    # Every further pass changes nothing -- the corruption never heals,
    # so the marker is never resolved and ownership is never retired.
    await acceptance.service.resume_settlements("demo")
    await acceptance.service.resume_settlements("demo")
    assert acceptance.queue.get(issue_id).state is IssueState.REVIEW
    assert _assignment_state(acceptance.database, assignment_id) == "acknowledged"
    assert _claim_state(acceptance.database, claim_id) == "active"
    assert not _hold_released(acceptance.database, assignment_id)
    assert _terminal_settled_count(acceptance.database, issue_id) == 0
    assert (
        acceptance.database.scalar(
            "SELECT COUNT(*) FROM external_effects WHERE effect_id = ?",
            (f"completion_held:{issue_id}:{review_id}",),
        )
        == 1
    )
    held_again = _completion_held_request(acceptance.database, issue_id, review_id)
    assert held_again is not None
    assert held_again["reason"].startswith("ownership_held:contradictory_settlement")


# =====================================================================
# Scenario 11 -- Sol correction 8e5d1413: the REAL child-start hook and
# a real packet reservation bind through the evidenced invocation
# table, never a ``child_id`` == ``tool_use_id`` equality.
# =====================================================================


@pytest.mark.asyncio
async def test_scenario11_real_child_start_hook_binds_invocation_and_converges(
    acceptance: Acceptance,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Drives the REAL producer path this correction fixes end to end:
    a synthetic lead transcript carrying a launch record is fed through
    the actual child-start hook entry point
    (``tests.test_lead_children.run_child_event``, exactly as
    ``test_launch_result_transcript_binds_invocation_at_child_start``
    does), and a packet is reserved through the real
    ``SubagentPackets.reserve`` API with a DISTINCT ``tool_use_id`` from
    the hook's own ``agent_id`` -- never the same string. The merge flow
    then proves the issue holds on exactly this evidenced binding
    (``ownership_held:owned_child:agent-1``) and converges once the
    child completes (again through the real stop hook) and the packet
    is accepted."""

    claims = _wire_claims(acceptance)
    _wire_completion_barrier(acceptance)

    session_id = "session-322"
    cell_id = "cell-322"
    issue_id = "ENG-322"
    agent_id = "agent-1"
    tool_use_id = "toolu_123"

    acceptance.seat_cell(cell_id=cell_id, session_id=session_id)
    _admit(acceptance, issue_id)
    assignment_id = _publish_and_acknowledge(
        acceptance,
        issue_id,
        cell_id=cell_id,
        session_id=session_id,
        instruction_id="chat-322",
    )
    claim_id = claims.open(
        project_key="demo", issue_id=issue_id, cell_id=cell_id, role="development"
    ).claim_id

    packets = SubagentPackets(acceptance.database, events=acceptance.events)
    packet = packets.create(
        issue_id=issue_id,
        project_key="demo",
        cell_id=cell_id,
        session_id=session_id,
        generation=1,
        model_tier="sonnet",
        effort="medium",
        allowed_files=["file.py"],
        worktree=str(tmp_path),
        red_test="pytest -q",
        verification=[],
        invariants="none",
        resource_note="low",
    )

    # The REAL child-start hook: a synthetic transcript carrying the
    # exact real-producer shape (a top-level ``toolUseResult.agentId``
    # alongside the launching ``tool_result`` block's own
    # ``tool_use_id``), fed through the actual CLI entry point.
    transcript = tmp_path / "lead.jsonl"
    _write_transcript(transcript, [_launch_result_line(agent_id, tool_use_id)])
    start_payload = {
        "session_id": session_id,
        "agent_id": agent_id,
        "transcript_path": str(transcript),
    }
    assert run_child_event(tmp_path, monkeypatch, start_payload, completed=False) == 0

    assert (
        acceptance.database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = ?",
            (session_id, agent_id),
        )
        == "started"
    )
    assert (
        acceptance.database.scalar(
            "SELECT tool_use_id FROM lead_child_invocations "
            "WHERE session_id = ? AND child_id = ?",
            (session_id, agent_id),
        )
        == tool_use_id
    )

    # A real packet reservation, under a DISTINCT tool_use_id from the
    # hook's own agent_id -- the whole point of Sol 8e5d1413.
    packets.reserve(packet.packet_id, session_id=session_id, tool_use_id=tool_use_id)

    outcome = await acceptance.submit(issue_id, sha=SHA_10)

    assert outcome.state == "merged"
    # The evidenced binding holds the issue short of done -- through
    # this issue's OWN inventory/finalizer, never a raw id equality.
    assert acceptance.queue.get(issue_id).state is IssueState.REVIEW
    assert _assignment_state(acceptance.database, assignment_id) == "acknowledged"
    assert _claim_state(acceptance.database, claim_id) == "active"
    held = _completion_held_request(acceptance.database, issue_id, outcome.review_id)
    assert held is not None
    assert held["reason"] == f"ownership_held:{OWNED_CHILD}:{agent_id}"

    # The obligation resolves: the REAL stop hook completes the child
    # (converging any invocation binding one more time, per Sol
    # 8e5d1413's stop-side convergence), and the packet is accepted.
    stop_payload = {
        "session_id": session_id,
        "agent_id": agent_id,
        "transcript_path": str(transcript),
    }
    assert run_child_event(tmp_path, monkeypatch, stop_payload, completed=True) == 0
    assert (
        acceptance.database.scalar(
            "SELECT state FROM lead_children WHERE session_id = ? "
            "AND child_id = ?",
            (session_id, agent_id),
        )
        == "completed"
    )
    acceptance.database.execute(
        "UPDATE subagent_packets SET state = 'accepted' WHERE packet_id = ?",
        (packet.packet_id,),
    )

    await acceptance.service.resume_settlements("demo")

    assert acceptance.queue.get(issue_id).state is IssueState.DONE
    assert _assignment_state(acceptance.database, assignment_id) == "superseded"
    assert _claim_state(acceptance.database, claim_id) == "closed"
    assert _terminal_settled_count(acceptance.database, issue_id) == 1


# =====================================================================
# Scenario 10 -- status invariant
# =====================================================================

# Not written here: ``tests/test_cli.py`` already carries this exact
# INFRA-322 item 9 coverage --
# ``test_queue_list_reports_projection_drift_for_a_settled_merge_stuck_in_review``,
# ``test_queue_list_omits_projection_drift_suffix_when_nothing_has_drifted``,
# and ``test_status_json_lists_projection_drift_for_a_settled_merge_stuck_in_review``
# -- against the same CLI harness this file does not own, so it is
# skipped here rather than duplicated.
