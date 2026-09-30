from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path

import pytest

from hermes_orchestrator.candidate_withdrawal import (
    CandidateWithdrawal,
    LaneHeadMeasurement,
    WithdrawalRefused,
)
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.review_holds import (
    SUCCESSION_AUTHORITY_CONSUMED,
    SUCCESSION_EVENT,
    SUCCESSION_NO_CHAIN_ANCHOR,
    SUCCESSION_RECORDED,
    SUCCESSION_REPLAYED,
    ReviewHoldRefused,
    ReviewHolds,
    record_succession_in,
    succession_authority_id,
    succession_chain_in,
    succession_edge_in,
)
from hermes_orchestrator.transport_state import next_pending_wake_id
from tests.integration.test_fable_ready_acceptance import (
    BASE,
    NOW,
    REPOSITORY,
    SHA_A,
    SHA_B,
    SHA_C,
)
from tests.test_merger_turns import flow as flow


async def setup(flow):
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    first = await flow.emitter.emit("demo", "ENG-9", verification=(("test", "ok"),))
    flow.stage("ENG-10", SHA_B, pr_number=15)
    second = await flow.emitter.emit("demo", "ENG-10", verification=(("test", "ok"),))
    channel = flow.merger.read_channel("demo")
    service = ReviewHolds(
        flow.database, manifest_root=flow.manifest_root, repository=REPOSITORY
    )
    identity = dict(
        project="demo",
        event=first.event.event_id,
        candidate=SHA_A,
        thread=channel.thread_id,
        generation=channel.generation,
    )
    hold_args = dict(
        **identity,
        before_event=second.event.event_id,
        verdict_json=flow.verdict(SHA_A, branch, 14),
        reason="preserve active recovery",
    )
    return service, identity, hold_args, second


def states(flow):
    return {
        r["issue_id"]: r["state"]
        for r in flow.database.execute("SELECT issue_id,state FROM wake_deliveries")
    }


@pytest.mark.asyncio
async def test_hold_survives_recovery_and_allows_prerequisite_then_normal_submission(
    flow,
):
    service, identity, args, second = await setup(flow)
    saved = service.hold(**args)
    assert service.hold(**args) == saved
    assert states(flow) == {"ENG-9": "review_held", "ENG-10": "pending"}
    assert flow.turns.outstanding_wake("demo") is None
    assert flow.database.scalar("SELECT count(*) FROM submitted_verdicts") == 0
    assert flow.github.merge_calls == []
    with pytest.raises(ReviewHoldRefused, match="not settled"):
        service.resume(**identity)
    # Reconstruct the service and recover through the ordinary queue path.
    service = ReviewHolds(
        flow.database, manifest_root=flow.manifest_root, repository=REPOSITORY
    )
    await flow.turns.recover_outstanding(("demo",))
    assert states(flow)["ENG-10"] == "delivered"
    with pytest.raises(ReviewHoldRefused, match="occupies"):
        service.resume(**identity)
    result = await flow.submit(
        "ENG-10",
        second.event.event_id,
        SHA_B,
        flow.verdict(SHA_B, "feature/eng-10", 15),
    )
    assert result.kind == "merged"
    released = service.resume(**identity)
    # The release reports the revision ITS OWN transaction committed.
    assert released == {**saved, "revision": 2}
    assert service.resume(**identity) == released
    assert states(flow)["ENG-9"] == "delivered"
    flow.stage("ENG-9", SHA_A, pr_number=14)
    result = await flow.submit("ENG-9", identity["event"], SHA_A, saved["verdict_json"])
    assert result.kind == "merged"
    assert [r["expected_head_sha"] for r in flow.github.merge_calls] == [SHA_B, SHA_A]


@pytest.mark.asyncio
async def test_already_admitted_wake_cannot_release_its_slot(flow):
    service, identity, args, _ = await setup(flow)
    first = flow.turns.outstanding_wake("demo")[0]
    flow.stage("ENG-9", SHA_A, pr_number=14)
    flow.admission.admit("demo", first, received_generation=identity["generation"])
    before = flow.database.scalar("SELECT count(*) FROM events")
    with pytest.raises(ReviewHoldRefused, match="unadmitted"):
        service.hold(**args)
    assert states(flow) == {"ENG-9": "admitted", "ENG-10": "pending"}
    assert flow.database.scalar("SELECT count(*) FROM events") == before
    assert flow.github.merge_calls == []


@pytest.mark.asyncio
async def test_resumed_review_rejects_changed_base_before_submission(flow):
    from hermes_orchestrator.merger_turns import SubmissionRejected

    service, identity, args, second = await setup(flow)
    saved = service.hold(**args)
    await flow.turns.recover_outstanding(("demo",))
    result = await flow.submit(
        "ENG-10", second.event.event_id, SHA_B,
        flow.verdict(SHA_B, "feature/eng-10", 15),
    )
    assert result.kind == "merged"
    service.resume(**identity)
    flow.stage("ENG-9", SHA_A, pr_number=14)
    calls = []

    def reject_base(*args):
        calls.append(args)
        return False

    flow.admission._base_policy = reject_base
    with pytest.raises(SubmissionRejected, match="base violates"):
        await flow.submit("ENG-9", identity["event"], SHA_A, saved["verdict_json"])
    assert calls
    assert flow.database.scalar(
        "SELECT count(*) FROM submitted_verdicts WHERE event_id=?",
        (identity["event"],),
    ) == 0
    assert [r["expected_head_sha"] for r in flow.github.merge_calls] == [SHA_B]
    assert states(flow)["ENG-9"] == "delivered"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,value",
    [
        ("candidate", "f" * 40),
        ("thread", "foreign"),
        ("generation", 99),
        ("before_event", "missing"),
        ("reason", ""),
    ],
)
async def test_invalid_hold_is_read_only(flow, field, value):
    service, _identity, args, _ = await setup(flow)
    before = flow.database.scalar("SELECT count(*) FROM events")
    args[field] = value
    with pytest.raises(ValueError):
        service.hold(**args)
    assert states(flow)["ENG-9"] == "delivered"
    assert flow.database.scalar("SELECT count(*) FROM events") == before
    assert flow.github.merge_calls == []


@pytest.mark.asyncio
async def test_hold_requires_explicit_approval(flow):
    service, _, args, _ = await setup(flow)
    doc = json.loads(args["verdict_json"])
    doc["reviewed_sha"] = SHA_B
    args["verdict_json"] = json.dumps(doc)
    with pytest.raises(ValueError):
        service.hold(**args)
    assert states(flow)["ENG-9"] == "delivered"


@pytest.mark.asyncio
async def test_held_wake_cannot_be_submitted_after_prevalidation_race(flow):
    service, identity, args, _ = await setup(flow)
    service.hold(**args)
    row = flow.turns._persist_submission(
        event_id=identity["event"],
        project_key="demo",
        issue_id="ENG-9",
        candidate_sha=SHA_A,
        reviewed_thread_id=identity["thread"],
        reviewed_generation=identity["generation"],
        verdict_json=args["verdict_json"],
    )
    assert row is None
    assert flow.database.scalar("SELECT count(*) FROM submitted_verdicts") == 0


@pytest.mark.asyncio
async def test_custody_drift_refuses_resume(flow):
    service, identity, args, _ = await setup(flow)
    service.hold(**args)
    with flow.database.transaction() as c:
        c.execute(
            "INSERT INTO work_claims(claim_id,project_key,issue_id,cell_id,"
            "role,child_lane,state,opened_at,updated_at) VALUES "
            "('new','demo','ENG-9','cell','development','','active','now','now')"
        )
    with pytest.raises(ReviewHoldRefused, match="custody changed"):
        service.resume(**identity)
    assert states(flow)["ENG-9"] == "review_held"


@pytest.mark.asyncio
async def test_already_submitted_verdict_cannot_be_held(flow):
    service, identity, args, _ = await setup(flow)
    assert flow.turns._persist_submission(
        event_id=identity["event"],
        project_key="demo",
        issue_id="ENG-9",
        candidate_sha=SHA_A,
        reviewed_thread_id=identity["thread"],
        reviewed_generation=identity["generation"],
        verdict_json=args["verdict_json"],
    )
    with pytest.raises(ReviewHoldRefused, match="submission"):
        service.hold(**args)
    assert states(flow)["ENG-9"] == "delivered"


@pytest.mark.asyncio
async def test_ordinary_submit_refuses_held_review_without_merging(flow):
    from hermes_orchestrator.merger_turns import SubmissionRejected

    service, identity, args, _ = await setup(flow)
    service.hold(**args)
    with pytest.raises(SubmissionRejected, match="explicitly held"):
        await flow.submit("ENG-9", identity["event"], SHA_A, args["verdict_json"])
    assert flow.github.merge_calls == []


@pytest.mark.asyncio
async def test_duplicate_delivery_cannot_release_a_hold(flow):
    service, _identity, args, _ = await setup(flow)
    event = flow.turns.outstanding_wake("demo")[0]
    service.hold(**args)
    messages = list(flow.processes.messages())
    await flow.delivery.deliver("demo", event)
    assert states(flow)["ENG-9"] == "review_held"
    assert flow.processes.messages() == messages


# --- INFRA-360: reassess a hold whose prerequisite was replaced -------------

#: A fourth candidate, for the second successor in the lineage below.
SHA_D = "d4" * 20

#: Every durable table a reassessment must leave byte-identical: it moves
#: an ordering edge, never an approval, a claim, an integration or a
#: completion.
UNTOUCHED_TABLES = (
    "wake_deliveries",
    "reviews",
    "submitted_verdicts",
    "merge_settlements",
    "work_claims",
    "worktree_leases",
)


def snapshot(flow):
    return {
        table: [dict(r) for r in flow.database.execute(f"SELECT * FROM {table}")]
        for table in UNTOUCHED_TABLES
    }


def wake_state(flow, event_id):
    return flow.database.scalar(
        "SELECT state FROM wake_deliveries WHERE project_key='demo' AND event_id=?",
        (event_id,),
    )


def journal(flow, project, event):
    return [
        r["event_type"]
        for r in flow.database.execute(
            "SELECT event_type FROM events WHERE aggregate_type='review_hold' "
            "AND aggregate_id=? ORDER BY sequence",
            (f"{project}:{event}",),
        )
    ]


async def correct(flow, issue, event_id, sha, pr_number):
    """The real corrections round that durably replaces a prerequisite."""

    outcome = await flow.submit(
        issue,
        event_id,
        sha,
        flow.verdict(sha, f"feature/{issue.lower()}", pr_number, defect=True),
    )
    assert outcome.kind == "corrections_required"
    return outcome


async def succeed(flow, issue, sha, pr_number):
    """The real successor emission for the same issue."""

    flow.stage(issue, sha, pr_number=pr_number)
    return await flow.emitter.emit("demo", issue, verification=(("test", "ok"),))


@pytest.mark.asyncio
async def test_reassessed_hold_releases_only_on_the_successors_own_settlement(flow):
    """The full continuation: hold A behind B; B is corrected and B2
    succeeds it; the Merger reassesses A onto B2; a pending and then a
    failed successor still cannot release A; only the real merge and
    settlement of the finally-reassessed successor lets A resume into
    ordinary admission with its current-base check."""

    from tests.integration.test_fable_ready_acceptance import BASE

    service, identity, args, second = await setup(flow)
    saved = service.hold(**args)
    assert service.revision("demo", identity["event"]) == 1
    await flow.turns.recover_outstanding(("demo",))

    # B is corrected; B2 succeeds it in the same issue lineage.
    await correct(flow, "ENG-10", second.event.event_id, SHA_B, 15)
    b2 = await succeed(flow, "ENG-10", SHA_C, 16)

    before = snapshot(flow)
    revised = service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="the exact prerequisite was corrected; B2 carries the ordering",
    )
    # The ordering moved and nothing else did.
    assert (
        revised["before_event"],
        revised["before_candidate"],
        revised["before_issue"],
    ) == (b2.event.event_id, SHA_C, "ENG-10")
    prior_digest = flow.database.scalar(
        "SELECT manifest_digest FROM wake_deliveries WHERE event_id=?",
        (second.event.event_id,),
    )
    assert revised["superseded_prerequisite"] == {
        "event": second.event.event_id,
        "candidate": SHA_B,
        "issue": "ENG-10",
        "review_state": "corrections_required",
        "review_id": flow.database.scalar(
            "SELECT review_id FROM reviews WHERE event_id=?",
            (second.event.event_id,),
        ),
        "replacement": "review",
        "replacement_sequence": flow.database.scalar(
            "SELECT max(sequence) FROM events WHERE event_type='review.recorded' "
            "AND correlation_id=?",
            (second.event.event_id,),
        ),
        "withdrawal_lease_id": None,
        "withdrawal_writer_generation": None,
        "manifest_digest": prior_digest,
        "manifest_inode": flow.database.scalar(
            "SELECT manifest_inode FROM wake_deliveries WHERE event_id=?",
            (second.event.event_id,),
        ),
        "status": "CANDIDATE_READY",
        "base_sha": BASE,
        "branch": "feature/eng-10",
    }
    # The ordering is authorized by the durable edge the successor's own
    # registration journaled, not by any inference here.
    assert revised["succession_edge"]["predecessor_event"] == second.event.event_id
    assert revised["succession_edge"]["successor_event"] == b2.event.event_id
    assert revised["successor_identity"] == {
        "event": b2.event.event_id,
        "candidate": SHA_C,
        "issue": "ENG-10",
        "manifest_digest": flow.database.scalar(
            "SELECT manifest_digest FROM wake_deliveries WHERE event_id=?",
            (b2.event.event_id,),
        ),
        "manifest_inode": flow.database.scalar(
            "SELECT manifest_inode FROM wake_deliveries WHERE event_id=?",
            (b2.event.event_id,),
        ),
        "status": "CANDIDATE_READY",
        "base_sha": BASE,
        "branch": "feature/eng-10",
    }
    assert revised["reassessed_by"] == (
        f"{identity['thread']}:{identity['generation']}"
    )
    assert revised["revision"] == 2 == service.revision("demo", identity["event"])
    for carried in (
        "project_key",
        "event_id",
        "candidate_sha",
        "thread_id",
        "generation",
        "original_state",
        "manifest_digest",
        "verdict_json",
        "normalized_verdict_json",
        "custody",
    ):
        assert revised[carried] == saved[carried], carried
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == [
        "review.hold.created",
        "review.hold.reassessed",
    ]
    assert flow.github.merge_calls == []

    # A PENDING successor cannot release: it still occupies the reviewer.
    with pytest.raises(ReviewHoldRefused, match="occupies"):
        service.resume(**identity)

    # A FAILED successor cannot release either -- now with the reviewer
    # free, so it is the settlement predicate itself that refuses.
    await correct(flow, "ENG-10", b2.event.event_id, SHA_C, 16)
    assert wake_state(flow, b2.event.event_id) == "completed"
    assert wake_state(flow, identity["event"]) == "review_held"
    with pytest.raises(ReviewHoldRefused, match="not settled"):
        service.resume(**identity)

    # The Merger reassesses once more, onto the next real successor.
    b3 = await succeed(flow, "ENG-10", SHA_D, 17)
    third = service.reassess(
        **identity,
        successor_event=b3.event.event_id,
        expected_revision=2,
        reason="B2 was corrected in turn; B3 carries the ordering",
    )
    assert third["superseded_prerequisite"]["event"] == b2.event.event_id
    assert third["superseded_prerequisite"]["candidate"] == SHA_C
    assert third["superseded_prerequisite"]["review_state"] == "corrections_required"
    assert third["superseded_prerequisite"]["replacement"] == "review"
    assert third["successor_identity"]["candidate"] == SHA_D
    assert third["revision"] == 3
    assert third["verdict_json"] == saved["verdict_json"]

    # Its real review, merge and settlement finally release the hold.
    outcome = await flow.submit(
        "ENG-10", b3.event.event_id, SHA_D, flow.verdict(SHA_D, "feature/eng-10", 17)
    )
    assert outcome.kind == "merged"
    released = service.resume(**identity)
    assert released == {**third, "revision": 4}
    assert service.resume(**identity) == released
    assert states(flow)["ENG-9"] == "delivered"

    # A re-enters ORDINARY admission: the current-base check runs, and the
    # preserved original approval is what submits.
    consulted = []
    policy = flow.admission._base_policy

    def recording(*call):
        consulted.append(call)
        return policy(*call)

    flow.admission._base_policy = recording
    flow.stage("ENG-9", SHA_A, pr_number=14)
    result = await flow.submit("ENG-9", identity["event"], SHA_A, saved["verdict_json"])
    assert result.kind == "merged"
    assert consulted and all(call == ("demo", BASE) for call in consulted)
    assert [r["expected_head_sha"] for r in flow.github.merge_calls] == [SHA_D, SHA_A]


