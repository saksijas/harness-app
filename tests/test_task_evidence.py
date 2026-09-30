"""INFRA-354: task-local delivery evidence read model.

Every test writes schema-shaped rows into the real migrated tables (see
``tests/task_evidence_fixtures.py``) and reads them back through the one
production entry point, :func:`read_task_evidence`.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.publication_narrative import read_issue_base_url
from hermes_orchestrator.task_evidence import read_task_evidence
from tests import task_evidence_fixtures as fx

NOW = fx.BASE + timedelta(hours=2)


@pytest.fixture
def db(tmp_path: Path):
    database = Database.open(tmp_path / "state.db")
    fx.package(database)
    fx.cell(database)
    yield database
    database.close()


def _read(db: Database, issue_id: str, **kwargs):
    # The fixture project self-hosts (like agent-orchestration) unless a
    # test says otherwise.
    kwargs.setdefault("self_host", True)
    return read_task_evidence(
        db,
        project_key=fx.PROJECT,
        issue_id=issue_id,
        github_repo=fx.REPO,
        linear_base_url=read_issue_base_url,
        now=kwargs.pop("now", NOW),
        **kwargs,
    )


def _items(evidence, sha: str) -> dict[str, list]:
    candidate = next(c for c in evidence.candidates if c.candidate_sha == sha)
    grouped: dict[str, list] = {}
    for item in candidate.items:
        grouped.setdefault(item.kind, []).append(item)
    return grouped


def test_full_trace_reads_every_fact_from_its_own_owner(db: Database) -> None:
    trace = fx.full_trace(db)

    evidence = _read(db, trace.issue_id)

    assert evidence.unavailable == ()
    assert evidence.title == f"Deliver {trace.issue_id}"
    assert evidence.linear_url == (f"https://linear.app/jo-demo/issue/{trace.issue_id}")
    assert evidence.admission is not None
    assert evidence.admission.source == "admitted_issues"
    assert evidence.admission.at == fx.at(0)

    (attempt,) = evidence.attempts
    assert attempt.assignment_id == trace.assignment_id
    assert attempt.live is False
    assert attempt.claim is not None and attempt.claim.ref == trace.claim_id
    assert attempt.claim.detail == "terminal:merged"
    assert attempt.branch is not None
    assert attempt.branch.ref == f"feature/{trace.issue_id.lower()}"
    worker = attempt.worker
    assert (worker.role, worker.runtime, worker.model, worker.slot_limit) == (
        "implementer",
        "claude-code",
        "opus",
        6,
    )
    assert (worker.session_id, worker.cell_id) == (fx.SESSION, fx.CELL)
    assert worker.cell_state == "active"
    assert worker.binding_generation == 3
    assert worker.live_workers == 0
    assert worker.unavailable == ()

    latest, older = evidence.candidates
    assert latest.candidate_sha == trace.second_sha and latest.latest
    assert older.candidate_sha == trace.first_sha and not older.latest

    chain = _items(evidence, trace.second_sha)
    assert [i.status for i in chain["delivery"]] == ["observed"]
    assert chain["delivery"][0].source == "wake_deliveries"
    assert chain["pull_request"][0].link == (f"https://github.com/{fx.REPO}/pull/455")
    assert chain["review"][0].state == "merged"
    assert chain["review"][0].detail == "proven reviewed_tree_equivalent"
    assert chain["integration"][0].source == "aggregate_stack_members"
    assert chain["integration"][0].status == "observed"
    assert chain["ci"][0].ref == trace.merge_sha
    assert chain["merge"][0].ref == trace.merge_sha
    assert chain["activation"][0].status == "observed"
    assert chain["activation"][0].source == "activation_applies"
    assert chain["outcome"][0].label == "Merge activated in runtime generation 219"
    assert chain["outcome"][0].source == "control_operations"

    first = _items(evidence, trace.first_sha)
    assert first["review"][0].status == "superseded"
    assert first["correction"][0].ref == trace.correction_id
    assert "merge" not in first and "activation" not in first

    recovery = evidence.recovery
    assert recovery.obligations == ()
    assert recovery.stage is None
    assert recovery.final_outcome is not None
    assert recovery.final_outcome.ref == f"merge.activated:{trace.merge_sha}"
    assert recovery.admission_proof is not None
    assert recovery.admission_proof.startswith("channel_receipt at ")
    assert trace.second_event in recovery.admission_proof
    assert recovery.interventions == 1  # the operator's own admission
    assert evidence.attention == ()

    aggregates = {entry.aggregate_id for entry in evidence.history}
    assert {
        trace.issue_id,
        trace.assignment_id,
        trace.claim_id,
        trace.correction_id,
        trace.second_review,
        f"activate:{trace.merge_sha}",
        f"wake:{fx.PROJECT}:{trace.second_event}",
    } <= aggregates
    assert evidence.history_total == len(evidence.history)


@pytest.mark.parametrize(
    ("activation", "expected_state"),
    [(None, "none"), ("intended", "intended"), ("restarted", "restarted")],
)
def test_merged_candidate_with_activation_pending_stays_pending(
    db: Database, activation: str | None, expected_state: str
) -> None:
    trace = fx.full_trace(db, "INFRA-7002", activation=activation, receipt=False)

    evidence = _read(db, trace.issue_id)

    chain = _items(evidence, trace.second_sha)
    # The merge is observed from merge_settlements...
    assert chain["merge"][0].status == "observed"
    # ...and the activation is read from its own owner, never implied by it.
    (activation_item,) = chain["activation"]
    assert activation_item.status == "pending"
    assert activation_item.state == expected_state
    assert activation_item.label.startswith("Activation pending")
    (receipt,) = chain["outcome"]
    assert receipt.status == "pending"
    assert receipt.label == "Activation receipt not recorded"

    recovery = evidence.recovery
    assert recovery.final_outcome is None
    assert recovery.stage == "activation"
    assert recovery.owner == "post-merge activation"
    # A pending activation is a routine wait, not an alert.
    assert evidence.attention == ()


def test_verified_intent_without_receipt_is_not_reported_as_activated(
    db: Database,
) -> None:
    trace = fx.full_trace(db, "INFRA-7003", activation="verified", receipt=False)

    evidence = _read(db, trace.issue_id)

    chain = _items(evidence, trace.second_sha)
    assert chain["activation"][0].status == "observed"
    assert chain["outcome"][0].status == "pending"
    assert evidence.recovery.final_outcome is None


def test_refused_activation_is_a_failure_with_its_own_fingerprint(
    db: Database,
) -> None:
    trace = fx.full_trace(db, "INFRA-7004", activation="refused", receipt=False)

    evidence = _read(db, trace.issue_id)

    kinds = {(item.kind, item.ref) for item in evidence.attention}
    assert ("failure", f"activate:{trace.merge_sha}") in kinds
    assert evidence.recovery.oldest_blocked_since == fx.at(56.5)
    assert evidence.recovery.oldest_blocked_age_seconds == int(
        (NOW - (fx.BASE + timedelta(minutes=56.5))).total_seconds()
    )
    assert evidence.recovery.last_refusal is not None
    assert evidence.recovery.last_refusal.event_type == "activation.refused"


def test_running_attempt_refers_to_its_actual_branch_session_and_claim(
    db: Database,
) -> None:
    fx.admit(db, "INFRA-7005")
    fx.attempt(
        db,
        "INFRA-7005",
        assignment_id="asg-live-7005",
        claim_id="clm-live-7005",
        lease_id="lse-live-7005",
    )

    evidence = _read(db, "INFRA-7005")

    (attempt,) = evidence.attempts
    assert attempt.live
    assert attempt.claim is not None
    assert (attempt.claim.ref, attempt.claim.status) == ("clm-live-7005", "pending")
    assert attempt.branch is not None and attempt.branch.ref == "feature/infra-7005"
    assert attempt.worker.session_id == fx.SESSION
    assert evidence.recovery.stage == "attempt"
    assert evidence.recovery.owner == f"session {fx.SESSION}"
    assert evidence.candidates == ()


def test_missing_role_package_names_each_unavailable_worker_fact(
    db: Database,
) -> None:
    fx.admit(db, "INFRA-7006")
    fx.attempt(
        db,
        "INFRA-7006",
        assignment_id="asg-7006",
        claim_id="clm-7006",
        lease_id="lse-7006",
        package_hash="ff" * 32,
    )

    (attempt,) = _read(db, "INFRA-7006").attempts

    worker = attempt.worker
    assert (worker.role, worker.runtime, worker.model, worker.slot_limit) == (
        None,
        None,
        None,
        None,
    )
    assert set(worker.unavailable) == {"role", "runtime", "model", "capacity"}


def test_conflict_and_stale_observation_attention(db: Database) -> None:
    fx.cell(db, "cell-dead-01", "sess-dead-01", state="failed", generation=1)
    fx.admit(db, "INFRA-7007")
    fx.attempt(
        db,
        "INFRA-7007",
        assignment_id="asg-a-7007",
        claim_id="clm-a-7007",
        lease_id="lse-a-7007",
    )
    fx.attempt(
        db,
        "INFRA-7007",
        assignment_id="asg-b-7007",
        claim_id="clm-b-7007",
        lease_id="lse-b-7007",
        cell_id="cell-dead-01",
        session_id="sess-dead-01",
        minute=9,
    )

    evidence = _read(db, "INFRA-7007")

    by_kind = {item.kind: item for item in evidence.attention}
    assert by_kind["conflict"].ref == "asg-a-7007,asg-b-7007"
    assert by_kind["stale_observation"].ref == "asg-b-7007"
    assert "failed" in by_kind["stale_observation"].reason


def test_stalled_delivery_alerts_once_per_meaningful_change(db: Database) -> None:
    fx.admit(db, "INFRA-7008")
    sha = "8" * 40
    fx.candidate(db, "INFRA-7008", sha, "candidate_ready-7008", minute=20)
    fx.wake(db, "INFRA-7008", sha, "candidate_ready-7008", state="stalled", minute=21)

    first = _read(db, "INFRA-7008")
    again = _read(db, "INFRA-7008", now=NOW + timedelta(minutes=5))

    (alert,) = first.attention
    assert alert.kind == "actionable_wait"
    assert alert.ref == "candidate_ready-7008"
    # Unchanged owner state -> the same fingerprint: no repeated alert.
    assert [a.fingerprint for a in again.attention] == [alert.fingerprint]

    with db.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET state = 'rejected' WHERE event_id = ?",
            ("candidate_ready-7008",),
        )
    changed = _read(db, "INFRA-7008")
    (new_alert,) = changed.attention
    assert new_alert.kind == "failure"
    assert new_alert.fingerprint != alert.fingerprint


def test_queued_delivered_admitted_and_verified_are_distinct(db: Database) -> None:
    fx.admit(db, "INFRA-7009")
    shas = {
        name: name[0] * 40
        for name in ("queued", "delivered", "verified", "resubmitted")
    }
    for index, (name, sha) in enumerate(shas.items()):
        fx.candidate(db, "INFRA-7009", sha, f"ev-{name}", minute=10 + index)
    fx.wake(
        db,
        "INFRA-7009",
        shas["queued"],
        "ev-queued",
        state="pending",
        minute=10,
        admitted=False,
    )
    fx.insert(
        db,
        "wake_deliveries",
        project_key=fx.PROJECT,
        event_id="ev-delivered",
        status="FABLE_READY",
        issue_id="INFRA-7009",
        candidate_sha=shas["delivered"],
        base_sha="b" * 40,
        branch="feature/x",
        manifest_path="/m",
        manifest_digest="d",
        manifest_device=1,
        manifest_inode=1,
        manifest_size=1,
        manifest_mtime_ns=1,
        manifest_mode=1,
        state="delivered",
        created_at=fx.at(11),
        updated_at=fx.at(11),
        dispatched_at=fx.at(11.2),
    )
    fx.wake(
        db, "INFRA-7009", shas["verified"], "ev-verified", state="completed", minute=12
    )
    fx.review(
        db,
        "INFRA-7009",
        shas["verified"],
        "ev-verified",
        state="corrections_required",
        number=0,
        minute=12.5,
    )
    # Completed by a resubmission before any verdict (cli candidate submit).
    fx.wake(
        db,
        "INFRA-7009",
        shas["resubmitted"],
        "ev-resubmitted",
        state="completed",
        minute=13,
    )

    evidence = _read(db, "INFRA-7009")

    labels = {
        c.candidate_sha: next(i for i in c.items if i.kind == "delivery").label
        for c in evidence.candidates
    }
    assert "queued, not yet delivered" in labels[shas["queued"]]
    assert "delivered, admission unproven" in labels[shas["delivered"]]
    assert "wake completed; verdict recorded" in labels[shas["verified"]]
    assert "wake completed; no verdict recorded" in labels[shas["resubmitted"]]
    resubmitted = next(
        c for c in evidence.candidates if c.candidate_sha == shas["resubmitted"]
    )
    assert resubmitted.items[0].status == "superseded"


def test_next_retry_comes_only_from_a_recorded_lease(db: Database) -> None:
    fx.admit(db, "INFRA-7010")
    sha = "a" * 40
    fx.candidate(db, "INFRA-7010", sha, "ev-7010", minute=10)
    review_id = fx.review(
        db, "INFRA-7010", sha, "ev-7010", state="approved", number=12, minute=11
    )
    lease = (NOW + timedelta(minutes=3)).isoformat()
    fx.settlement(
        db,
        "INFRA-7010",
        sha,
        review_id,
        "ev-7010",
        state="merging",
        merge_sha=None,
        number=12,
        minute=12,
        lease_expires_at=lease,
    )

    evidence = _read(db, "INFRA-7010")

    assert evidence.recovery.next_retry_at == lease
    assert evidence.recovery.next_retry_source == "merge settlement lease expires"
    assert evidence.recovery.stage == "merge"

    # With no lease recorded there is no invented retry time.
    fx.admit(db, "INFRA-7011")
    assert _read(db, "INFRA-7011").recovery.next_retry_at is None


def test_pause_and_system_off_are_read_from_their_owners(db: Database) -> None:
    fx.admit(db, "INFRA-7012", state="blocked")
    fx.insert(
        db,
        "project_pauses",
        project_key=fx.PROJECT,
        reason="maintenance window",
        actor="operator",
        paused_at=fx.at(3),
    )
    with db.transaction() as connection:
        connection.execute(
            "INSERT INTO system_operating_state (state_id, intent, phase, force, "
            "requested_by, reason, remaining_json, receipt_json, requested_at, "
            "updated_at, version) VALUES (1, 'off', 'off', 0, 'operator', "
            "'night', '[]', '{}', ?, ?, 1)",
            (fx.at(4), fx.at(4)),
        )

    control = _read(db, "INFRA-7012").control

    assert control.project_paused
    assert control.pause_reason == "maintenance window"
    assert control.execution_allowed is False
    assert (control.system_intent, control.system_phase) == ("off", "off")
    assert control.admitted_state == "blocked"


def test_history_is_bounded_newest_kept_in_order(db: Database) -> None:
    fx.admit(db, "INFRA-7013")
    for index in range(12):
        fx.event(db, f"issue.noted_{index:02d}", "issue", "INFRA-7013")

    evidence = _read(db, "INFRA-7013", history_limit=5)

    assert evidence.history_total == 13
    assert evidence.history_truncated
    assert [e.event_type for e in evidence.history] == [
        f"issue.noted_{index:02d}" for index in range(7, 12)
    ]


def test_history_actor_is_canonicalized_for_both_old_and_new_spellings(
    db: Database,
) -> None:
    """INFRA-521 (INFRA-400 slice 7): ``events.actor`` values that name a
    model or a tool (``codex_merger``, ``codex_queue``, ``claude``, the
    legacy ``sol``) display as their role name in the task's history --
    the same real reader (:func:`read_task_evidence`, the console task
    page and its JSON twin) must show identical role names whichever
    spelling a given row was written with, and never rewrite the stored
    row."""

    fx.admit(db, "INFRA-7020")
    fx.event(db, "review.opened", "issue", "INFRA-7020", actor="codex_merger")
    fx.event(db, "review.queued", "issue", "INFRA-7020", actor="codex_queue")
    fx.event(db, "lead_session.human_input", "issue", "INFRA-7020", actor="claude")
    fx.event(db, "sol_task.retired", "issue", "INFRA-7020", actor="sol")
    fx.event(db, "review.opened_again", "issue", "INFRA-7020", actor="reviewer")
    fx.event(db, "project.resumed", "issue", "INFRA-7020", actor="operator")

    evidence = _read(db, "INFRA-7020")

    by_event = {entry.event_type: entry for entry in evidence.history}
    assert by_event["review.opened"].actor == "reviewer"
    assert by_event["review.queued"].actor == "review_queue"
    assert by_event["lead_session.human_input"].actor == "builder"
    assert by_event["sol_task.retired"].actor == "reviewer"
    # Already-canonical (a hypothetical future writer) reads unchanged.
    assert by_event["review.opened_again"].actor == "reviewer"
    # An actor outside this slice's rename is untouched and still drives
    # the pre-existing operator/intervention classification.
    assert by_event["project.resumed"].actor == "operator"
    assert by_event["project.resumed"].intervention is True
    assert by_event["review.opened"].intervention is False

    # The stored row itself is the raw spelling, never rewritten.
    raw_actors = {
        row["event_type"]: row["actor"]
        for row in db.execute(
            "SELECT event_type, actor FROM events WHERE aggregate_id = ?",
            ("INFRA-7020",),
        ).fetchall()
    }
    assert raw_actors["review.opened"] == "codex_merger"
    assert raw_actors["review.queued"] == "codex_queue"
    assert raw_actors["lead_session.human_input"] == "claude"
    assert raw_actors["sol_task.retired"] == "sol"


def test_unknown_task_reads_empty_not_guessed(db: Database) -> None:
    evidence = _read(db, "INFRA-9999")

    assert evidence.admission is None
    assert evidence.attempts == ()
    assert evidence.candidates == ()
    assert evidence.recovery.final_outcome is None
    assert evidence.attention == ()
    assert evidence.linear_url is None


def test_non_self_host_merge_is_not_applicable_and_the_merge_is_final(
    db: Database,
) -> None:
    trace = fx.full_trace(db, "INFRA-7014", activation=None, receipt=False)

    evidence = _read(db, trace.issue_id, self_host=False)

    chain = _items(evidence, trace.second_sha)
    (activation,) = chain["activation"]
    assert activation.status == "not_applicable"
    assert "outcome" not in chain
    assert evidence.recovery.obligations == ()
    assert evidence.recovery.final_outcome is not None
    assert evidence.recovery.final_outcome.kind == "merge"
    assert evidence.recovery.final_outcome.ref == trace.merge_sha


def test_unknown_self_host_never_invents_a_pending_activation(db: Database) -> None:
    trace = fx.full_trace(db, "INFRA-7015", activation=None, receipt=False)

    evidence = _read(db, trace.issue_id, self_host=None)

    chain = _items(evidence, trace.second_sha)
    (activation,) = chain["activation"]
    assert activation.status == "unavailable"
    assert "outcome" not in chain
    assert evidence.recovery.obligations == ()


def test_self_host_with_a_recorded_intent_still_reads_the_intent(
    db: Database,
) -> None:
    trace = fx.full_trace(db, "INFRA-7016", activation="intended", receipt=False)

    chain = _items(_read(db, trace.issue_id, self_host=True), trace.second_sha)

    assert chain["activation"][0].status == "pending"
    assert chain["outcome"][0].status == "pending"


@pytest.mark.parametrize(
    ("event_type", "refusal"),
    [
        ("activation.rolled_back", True),
        ("activation.ambiguous", True),
        ("merger.turn_stalled", True),
        ("review.ci_settlement_blocked", True),
        ("wake.graph_blocked", True),
        ("redaction_failure", True),
        ("continuation.held_paused", False),
        ("continuation.held_system", False),
        ("subagent_packet.rejected", False),
    ],
)
def test_last_refusal_uses_the_explicit_event_allowlist(
    db: Database, event_type: str, refusal: bool
) -> None:
    fx.admit(db, "INFRA-7017")
    fx.event(db, event_type, "issue", "INFRA-7017")

    evidence = _read(db, "INFRA-7017")

    last = evidence.recovery.last_refusal
    if refusal:
        assert last is not None and last.event_type == event_type
    else:
        assert last is None
        assert not evidence.history[-1].attention
