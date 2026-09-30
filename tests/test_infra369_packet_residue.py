"""INFRA-369: obsolete terminal packet residue settles through the
ordinary lifecycle reconciliation.

Every case drives a production completion boundary --
``ReviewService.reconcile_terminal_ownership`` (the daemon tick /
``resume_settlements`` sweep), the fresh merge path through
``Acceptance.submit``, or the canonical finalizer
``settle_issue_ownership_in`` inside ``Database.transaction`` exactly as
those callers compose it -- over a real migrated database. Reviews,
settlements and merge shas come from genuine merges driven through the
``Acceptance`` harness; only the pre-fix residue (a live assignment and
a stale ``returned`` packet on an already-Done issue) is rewound by
direct SQL, since the fixed flow can no longer leave it behind.

Case map (Linear INFRA-369):

    (a) test_incident_stale_returned_packet_settles_then_unrelated_review_settles
    (b) test_replay_restart_and_second_reconciler_produce_one_effect
    (c) test_active_invocation_is_refused_with_next_action_and_zero_writes
    (d) test_unrepresented_result_is_refused_with_next_action_and_zero_writes
    (e) test_concurrent_reconciliation_has_exactly_one_winner

Critique round (A1-A3):

    test_cross_project_residue_holds_and_names_reject_packet
    test_permanently_held_issue_is_not_reselected_by_the_sweep
    test_packet_returned_after_review_submission_holds
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.completion_barrier import SCOPE_REQUIRED_EVENT
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_assignments import LeadAssignments
from hermes_orchestrator.subagent_packets import SubagentPackets
from hermes_orchestrator.terminal_ownership import (
    NONTERMINAL_PACKET,
    OBSOLETE_PACKET_DISPOSITION,
    TERMINAL_SETTLED_EVENT,
    OwnershipSettlement,
    settle_issue_ownership_in,
    terminal_residue_issues,
)
from hermes_orchestrator.work_claims import WorkClaims
from tests.integration.test_codex_merge_acceptance import NOW as HARNESS_NOW
from tests.integration.test_codex_merge_acceptance import Acceptance
from tests.test_completion_barrier import _admit, _event_count, _wire_completion_barrier
from tests.test_terminal_ownership_flow import (
    _assignment_state,
    _claim_state,
    _completion_held_request,
    _publish_and_acknowledge,
    _resolve_ci,
    _seed_packet,
    _terminal_settled_count,
    _wire_claims,
)

#: Returned strictly BEFORE every harness settlement (``HARNESS_NOW``).
BEFORE_SETTLEMENT = "2026-08-20T09:30:00+00:00"
#: Returned strictly AFTER every harness settlement.
AFTER_SETTLEMENT = "2026-09-02T10:00:00+00:00"

SHA_A = "a369a1".ljust(40, "1")
SHA_B = "b369b2".ljust(40, "2")
SHA_C = "c369c3".ljust(40, "3")
SHA_D = "d369d4".ljust(40, "4")
SHA_E = "e369e5".ljust(40, "5")
SHA_F = "f369f6".ljust(40, "6")
SHA_G = "0369a7".ljust(40, "7")
SHA_H = "1369b8".ljust(40, "8")
SHA_I = "2369c9".ljust(40, "9")
SHA_J = "3369d0".ljust(40, "0")

#: A project the harness never settles under -- the live incident's
#: ``pr2`` packets against ``pr2-reboot`` reviews and settlements.
FOREIGN_PROJECT = "demo-legacy"

REJECTED_EVENT = "subagent_packet.rejected"


@pytest.fixture
def acceptance(tmp_path: Path) -> Iterator[Acceptance]:
    harness = Acceptance(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


# --- fixtures ---------------------------------------------------------


def _seed_returned_packet(
    database: Any,
    *,
    packet_id: str,
    issue_id: str,
    project_key: str = "demo",
    returned_blobs_json: str | None = "{}",
    returned_at: str = BEFORE_SETTLEMENT,
    state: str = "returned",
    tool_use_id: str | None = None,
) -> None:
    """A schema-shaped packet as ``SubagentPackets`` leaves it after a
    real reserve/settle: bound invocation, measured reserve snapshot,
    measured return snapshot, ``updated_at`` = the return stamp."""

    _seed_packet(
        database,
        packet_id=packet_id,
        issue_id=issue_id,
        cell_id=f"cell-{issue_id.lower()}",
        session_id=f"session-{issue_id.lower()}",
        state=state,
        project_key=project_key,
        stamp="2026-08-20T09:00:00+00:00",
    )
    database.execute(
        "UPDATE subagent_packets SET tool_use_id = ?, allowed_files_json = ?, "
        "reserved_blobs_json = ?, returned_blobs_json = ?, updated_at = ? "
        "WHERE packet_id = ?",
        (
            tool_use_id or f"toolu_{packet_id}",
            json.dumps(["src/app.py", "tests/test_app.py"]),
            json.dumps({"src/app.py": "0" * 64, "tests/test_app.py": "absent"}),
            None if state == "reserved" else returned_blobs_json,
            returned_at,
            packet_id,
        ),
    )


async def _done_issue_with_stale_assignment(
    acceptance: Acceptance, issue_id: str, sha: str
) -> tuple[str, str, str, str]:
    """A genuine merge to Done, then rewind exactly the live residue the
    incident carried: the settled epoch's assignment acknowledged again
    (its claim stays closed). Returns (assignment, claim, review, merge_sha).
    """

    claims = _wire_claims(acceptance)
    _admit(acceptance, issue_id)
    cell_id = f"cell-{issue_id.lower()}"
    assignment_id = _publish_and_acknowledge(
        acceptance,
        issue_id,
        cell_id=cell_id,
        session_id=f"session-{issue_id.lower()}",
        instruction_id=f"chat-{issue_id}",
    )
    claim = claims.open(
        project_key="demo", issue_id=issue_id, cell_id=cell_id, role="development"
    )
    outcome = await acceptance.submit(issue_id, sha=sha)
    _resolve_ci(acceptance, outcome.merge_sha)
    assert outcome.state == "merged"
    assert acceptance.queue.get(issue_id).state is IssueState.DONE
    acceptance.database.execute(
        "UPDATE lead_assignments SET state = 'acknowledged' WHERE assignment_id = ?",
        (assignment_id,),
    )
    assert _claim_state(acceptance.database, claim.claim_id) == "closed"
    return assignment_id, claim.claim_id, outcome.review_id, outcome.merge_sha


def _packet_row(database: Any, packet_id: str) -> dict[str, Any]:
    row = database.execute(
        "SELECT * FROM subagent_packets WHERE packet_id = ?", (packet_id,)
    ).fetchone()
    assert row is not None
    return dict(row)


def _rejected_events(database: Any, packet_id: str) -> list[dict[str, Any]]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? "
        "AND aggregate_id = ? ORDER BY sequence ASC",
        (REJECTED_EVENT, packet_id),
    ).fetchall()
    return [json.loads(str(row["payload_json"])) for row in rows]


def _terminal_settled_payloads(database: Any, issue_id: str) -> list[dict[str, Any]]:
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? "
        "AND aggregate_id = ? ORDER BY sequence ASC",
        (TERMINAL_SETTLED_EVENT, issue_id),
    ).fetchall()
    return [json.loads(str(row["payload_json"])) for row in rows]


_SNAPSHOT_TABLES = (
    "subagent_packets",
    "lead_assignments",
    "work_claims",
    "assignment_replay_holds",
    "external_effects",
    "admitted_issues",
    "worktree_leases",
)


def _ledger_snapshot(database: Any) -> dict[str, Any]:
    """Every durable row the finalizer or its sweep could write."""

    snapshot: dict[str, Any] = {
        "events": database.scalar("SELECT COUNT(*) FROM events")
    }
    for table in _SNAPSHOT_TABLES:
        rows = database.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
        snapshot[table] = [tuple(row) for row in rows]
    return snapshot


def _settle_in(
    database: Database, *, issue_id: str, review_id: str
) -> OwnershipSettlement:
    """The finalizer exactly as ``reconcile_terminal_ownership`` composes it."""

    events = EventStore(database)
    with database.transaction() as connection:
        return settle_issue_ownership_in(
            connection,
            events=events,
            assignments=LeadAssignments(database, events=events),
            claims=WorkClaims(database, events=events),
            project_key="demo",
            issue_id=issue_id,
            review_id=review_id,
            now=HARNESS_NOW,
            close_claims=False,
        )


# =====================================================================
# (a) The incident
# =====================================================================


@pytest.mark.asyncio
async def test_incident_stale_returned_packet_settles_then_unrelated_review_settles(
    acceptance: Acceptance,
) -> None:
    """1ALL-2704's exact shape: Done, merged + settled review, closed
    claim, live acknowledged assignment, and a stale ``returned`` packet
    whose measured result is ``{}``. Before INFRA-369 the sweep held
    ``nonterminal_packet`` forever and only a manual ``reject_packet``
    released it; then 1ALL-3283 merged with its own such packet and was
    held ``scope_required``."""

    _wire_completion_barrier(acceptance)
    issue_a = "ENG-3691"
    packet_a = "pkt-3691-stale"
    assignment_a, claim_a, review_a, merge_a = await _done_issue_with_stale_assignment(
        acceptance, issue_a, SHA_A
    )
    _seed_returned_packet(acceptance.database, packet_id=packet_a, issue_id=issue_a)
    before = _packet_row(acceptance.database, packet_a)
    baseline_settled = _terminal_settled_count(acceptance.database, issue_a)

    assert issue_a in terminal_residue_issues(acceptance.database, project_key="demo")

    touched = await acceptance.service.reconcile_terminal_ownership("demo")

    assert touched == (issue_a,)
    after = _packet_row(acceptance.database, packet_a)
    assert after["state"] == "rejected"
    # Evidence and linkage preserved: only state/updated_at moved.
    for column, value in before.items():
        if column not in ("state", "updated_at"):
            assert after[column] == value, column
    assert _rejected_events(acceptance.database, packet_a) == [
        {
            "reason": f"terminal:merged:{review_a}",
            "disposition": OBSOLETE_PACKET_DISPOSITION,
            "review_id": review_a,
            "merge_sha": merge_a,
            "prior_state": "returned",
            "measured_files": 0,
        }
    ]
    assert _assignment_state(acceptance.database, assignment_a) == "superseded"
    assert _claim_state(acceptance.database, claim_a) == "closed"
    assert _terminal_settled_count(acceptance.database, issue_a) == baseline_settled + 1
    last = _terminal_settled_payloads(acceptance.database, issue_a)[-1]
    assert last["rejected_packets"] == [packet_a]
    assert last["retired_assignments"] == [assignment_a]
    assert last["review_id"] == review_a and last["merge_sha"] == merge_a
    assert acceptance.queue.get(issue_a).state is IssueState.DONE

    # The unrelated review (1ALL-3283's shape): its own obsolete packet
    # no longer holds its fresh merge short of Done.
    issue_b = "ENG-3692"
    packet_b = "pkt-3692-stale"
    claims = _wire_claims(acceptance)
    _admit(acceptance, issue_b)
    assignment_b = _publish_and_acknowledge(
        acceptance,
        issue_b,
        cell_id="cell-eng-3692",
        session_id="session-eng-3692",
        instruction_id="chat-3692",
    )
    claim_b = claims.open(
        project_key="demo",
        issue_id=issue_b,
        cell_id="cell-eng-3692",
        role="development",
    ).claim_id
    _seed_returned_packet(acceptance.database, packet_id=packet_b, issue_id=issue_b)

    outcome_b = await acceptance.submit(issue_b, sha=SHA_B, pr_number=15)

    assert outcome_b.state == "merged"
    assert outcome_b.review_id != review_a and outcome_b.merge_sha != merge_a
    assert acceptance.queue.get(issue_b).state is IssueState.DONE
    assert (
        _completion_held_request(acceptance.database, issue_b, outcome_b.review_id)
        is None
    )
    assert _event_count(acceptance.database, SCOPE_REQUIRED_EVENT) == 0
    assert _packet_row(acceptance.database, packet_b)["state"] == "rejected"
    (event_b,) = _rejected_events(acceptance.database, packet_b)
    assert event_b["review_id"] == outcome_b.review_id
    assert event_b["merge_sha"] == outcome_b.merge_sha
    assert _assignment_state(acceptance.database, assignment_b) == "superseded"
    assert _claim_state(acceptance.database, claim_b) == "closed"
    # Issue A is untouched by B's settlement.
    assert len(_rejected_events(acceptance.database, packet_a)) == 1


# =====================================================================
# (b) Replay / restart / second reconciler
# =====================================================================


@pytest.mark.asyncio
async def test_replay_restart_and_second_reconciler_produce_one_effect(
    acceptance: Acceptance, tmp_path: Path
) -> None:
    issue_id = "ENG-3693"
    packet_id = "pkt-3693-stale"
    _, _, review_id, _ = await _done_issue_with_stale_assignment(
        acceptance, issue_id, SHA_C
    )
    _seed_returned_packet(acceptance.database, packet_id=packet_id, issue_id=issue_id)
    baseline_settled = _terminal_settled_count(acceptance.database, issue_id)

    assert await acceptance.service.reconcile_terminal_ownership("demo") == (issue_id,)
    converged = _ledger_snapshot(acceptance.database)

    # Replay on the same service, the full recovery boundary, and a
    # second reconciler on its own connection (a restarted daemon).
    assert await acceptance.service.reconcile_terminal_ownership("demo") == ()
    await acceptance.service.resume_settlements("demo")
    second = Database.open(tmp_path / "state.db")
    try:
        replay = _settle_in(second, issue_id=issue_id, review_id=review_id)
    finally:
        second.close()

    assert replay.kind == "already_settled"
    assert replay.rejected_packets == ()
    assert len(_rejected_events(acceptance.database, packet_id)) == 1
    assert _terminal_settled_count(acceptance.database, issue_id) == (
        baseline_settled + 1
    )
    assert (
        _ledger_snapshot(acceptance.database)["subagent_packets"]
        == (converged["subagent_packets"])
    )
    assert issue_id not in terminal_residue_issues(acceptance.database)


# =====================================================================
# (c) Active invocation
# =====================================================================


@pytest.mark.asyncio
async def test_active_invocation_is_refused_with_next_action_and_zero_writes(
    acceptance: Acceptance, capsys: pytest.CaptureFixture[str]
) -> None:
    issue_id = "ENG-3694"
    active = "pkt-3694-active"
    stale = "pkt-3694-stale"
    assignment_id, _, review_id, _ = await _done_issue_with_stale_assignment(
        acceptance, issue_id, SHA_D
    )
    # An obsolete packet on the same issue is NOT terminalized while the
    # active invocation holds: the hold is all-or-nothing.
    _seed_returned_packet(acceptance.database, packet_id=stale, issue_id=issue_id)
    _seed_returned_packet(
        acceptance.database,
        packet_id=active,
        issue_id=issue_id,
        state="reserved",
        tool_use_id="toolu_3694_live",
    )
    before = _ledger_snapshot(acceptance.database)
    capsys.readouterr()

    assert await acceptance.service.reconcile_terminal_ownership("demo") == ()

    assert _ledger_snapshot(acceptance.database) == before
    err = capsys.readouterr().err
    assert f"{NONTERMINAL_PACKET}:{active}" in err
    assert "next action:" in err and '"intent": "reject_packet"' in err
    assert "toolu_3694_live" in err

    held = _settle_in(acceptance.database, issue_id=issue_id, review_id=review_id)
    assert held.kind == "held"
    assert held.reason == f"{NONTERMINAL_PACKET}:{active}"
    assert held.next_action is not None
    assert f'"packet_id": "{active}"' in held.next_action
    assert _ledger_snapshot(acceptance.database) == before
    assert _assignment_state(acceptance.database, assignment_id) == "acknowledged"

    # The fresh merge path records the same next action in its durable
    # completion_held marker.
    _wire_completion_barrier(acceptance)
    issue_fresh = "ENG-3695"
    _admit(acceptance, issue_fresh)
    _seed_returned_packet(
        acceptance.database,
        packet_id="pkt-3695-active",
        issue_id=issue_fresh,
        state="reserved",
        tool_use_id="toolu_3695_live",
    )
    outcome = await acceptance.submit(issue_fresh, sha=SHA_E, pr_number=16)
    assert outcome.state == "merged"
    assert acceptance.queue.get(issue_fresh).state is IssueState.REVIEW
    marker = _completion_held_request(
        acceptance.database, issue_fresh, outcome.review_id
    )
    assert marker is not None
    assert marker["reason"] == f"ownership_held:{NONTERMINAL_PACKET}:pkt-3695-active"
    assert '"intent": "reject_packet"' in marker["next_action"]
    assert _packet_row(acceptance.database, "pkt-3695-active")["state"] == "reserved"


# =====================================================================
# (d) Unrepresented result
# =====================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("variant", "packet_kwargs", "fragment"),
    [
        (
            "measured_result",
            {"returned_blobs_json": json.dumps({"src/app.py": "f" * 64})},
            "measured result never accepted",
        ),
        (
            "unmeasured_result",
            {"returned_blobs_json": None},
            "measured result never accepted",
        ),
        (
            "returned_after_settlement",
            {"returned_at": AFTER_SETTLEMENT},
            "returned after the merged sha was submitted",
        ),
        (
            "conflicting_custody",
            {"project_key": "demo-reboot"},
            "filed under project demo-reboot",
        ),
    ],
)
async def test_unrepresented_result_is_refused_with_next_action_and_zero_writes(
    acceptance: Acceptance,
    capsys: pytest.CaptureFixture[str],
    variant: str,
    packet_kwargs: dict[str, Any],
    fragment: str,
) -> None:
    issue_id = "ENG-3696"
    packet_id = f"pkt-3696-{variant}"
    assignment_id, _, review_id, _ = await _done_issue_with_stale_assignment(
        acceptance, issue_id, SHA_F
    )
    _seed_returned_packet(
        acceptance.database, packet_id=packet_id, issue_id=issue_id, **packet_kwargs
    )
    before = _ledger_snapshot(acceptance.database)
    capsys.readouterr()

    assert await acceptance.service.reconcile_terminal_ownership("demo") == ()

    assert _ledger_snapshot(acceptance.database) == before
    err = capsys.readouterr().err
    assert f"{NONTERMINAL_PACKET}:{packet_id}" in err
    held = _settle_in(acceptance.database, issue_id=issue_id, review_id=review_id)
    assert held.kind == "held"
    assert held.next_action is not None
    assert fragment in held.next_action
    assert '"intent": "accept_packet"' in held.next_action
    assert '"intent": "reject_packet"' in held.next_action
    assert _ledger_snapshot(acceptance.database) == before

    # The named clearing command (the ``reject_packet`` intent's backend)
    # is an explicit disposition; the next ordinary pass then settles.
    SubagentPackets(acceptance.database, events=acceptance.events).reject(
        packet_id, reason="result not in merged work"
    )
    assert await acceptance.service.reconcile_terminal_ownership("demo") == (issue_id,)
    assert _assignment_state(acceptance.database, assignment_id) == "superseded"
    (disposition,) = _rejected_events(acceptance.database, packet_id)
    assert disposition == {"reason": "result not in merged work"}


# =====================================================================
# (e) Concurrent reconcilers
# =====================================================================


@pytest.mark.asyncio
async def test_concurrent_reconciliation_has_exactly_one_winner(
    acceptance: Acceptance, tmp_path: Path
) -> None:
    issue_id = "ENG-3697"
    packet_id = "pkt-3697-stale"
    _, _, review_id, _ = await _done_issue_with_stale_assignment(
        acceptance, issue_id, SHA_A
    )
    _seed_returned_packet(acceptance.database, packet_id=packet_id, issue_id=issue_id)
    baseline_settled = _terminal_settled_count(acceptance.database, issue_id)

    barrier = threading.Barrier(2)
    results: list[OwnershipSettlement] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def reconcile() -> None:
        database = Database.open(tmp_path / "state.db")
        try:
            barrier.wait(timeout=10)
            settlement = _settle_in(database, issue_id=issue_id, review_id=review_id)
            with lock:
                results.append(settlement)
        except BaseException as error:  # surfaced below
            with lock:
                errors.append(error)
        finally:
            database.close()

    threads = [threading.Thread(target=reconcile) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert errors == []
    assert sorted(result.kind for result in results) == [
        "already_settled",
        "settled",
    ]
    (winner,) = [result for result in results if result.kind == "settled"]
    assert winner.rejected_packets == (packet_id,)
    assert len(_rejected_events(acceptance.database, packet_id)) == 1
    assert _terminal_settled_count(acceptance.database, issue_id) == (
        baseline_settled + 1
    )
    assert _packet_row(acceptance.database, packet_id)["state"] == "rejected"


# =====================================================================
# Critique round: A1 cross-project, A2 narrowed sweep, A3 cutoff
# =====================================================================


async def _done_issue(acceptance: Acceptance, issue_id: str, sha: str) -> Any:
    """A genuine merge to Done with no live ownership left behind."""

    _admit(acceptance, issue_id)
    outcome = await acceptance.submit(issue_id, sha=sha)
    _resolve_ci(acceptance, outcome.merge_sha)
    assert outcome.state == "merged"
    assert acceptance.queue.get(issue_id).state is IssueState.DONE
    return outcome


@pytest.mark.asyncio
async def test_cross_project_residue_holds_and_names_reject_packet(
    acceptance: Acceptance, capsys: pytest.CaptureFixture[str]
) -> None:
    """The live shape of 1ALL-2704/3283/3278: the packet is filed under
    one project while the merged review, its settlement and the admitted
    issue live under another. No durable identity links the two, so the
    packet is never terminalized automatically -- it holds, and the
    next action is an explicit ``reject_packet``."""

    _wire_completion_barrier(acceptance)

    # Fresh merge: held once, the next action recorded in the marker.
    fresh = "ENG-3698"
    fresh_packet = "pkt-3698-foreign"
    _admit(acceptance, fresh)
    _seed_returned_packet(
        acceptance.database,
        packet_id=fresh_packet,
        issue_id=fresh,
        project_key=FOREIGN_PROJECT,
    )
    outcome = await acceptance.submit(fresh, sha=SHA_G)
    _resolve_ci(acceptance, outcome.merge_sha)
    assert outcome.state == "merged"
    assert acceptance.queue.get(fresh).state is IssueState.REVIEW
    marker = _completion_held_request(acceptance.database, fresh, outcome.review_id)
    assert marker is not None
    assert marker["reason"] == f"ownership_held:{NONTERMINAL_PACKET}:{fresh_packet}"
    assert f"filed under project {FOREIGN_PROJECT}" in marker["next_action"]
    assert '"intent": "reject_packet"' in marker["next_action"]
    assert f'"packet_id": "{fresh_packet}"' in marker["next_action"]
    assert _packet_row(acceptance.database, fresh_packet)["state"] == "returned"

    # Already Done with no live ownership (1ALL-3283 as found live): the
    # sweep never selects it, and the finalizer holds naming reject.
    done = "ENG-3699"
    done_packet = "pkt-3699-foreign"
    done_outcome = await _done_issue(acceptance, done, SHA_H)
    _seed_returned_packet(
        acceptance.database,
        packet_id=done_packet,
        issue_id=done,
        project_key=FOREIGN_PROJECT,
    )
    assert done not in terminal_residue_issues(acceptance.database)
    before = _ledger_snapshot(acceptance.database)
    capsys.readouterr()
    await acceptance.service.reconcile_terminal_ownership("demo")
    assert done_packet not in capsys.readouterr().err
    assert (
        _ledger_snapshot(acceptance.database)["subagent_packets"]
        == before["subagent_packets"]
    )
    held = _settle_in(
        acceptance.database, issue_id=done, review_id=done_outcome.review_id
    )
    assert held.kind == "held"
    assert held.reason == f"{NONTERMINAL_PACKET}:{done_packet}"
    assert held.next_action is not None
    assert '"intent": "reject_packet"' in held.next_action
    assert f'"packet_id": "{done_packet}"' in held.next_action

    # The explicit disposition the lead runs clears it.
    SubagentPackets(acceptance.database, events=acceptance.events).reject(
        done_packet, reason="cross-project residue of a merged issue"
    )
    cleared = _settle_in(
        acceptance.database, issue_id=done, review_id=done_outcome.review_id
    )
    assert cleared.kind == "already_settled"


@pytest.mark.asyncio
async def test_permanently_held_issue_is_not_reselected_by_the_sweep(
    acceptance: Acceptance, capsys: pytest.CaptureFixture[str]
) -> None:
    """A Done issue whose only residue is a packet that can never settle
    automatically is not re-selected, pass after pass; one whose packet
    CAN settle is selected by the packet arm alone and settles once."""

    measured = "ENG-3700"
    reserved = "ENG-3701"
    settleable = "ENG-3702"
    await _done_issue(acceptance, measured, SHA_I)
    await _done_issue(acceptance, reserved, SHA_J)
    _seed_returned_packet(
        acceptance.database,
        packet_id="pkt-3700-measured",
        issue_id=measured,
        returned_blobs_json=json.dumps({"src/app.py": "e" * 64}),
    )
    _seed_returned_packet(
        acceptance.database,
        packet_id="pkt-3701-active",
        issue_id=reserved,
        state="reserved",
        tool_use_id="toolu_3701_live",
    )
    before = _ledger_snapshot(acceptance.database)

    for _ in range(2):
        capsys.readouterr()
        assert terminal_residue_issues(acceptance.database) == ()
        assert await acceptance.service.reconcile_terminal_ownership("demo") == ()
        err = capsys.readouterr().err
        assert measured not in err and reserved not in err
    assert _ledger_snapshot(acceptance.database) == before

    settled_outcome = await _done_issue(acceptance, settleable, SHA_A)
    _seed_returned_packet(
        acceptance.database, packet_id="pkt-3702-stale", issue_id=settleable
    )
    assert terminal_residue_issues(acceptance.database) == (settleable,)
    assert await acceptance.service.reconcile_terminal_ownership("demo") == (
        settleable,
    )
    (event,) = _rejected_events(acceptance.database, "pkt-3702-stale")
    assert event["review_id"] == settled_outcome.review_id
    assert terminal_residue_issues(acceptance.database) == ()
    assert await acceptance.service.reconcile_terminal_ownership("demo") == ()


@pytest.mark.asyncio
async def test_packet_returned_after_review_submission_holds(
    acceptance: Acceptance, capsys: pytest.CaptureFixture[str]
) -> None:
    """The cutoff is the merged review's ``created_at`` (when its sha was
    submitted), not the settlement: a packet that returned ``{}`` in
    between may have committed on top of the submitted sha, so its
    commit need not be in the merge -- it holds."""

    issue_id = "ENG-3703"
    packet_id = "pkt-3703-late"
    assignment_id, _, review_id, _ = await _done_issue_with_stale_assignment(
        acceptance, issue_id, SHA_B
    )
    submitted_at = "2026-08-25T08:00:00+00:00"
    acceptance.database.execute(
        "UPDATE reviews SET created_at = ? WHERE review_id = ?",
        (submitted_at, review_id),
    )
    settled_at = acceptance.database.scalar(
        "SELECT updated_at FROM merge_settlements WHERE settlement_id = ?",
        (review_id,),
    )
    returned_at = "2026-08-26T08:00:00+00:00"
    assert submitted_at < returned_at < str(settled_at)
    _seed_returned_packet(
        acceptance.database,
        packet_id=packet_id,
        issue_id=issue_id,
        returned_at=returned_at,
    )
    before = _ledger_snapshot(acceptance.database)
    capsys.readouterr()

    assert await acceptance.service.reconcile_terminal_ownership("demo") == ()

    assert _ledger_snapshot(acceptance.database) == before
    assert f"{NONTERMINAL_PACKET}:{packet_id}" in capsys.readouterr().err
    held = _settle_in(acceptance.database, issue_id=issue_id, review_id=review_id)
    assert held.kind == "held"
    assert held.next_action is not None
    assert "returned after the merged sha was submitted" in held.next_action
    assert _assignment_state(acceptance.database, assignment_id) == "acknowledged"