@pytest.mark.asyncio
async def test_a_merely_finalizing_successor_cannot_release_the_hold(flow):
    """The successor's merge crossed the GitHub boundary and left the
    settlement unresolved: approved and merging is not merged and
    settled, so the hold stays exactly where it was."""

    service, identity, args, second = await setup(flow)
    service.hold(**args)
    await flow.turns.recover_outstanding(("demo",))
    await correct(flow, "ENG-10", second.event.event_id, SHA_B, 15)
    b2 = await succeed(flow, "ENG-10", SHA_C, 16)
    service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="corrected prerequisite replaced by B2",
    )

    flow.github.merge_error = RuntimeError("transient boundary failure")
    with pytest.raises(RuntimeError, match="transient boundary failure"):
        await flow.submit(
            "ENG-10",
            b2.event.event_id,
            SHA_C,
            flow.verdict(SHA_C, "feature/eng-10", 16),
        )
    # Finalizing, not finished: approved, merging, and not completed.
    assert (
        flow.database.scalar(
            "SELECT state FROM reviews WHERE event_id=?", (b2.event.event_id,)
        )
        == "approved"
    )
    assert (
        flow.database.scalar(
            "SELECT state FROM merge_settlements WHERE event_id=?",
            (b2.event.event_id,),
        )
        == "merging"
    )
    assert wake_state(flow, b2.event.event_id) != "completed"

    before = snapshot(flow)
    with pytest.raises(ReviewHoldRefused):
        service.resume(**identity)
    assert snapshot(flow) == before
    assert states(flow)["ENG-9"] == "review_held"
    assert journal(flow, "demo", identity["event"]) == [
        "review.hold.created",
        "review.hold.reassessed",
    ]


@pytest.mark.asyncio
async def test_reassess_refuses_an_unrelated_or_identical_successor(flow):
    service, identity, args, second = await setup(flow)
    service.hold(**args)
    await flow.turns.recover_outstanding(("demo",))
    await correct(flow, "ENG-10", second.event.event_id, SHA_B, 15)
    other = await succeed(flow, "ENG-11", SHA_C, 16)

    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])

    def refused(match, **overrides):
        call = dict(identity, expected_revision=1, reason="explicit reassessment")
        call.update(overrides)
        with pytest.raises(ReviewHoldRefused, match=match):
            service.reassess(**call)

    # A different issue is never silently treated as the successor.
    refused("issue lineage", successor_event=other.event.event_id)
    # Neither is the prerequisite itself, nor an event with no wake.
    refused("current prerequisite", successor_event=second.event.event_id)
    refused("names no wake", successor_event="fable_ready-nothing")
    # Nor the held review's own event.
    refused("its own prerequisite", successor_event=identity["event"])
    # Nor a blank reason.
    refused("reason is required", successor_event=other.event.event_id, reason=" ")

    # A NEW event that still carries the replaced prerequisite's exact
    # candidate advances nothing. Production's unique index forbids two
    # live same-status wakes for one candidate, so the guard is proved
    # against a copy recorded under a distinct status.
    with flow.database.transaction() as c:
        columns = [
            d[0] for d in c.execute("SELECT * FROM wake_deliveries LIMIT 0").description
        ]
        row = dict(
            c.execute(
                "SELECT * FROM wake_deliveries WHERE project_key=? AND event_id=?",
                ("demo", second.event.event_id),
            ).fetchone()
        )
        row["event_id"] = "replay-" + row["event_id"]
        row["status"] = "FABLE_READY_REPLAY"
        c.execute(
            f"INSERT INTO wake_deliveries({','.join(columns)}) "
            f"VALUES ({','.join('?' * len(columns))})",
            tuple(row[name] for name in columns),
        )
    before = snapshot(flow)
    refused(
        "current prerequisite candidate",
        successor_event="replay-" + second.event.event_id,
    )

    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries


@pytest.mark.asyncio
async def test_reassess_refuses_a_settled_or_unreplaced_prerequisite(flow):
    """An exact prerequisite that really integrated is resumed, never
    reassessed away from."""

    service, identity, args, second = await setup(flow)
    service.hold(**args)
    await flow.turns.recover_outstanding(("demo",))
    outcome = await flow.submit(
        "ENG-10",
        second.event.event_id,
        SHA_B,
        flow.verdict(SHA_B, "feature/eng-10", 15),
    )
    assert outcome.kind == "merged"
    successor = await succeed(flow, "ENG-10", SHA_C, 16)

    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    with pytest.raises(ReviewHoldRefused, match="not durably replaced"):
        service.reassess(
            **identity,
            successor_event=successor.event.event_id,
            expected_revision=1,
            reason="the prerequisite already merged",
        )
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries
    # The supported path for a settled prerequisite is unchanged.
    assert service.resume(**identity)["before_event"] == second.event.event_id


@pytest.mark.asyncio
async def test_duplicate_reassess_returns_the_recorded_outcome(flow):
    service, identity, args, second = await setup(flow)
    service.hold(**args)
    await flow.turns.recover_outstanding(("demo",))
    await correct(flow, "ENG-10", second.event.event_id, SHA_B, 15)
    b2 = await succeed(flow, "ENG-10", SHA_C, 16)
    call = dict(
        identity,
        successor_event=b2.event.event_id,
        reason="B2 carries the ordering",
    )
    revised = service.reassess(**call, expected_revision=1)
    entries = journal(flow, "demo", identity["event"])

    # The same successor replays as a no-op whether the caller retried
    # with the revision it held or with the one the write produced.
    assert service.reassess(**call, expected_revision=1) == revised
    assert service.reassess(**call, expected_revision=2) == revised
    assert journal(flow, "demo", identity["event"]) == entries
    assert service.revision("demo", identity["event"]) == 2


@pytest.mark.asyncio
async def test_stale_expected_revision_refuses_with_zero_writes(flow):
    service, identity, args, second = await setup(flow)
    service.hold(**args)
    await flow.turns.recover_outstanding(("demo",))
    await correct(flow, "ENG-10", second.event.event_id, SHA_B, 15)
    b2 = await succeed(flow, "ENG-10", SHA_C, 16)
    service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="B2 carries the ordering",
    )
    await correct(flow, "ENG-10", b2.event.event_id, SHA_C, 16)
    b3 = await succeed(flow, "ENG-10", SHA_D, 17)

    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    total = flow.database.scalar("SELECT count(*) FROM events")
    for stale in (0, 1, 3):
        with pytest.raises(ReviewHoldRefused, match="stale hold revision"):
            service.reassess(
                **identity,
                successor_event=b3.event.event_id,
                expected_revision=stale,
                reason="a decision made against an overtaken revision",
            )
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries
    assert flow.database.scalar("SELECT count(*) FROM events") == total
    # The winning ordering is intact.
    assert service.reassess(
        **identity,
        successor_event=b3.event.event_id,
        expected_revision=2,
        reason="the current revision wins",
    )["before_candidate"] == SHA_D


@pytest.mark.asyncio
async def test_two_connections_leave_exactly_one_reassessment_winner(flow):
    from hermes_orchestrator.db import Database

    service, identity, args, second = await setup(flow)
    service.hold(**args)
    await flow.turns.recover_outstanding(("demo",))
    await correct(flow, "ENG-10", second.event.event_id, SHA_B, 15)
    b2 = await succeed(flow, "ENG-10", SHA_C, 16)
    # The losing connection's own decision names a wake that does not
    # exist yet: the compare-and-set is what refuses it, before any
    # lineage is even looked up.
    b3 = "fable_ready-eng-10-d4d4d4d4d4d4-20260828T120000"

    rival_db = Database.open(flow.root / "state.db")
    try:
        rival = ReviewHolds(
            rival_db, manifest_root=flow.manifest_root, repository=REPOSITORY
        )
        # Both connections read the same revision and decide differently.
        assert rival.revision("demo", identity["event"]) == 1
        winner = service.reassess(
            **identity,
            successor_event=b2.event.event_id,
            expected_revision=1,
            reason="this connection's decision",
        )
        before = snapshot(flow)
        entries = journal(flow, "demo", identity["event"])
        with pytest.raises(ReviewHoldRefused, match="stale hold revision"):
            rival.reassess(
                **identity,
                successor_event=b3,
                expected_revision=1,
                reason="the losing connection's decision",
            )
        assert snapshot(flow) == before
        assert journal(flow, "demo", identity["event"]) == entries
        assert rival.revision("demo", identity["event"]) == 2

        # Resume and reassessment cannot overwrite one another either:
        # once the winner's prerequisite settles and one connection
        # releases the hold, the other's reassessment writes nothing.
        flow.stage("ENG-10", SHA_C, pr_number=16)
        outcome = await flow.submit(
            "ENG-10",
            b2.event.event_id,
            SHA_C,
            flow.verdict(SHA_C, "feature/eng-10", 16),
        )
        assert outcome.kind == "merged"
        assert service.resume(**identity) == {**winner, "revision": 3}
        before = snapshot(flow)
        entries = journal(flow, "demo", identity["event"])
        with pytest.raises(ReviewHoldRefused, match="already released"):
            rival.reassess(
                **identity,
                successor_event=b3,
                expected_revision=2,
                reason="too late: the hold is released",
            )
        assert snapshot(flow) == before
        assert journal(flow, "demo", identity["event"]) == entries
    finally:
        rival_db.close()


@pytest.mark.asyncio
async def test_restart_retains_the_revised_ordering_and_original_evidence(flow):
    from hermes_orchestrator.db import Database

    service, identity, args, second = await setup(flow)
    saved = service.hold(**args)
    await flow.turns.recover_outstanding(("demo",))
    await correct(flow, "ENG-10", second.event.event_id, SHA_B, 15)
    b2 = await succeed(flow, "ENG-10", SHA_C, 16)
    revised = service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="B2 carries the ordering",
    )

    restarted_db = Database.open(flow.root / "state.db")
    try:
        restarted = ReviewHolds(
            restarted_db, manifest_root=flow.manifest_root, repository=REPOSITORY
        )
        assert restarted.revision("demo", identity["event"]) == 2
        # The revised ordering survives: the OLD prerequisite is still
        # unsettled and can never release the hold again.
        with pytest.raises(ReviewHoldRefused, match="occupies"):
            restarted.resume(**identity)
        outcome = await flow.submit(
            "ENG-10",
            b2.event.event_id,
            SHA_C,
            flow.verdict(SHA_C, "feature/eng-10", 16),
        )
        assert outcome.kind == "merged"
        released = restarted.resume(**identity)
    finally:
        restarted_db.close()

    assert released == {**revised, "revision": 3}
    assert released["verdict_json"] == saved["verdict_json"]
    assert released["normalized_verdict_json"] == saved["normalized_verdict_json"]
    assert released["custody"] == saved["custody"]
    assert released["manifest_digest"] == saved["manifest_digest"]
    assert released["superseded_prerequisite"]["event"] == second.event.event_id
    assert journal(flow, "demo", identity["event"]) == [
        "review.hold.created",
        "review.hold.reassessed",
        "review.hold.resumed",
    ]


# --- Sol correction a10f4f51 ------------------------------------------------
#
# Packet 1 durable lineage, packet 2 exact identity, packet 3 custody.
# The composed CLI entry-point coverage packet 4 asks for lives in
# tests/test_cli.py and imports the helpers below.

#: A fifth candidate, for an earlier same-issue attempt.
SHA_E = "e5" * 20


class StubProbe:
    """The bounded read-only lane probe, with a scripted measurement.

    Mirrors ``candidate_withdrawal.LaneHeadProbe``: the production
    implementation runs only read-only git commands, so a test double is
    the measurement it would have returned.
    """

    def __init__(self, *, branch="feature/eng-9", local=None, remote=None,
                 clean=True, fail=None):
        self.measurement = LaneHeadMeasurement(
            local_branch=branch,
            local_head=SHA_A if local is None else local,
            remote_head=SHA_A if remote is None else remote,
            tree_clean=clean,
        )
        self.fail = fail
        self.calls = []

    def measure(self, path, branch, remote, repo_path):
        self.calls.append((path, branch, remote, repo_path))
        if self.fail is not None:
            raise WithdrawalRefused(self.fail)
        return self.measurement


def sol_lease(
    flow,
    issue,
    sha,
    *,
    lease_id=None,
    writer_ref="thr_legacy:1",
    generation=3,
    role="sol",
):
    """The production-shaped held Sol custody of one issue's worktree."""

    lease_id = lease_id or f"lease-{issue}"
    with flow.database.transaction() as c:
        c.execute(
            "INSERT INTO worktree_leases(lease_id,project_key,issue_id,repo_path,"
            "path,branch,remote,state,acquired_at,updated_at,writer_role,"
            "writer_ref,writer_generation,submitted_candidate_sha) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                lease_id,
                "demo",
                issue,
                str(flow.root / "repo"),
                str(flow.root / f"worktree-{issue}"),
                f"feature/{issue.lower()}",
                "origin",
                "active",
                "2026-08-28T12:00:00+00:00",
                "2026-08-28T12:00:00+00:00",
                role,
                writer_ref,
                generation,
                sha,
            ),
        )
    return lease_id


def designate_aggregate(flow, *, head=SHA_A, intent="none"):
    """The project's aggregate pull request, at a known revision pair."""

    with flow.database.transaction() as c:
        c.execute(
            "INSERT INTO aggregate_pull_requests(project_key,repository,pr_number,"
            "branch,base_branch,head_sha,revision,designation_revision,"
            "designated_at,designated_by,state,updated_at,intent_state) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "demo",
                REPOSITORY,
                99,
                "aggregate/demo",
                "main",
                head,
                4,
                2,
                "2026-08-28T12:00:00+00:00",
                "operator",
                "accepting",
                "2026-08-28T12:00:00+00:00",
                intent,
            ),
        )


def cli_arguments(flow):
    """``--repo-root``/``--state-dir`` whose state directory IS this
    production-shaped flow's own, so ``cli.main`` composes the real
    review-hold / review-reassess / review-resume handlers over exactly
    these rows."""

    root = flow.root / "cli"
    config = root / "config"
    config.mkdir(parents=True, exist_ok=True)
    (config / "projects.yaml").write_text(
        "projects:\n"
        "  demo:\n"
        "    linear_team: ENG\n"
        f"    repo_path: {flow.root / 'repo'}\n"
        "    integration_branch: main\n"
        f"    github_repo: {REPOSITORY}\n",
        encoding="utf-8",
    )
    (config / "policies.yaml").write_text(
        "mode: observe\nmax_unresolved_ci_merges: 2\n", encoding="utf-8"
    )
    prompts = root / "prompts"
    prompts.mkdir(exist_ok=True)
    for name in ("claude-lead.md", "claude-harness.md", "codex-merger.md"):
        (prompts / name).write_text(f"# {name}\n", encoding="utf-8")
    return ["--repo-root", str(root), "--state-dir", str(flow.root)]


async def held_with_corrected_prerequisite(flow):
    """A held approval whose exact prerequisite was really corrected, and
    the real successor emitted for that issue. The shared starting point
    for the lineage, identity and custody cases below."""

    service, identity, args, second = await setup(flow)
    saved = service.hold(**args)
    await flow.turns.recover_outstanding(("demo",))
    await correct(flow, "ENG-10", second.event.event_id, SHA_B, 15)
    successor = await succeed(flow, "ENG-10", SHA_C, 16)
    return service, identity, saved, second, successor


def refusal(service, identity, **overrides):
    call = dict(identity, expected_revision=1, reason="explicit reassessment")
    call.update(overrides)
    with pytest.raises(ReviewHoldRefused) as caught:
        service.reassess(**call)
    return caught.value


@pytest.mark.asyncio
async def test_a_never_reviewed_prerequisite_is_replaced_only_by_its_withdrawal(
    flow,
):
    """Packet 1(b). Absence of a review row proves nothing: the live
    queued prerequisite refuses. Only the repository's complete correlated
    ``CandidateWithdrawal`` receipt pair replaces a never-reviewed
    prerequisite -- and only a candidate registered AFTER that withdrawal
    carries the durable succession edge that can take the ordering."""

    service, identity, args, second = await setup(flow)
    service.hold(**args)
    # Registered while the prerequisite was still live: no edge is
    # journaled for it, ever.
    early = await succeed(flow, "ENG-10", SHA_C, 16)
    assert succession_edge_in(
        flow.database, project_key="demo", successor_event=early.event.event_id
    ) is None

    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    unproven = refusal(service, identity, successor_event=early.event.event_id)
    assert unproven.code == "predecessor_not_replaced"
    assert "terminal withdrawn shape" in str(unproven)
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries

    # The one supported durable withdrawal, through its real service.
    lease = sol_lease(flow, "ENG-10", SHA_B, generation=4)
    outcome = CandidateWithdrawal(
        flow.database,
        EventStore(flow.database),
        StubProbe(branch="feature/eng-10", local=BASE, remote=BASE),
    ).withdraw_stale_submission(
        project_key="demo",
        issue_id="ENG-10",
        event_id=second.event.event_id,
        candidate_sha=SHA_B,
        lease_id=lease,
        expected_writer_ref="thr_legacy:1",
        expected_writer_generation=4,
        expected_restored_head=BASE,
        reason="submitted by mistake",
    )
    assert outcome.kind == "withdrawn"
    assert wake_state(flow, second.event.event_id) == "rejected"

    # The candidate registered BEFORE the withdrawal still has no edge.
    before = snapshot(flow)
    unlinked = refusal(service, identity, successor_event=early.event.event_id)
    assert unlinked.code == "successor_not_linked"
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries

    successor = await succeed(flow, "ENG-10", SHA_D, 17)
    edge = succession_edge_in(
        flow.database, project_key="demo", successor_event=successor.event.event_id
    )
    assert edge is not None
    assert edge["replacement"] == "withdrawal"
    assert edge["predecessor_event"] == second.event.event_id
    assert edge["withdrawal_lease_id"] == lease

    revised = service.reassess(
        **identity,
        successor_event=successor.event.event_id,
        expected_revision=1,
        reason="the never-reviewed prerequisite was durably withdrawn",
    )
    assert revised["before_event"] == successor.event.event_id
    assert revised["superseded_prerequisite"]["replacement"] == "withdrawal"
    assert revised["superseded_prerequisite"]["review_state"] is None
    assert revised["superseded_prerequisite"]["review_id"] is None
    assert revised["superseded_prerequisite"]["withdrawal_lease_id"] == lease
    assert revised["revision"] == 2
    assert journal(flow, "demo", identity["event"]) == [
        "review.hold.created",
        "review.hold.reassessed",
    ]


async def withdrawn_prerequisite(flow):
    """A held approval whose never-reviewed prerequisite was durably
    withdrawn, and the successor registered after that withdrawal."""

    service, identity, args, second = await setup(flow)
    service.hold(**args)
    lease = sol_lease(flow, "ENG-10", SHA_B, generation=4)
    CandidateWithdrawal(
        flow.database,
        EventStore(flow.database),
        StubProbe(branch="feature/eng-10", local=BASE, remote=BASE),
    ).withdraw_stale_submission(
        project_key="demo",
        issue_id="ENG-10",
        event_id=second.event.event_id,
        candidate_sha=SHA_B,
        lease_id=lease,
        expected_writer_ref="thr_legacy:1",
        expected_writer_generation=4,
        expected_restored_head=BASE,
        reason="submitted by mistake",
    )
    successor = await succeed(flow, "ENG-10", SHA_C, 16)
    return service, identity, lease, second, successor


#: Every identity/correlation/generation field of the two withdrawal
#: receipts, each of which must independently defeat the proof.
WITHDRAWN_RECEIPT_FIELDS = (
    "event_id",
    "candidate_sha",
    "issue_id",
    "lease_id",
    "project_key",
    "prior_writer_ref",
    "expected_writer_generation",
    "prior_writer_generation",
    "writer_generation_after",
    "expected_restored_head",
    "measured_local_head",
    "measured_remote_head",
    "reason",
    "prior_state",
)
TRANSFER_RECEIPT_FIELDS = (
    *WITHDRAWN_RECEIPT_FIELDS[:-2],
    "from_writer_role",
    "from_writer_ref",
    "to_writer_role",
    "to_writer_ref",
    "submitted_candidate_sha",
    "writer_generation",
    "reason",
)


def receipt_row(flow, event_type):
    return flow.database.execute(
        "SELECT rowid AS row_id,payload_json,correlation_id,aggregate_id FROM events "
        "WHERE event_type=? AND actor='candidate_withdrawal'",
        (event_type,),
    ).fetchone()


def rewrite_receipt(flow, event_type, *, payload=None, correlation=None,
                    aggregate=None, delete=False):
    row = receipt_row(flow, event_type)
    with flow.database.transaction() as c:
        if delete:
            c.execute("DELETE FROM events WHERE rowid=?", (row["row_id"],))
            return
        c.execute(
            "UPDATE events SET payload_json=?,correlation_id=?,aggregate_id=? "
            "WHERE rowid=?",
            (
                json.dumps(payload, sort_keys=True, separators=(",", ":"))
                if payload is not None
                else row["payload_json"],
                correlation if correlation is not None else row["correlation_id"],
                aggregate if aggregate is not None else row["aggregate_id"],
                row["row_id"],
            ),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event_type,fields",
    [
        ("wake_delivery.withdrawn", WITHDRAWN_RECEIPT_FIELDS),
        ("worktree.writer_transferred", TRANSFER_RECEIPT_FIELDS),
    ],
)
async def test_each_withdrawal_receipt_field_independently_defeats_the_proof(
    flow, event_type, fields
):
    """Packet 1(b). The no-review path reuses ``CandidateWithdrawal``'s own
    strict two-receipt predicate, so every identity, correlation and
    generation field of EITHER receipt -- mismatched, removed, or with an
    extra key -- refuses with zero writes."""

    service, identity, _lease, _b1, b2 = await withdrawn_prerequisite(flow)
    original = receipt_row(flow, event_type)
    payload = json.loads(original["payload_json"])
    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])

    def refuse(note):
        # The event count is read immediately BEFORE the call, so the
        # test's own receipt mutation (a delete, for one) is never
        # mistaken for a write by the refusal.
        total = flow.database.scalar("SELECT count(*) FROM events")
        caught = refusal(service, identity, successor_event=b2.event.event_id)
        assert caught.code == "predecessor_withdrawal_receipt_mismatch", note
        assert snapshot(flow) == before, note
        assert journal(flow, "demo", identity["event"]) == entries, note
        assert flow.database.scalar("SELECT count(*) FROM events") == total, note

    for field in fields:
        value = payload[field]
        mutated = dict(payload)
        if field == "reason" and event_type == "wake_delivery.withdrawn":
            # The withdrawal's free-text justification is bound
            # byte-for-byte only on the WITHDRAWING caller's own replay
            # (it is that caller's own argument); a third-party verifier
            # has nothing to compare a different-but-plausible text
            # against, so what it proves is that the field is present and
            # is a genuine non-empty string.
            mutated[field] = ""
        elif isinstance(value, int) and not isinstance(value, bool):
            mutated[field] = value + 1
        elif value is None:
            mutated[field] = "no-longer-null"
        else:
            mutated[field] = "drifted"
        rewrite_receipt(flow, event_type, payload=mutated)
        refuse(f"mismatched {field}")
        removed = {name: item for name, item in payload.items() if name != field}
        rewrite_receipt(flow, event_type, payload=removed)
        refuse(f"removed {field}")
        rewrite_receipt(flow, event_type, payload=dict(payload, extra="x"))
        refuse(f"extra key beside {field}")
        rewrite_receipt(flow, event_type, payload=payload)

    # The correlation and the aggregate the receipt lives on are identity
    # too: a foreign one proves nothing about THIS withdrawal.
    rewrite_receipt(flow, event_type, correlation="foreign-event")
    refuse("foreign correlation")
    rewrite_receipt(flow, event_type, correlation=original["correlation_id"])
    rewrite_receipt(flow, event_type, aggregate="wake:demo:foreign")
    refuse("foreign aggregate")
    rewrite_receipt(flow, event_type, aggregate=original["aggregate_id"])
    rewrite_receipt(flow, event_type, delete=True)
    refuse("removed receipt")


@pytest.mark.asyncio
async def test_the_exact_withdrawal_receipt_pair_succeeds_once_and_replays(flow):
    """Packet 1(b). The intact pair takes the ordering forward exactly
    once; the identical call replays without a second journal entry."""

    service, identity, _lease, _b1, b2 = await withdrawn_prerequisite(flow)
    revised = service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="the withdrawn prerequisite's own successor",
    )
    entries = journal(flow, "demo", identity["event"])
    assert entries == ["review.hold.created", "review.hold.reassessed"]
    assert service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="retried",
    ) == revised
    assert journal(flow, "demo", identity["event"]) == entries


@pytest.mark.asyncio
@pytest.mark.parametrize("live", ["pending", "claimed", "delivered", "admitted"])
async def test_every_live_never_reviewed_prerequisite_refuses(flow, live):
    """Packet 1(b), the direct-service half of the CLI-composed case: a
    prerequisite still in any live delivery state, with no review and no
    withdrawal receipt, is never treated as replaced."""

    service, identity, args, second = await setup(flow)
    service.hold(**args)
    successor = await succeed(flow, "ENG-10", SHA_C, 16)
    with flow.database.transaction() as c:
        c.execute(
            "UPDATE wake_deliveries SET state=? WHERE project_key='demo' "
            "AND event_id=?",
            (live, second.event.event_id),
        )

    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    caught = refusal(service, identity, successor_event=successor.event.event_id)
    assert caught.code == "predecessor_not_replaced"
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries


@pytest.mark.asyncio
async def test_lineage_refuses_backward_repeated_and_cyclic_successors(flow):
    """Packet 1. Corrected B1 -> B2 -> B3 advances once per replacement
    and never backwards: a traversed wake, a cycle and the held review's
    own wake all refuse with zero writes, while the real forward
    successor succeeds once and replays."""

    service, identity, _saved, b1, b2 = await held_with_corrected_prerequisite(flow)
    other = await succeed(flow, "ENG-11", SHA_E, 19)

    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    assert refusal(
        service, identity, successor_event=b1.event.event_id
    ).code == "successor_is_current_prerequisite"
    assert refusal(
        service, identity, successor_event=other.event.event_id
    ).code == "successor_wrong_issue"
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries

    first = service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="B1 was corrected; B2 carries the ordering",
    )
    assert first["revision"] == 2
    # Idempotent replay: no second event, whatever revision is offered.
    entries = journal(flow, "demo", identity["event"])
    for offered in (1, 2):
        assert service.reassess(
            **identity,
            successor_event=b2.event.event_id,
            expected_revision=offered,
            reason="retried",
        ) == first
    assert journal(flow, "demo", identity["event"]) == entries

    # B2 -> B1 is the cycle the candidate allowed; it refuses.
    before = snapshot(flow)
    assert refusal(
        service, identity, successor_event=b1.event.event_id, expected_revision=2
    ).code == "successor_already_traversed"
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries

    await correct(flow, "ENG-10", b2.event.event_id, SHA_C, 16)
    b3 = await succeed(flow, "ENG-10", SHA_D, 17)
    second = service.reassess(
        **identity,
        successor_event=b3.event.event_id,
        expected_revision=2,
        reason="B2 was corrected in turn; B3 carries the ordering",
    )
    assert second["revision"] == 3
    assert second["superseded_prerequisite"]["event"] == b2.event.event_id

    # Every previously traversed candidate stays refused.
    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    for traversed in (b1.event.event_id, b2.event.event_id):
        assert refusal(
            service, identity, successor_event=traversed, expected_revision=3
        ).code == "successor_already_traversed"
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries


@pytest.mark.asyncio
async def test_a_candidate_registered_before_the_replacement_has_no_edge(flow):
    """Packet 1. The defect this correction closes: B2 emitted while B1
    was still live and unreviewed. Correcting B1 afterwards does not
    retroactively make B2 its successor -- no edge was ever journaled for
    it, so reassessment refuses with zero writes and the hold stays at
    revision 1."""

    service, identity, args, second = await setup(flow)
    service.hold(**args)
    await flow.turns.recover_outstanding(("demo",))
    assert wake_state(flow, second.event.event_id) == "delivered"
    # Registered while B1 is delivered and before any review exists.
    early = await succeed(flow, "ENG-10", SHA_C, 16)
    assert succession_edge_in(
        flow.database, project_key="demo", successor_event=early.event.event_id
    ) is None
    # INFRA-381 correction e60dcbc8 packet 1: the corrections round below
    # now also weighs "early" (still pending) as a possible descendant
    # supersession of B1 while B1 is being corrected, so the fake git
    # must answer for that pair. "early" was registered before B1 was
    # ever reviewed and is not B1's descendant.
    flow.git.ancestor[(SHA_B, SHA_C)] = False
    await correct(flow, "ENG-10", second.event.event_id, SHA_B, 15)

    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    total = flow.database.scalar("SELECT count(*) FROM events")
    caught = refusal(service, identity, successor_event=early.event.event_id)
    assert caught.code == "successor_not_linked"
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries
    assert flow.database.scalar("SELECT count(*) FROM events") == total
    assert service.revision("demo", identity["event"]) == 1

    # A candidate registered AFTER the correction carries the edge and is
    # the one the ordering can move to.
    later = await succeed(flow, "ENG-10", SHA_D, 17)
    edge = succession_edge_in(
        flow.database, project_key="demo", successor_event=later.event.event_id
    )
    assert edge is not None
    assert (edge["predecessor_event"], edge["replacement"]) == (
        second.event.event_id,
        "review",
    )
    assert service.reassess(
        **identity,
        successor_event=later.event.event_id,
        expected_revision=1,
        reason="the corrected prerequisite's registered successor",
    )["before_candidate"] == SHA_D


def edges(flow):
    """Every recorded succession edge, oldest first."""

    return [
        json.loads(r["payload_json"])
        for r in flow.database.execute(
            "SELECT payload_json FROM events WHERE event_type=? ORDER BY sequence",
            (SUCCESSION_EVENT,),
        ).fetchall()
    ]


@pytest.mark.asyncio
async def test_one_replacement_epoch_authorizes_exactly_one_successor(flow):
    """Sol correction a989bb4d, required test 1. B1 is corrected, then B2
    AND B3 are emitted while B2 is still live and unreviewed. Only B2
    consumes B1's successor authority; B3 carries no edge, and reassessing
    B1 straight to B3 refuses with a typed reason, zero writes and a
    byte-for-byte unchanged journal and revision."""

    service, identity, _saved, b1, b2 = await held_with_corrected_prerequisite(flow)
    b3 = await succeed(flow, "ENG-10", SHA_D, 17)

    # Exactly one edge exists for B1's epoch, and it names B2.
    recorded = edges(flow)
    assert len(recorded) == 1
    assert (recorded[0]["predecessor_event"], recorded[0]["successor_event"]) == (
        b1.event.event_id,
        b2.event.event_id,
    )
    assert recorded[0]["authority_id"] == succession_authority_id(
        "demo",
        b1.event.event_id,
        "review",
        recorded[0]["replacement_sequence"],
    )
    assert (
        succession_edge_in(
            flow.database, project_key="demo", successor_event=b3.event.event_id
        )
        is None
    )

    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    total = flow.database.scalar("SELECT count(*) FROM events")
    revision = service.revision("demo", identity["event"])
    caught = refusal(service, identity, successor_event=b3.event.event_id)
    assert caught.code == "successor_not_linked"
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries
    assert flow.database.scalar("SELECT count(*) FROM events") == total
    assert service.revision("demo", identity["event"]) == revision == 1

    # The one authorized successor still moves the ordering.
    assert service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="the candidate that consumed B1's successor authority",
    )["revision"] == 2


@pytest.mark.asyncio
async def test_an_unrelated_same_issue_registration_never_gains_an_edge(flow):
    """Required test 2. A further same-issue candidate registered without
    the exact predecessor authority (B1's is already consumed by B2, and
    B2 is not replaced) records nothing and is not an eligible successor
    -- neither from B1 nor, after the ordering moves, from B2."""

    service, identity, _saved, _b1, b2 = await held_with_corrected_prerequisite(flow)
    unrelated = await succeed(flow, "ENG-10", SHA_E, 18)
    assert (
        succession_edge_in(
            flow.database, project_key="demo", successor_event=unrelated.event.event_id
        )
        is None
    )
    assert len(edges(flow)) == 1

    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    assert refusal(
        service, identity, successor_event=unrelated.event.event_id
    ).code == "successor_not_linked"
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries

    service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="B1 -> B2",
    )
    # INFRA-381 correction e60dcbc8 packet 1: the corrections round below
    # now also weighs the still-pending "unrelated" wake as a possible
    # descendant supersession of B2 while B2 is being corrected, so the
    # fake git must answer for that pair. "unrelated" carries no
    # predecessor authority from B2 and is not its descendant.
    flow.git.ancestor[(SHA_C, SHA_E)] = False
    await correct(flow, "ENG-10", b2.event.event_id, SHA_C, 16)
    # B2 is replaced now, but the unrelated wake was registered BEFORE
    # that replacement, so B2's freshly opened authority is still unclaimed
    # and the unrelated wake holds no edge to it either.
    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    assert refusal(
        service, identity, successor_event=unrelated.event.event_id,
        expected_revision=2,
    ).code == "successor_not_linked"
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries


def register_for(flow, merger, *, event_id, candidate, issue="ENG-10",
                 branch="feature/eng-10"):
    """One complete production ``register_wake`` for a fresh candidate."""

    from hermes_orchestrator.manifests import read_manifest_snapshot
    from tests.test_merger_turns import _minimal_wake

    event = _minimal_wake(
        flow.manifest_root,
        event_id=event_id,
        issue_id=issue,
        candidate_sha=candidate,
        branch=branch,
    )
    snapshot_ = read_manifest_snapshot(
        Path(event.manifest_path),
        root=flow.manifest_root,
        expected_digest=event.manifest_digest,
    )
    return merger.register_wake("demo", event, manifest=snapshot_)


@pytest.mark.asyncio
async def test_two_production_registrations_race_one_authority(flow):
    """Sol correction e3b49523, required test 3. TWO complete production
    ``CodexMerger.register_wake`` calls, on two separate ``Database``
    connections in two threads, released together by a barrier
    immediately before the call, after ONE replacement.

    A second barrier is armed inside the transaction (via the module's
    ``authority_write_hook``) after the chain tail and its FREE authority
    have been read and before the edge is inserted, so the window in
    which both registrations overlap is as wide as SQLite allows. It is
    deliberately given a timeout: ``BEGIN IMMEDIATE`` means the loser
    cannot be inside its own transaction while the winner holds the write
    lock, so the winner times out of that barrier and commits, and the
    loser then reads the already-advanced chain. Exactly one wake carries
    the edge, the other reports the typed consumed outcome, and no
    partial succession event exists either way."""

    import threading

    from hermes_orchestrator import review_holds as holds_module
    from hermes_orchestrator.codex_merger import CodexMerger
    from hermes_orchestrator.db import Database

    service, _identity, args, second = await setup(flow)
    service.hold(**args)
    await flow.turns.recover_outstanding(("demo",))
    await correct(flow, "ENG-10", second.event.event_id, SHA_B, 15)
    assert edges(flow) == []

    entrants = {
        "one": ("fable-ready-race-one", SHA_C),
        "two": ("fable-ready-race-two", SHA_D),
    }
    start = threading.Barrier(2)
    inside = threading.Barrier(2)
    results: dict[str, object] = {}
    failures: dict[str, BaseException] = {}

    def widen(authority):
        del authority
        with contextlib.suppress(threading.BrokenBarrierError):
            inside.wait(timeout=2.0)

    def run(name):
        event_id, candidate = entrants[name]
        try:
            # Each thread owns its own connection: sqlite3 keeps its
            # same-thread guard on, exactly as production does.
            database = Database.open(flow.root / "state.db")
            try:
                merger = CodexMerger(
                    rpc=flow.rpc,
                    database=database,
                    projects=flow.projects,
                    prompt_file=Path("prompts/codex-merger.md"),
                    now=lambda: NOW,
                )
                start.wait(timeout=20.0)
                results[name] = register_for(
                    flow, merger, event_id=event_id, candidate=candidate
                )
            finally:
                database.close()
        except BaseException as error:  # pragma: no cover - reported below
            failures[name] = error
            start.abort()
            inside.abort()

    holds_module.authority_write_hook = widen
    try:
        threads = [
            threading.Thread(target=run, args=(name,), daemon=True)
            for name in entrants
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60.0)
            assert not thread.is_alive()
    finally:
        holds_module.authority_write_hook = None
    assert not failures, failures
    assert set(results) == {"one", "two"}

    outcomes = sorted(registration.succession for registration in results.values())
    assert outcomes == [SUCCESSION_AUTHORITY_CONSUMED, SUCCESSION_RECORDED]
    winner = next(
        name
        for name, registration in results.items()
        if registration.succession == SUCCESSION_RECORDED
    )
    # BOTH wakes are durably registered; only one carries an edge.
    for event_id, _candidate in entrants.values():
        assert wake_state(flow, event_id) is not None
    recorded = edges(flow)
    assert len(recorded) == 1
    assert recorded[0]["predecessor_event"] == second.event.event_id
    assert recorded[0]["successor_event"] == entrants[winner][0]
    assert recorded[0]["authority_id"] == succession_authority_id(
        "demo", second.event.event_id, "review", recorded[0]["replacement_sequence"]
    )
    # The loser left nothing at all behind.
    loser = "two" if winner == "one" else "one"
    assert (
        succession_edge_in(
            flow.database, project_key="demo", successor_event=entrants[loser][0]
        )
        is None
    )
    assert flow.database.scalar(
        "SELECT count(*) FROM events WHERE event_type=?", (SUCCESSION_EVENT,)
    ) == 1


@pytest.mark.asyncio
async def test_the_exact_successor_replays_its_own_edge(flow):
    """Replay of the winning registration is idempotent: the same edge
    comes back and no second event is appended."""

    _service, _identity, _saved, _b1, b2 = await held_with_corrected_prerequisite(
        flow
    )
    total = flow.database.scalar("SELECT count(*) FROM events")
    with flow.database.transaction() as c:
        replay = record_succession_in(
            c,
            EventStore(flow.database),
            project_key="demo",
            successor_event=b2.event.event_id,
            issue_id="ENG-10",
            successor_candidate=SHA_C,
        )
    assert replay.kind == SUCCESSION_REPLAYED
    assert replay.edge is not None
    assert replay.edge["successor_event"] == b2.event.event_id
    assert len(edges(flow)) == 1
    assert flow.database.scalar("SELECT count(*) FROM events") == total


@pytest.mark.asyncio
async def test_an_unrelated_corrected_wake_never_diverts_the_chain(flow):
    """Sol correction e3b49523, required test 1. B2 consumes B1; the
    unrelated B3 is registered with no edge; B2 is corrected; B3 is
    corrected LATER, so its replacement receipt is the issue's newest.
    The next registration must still bind to B2 -- the active chain tail
    -- and the hold must advance B1 -> B2 -> B4 rather than stranding."""

    service, identity, _saved, _b1, b2 = await held_with_corrected_prerequisite(flow)
    b3 = await succeed(flow, "ENG-10", SHA_D, 17)
    assert (
        succession_edge_in(
            flow.database, project_key="demo", successor_event=b3.event.event_id
        )
        is None
    )

    # INFRA-381 correction e60dcbc8 packet 1: the corrections round below
    # now also weighs the still-pending b3 as a possible descendant
    # supersession of B2 while B2 is being corrected, so the fake git
    # must answer for that pair. b3 is the unrelated wake this test's
    # docstring says never diverts the chain -- not B2's descendant.
    flow.git.ancestor[(SHA_C, SHA_D)] = False
    await correct(flow, "ENG-10", b2.event.event_id, SHA_C, 16)
    await flow.turns.recover_outstanding(("demo",))
    await correct(flow, "ENG-10", b3.event.event_id, SHA_D, 17)
    # B3's replacement really IS the newest for this issue.
    assert flow.database.scalar(
        "SELECT max(sequence) FROM events WHERE event_type='review.recorded' "
        "AND correlation_id=?",
        (b3.event.event_id,),
    ) > flow.database.scalar(
        "SELECT max(sequence) FROM events WHERE event_type='review.recorded' "
        "AND correlation_id=?",
        (b2.event.event_id,),
    )

    b4 = await succeed(flow, "ENG-10", SHA_E, 18)
    edge = succession_edge_in(
        flow.database, project_key="demo", successor_event=b4.event.event_id
    )
    assert edge is not None
    assert edge["predecessor_event"] == b2.event.event_id
    assert edge["predecessor_candidate"] == SHA_C

    # The hold walks the real chain and is never stranded.
    assert service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="B1 -> B2",
    )["revision"] == 2
    advanced = service.reassess(
        **identity,
        successor_event=b4.event.event_id,
        expected_revision=2,
        reason="B2 -> B4",
    )
    assert advanced["revision"] == 3
    assert advanced["superseded_prerequisite"]["event"] == b2.event.event_id
    assert advanced["before_event"] == b4.event.event_id


@pytest.mark.asyncio
async def test_an_unrelated_withdrawn_wake_never_diverts_the_chain(flow):
    """Required test 2: the same branch, with WITHDRAWAL as the unrelated
    wake's replacement proof. It neither consumes the legitimate tail's
    authority nor becomes the chain head."""

    service, identity, _saved, _b1, b2 = await held_with_corrected_prerequisite(flow)
    stray = await succeed(flow, "ENG-10", SHA_D, 17)
    assert wake_state(flow, stray.event.event_id) == "pending"

    lease = sol_lease(flow, "ENG-10", SHA_D, generation=4)
    outcome = CandidateWithdrawal(
        flow.database,
        EventStore(flow.database),
        StubProbe(branch="feature/eng-10", local=BASE, remote=BASE),
    ).withdraw_stale_submission(
        project_key="demo",
        issue_id="ENG-10",
        event_id=stray.event.event_id,
        candidate_sha=SHA_D,
        lease_id=lease,
        expected_writer_ref="thr_legacy:1",
        expected_writer_generation=4,
        expected_restored_head=BASE,
        reason="an unrelated stray candidate",
    )
    assert outcome.kind == "withdrawn"
    assert (
        succession_edge_in(
            flow.database, project_key="demo", successor_event=stray.event.event_id
        )
        is None
    )

    await correct(flow, "ENG-10", b2.event.event_id, SHA_C, 16)
    b4 = await succeed(flow, "ENG-10", SHA_E, 18)
    edge = succession_edge_in(
        flow.database, project_key="demo", successor_event=b4.event.event_id
    )
    assert edge is not None
    assert edge["predecessor_event"] == b2.event.event_id
    assert edge["replacement"] == "review"
    assert len(edges(flow)) == 2

    assert service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="B1 -> B2",
    )["revision"] == 2
    assert service.reassess(
        **identity,
        successor_event=b4.event.event_id,
        expected_revision=2,
        reason="B2 -> B4",
    )["revision"] == 3


@pytest.mark.asyncio
async def test_registration_reports_its_typed_succession_outcome(flow):
    """The outcome vocabulary really is carried back on
    ``WakeRegistration.succession`` through the real registration path."""

    from hermes_orchestrator.manifests import read_manifest_snapshot
    from tests.test_merger_turns import _minimal_wake

    _service, _identity, _saved, _b1, _b2 = await held_with_corrected_prerequisite(
        flow
    )

    def register(event_id, candidate):
        event = _minimal_wake(
            flow.manifest_root,
            event_id=event_id,
            issue_id="ENG-10",
            candidate_sha=candidate,
            branch="feature/eng-10",
        )
        snapshot_ = read_manifest_snapshot(
            Path(event.manifest_path),
            root=flow.manifest_root,
            expected_digest=event.manifest_digest,
        )
        return flow.merger.register_wake("demo", event, manifest=snapshot_)

    consumed = register("fable-ready-rival-one", SHA_D)
    assert consumed.succession == SUCCESSION_AUTHORITY_CONSUMED
    assert len(edges(flow)) == 1

    # A different issue with no replaced predecessor journals nothing.
    fresh = _minimal_wake(
        flow.manifest_root,
        event_id="fable-ready-fresh-issue",
        issue_id="ENG-12",
        candidate_sha=SHA_E,
        branch="feature/eng-12",
    )
    registration = flow.merger.register_wake(
        "demo",
        fresh,
        manifest=read_manifest_snapshot(
            Path(fresh.manifest_path),
            root=flow.manifest_root,
            expected_digest=fresh.manifest_digest,
        ),
    )
    # A different issue that no live hold names has no chain at all.
    assert registration.succession == SUCCESSION_NO_CHAIN_ANCHOR
    assert len(edges(flow)) == 1


@pytest.mark.asyncio
async def test_the_chain_advances_only_as_each_link_is_replaced(flow):
    """Required test 4. B1 -> B2 -> B3 is valid only once B2 is itself
    durably replaced, and the exact replay of each link is idempotent."""

    service, identity, _saved, _b1, b2 = await held_with_corrected_prerequisite(flow)
    b3 = await succeed(flow, "ENG-10", SHA_D, 17)
    assert (
        succession_edge_in(
            flow.database, project_key="demo", successor_event=b3.event.event_id
        )
        is None
    )
    # While B1 is still the prerequisite, B3 is unlinked: the ordering
    # cannot skip the candidate that consumed B1's authority.
    before = snapshot(flow)
    assert refusal(
        service, identity, successor_event=b3.event.event_id
    ).code == "successor_not_linked"
    assert snapshot(flow) == before

    first = service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="B1 -> B2",
    )
    entries = journal(flow, "demo", identity["event"])
    assert service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="replayed",
    ) == first
    assert journal(flow, "demo", identity["event"]) == entries

    # With B2 the prerequisite and still live, nothing can move at all.
    before = snapshot(flow)
    assert refusal(
        service, identity, successor_event=b3.event.event_id, expected_revision=2
    ).code == "predecessor_not_replaced"
    assert snapshot(flow) == before

    # Replacing B2 opens B2's own epoch; the NEXT registration takes it.
    # INFRA-381 correction e60dcbc8 packet 1: the corrections round below
    # now also weighs the still-pending b3 as a possible descendant
    # supersession of B2 while B2 is being corrected, so the fake git
    # must answer for that pair. b3 was already proven unlinked to B1
    # above and is not B2's descendant either.
    flow.git.ancestor[(SHA_C, SHA_D)] = False
    await correct(flow, "ENG-10", b2.event.event_id, SHA_C, 16)
    b4 = await succeed(flow, "ENG-10", SHA_E, 18)
    edge = succession_edge_in(
        flow.database, project_key="demo", successor_event=b4.event.event_id
    )
    assert edge is not None
    assert edge["predecessor_event"] == b2.event.event_id
    assert edge["authority_id"] == succession_authority_id(
        "demo", b2.event.event_id, "review", edge["replacement_sequence"]
    )
    second = service.reassess(
        **identity,
        successor_event=b4.event.event_id,
        expected_revision=2,
        reason="B2 -> B4",
    )
    assert second["revision"] == 3
    entries = journal(flow, "demo", identity["event"])
    assert service.reassess(
        **identity,
        successor_event=b4.event.event_id,
        expected_revision=2,
        reason="replayed",
    ) == second
    assert journal(flow, "demo", identity["event"]) == entries


@pytest.mark.asyncio
async def test_a_skipped_candidate_cannot_take_the_ordering(flow):
    """Packet 1. The chain is walked one link at a time: with the hold
    still on B1, B3 -- whose edge names B2 -- authorizes nothing, and B2
    (whose edge names B1) is the one supported next step."""

    service, identity, _saved, _b1, b2 = await held_with_corrected_prerequisite(flow)
    await correct(flow, "ENG-10", b2.event.event_id, SHA_C, 16)
    b3 = await succeed(flow, "ENG-10", SHA_D, 17)
    assert succession_edge_in(
        flow.database, project_key="demo", successor_event=b3.event.event_id
    )["predecessor_event"] == b2.event.event_id

    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    total = flow.database.scalar("SELECT count(*) FROM events")
    caught = refusal(service, identity, successor_event=b3.event.event_id)
    assert caught.code == "successor_not_linked"
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries
    assert flow.database.scalar("SELECT count(*) FROM events") == total
    assert service.revision("demo", identity["event"]) == 1

    # One link at a time: B1 -> B2 first, and only then B2 -> B3.
    assert service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="the first link",
    )["revision"] == 2
    assert service.reassess(
        **identity,
        successor_event=b3.event.event_id,
        expected_revision=2,
        reason="the second link",
    )["revision"] == 3


@pytest.mark.asyncio
async def test_a_forged_or_foreign_succession_edge_is_refused(flow):
    """Packet 1. The edge is identity, not a flag: one that names a
    different predecessor, candidate, issue or successor authorizes
    nothing, and neither does one whose recorded replacement disagrees
    with what the prerequisite proves now."""

    service, identity, _saved, _b1, b2 = await held_with_corrected_prerequisite(
        flow
    )
    row = flow.database.execute(
        "SELECT rowid AS row_id,payload_json FROM events WHERE event_type=? AND "
        "correlation_id=?",
        ("wake.succession_recorded", b2.event.event_id),
    ).fetchone()
    assert row is not None
    edge = json.loads(row["payload_json"])

    def rewrite(**changes):
        with flow.database.transaction() as c:
            c.execute(
                "UPDATE events SET payload_json=? WHERE rowid=?",
                (
                    json.dumps(
                        {**edge, **changes}, sort_keys=True, separators=(",", ":")
                    ),
                    row["row_id"],
                ),
            )

    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    for changes, code in (
        # Anything the decoder can disprove from the durable row is
        # malformed, not merely mismatched.
        ({"predecessor_event": "foreign"}, "succession_edge_malformed"),
        ({"predecessor_candidate": SHA_E}, "succession_edge_malformed"),
        ({"issue_id": "ENG-11"}, "succession_edge_malformed"),
        ({"successor_event": "foreign"}, "succession_edge_malformed"),
        ({"successor_candidate": SHA_E}, "succession_edge_malformed"),
        ({"replacement": "withdrawal"}, "succession_edge_malformed"),
        ({"replacement_sequence": 1}, "succession_edge_malformed"),
        # These two are outside the epoch authority, so the edge still
        # decodes and reassessment's own binding is what refuses.
        ({"replacement_review_id": "review:foreign"}, "successor_edge_mismatch"),
        ({"withdrawal_lease_id": "lease-x"}, "successor_edge_mismatch"),
    ):
        rewrite(**changes)
        caught = refusal(service, identity, successor_event=b2.event.event_id)
        assert caught.code == code, changes
        assert snapshot(flow) == before, changes
        assert journal(flow, "demo", identity["event"]) == entries, changes
    rewrite()
    assert service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="the intact edge",
    )["revision"] == 2


@pytest.mark.asyncio
async def test_an_earlier_same_issue_attempt_is_not_the_forward_successor(flow):
    """Packet 1. An earlier same-issue attempt, already adjudicated long
    before this replacement, carries an edge to ITS own predecessor (or
    none at all) -- never one naming this hold's prerequisite -- so it can
    never be taken as the successor, even though this hold never traversed
    it."""

    await flow.merger.ensure_thread("demo")
    # An earlier ENG-10 attempt, reviewed and corrected before the hold.
    flow.stage("ENG-10", SHA_E, pr_number=13)
    earlier = await flow.emitter.emit("demo", "ENG-10", verification=(("test", "ok"),))
    await correct(flow, "ENG-10", earlier.event.event_id, SHA_E, 13)

    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    first = await flow.emitter.emit("demo", "ENG-9", verification=(("test", "ok"),))
    flow.stage("ENG-10", SHA_B, pr_number=15)
    second = await flow.emitter.emit("demo", "ENG-10", verification=(("test", "ok"),))
    channel = flow.merger.read_channel("demo")
    service = ReviewHolds(
        flow.database, manifest_root=flow.manifest_root, repository=REPOSITORY
    )
    identity = dict(
        project="demo",
        event=first.event.event_id,
        candidate=SHA_A,
        thread=channel.thread_id,
        generation=channel.generation,
    )
    service.hold(
        **identity,
        before_event=second.event.event_id,
        verdict_json=flow.verdict(SHA_A, branch, 14),
        reason="preserve active recovery",
    )
    await flow.turns.recover_outstanding(("demo",))
    await correct(flow, "ENG-10", second.event.event_id, SHA_B, 15)
    successor = await succeed(flow, "ENG-10", SHA_C, 16)

    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    caught = refusal(service, identity, successor_event=earlier.event.event_id)
    assert caught.code == "successor_not_linked"
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries

    # The real forward successor still advances the ordering exactly once.
    revised = service.reassess(
        **identity,
        successor_event=successor.event.event_id,
        expected_revision=1,
        reason="the corrected prerequisite's own successor",
    )
    assert revised["before_candidate"] == SHA_C


def manifest_file(flow, event_id):
    return flow.manifest_root / f"{event_id}.json"


#: The advisory stat columns INFRA-411 removed from every blocking
#: comparison. They are still written, and never read as authority.
IDENTITY_COLUMNS = (
    "manifest_device",
    "manifest_inode",
    "manifest_size",
    "manifest_mtime_ns",
    "manifest_mode",
)


def stored_identity(flow, event_id):
    """The advisory stat columns the wake row records for ``event_id``."""

    row = flow.database.execute(
        "SELECT " + ", ".join(IDENTITY_COLUMNS) + " FROM wake_deliveries "
        "WHERE project_key='demo' AND event_id=?",
        (event_id,),
    ).fetchone()
    return tuple(row)


def relocate_manifest(flow, event_id):
    """Replace one sealed manifest with a BYTE-IDENTICAL file at a new
    inode, preserving its mode and mtime, so the content digest still
    matches and only the stat record has moved -- exactly what restoring
    or relocating the state directory does to every manifest."""

    path = manifest_file(flow, event_id)
    data = path.read_bytes()
    stat = path.stat()
    path.unlink()
    path.write_bytes(data)
    os.chmod(path, stat.st_mode)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert path.read_bytes() == data
    assert path.stat().st_ino != stat.st_ino


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["predecessor", "successor"])
@pytest.mark.parametrize(
    "drift",
    [
        "manifest_device",
        "manifest_inode",
        "manifest_size",
        "manifest_mtime_ns",
        "manifest_mode",
        "same_bytes_new_inode",
    ],
)
async def test_a_stat_drift_alone_never_refuses_a_reassessment(flow, end, drift):
    """INFRA-411 acceptance at the sealed-manifest entry point.

    A reboot renumbers ``st_dev``, and restoring or relocating the state
    directory republishes every manifest byte-for-byte at a new inode --
    including, here, the sealed manifest of either end. The content
    digest and the whole immutable payload are unchanged, so the
    reassessment proceeds with no operator action.
    """

    service, identity, _saved, b1, b2 = await held_with_corrected_prerequisite(flow)
    target = b1 if end == "predecessor" else b2
    if drift == "same_bytes_new_inode":
        relocate_manifest(flow, target.event.event_id)
    else:
        with flow.database.transaction() as c:
            c.execute(
                f"UPDATE wake_deliveries SET {drift} = {drift} + 1 "
                "WHERE project_key='demo' AND event_id=?",
                (target.event.event_id,),
            )
    stale = stored_identity(flow, target.event.event_id)

    revised = service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="the exact prerequisite was corrected; B2 carries the ordering",
    )

    assert revised["before_event"] == b2.event.event_id
    # Nothing corrected the advisory columns either.
    assert stored_identity(flow, target.event.event_id) == stale


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["predecessor", "successor"])
@pytest.mark.parametrize(
    "column,value",
    [
        # INFRA-411: the advisory stat columns are deliberately absent --
        # the acceptance test above proves each of them SETTLES. What is
        # left is the content digest and the immutable payload.
        ("status", "FABLE_BLOCKED"),
        ("manifest_digest", "0" * 64),
        ("base_sha", "9" * 40),
        ("branch", "feature/rewritten"),
    ],
)
async def test_every_registered_identity_field_is_reproven(flow, end, column, value):
    """Packet 2. Each BLOCKING registered field of EITHER end --
    including the wake's own ``status``, which ordinary admission also
    binds -- independently refuses with zero writes."""

    service, identity, _saved, b1, b2 = await held_with_corrected_prerequisite(flow)
    target = b1 if end == "predecessor" else b2
    with flow.database.transaction() as c:
        c.execute(
            f"UPDATE wake_deliveries SET {column}=? WHERE project_key='demo' "
            "AND event_id=?",
            (value, target.event.event_id),
        )

    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    total = flow.database.scalar("SELECT count(*) FROM events")
    caught = refusal(service, identity, successor_event=b2.event.event_id)
    assert caught.code == f"{end}_manifest_mismatch"
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries
    assert flow.database.scalar("SELECT count(*) FROM events") == total


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "column,value,code",
    [
        ("candidate_sha", SHA_E, "predecessor_identity_mismatch"),
        ("issue_id", "ENG-11", "predecessor_identity_mismatch"),
    ],
)
async def test_a_drifted_predecessor_wake_identity_refuses(flow, column, value, code):
    """Packet 2. The recorded prerequisite wake must still carry the held
    prerequisite's exact candidate and issue."""

    service, identity, _saved, b1, b2 = await held_with_corrected_prerequisite(flow)
    with flow.database.transaction() as c:
        c.execute(
            f"UPDATE wake_deliveries SET {column}=? WHERE project_key='demo' "
            "AND event_id=?",
            (value, b1.event.event_id),
        )
    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    caught = refusal(service, identity, successor_event=b2.event.event_id)
    assert caught.code == code
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"aggregate_id": "review:foreign"},
        {"correlation_id": "foreign-event"},
        {"payload": {"issue_id": "ENG-11"}},
        {"payload": {"reviewed_sha": SHA_E}},
        {"delete": True},
    ],
)
async def test_the_predecessor_recording_receipt_is_bound_on_every_identity(
    flow, change
):
    """Packet 2. The ``review.recorded`` receipt is the prerequisite
    review's replacement anchor only when it sits on that exact review's
    aggregate, correlates to that exact wake event, and names that exact
    issue and reviewed sha."""

    service, identity, _saved, b1, b2 = await held_with_corrected_prerequisite(flow)
    row = flow.database.execute(
        "SELECT rowid AS row_id,payload_json,correlation_id,aggregate_id FROM events "
        "WHERE event_type='review.recorded' AND correlation_id=?",
        (b1.event.event_id,),
    ).fetchone()
    assert row is not None
    with flow.database.transaction() as c:
        if change.get("delete"):
            c.execute("DELETE FROM events WHERE rowid=?", (row["row_id"],))
        else:
            payload = json.loads(row["payload_json"])
            payload.update(change.get("payload", {}))
            c.execute(
                "UPDATE events SET payload_json=?,correlation_id=?,aggregate_id=? "
                "WHERE rowid=?",
                (
                    json.dumps(payload, sort_keys=True, separators=(",", ":")),
                    change.get("correlation_id", row["correlation_id"]),
                    change.get("aggregate_id", row["aggregate_id"]),
                    row["row_id"],
                ),
            )

    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    caught = refusal(service, identity, successor_event=b2.event.event_id)
    assert caught.code == "predecessor_replacement_unjournaled"
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries
    assert service.revision("demo", identity["event"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "column,value",
    [
        ("candidate_sha", SHA_D),
        ("base_sha", "9" * 40),
        ("branch", "feature/rewritten"),
        ("manifest_digest", "0" * 64),
    ],
)
async def test_reassess_refuses_a_successor_whose_sealed_manifest_disagrees(
    flow, column, value
):
    """Packet 2. The successor is re-proven against its own sealed
    manifest snapshot -- stored digest, event, candidate, base, branch and
    issue -- inside the decision, so a wake row that ordinary admission
    could never admit can never carry the ordering either."""

    service, identity, _saved, _b1, b2 = await held_with_corrected_prerequisite(flow)
    with flow.database.transaction() as c:
        c.execute(
            f"UPDATE wake_deliveries SET {column}=? WHERE project_key='demo' "
            "AND event_id=?",
            (value, b2.event.event_id),
        )

    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    caught = refusal(service, identity, successor_event=b2.event.event_id)
    assert caught.code == "successor_manifest_mismatch"
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries


@pytest.mark.asyncio
async def test_reassess_refuses_a_successor_whose_manifest_is_gone(flow):
    """Packet 2. A deleted immutable manifest is missing evidence, never
    absent objection."""

    service, identity, _saved, _b1, b2 = await held_with_corrected_prerequisite(flow)
    manifest_file(flow, b2.event.event_id).unlink()

    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    caught = refusal(service, identity, successor_event=b2.event.event_id)
    assert caught.code == "successor_manifest_mismatch"
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "column,value,code",
    [
        ("reviewed_sha", SHA_D, "predecessor_review_identity_mismatch"),
        ("issue_id", "ENG-11", "predecessor_review_identity_mismatch"),
    ],
)
async def test_reassess_refuses_a_predecessor_review_that_is_not_the_hold(
    flow, column, value, code
):
    """Packet 2. A replacement-looking review state is not enough: the
    review must still carry the hold payload's exact issue and reviewed
    sha, and the prior journal entry stays authoritative."""

    service, identity, _saved, b1, b2 = await held_with_corrected_prerequisite(flow)
    with flow.database.transaction() as c:
        c.execute(
            f"UPDATE reviews SET {column}=? WHERE project_key='demo' AND event_id=?",
            (value, b1.event.event_id),
        )

    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    caught = refusal(service, identity, successor_event=b2.event.event_id)
    assert caught.code == code
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries
    # The recorded hold is still exactly what it was.
    assert service.revision("demo", identity["event"]) == 1


@pytest.mark.asyncio
async def test_reassess_refuses_a_drifted_predecessor_wake_or_manifest(flow):
    """Packet 2. The replaced prerequisite end is re-proven too."""

    service, identity, _saved, b1, b2 = await held_with_corrected_prerequisite(flow)
    manifest_file(flow, b1.event.event_id).unlink()
    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    assert refusal(
        service, identity, successor_event=b2.event.event_id
    ).code == "predecessor_manifest_mismatch"
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries

    with flow.database.transaction() as c:
        c.execute(
            "UPDATE wake_deliveries SET candidate_sha=? WHERE project_key='demo' "
            "AND event_id=?",
            (SHA_E, b1.event.event_id),
        )
    before = snapshot(flow)
    assert refusal(
        service, identity, successor_event=b2.event.event_id
    ).code == "predecessor_identity_mismatch"
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries


@pytest.mark.asyncio
async def test_a_reassessment_event_carries_both_proven_identities(flow):
    """Packet 2. The journal carries the PROVEN predecessor and successor
    identities -- manifest digest, base and branch for both ends -- not
    unverified wake fields, on the write and on its replay."""

    service, identity, _saved, b1, b2 = await held_with_corrected_prerequisite(flow)
    revised = service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="B1 was corrected",
    )
    recorded = json.loads(
        flow.database.scalar(
            "SELECT payload_json FROM events WHERE aggregate_type='review_hold' "
            "AND event_type='review.hold.reassessed' AND aggregate_id=?",
            (f"demo:{identity['event']}",),
        )
    )
    assert recorded == revised
    digests = dict(
        flow.database.execute(
            "SELECT event_id,manifest_digest FROM wake_deliveries WHERE "
            "project_key='demo'"
        ).fetchall()
    )
    assert recorded["successor_identity"]["manifest_digest"] == (
        digests[b2.event.event_id]
    )
    assert recorded["superseded_prerequisite"]["manifest_digest"] == (
        digests[b1.event.event_id]
    )
    assert recorded["before_manifest_digest"] == digests[b2.event.event_id]
    # The replay returns the same recorded, proven identities.
    assert service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="retried",
    ) == recorded


# --- packet 3: leased custody and aggregate publication ---------------------


async def held_under_sol_custody(flow, *, probe=None, aggregate=None):
    """A held approval whose issue really is under Sol worktree custody."""

    service, identity, args, second = await setup(flow)
    lease = sol_lease(flow, "ENG-9", SHA_A)
    if aggregate is not None:
        designate_aggregate(flow, intent=aggregate)
    service = ReviewHolds(
        flow.database,
        manifest_root=flow.manifest_root,
        repository=REPOSITORY,
        probe=probe if probe is not None else StubProbe(),
    )
    saved = service.hold(**args)
    await flow.turns.recover_outstanding(("demo",))
    await correct(flow, "ENG-10", second.event.event_id, SHA_B, 15)
    successor = await succeed(flow, "ENG-10", SHA_C, 16)
    return service, identity, saved, lease, second, successor


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "probe,code",
    [
        (StubProbe(clean=False), "custody_tree_dirty"),
        (StubProbe(branch="feature/elsewhere"), "custody_wrong_branch"),
        (StubProbe(local=SHA_D), "custody_local_head_drift"),
        (StubProbe(remote=SHA_D), "custody_remote_head_drift"),
        (StubProbe(fail="git_probe_failed"), "custody_probe_failed"),
    ],
)
async def test_a_drifted_leased_checkout_refuses_reassessment(flow, probe, code):
    """Packet 3. A dirty tree, a wrong branch, a local-head drift and a
    live remote-head drift each leave the custody ROWS byte-identical, so
    only the bounded git measurement can see them -- and each refuses with
    zero database and event writes."""

    service, identity, _saved, _lease, _b1, b2 = await held_under_sol_custody(flow)
    service._probe = probe

    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    total = flow.database.scalar("SELECT count(*) FROM events")
    caught = refusal(service, identity, successor_event=b2.event.event_id)
    assert caught.code == code
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries
    assert flow.database.scalar("SELECT count(*) FROM events") == total


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "column,value,code",
    [
        ("submitted_candidate_sha", SHA_D, "custody_lease_drift"),
        ("writer_role", "fable", "custody_lease_drift"),
        ("writer_ref", None, "custody_lease_drift"),
        ("cleanup_owner", "checkpoint:x", "custody_lease_claimed"),
        ("writer_generation", 9, "held_custody_changed"),
    ],
)
async def test_lease_identity_drift_refuses_reassessment(flow, column, value, code):
    """Packet 3. The Sol writer identity is exact: role, ref, generation
    and submitted sha. A submitted-sha, role or ref drift is caught by
    the pre-transaction lease measurement; a generation drift is caught by
    the recorded-custody comparison. Either way: a typed refusal and
    nothing written."""

    service, identity, _saved, lease, _b1, b2 = await held_under_sol_custody(flow)
    with flow.database.transaction() as c:
        c.execute(
            f"UPDATE worktree_leases SET {column}=? WHERE lease_id=?",
            (value, lease),
        )

    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    total = flow.database.scalar("SELECT count(*) FROM events")
    caught = refusal(service, identity, successor_event=b2.event.event_id)
    assert caught.code == code
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries
    assert flow.database.scalar("SELECT count(*) FROM events") == total


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", ["pending", "pushed"])
async def test_a_pending_publication_intent_refuses_reassessment(flow, intent):
    """Packet 3. A concurrent aggregate publication is never raced: the
    refusal names the supported reconciliation."""

    service, identity, _saved, _lease, _b1, b2 = await held_under_sol_custody(
        flow, aggregate=intent
    )
    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    caught = refusal(service, identity, successor_event=b2.event.event_id)
    assert caught.code == "aggregate_publication_pending"
    assert "aggregate-pr reconcile" in str(caught)
    assert snapshot(flow) == before
    assert journal(flow, "demo", identity["event"]) == entries


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "column", ["designation_revision", "revision", "head_sha", "intent_state"]
)
async def test_an_aggregate_change_between_measurement_and_write_refuses(
    flow, column
):
    """Packet 3. Two connections: the aggregate authority commits between
    the reassessment's measurement and its transaction. Exactly one wins
    -- the aggregate writer -- and the loser refuses with the documented
    recovery and no partial state."""

    from hermes_orchestrator.db import Database

    service, identity, _saved, _lease, _b1, b2 = await held_under_sol_custody(
        flow, aggregate="none"
    )
    rival_db = Database.open(flow.root / "state.db")
    measured = service._measure
    value = {"head_sha": SHA_D, "intent_state": "pending"}.get(column)

    def racing(project, issue, held):
        outcome = measured(project, issue, held)
        with rival_db.transaction() as c:
            if value is None:
                c.execute(
                    f"UPDATE aggregate_pull_requests SET {column}={column}+1 "
                    "WHERE project_key='demo'"
                )
            else:
                c.execute(
                    f"UPDATE aggregate_pull_requests SET {column}=? "
                    "WHERE project_key='demo'",
                    (value,),
                )
        return outcome

    try:
        service._measure = racing
        before = snapshot(flow)
        entries = journal(flow, "demo", identity["event"])
        caught = refusal(service, identity, successor_event=b2.event.event_id)
        assert caught.code == "aggregate_revision_drift"
        assert "aggregate-pr reconcile" in str(caught)
        assert snapshot(flow) == before
        assert journal(flow, "demo", identity["event"]) == entries
        # The aggregate authority's write is the one that stands.
        assert rival_db.scalar(
            f"SELECT {column} FROM aggregate_pull_requests WHERE project_key='demo'"
        ) == (value if value is not None else {"designation_revision": 3,
                                               "revision": 5}[column])
    finally:
        rival_db.close()


@pytest.mark.asyncio
async def test_clean_custody_survives_reassessment_and_replay(flow):
    """Packet 3. A clean, exact Sol lease with no conflicting publication
    state: the ordering moves and every custody row -- work claims,
    worktree leases, the leased checkout and the aggregate -- is preserved
    byte-for-byte, on the write and on its replay."""

    probe = StubProbe()
    service, identity, _saved, _lease, _b1, b2 = await held_under_sol_custody(
        flow, probe=probe, aggregate="none"
    )
    custody_before = [
        dict(r) for r in flow.database.execute("SELECT * FROM worktree_leases")
    ]
    aggregate_before = [
        dict(r)
        for r in flow.database.execute("SELECT * FROM aggregate_pull_requests")
    ]
    claims_before = [
        dict(r) for r in flow.database.execute("SELECT * FROM work_claims")
    ]

    revised = service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="B1 was corrected under preserved Sol custody",
    )
    assert revised["revision"] == 2
    assert probe.calls == [
        (
            str(flow.root / "worktree-ENG-9"),
            "feature/eng-9",
            "origin",
            str(flow.root / "repo"),
        )
    ]
    assert service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="retried",
    ) == revised
    assert [
        dict(r) for r in flow.database.execute("SELECT * FROM worktree_leases")
    ] == custody_before
    assert [
        dict(r)
        for r in flow.database.execute("SELECT * FROM aggregate_pull_requests")
    ] == aggregate_before
    assert [
        dict(r) for r in flow.database.execute("SELECT * FROM work_claims")
    ] == claims_before
    assert journal(flow, "demo", identity["event"]) == [
        "review.hold.created",
        "review.hold.reassessed",
    ]


# --- Sol correction 560de3ca: hold-anchored, project-scoped chains ----------


async def held_behind_a_pending_prerequisite(flow, *, history):
    """A hold anchored on a NEWER pending ENG-10 prerequisite, behind the
    older history the issue already carries.

    ``history="completed"`` drives an older ENG-10 candidate through a
    real corrections round, so the issue already owns a COMPLETED wake
    whose review is durably replaced -- exactly the row the old
    "oldest wake is the root" and "newest replacement wins" rules both
    latched onto. ``history="blocked"`` additionally leaves a second
    older wake in a non-terminal blocked state with no edges at all --
    the legacy shape that used to strand the chain.
    """

    await flow.merger.ensure_thread("demo")
    flow.stage("ENG-10", SHA_E, pr_number=11)
    first = await flow.emitter.emit("demo", "ENG-10", verification=(("test", "ok"),))
    await correct(flow, "ENG-10", first.event.event_id, SHA_E, 11)
    assert wake_state(flow, first.event.event_id) == "completed"
    blocked = None
    if history == "blocked":
        blocked = await succeed(flow, "ENG-10", SHA_D, 12)
        with flow.database.transaction() as c:
            c.execute(
                "UPDATE wake_deliveries SET state='deferred',thread_id=NULL,"
                "generation=NULL,claim_token=NULL,claim_expires_at=NULL "
                "WHERE project_key='demo' AND event_id=?",
                (blocked.event.event_id,),
            )

    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    held = await flow.emitter.emit("demo", "ENG-9", verification=(("test", "ok"),))
    flow.stage("ENG-10", SHA_B, pr_number=15)
    prerequisite = await flow.emitter.emit(
        "demo", "ENG-10", verification=(("test", "ok"),)
    )
    assert wake_state(flow, held.event.event_id) == "delivered"
    assert wake_state(flow, prerequisite.event.event_id) == "pending"
    channel = flow.merger.read_channel("demo")
    service = ReviewHolds(
        flow.database, manifest_root=flow.manifest_root, repository=REPOSITORY
    )
    identity = dict(
        project="demo",
        event=held.event.event_id,
        candidate=SHA_A,
        thread=channel.thread_id,
        generation=channel.generation,
    )
    service.hold(
        **identity,
        before_event=prerequisite.event.event_id,
        verdict_json=flow.verdict(SHA_A, branch, 14),
        reason="preserve active recovery",
    )
    return service, identity, prerequisite, first, blocked


@pytest.mark.asyncio
@pytest.mark.parametrize("history", ["completed", "blocked"])
async def test_a_hold_anchors_its_own_prerequisite_over_older_history(flow, history):
    """Sol correction 560de3ca, required tests 1 and 2. An older COMPLETED
    ENG-10 wake whose own review is durably replaced -- and, for
    ``blocked``, a further older blocked wake with no edges at all --
    must not anchor anything. The
    hold's OWN pending prerequisite is the chain root: correcting it opens
    its authority, the next registration consumes it, and the hold
    advances once and replays idempotently. No unadvanceable hold."""

    service, identity, prerequisite, older, blocked = (
        await held_behind_a_pending_prerequisite(flow, history=history)
    )
    assert edges(flow) == []
    await flow.turns.recover_outstanding(("demo",))
    await correct(flow, "ENG-10", prerequisite.event.event_id, SHA_B, 15)
    successor = await succeed(flow, "ENG-10", SHA_C, 16)

    edge = succession_edge_in(
        flow.database, project_key="demo", successor_event=successor.event.event_id
    )
    assert edge is not None
    assert edge["project_key"] == "demo"
    assert edge["predecessor_event"] == prerequisite.event.event_id
    assert edge["predecessor_candidate"] == SHA_B
    # The older history anchored nothing.
    assert len(edges(flow)) == 1
    assert (
        succession_edge_in(
            flow.database, project_key="demo", successor_event=older.event.event_id
        )
        is None
    )
    if blocked is not None:
        assert (
            succession_edge_in(
                flow.database,
                project_key="demo",
                successor_event=blocked.event.event_id,
            )
            is None
        )

    revised = service.reassess(
        **identity,
        successor_event=successor.event.event_id,
        expected_revision=1,
        reason="the held prerequisite's own successor",
    )
    assert revised["revision"] == 2
    assert revised["before_event"] == successor.event.event_id
    entries = journal(flow, "demo", identity["event"])
    assert service.reassess(
        **identity,
        successor_event=successor.event.event_id,
        expected_revision=1,
        reason="replayed",
    ) == revised
    assert journal(flow, "demo", identity["event"]) == entries


@pytest.mark.asyncio
async def test_hold_refuses_an_already_replaced_prerequisite(flow):
    """Required test 2's other half: a hold that could never advance is
    never created. The refusal is typed, writes nothing, and names the
    supported recovery.

    The shape is defence in depth -- the ordinary lifecycle cannot offer
    a QUEUED prerequisite that is already durably replaced, because a
    correction completes the wake -- so the drifted rows are
    reconstructed here in exactly the durable shape the replacement proof
    reads: the review row plus its own ``review.recorded`` receipt."""

    service, _identity, args, second = await setup(flow)
    with flow.database.transaction() as c:
        c.execute(
            "INSERT INTO reviews(review_id,project_key,issue_id,event_id,repository,"
            "branch,pr_number,reviewed_sha,state,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                "review:drifted",
                "demo",
                "ENG-10",
                second.event.event_id,
                REPOSITORY,
                "feature/eng-10",
                15,
                SHA_B,
                "corrections_required",
                "2026-08-28T12:00:00+00:00",
                "2026-08-28T12:00:00+00:00",
            ),
        )
        EventStore(flow.database).append(
            c,
            EventInput(
                event_type="review.recorded",
                aggregate_type="review",
                aggregate_id="review:drifted",
                correlation_id=second.event.event_id,
                actor="codex_merger",
                payload={
                    "issue_id": "ENG-10",
                    "reviewed_sha": SHA_B,
                    "state": "corrections_required",
                    "packet_count": 1,
                },
            ),
        )
    assert wake_state(flow, second.event.event_id) == "pending"

    before = snapshot(flow)
    total = flow.database.scalar("SELECT count(*) FROM events")
    with pytest.raises(ReviewHoldRefused) as caught:
        service.hold(**args)
    assert caught.value.code == "prerequisite_not_holdable"
    assert "hold behind that successor candidate instead" in str(caught.value)
    assert snapshot(flow) == before
    assert flow.database.scalar("SELECT count(*) FROM events") == total
    assert service.revision("demo", args["event"]) == 0


def seed_colliding_project(
    flow,
    project,
    *,
    predecessor,
    successor,
    issue="ENG-10",
    predecessor_candidate=SHA_B,
    successor_candidate=SHA_C,
):
    """A SECOND project with real colliding wake rows, a real durable
    replacement for its predecessor and a live hold anchoring it -- so
    its edge is written by the production recorder under the
    deterministic authority id, never by hand."""

    stamp = "2026-08-28T12:00:00+00:00"
    store = EventStore(flow.database)
    with flow.database.transaction() as c:
        for event_id, sha in (
            (predecessor, predecessor_candidate),
            (successor, successor_candidate),
        ):
            c.execute(
                "INSERT INTO wake_deliveries(project_key,event_id,status,issue_id,"
                "candidate_sha,base_sha,branch,manifest_path,manifest_digest,"
                "manifest_device,manifest_inode,manifest_size,manifest_mtime_ns,"
                "manifest_mode,state,attempts,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?)",
                (
                    project,
                    event_id,
                    "FABLE_READY",
                    issue,
                    sha,
                    BASE,
                    "feature/eng-10",
                    f"/nowhere/{event_id}.json",
                    "0" * 64,
                    1,
                    1,
                    1,
                    1,
                    0o100444,
                    "pending",
                    stamp,
                    stamp,
                ),
            )
        review_id = f"review:{project}:{predecessor}"
        c.execute(
            "INSERT INTO reviews(review_id,project_key,issue_id,event_id,repository,"
            "branch,pr_number,reviewed_sha,state,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (
                review_id,
                project,
                issue,
                predecessor,
                REPOSITORY,
                "feature/eng-10",
                21,
                predecessor_candidate,
                "corrections_required",
                stamp,
                stamp,
            ),
        )
        store.append(
            c,
            EventInput(
                event_type="review.recorded",
                aggregate_type="review",
                aggregate_id=review_id,
                correlation_id=predecessor,
                actor="codex_merger",
                payload={
                    "issue_id": issue,
                    "reviewed_sha": predecessor_candidate,
                    "state": "corrections_required",
                    "packet_count": 1,
                },
            ),
        )
        store.append(
            c,
            EventInput(
                event_type="review.hold.created",
                aggregate_type="review_hold",
                aggregate_id=f"{project}:held-{project}",
                correlation_id=f"held-{project}",
                actor="review_holds",
                payload={
                    "project_key": project,
                    "before_event": predecessor,
                    "before_issue": issue,
                },
            ),
        )
    with flow.database.transaction() as c:
        return record_succession_in(
            c,
            store,
            project_key=project,
            successor_event=successor,
            issue_id=issue,
            successor_candidate=successor_candidate,
        )


@pytest.mark.asyncio
async def test_a_foreign_project_edge_has_zero_effect(flow):
    """Sol correction 2129b634, required test 1. Two projects hold REAL
    wake rows with colliding issue and event ids, and each records its own
    deterministic edge through the production recorder. Traversal,
    registration and reassessment in each project see only their own."""

    service, identity, _saved, b1, b2 = await held_with_corrected_prerequisite(flow)
    outcome = seed_colliding_project(
        flow, "other", predecessor=b1.event.event_id, successor=b2.event.event_id
    )
    assert outcome.kind == SUCCESSION_RECORDED
    assert outcome.edge is not None
    assert outcome.edge["project_key"] == "other"
    assert outcome.edge["authority_id"] == succession_authority_id(
        "other",
        b1.event.event_id,
        "review",
        outcome.edge["replacement_sequence"],
    )
    # Two edges exist, one per project, on different aggregates and ids.
    assert len(edges(flow)) == 2
    assert {edge["project_key"] for edge in edges(flow)} == {"demo", "other"}

    mine = succession_edge_in(
        flow.database, project_key="demo", successor_event=b2.event.event_id
    )
    theirs = succession_edge_in(
        flow.database, project_key="other", successor_event=b2.event.event_id
    )
    assert mine is not None and mine["project_key"] == "demo"
    assert theirs is not None and theirs["project_key"] == "other"
    assert mine["authority_id"] != theirs["authority_id"]

    # Each project's traversal walks only its own edges, and the other's
    # perfectly valid edge never makes this one malformed.
    with flow.database.transaction() as c:
        assert succession_chain_in(
            c, project_key="demo", issue_id="ENG-10", anchor=b1.event.event_id
        ) == [b1.event.event_id, b2.event.event_id]
        assert succession_chain_in(
            c, project_key="other", issue_id="ENG-10", anchor=b1.event.event_id
        ) == [b1.event.event_id, b2.event.event_id]

    # Registration in one project cannot consume the other's authority.
    with flow.database.transaction() as c:
        again = record_succession_in(
            c,
            EventStore(flow.database),
            project_key="other",
            successor_event="other-third",
            issue_id="ENG-10",
            successor_candidate=SHA_D,
        )
    assert again.kind == SUCCESSION_AUTHORITY_CONSUMED
    assert len(edges(flow)) == 2

    # And reassessment in this project is entirely unaffected.
    assert service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="unaffected by the other project",
    )["revision"] == 2


#: Every durable column of an edge receipt a forgery can touch.
_EDGE_ROW_COLUMNS = (
    "event_id",
    "event_type",
    "actor",
    "aggregate_type",
    "aggregate_id",
    "correlation_id",
    "payload_json",
)


def edge_row(flow):
    return flow.database.execute(
        "SELECT rowid AS row_id," + ",".join(_EDGE_ROW_COLUMNS) + " "
        "FROM events WHERE event_type=? AND json_extract(payload_json,"
        "'$.project_key')='demo'",
        (SUCCESSION_EVENT,),
    ).fetchone()


def _write_edge_row(flow, row, values):
    assignments = ",".join(f"{column}=?" for column in _EDGE_ROW_COLUMNS)
    with flow.database.transaction() as c:
        c.execute(
            f"UPDATE events SET {assignments} WHERE rowid=?",
            (*(values[column] for column in _EDGE_ROW_COLUMNS), row["row_id"]),
        )


def mutate_edge(flow, row, *, payload=None, **columns):
    values = {column: row[column] for column in _EDGE_ROW_COLUMNS}
    values.update(columns)
    if payload is not None:
        body = json.loads(row["payload_json"])
        body.update(payload)
        values["payload_json"] = json.dumps(
            body, sort_keys=True, separators=(",", ":")
        )
    _write_edge_row(flow, row, values)


def restore_edge(flow, row):
    _write_edge_row(flow, row, {column: row[column] for column in _EDGE_ROW_COLUMNS})


#: Every independent way one same-project edge receipt can stop being
#: provable from its own durable row.
EDGE_FORGERIES = (
    "event_type",
    "actor",
    "aggregate_type",
    "non_wake_aggregate",
    "split_payload_claims_us",
    "split_aggregate_claims_us",
    "unreadable_payload",
    "event_id",
    "aggregate_successor",
    "correlation_successor",
    "payload_authority",
    "predecessor_event",
    "predecessor_candidate",
    "predecessor_issue",
    "successor_event",
    "successor_candidate",
    "successor_issue",
    "issue",
    "epoch_kind",
    "epoch_sequence",
)


def forge(flow, row, kind, *, held_event):
    if kind == "event_type":
        # The field that IDENTIFIES the row as ours is itself corrupted:
        # it must still reach the decoder.
        mutate_edge(flow, row, event_type="wake.succession_forged")
    elif kind == "actor":
        mutate_edge(flow, row, actor="foreign_actor")
    elif kind == "aggregate_type":
        mutate_edge(flow, row, aggregate_type="review")
    elif kind == "non_wake_aggregate":
        mutate_edge(flow, row, aggregate_id="not-a-wake-aggregate")
    elif kind == "split_payload_claims_us":
        # The payload still names this project; the aggregate names
        # another. Half of the durable identity claims us.
        mutate_edge(flow, row, aggregate_id="wake:other:" + json.loads(
            row["payload_json"]
        )["successor_event"])
    elif kind == "split_aggregate_claims_us":
        # The aggregate still names this project; the payload names
        # another.
        mutate_edge(flow, row, payload={"project_key": "other"})
    elif kind == "unreadable_payload":
        with flow.database.transaction() as c:
            c.execute(
                "UPDATE events SET payload_json=? WHERE rowid=?",
                ("{not json at all", row["row_id"]),
            )
    elif kind == "event_id":
        mutate_edge(flow, row, event_id="00000000-0000-4000-8000-000000000000")
    elif kind == "aggregate_successor":
        mutate_edge(flow, row, aggregate_id="wake:demo:WRONG")
    elif kind == "correlation_successor":
        mutate_edge(flow, row, correlation_id="WRONG")
    elif kind == "payload_authority":
        mutate_edge(flow, row, payload={"authority_id": "not-the-authority"})
    elif kind == "predecessor_event":
        mutate_edge(flow, row, payload={"predecessor_event": "WRONG"})
    elif kind == "predecessor_candidate":
        mutate_edge(flow, row, payload={"predecessor_candidate": SHA_E})
    elif kind == "predecessor_issue":
        # A real wake of THIS project, but for another issue.
        mutate_edge(flow, row, payload={"predecessor_event": held_event})
    elif kind == "successor_event":
        mutate_edge(flow, row, payload={"successor_event": "WRONG"})
    elif kind == "successor_candidate":
        mutate_edge(flow, row, payload={"successor_candidate": SHA_E})
    elif kind == "successor_issue":
        mutate_edge(
            flow,
            row,
            aggregate_id=f"wake:demo:{held_event}",
            correlation_id=held_event,
            payload={"successor_event": held_event},
        )
    elif kind == "issue":
        mutate_edge(flow, row, payload={"issue_id": "ENG-11"})
    elif kind == "epoch_kind":
        mutate_edge(flow, row, payload={"replacement": "withdrawal"})
    elif kind == "epoch_sequence":
        mutate_edge(flow, row, payload={"replacement_sequence": 1})
    else:  # pragma: no cover - the table above is exhaustive
        raise AssertionError(kind)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", EDGE_FORGERIES)
async def test_an_unprovable_edge_refuses_the_whole_registration(flow, kind):
    """Sol correction 2129b634, required test 2. Every independent way a
    same-project receipt can stop being provable makes a COMPLETE
    production ``register_wake`` refuse transactionally: the typed
    malformed result, and byte-identical durable tables and events -- no
    wake row, claim, delivery state or partial edge."""

    from hermes_orchestrator.review_holds import SUCCESSION_CHAIN_MALFORMED

    _service, identity, _saved, _b1, _b2 = await held_with_corrected_prerequisite(
        flow
    )
    row = edge_row(flow)
    assert row is not None
    forge(flow, row, kind, held_event=identity["event"])

    tables = (
        "wake_deliveries",
        "reviews",
        "submitted_verdicts",
        "merge_settlements",
        "work_claims",
        "worktree_leases",
        "events",
    )

    def durable():
        return {
            table: [dict(r) for r in flow.database.execute(f"SELECT * FROM {table}")]
            for table in tables
        }

    before = durable()
    refused = register_for(
        flow, flow.merger, event_id="fable-ready-after-forgery", candidate=SHA_D
    )
    assert refused.state == SUCCESSION_CHAIN_MALFORMED, kind
    assert refused.succession == SUCCESSION_CHAIN_MALFORMED, kind
    assert durable() == before, kind


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", EDGE_FORGERIES)
async def test_an_unprovable_edge_refuses_reassessment_then_repairs(flow, kind):
    """Required test 3. The same forgeries answer ``review-reassess``
    with a stable typed zero-write refusal, leaving the hold journal and
    revision byte-for-byte unchanged; repairing the receipt lets the
    identical reassessment advance once and replay idempotently."""

    service, identity, _saved, _b1, b2 = await held_with_corrected_prerequisite(flow)
    row = edge_row(flow)
    assert row is not None
    forge(flow, row, kind, held_event=identity["event"])

    before = snapshot(flow)
    entries = journal(flow, "demo", identity["event"])
    revision = service.revision("demo", identity["event"])
    caught = refusal(service, identity, successor_event=b2.event.event_id)
    assert caught.code == "succession_edge_malformed", kind
    assert snapshot(flow) == before, kind
    assert journal(flow, "demo", identity["event"]) == entries, kind
    assert service.revision("demo", identity["event"]) == revision == 1, kind

    restore_edge(flow, row)
    advanced = service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="the repaired receipt",
    )
    assert advanced["revision"] == 2
    entries = journal(flow, "demo", identity["event"])
    assert service.reassess(
        **identity,
        successor_event=b2.event.event_id,
        expected_revision=1,
        reason="replayed",
    ) == advanced
    assert journal(flow, "demo", identity["event"]) == entries
    assert len(edges(flow)) == 1


@pytest.mark.asyncio
async def test_a_malformed_chain_refuses_the_whole_registration(flow):
    """Sol correction 560de3ca packet 2. A malformed chain refuses the
    COMPLETE production registration: the transaction rolls back, so no
    wake row, event, claim or delivery state is written, and the result is
    typed. Replay after the repair converges with no duplicate."""

    from hermes_orchestrator.review_holds import SUCCESSION_CHAIN_MALFORMED

    service, identity, _saved, b1, b2 = await held_with_corrected_prerequisite(flow)
    del service, identity, b2
    # A second, structurally valid edge out of the SAME predecessor in the
    # SAME project: the chain is no longer a simple path.
    with flow.database.transaction() as c:
        EventStore(flow.database).append(
            c,
            EventInput(
                event_type=SUCCESSION_EVENT,
                aggregate_type="wake_delivery",
                aggregate_id="wake:demo:duplicate-successor",
                correlation_id="duplicate-successor",
                actor="review_holds",
                payload={
                    "project_key": "demo",
                    "issue_id": "ENG-10",
                    "predecessor_event": b1.event.event_id,
                    "predecessor_candidate": SHA_B,
                    "successor_event": "duplicate-successor",
                    "successor_candidate": SHA_D,
                    "authority_id": "hand-written",
                    "replacement": "review",
                    "replacement_review_id": "review:duplicate",
                    "replacement_review_state": "corrections_required",
                    "replacement_sequence": 2,
                    "withdrawal_lease_id": None,
                    "withdrawal_writer_generation": None,
                },
            ),
        )
        duplicate = c.execute(
            "SELECT max(rowid) AS row_id FROM events"
        ).fetchone()["row_id"]

    tables = (
        "wake_deliveries",
        "reviews",
        "submitted_verdicts",
        "merge_settlements",
        "work_claims",
        "worktree_leases",
        "events",
    )

    def durable():
        return {
            table: [dict(r) for r in flow.database.execute(f"SELECT * FROM {table}")]
            for table in tables
        }

    before = durable()
    refused = register_for(
        flow, flow.merger, event_id="fable-ready-after-malformed", candidate=SHA_E
    )
    assert refused.state == SUCCESSION_CHAIN_MALFORMED
    assert refused.succession == SUCCESSION_CHAIN_MALFORMED
    # Zero writes, everywhere: no wake row, no event, no claim.
    assert durable() == before

    # Repair, then replay the identical registration: it converges.
    with flow.database.transaction() as c:
        c.execute("DELETE FROM events WHERE rowid=?", (duplicate,))
    repaired = register_for(
        flow, flow.merger, event_id="fable-ready-after-malformed", candidate=SHA_E
    )
    assert repaired.state != SUCCESSION_CHAIN_MALFORMED
    assert flow.database.scalar(
        "SELECT count(*) FROM wake_deliveries WHERE project_key='demo' "
        "AND event_id=?",
        ("fable-ready-after-malformed",),
    ) == 1
    replayed = register_for(
        flow, flow.merger, event_id="fable-ready-after-malformed", candidate=SHA_E
    )
    assert replayed.state != SUCCESSION_CHAIN_MALFORMED
    assert flow.database.scalar(
        "SELECT count(*) FROM wake_deliveries WHERE project_key='demo' "
        "AND event_id=?",
        ("fable-ready-after-malformed",),
    ) == 1
    assert len(edges(flow)) == 1


def _prioritise(flow, priorities: dict[str, int]) -> None:
    """Give each issue the ``admitted_issues`` row ``queue-add --priority``
    writes -- the only key the release order reads."""

    with flow.database.transaction() as c:
        for issue_id, priority in priorities.items():
            changed = c.execute(
                "UPDATE admitted_issues SET priority = ? WHERE issue_id = ?",
                (priority, issue_id),
            ).rowcount
            if changed == 0:
                c.execute(
                    "INSERT INTO admitted_issues("
                    "issue_id, project_key, priority, state) "
                    "VALUES (?, 'demo', ?, 'queued')",
                    (issue_id, priority),
                )


@pytest.mark.asyncio
async def test_the_hold_prerequisite_guard_reads_the_release_order(flow):
    """INFRA-442: ``review-hold --before-event`` refuses a prerequisite
    that is not the wake the queue releases NEXT. While the guard read
    "oldest" and release read "most urgent", the operator command
    refused a hold behind the wake that genuinely is next and accepted
    one behind a wake the queue would not reach for days."""

    service, _identity, args, _second = await setup(flow)
    flow.stage("ENG-11", SHA_C, pr_number=16)
    third = await flow.emitter.emit("demo", "ENG-11", verification=(("test", "ok"),))
    # ENG-10 is the OLDER pending wake; ENG-11 is the more urgent one,
    # so ENG-11 is what the next release returns.
    _prioritise(flow, {"ENG-10": 2, "ENG-11": 1})
    assert states(flow)["ENG-10"] == "pending"
    assert states(flow)["ENG-11"] == "pending"
    # The reviewer is held by ENG-9 right now, so ask the one shared
    # definition of release order who the queue releases next.
    assert next_pending_wake_id(flow.database, "demo") == third.event.event_id

    before = flow.database.scalar("SELECT count(*) FROM events")
    with pytest.raises(ReviewHoldRefused, match="not next in the normal queue"):
        service.hold(**args)
    assert flow.database.scalar("SELECT count(*) FROM events") == before
    assert states(flow)["ENG-9"] == "delivered"

    held = service.hold(**{**args, "before_event": third.event.event_id})

    assert held["before_event"] == third.event.event_id
    assert held["before_issue"] == "ENG-11"
    assert states(flow)["ENG-9"] == "review_held"
