"""INFRA-578 (2a, 2c): one red base, one repair.

When the integration head's post-merge CI fails, every later merge onto
that red base inherits the same failing jobs. CircleCI supersedes the
earlier failure with each newer head, so before INFRA-578 each later merge
raised its own wake and its own Builder correction for the same groups
(the pr2-reboot streak: 5bb64112 -> ac64aa8e -> 32eb6df8 -> bd4d965f,
four corrections for three identical jobs).

Replayed here through the real ``CiSettlementTick.tick_project`` over the
real ``Database``, ``CiWindow``, ``ReviewService``, ``CodexMerger`` and
``LeadCorrectionOutbox``. Each merge has its own issue, PR number,
candidate/merge sha, pipeline/workflow/job ids and a later clock.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

import tests.integration.test_codex_merge_acceptance as acceptance_module
import tests.test_reviews as reviews_module
from hermes_orchestrator.ci_settlement import CiSettlementTick
from hermes_orchestrator.circleci import CiCheck
from hermes_orchestrator.lead_outbox import (
    LeadCorrectionOutbox,
    reserve_correction_binding_in,
    resolve_correction_by_recovery_in,
    retire_correction_in,
)
from tests.integration.test_codex_merge_acceptance import (
    NOW,
    PROJECTS,
    Acceptance,
    merge_sha_for,
)
from tests.test_ci_settlement import (
    ClaimingDeliveryPort,
    _wire,
    acceptance,  # noqa: F401 - pytest fixture
)
from tests.test_reviews import _assign, _register_lease

BASE_JOBS = ("Lender Portal Browser Suite", "Unit Tests", "Integration Tests")

#: (issue id, candidate sha, PR number) per merge, in merge order. The
#: first four mirror the live pr2-reboot streak's distinct identities.
MERGES = {
    "A": ("1ALL-3544", "a1" + "3544".ljust(38, "1"), 3849),
    "B": ("1ALL-3650", "b2" + "3650".ljust(38, "2"), 3851),
    "C": ("1ALL-3664", "c3" + "3664".ljust(38, "3"), 3853),
    "D": ("1ALL-3290", "d4" + "3290".ljust(38, "4"), 3854),
    "E": ("1ALL-3701", "f5" + "3701".ljust(38, "5"), 3860),
    # A's fix: A's own issue and branch, a new candidate and PR.
    "F": ("1ALL-3544", "e6" + "3544".ljust(38, "6"), 3870),
    # F resubmitted after the Reviewer returned it: A's issue and branch.
    "G": ("1ALL-3544", "a7" + "3544".ljust(38, "7"), 3872),
}


class Clock:
    """One mutable clock for the harness, the tick and the outbox."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._monkeypatch = monkeypatch
        self.at = NOW

    def __call__(self) -> Any:
        return self.at

    def advance(self, minutes: int) -> None:
        self.at = self.at + timedelta(minutes=minutes)
        # The harness and its helpers read their module's ``NOW`` at call
        # time (``lambda: NOW``), so one patch moves every clock together.
        self._monkeypatch.setattr(acceptance_module, "NOW", self.at)
        self._monkeypatch.setattr(reviews_module, "NOW", self.at)


def _red(merge: str, *jobs: str) -> CiCheck:
    """A live-shaped CircleCI failure: run ids differ per merge."""

    seed = sum(map(ord, merge)) * 97
    lines = [
        f"pipeline {29000 + seed} ({seed:08x}-e413-4036-96b6-c3dd1982c027) "
        f"workflow CI ({seed:08x}-92b3-40b8-a6c2-a12abf39ac9b) failed",
        *(
            f"job {job} ({310000 + seed + index}) failed"
            for index, job in enumerate(jobs)
        ),
    ]
    return CiCheck(
        outcome="failure", reason="workflow CI failed", evidence=tuple(lines)
    )


def _harness(
    harness: Acceptance, clock: Clock
) -> tuple[CiSettlementTick, ClaimingDeliveryPort, LeadCorrectionOutbox]:
    _wire(harness)
    lead = LeadCorrectionOutbox(
        database=harness.database,
        events=harness.events,
        project_for_issue=lambda _issue_id: "demo",
        now=clock,
    )
    harness.service._lead = lead
    delivery = ClaimingDeliveryPort(merger=harness.merger)
    tick = CiSettlementTick(
        projects=PROJECTS,
        window=harness.window,
        reviews=harness.service,
        repairs=harness.merger,
        delivery=delivery,
        ci_policy=lambda _project_key: "circleci",
        now=clock,
    )
    return tick, delivery, lead


def _stage_candidate(harness: Acceptance, issue_id: str, sha: str) -> None:
    """Assign the issue and hand its worktree to the reviewer for ``sha``.

    A fix of an issue that already merged once (``F`` for ``A``) reuses
    the issue's one worktree lease, handed back to the reviewer at the
    fix's submission as production's emission boundary does."""

    live = harness.database.execute(
        "SELECT lease_id FROM worktree_leases WHERE issue_id = ?", (issue_id,)
    ).fetchone()
    if live is None:
        _assign(harness, issue_id=issue_id)
        _register_lease(harness, issue_id=issue_id, submitted_candidate_sha=sha)
        return
    with harness.database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET writer_role = 'sol', writer_ref = "
            "'thr_sol', submitted_candidate_sha = ? WHERE lease_id = ?",
            (sha, live["lease_id"]),
        )


async def _merge(harness: Acceptance, clock: Clock, name: str, check: CiCheck) -> Any:
    issue_id, sha, pr_number = MERGES[name]
    clock.advance(7)
    _stage_candidate(harness, issue_id, sha)
    outcome = await harness.submit(issue_id, sha=sha, pr_number=pr_number)
    assert outcome.state == "merged"
    assert outcome.merge_sha == merge_sha_for(sha)
    harness.ci.results[outcome.merge_sha] = check
    return outcome


def _corrections(harness: Acceptance) -> list[Any]:
    return harness.database.execute(
        "SELECT correction_id, issue_id, state, packets_json FROM lead_corrections "
        "WHERE source = 'ci_failure' ORDER BY rowid"
    ).fetchall()


def _ledger(harness: Acceptance, merge_sha: str) -> Any:
    return harness.database.execute(
        "SELECT state, packet_json, correction_json, recorded_at "
        "FROM ci_merge_ledger WHERE merge_sha = ?",
        (merge_sha,),
    ).fetchone()


def _review_state(harness: Acceptance, review_id: str) -> str:
    return str(
        harness.database.scalar(
            "SELECT state FROM reviews WHERE review_id = ?", (review_id,)
        )
    )


def _snapshot(harness: Acceptance) -> tuple[Any, ...]:
    """Every row a settlement pass could write."""

    def rows(sql: str) -> list[tuple[Any, ...]]:
        return [tuple(row) for row in harness.database.execute(sql).fetchall()]

    return (
        rows("SELECT * FROM ci_merge_ledger ORDER BY merge_sha"),
        rows("SELECT * FROM ci_repair_wakes ORDER BY merge_sha"),
        rows("SELECT * FROM lead_corrections ORDER BY correction_id"),
        rows("SELECT * FROM reviews ORDER BY review_id"),
        rows("SELECT * FROM subagent_packets ORDER BY packet_id"),
        harness.database.scalar("SELECT COUNT(*) FROM events"),
    )


def _covered_events(harness: Acceptance) -> list[dict[str, Any]]:
    return [
        json.loads(str(row["payload_json"]))
        for row in harness.database.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'ci_failure_groups.covered_by_red_base' ORDER BY sequence"
        ).fetchall()
    ]


async def _red_base(
    harness: Acceptance, tick: CiSettlementTick, clock: Clock
) -> tuple[Any, str]:
    """Merge A fails the three base jobs; the Builder gets ONE correction."""

    a = await _merge(harness, clock, "A", _red("A", *BASE_JOBS))
    report = await tick.tick_project("demo")
    assert report.failed == (a.merge_sha,)
    assert report.builder_routes == (a.merge_sha,)
    [correction] = _corrections(harness)
    assert correction["issue_id"] == MERGES["A"][0]
    assert len(json.loads(str(correction["packets_json"]))) == 3
    return a, str(correction["correction_id"])


@pytest.mark.asyncio
async def test_later_merges_failing_only_the_base_jobs_share_the_one_base_repair(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)
    tick, delivery, _lead = _harness(acceptance, clock)
    a, correction_id = await _red_base(acceptance, tick, clock)
    base_keys = sorted(
        str(group["group_key"])
        for group in acceptance.window.failure_groups("demo", a.merge_sha)
    )

    later = []
    predecessor = a
    for name in ("B", "C", "D"):
        outcome = await _merge(acceptance, clock, name, _red(name, *BASE_JOBS))
        report = await tick.tick_project("demo")

        # The red base moved to the new head; its own failure is the same
        # three jobs, and none of it becomes a new wake or correction.
        assert report.failed == (outcome.merge_sha,)
        assert report.covered_by_red_base == ((outcome.merge_sha, a.merge_sha),)
        assert report.registered_repairs == ()
        assert report.builder_routes == ()
        assert report.delivered_repairs == ()
        assert acceptance.merger.ci_repair_wake("demo", outcome.merge_sha) is None
        superseded = _ledger(acceptance, predecessor.merge_sha)
        assert superseded["state"] == "corrected"
        assert json.loads(str(superseded["correction_json"])) == {
            "kind": "successful_successor",
            "merge_sha": outcome.merge_sha,
        }
        stored = json.loads(str(_ledger(acceptance, outcome.merge_sha)["packet_json"]))
        assert stored["red_base"] == {
            "base_merge_sha": a.merge_sha,
            "covered": {
                key: {"merge_sha": a.merge_sha, "correction_id": correction_id}
                for key in base_keys
            },
        }
        # The merge's own evidence is kept, with its own run ids.
        assert sorted(g["group_key"] for g in stored["failure_groups"]) == base_keys
        assert outcome.merge_sha in stored["evidence"]
        assert _review_state(acceptance, outcome.review_id) == "merged"
        later.append(outcome)
        predecessor = outcome

    # Exactly one repair correction, anchored at A; none for B, C or D.
    [only] = _corrections(acceptance)
    assert str(only["correction_id"]) == correction_id
    assert only["issue_id"] == MERGES["A"][0]
    assert {
        json.loads(str(packet_json))["reviewed_sha"]
        for packet_json in [
            json.dumps(p) for p in json.loads(str(only["packets_json"]))
        ]
    } == {MERGES["A"][1]}
    assert acceptance.database.scalar("SELECT COUNT(*) FROM ci_repair_wakes") == 1
    assert acceptance.merger.ci_repair_wake("demo", a.merge_sha).state == "escalated"
    assert delivery.calls == []
    assert [event["merge_sha"] for event in _covered_events(acceptance)] == [
        outcome.merge_sha for outcome in later
    ]
    stamps = [_ledger(acceptance, o.merge_sha)["recorded_at"] for o in (a, *later)]
    assert stamps == sorted(stamps) and len(set(stamps)) == 4


@pytest.mark.asyncio
async def test_replaying_the_same_settlement_input_is_a_no_op(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)
    tick, delivery, _lead = _harness(acceptance, clock)
    a, _correction_id = await _red_base(acceptance, tick, clock)
    b = await _merge(acceptance, clock, "B", _red("B", *BASE_JOBS))
    first = await tick.tick_project("demo")
    assert first.covered_by_red_base == ((b.merge_sha, a.merge_sha),)
    before = _snapshot(acceptance)

    for _ in range(2):
        clock.advance(1)
        replay = await tick.tick_project("demo")
        assert replay.covered_by_red_base == ((b.merge_sha, a.merge_sha),)
        assert replay.registered_repairs == ()
        assert replay.builder_routes == ()
        assert _snapshot(acceptance) == before

    # A direct re-derivation is the same no-op.
    again = acceptance.window.cover_by_red_base("demo", b.merge_sha)
    assert again.fully_covered and not again.changed
    assert _snapshot(acceptance) == before
    assert delivery.calls == []


@pytest.mark.asyncio
async def test_a_new_failing_job_gets_a_repair_for_that_job_only(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)
    tick, delivery, _lead = _harness(acceptance, clock)
    a, correction_id = await _red_base(acceptance, tick, clock)
    b = await _merge(acceptance, clock, "B", _red("B", *BASE_JOBS, "Smoke Tests"))

    report = await tick.tick_project("demo")

    assert report.covered_by_red_base == ()
    assert report.registered_repairs == (b.merge_sha,)
    # One remaining group: today's Merger routine repair, for it alone.
    assert report.builder_routes == ()
    assert report.delivered_repairs == (b.merge_sha,)
    assert delivery.dispatched == [b.merge_sha]
    [group] = acceptance.window.failure_groups("demo", b.merge_sha)
    assert group["failure_signature"]["job"] == "Smoke Tests"
    wake = acceptance.merger.ci_repair_wake("demo", b.merge_sha)
    packet = acceptance.window.failure_packet("demo", b.merge_sha)
    assert wake is not None and packet is not None
    assert "Smoke Tests" in packet.evidence
    assert not any(job in packet.evidence for job in BASE_JOBS)
    stored = json.loads(str(_ledger(acceptance, b.merge_sha)["packet_json"]))
    assert sorted(stored["red_base"]["covered"]) == sorted(
        str(g["group_key"])
        for g in acceptance.window.failure_groups("demo", a.merge_sha)
    )
    assert {
        each["correction_id"] for each in stored["red_base"]["covered"].values()
    } == {correction_id}
    assert len(stored["red_base"]["original"]["failure_groups"]) == 4
    # Still exactly the one Builder correction, anchored at A.
    assert [str(row["correction_id"]) for row in _corrections(acceptance)] == [
        correction_id
    ]

    # Replay: the wake exists, so nothing is re-derived or re-written.
    before = _snapshot(acceptance)
    replay = await tick.tick_project("demo")
    assert replay.registered_repairs == ()
    assert _snapshot(acceptance)[:5] == before[:5]


@pytest.mark.asyncio
async def test_two_new_jobs_get_one_builder_correction_for_those_jobs_only(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)
    tick, delivery, lead = _harness(acceptance, clock)
    a, base_correction = await _red_base(acceptance, tick, clock)
    new_jobs = ("Smoke Tests", "Contract Tests")
    b = await _merge(acceptance, clock, "B", _red("B", *BASE_JOBS, *new_jobs))

    report = await tick.tick_project("demo")

    assert report.registered_repairs == (b.merge_sha,)
    assert report.builder_routes == (b.merge_sha,)
    base_row, new_row = _corrections(acceptance)
    assert str(base_row["correction_id"]) == base_correction
    assert new_row["issue_id"] == MERGES["B"][0]
    document = lead.fetch(str(new_row["correction_id"]))
    assert document["declared_count"] == 2
    assert sorted(
        job for p in document["packets"] for job in new_jobs if job in p["evidence"]
    ) == sorted(new_jobs)
    assert not any(
        job in p["evidence"] for p in document["packets"] for job in BASE_JOBS
    )

    # C fails all five: the base jobs are A's, the two new ones B's.
    c = await _merge(acceptance, clock, "C", _red("C", *BASE_JOBS, *new_jobs))
    third = await tick.tick_project("demo")

    assert third.covered_by_red_base == ((c.merge_sha, a.merge_sha),)
    assert third.registered_repairs == ()
    assert len(_corrections(acceptance)) == 2
    covered = json.loads(str(_ledger(acceptance, c.merge_sha)["packet_json"]))[
        "red_base"
    ]["covered"]
    owners = {each["merge_sha"]: each["correction_id"] for each in covered.values()}
    assert owners == {
        a.merge_sha: base_correction,
        b.merge_sha: str(new_row["correction_id"]),
    }
    assert delivery.calls == []


@pytest.mark.asyncio
async def test_a_green_head_settles_the_base_repair_and_every_covered_merge(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)
    tick, _delivery, _lead = _harness(acceptance, clock)
    a, correction_id = await _red_base(acceptance, tick, clock)
    covered = []
    for name in ("B", "C", "D"):
        covered.append(await _merge(acceptance, clock, name, _red(name, *BASE_JOBS)))
        await tick.tick_project("demo")
    base_before = _corrections(acceptance)

    green = await _merge(
        acceptance,
        clock,
        "E",
        CiCheck(outcome="success", reason="all workflows succeeded"),
    )
    report = await tick.tick_project("demo")

    assert report.resolved == (green.merge_sha,)
    assert report.failed == ()
    assert report.covered_by_red_base == ()
    assert _ledger(acceptance, covered[-1].merge_sha)["state"] == "corrected"
    for outcome in (a, *covered):
        lineage = acceptance.window.resolve_lineage("demo", outcome.merge_sha)
        assert lineage.terminal == green.merge_sha
        assert lineage.terminal_state == "resolved"
    # The covered merges settle through the lineage like any other merge.
    assert set(report.settled_reviews) == {
        green.review_id,
        *(outcome.review_id for outcome in covered),
    }
    for outcome in covered:
        settled = acceptance.database.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'review.ci_settled' AND aggregate_id = ?",
            (outcome.review_id,),
        ).fetchall()
        assert len(settled) == 1
        assert green.merge_sha in str(settled[0]["payload_json"])
    # The base repair itself is unchanged: A's escalated review and its one
    # correction keep today's lifecycle.
    assert _review_state(acceptance, a.review_id) == "qa_rejected"
    assert [tuple(row) for row in _corrections(acceptance)] == [
        tuple(row) for row in base_before
    ]
    assert [str(row["correction_id"]) for row in base_before] == [correction_id]


def _retire_by_fix(
    harness: Acceptance, lead: LeadCorrectionOutbox, correction_id: str, fix_sha: str
) -> None:
    """The production handoff of a correction-bound fix: the submission
    boundary reserves the correction for the fix candidate
    (``reserve_correction_binding_in``), and ``CodexMerger.register_wake``
    retires it (``retire_correction_in``) the moment the fix's review wake
    registers -- long before the fix merges or its CI settles."""

    correction = lead.get(correction_id)
    binding = {
        "correctionId": correction_id,
        "reviewedSha": correction.reviewed_sha,
        "payloadSha256": correction.payload_sha256,
        "projectKey": "demo",
        "issueId": correction.issue_id,
        "branch": correction.branch,
        "replacementCandidateSha": fix_sha,
    }
    event_id = f"evt-fix-{fix_sha[:8]}"
    with harness.database.transaction() as connection:
        reservation = reserve_correction_binding_in(
            connection,
            harness.events,
            binding=binding,
            candidate_sha=fix_sha,
            replacement_event_id=event_id,
            now=NOW,
        )
    with harness.database.transaction() as connection:
        retire_correction_in(
            connection,
            harness.events,
            project_key="demo",
            correction_id=correction_id,
            issue_id=correction.issue_id,
            branch=correction.branch,
            reviewed_sha=correction.reviewed_sha,
            payload_sha256=correction.payload_sha256,
            replacement_candidate_sha=fix_sha,
            replacement_event_id=event_id,
            now=NOW,
            reservation_event_id=reservation.event_id,
        )
    assert lead.get(correction_id).state == "resolved"


async def _covered_until_the_fix_is_submitted(
    harness: Acceptance, tick: CiSettlementTick, clock: Clock, lead: Any
) -> tuple[Any, Any, str]:
    """A red, B covered by A's repair, then A's fix F is submitted: the
    correction is resolved at F's review handoff, and B stays covered on
    every later tick while F is in flight, with zero writes."""

    a, correction_id = await _red_base(harness, tick, clock)
    b = await _merge(harness, clock, "B", _red("B", *BASE_JOBS))
    first = await tick.tick_project("demo")
    assert first.covered_by_red_base == ((b.merge_sha, a.merge_sha),)

    _retire_by_fix(harness, lead, correction_id, MERGES["F"][1])
    before = _snapshot(harness)
    for _ in range(2):
        clock.advance(1)
        report = await tick.tick_project("demo")
        assert report.covered_by_red_base == ((b.merge_sha, a.merge_sha),)
        assert report.registered_repairs == ()
        assert report.builder_routes == ()
        assert _snapshot(harness) == before
    assert len(_corrections(harness)) == 1
    return a, b, correction_id


async def _returned_with_a_review_correction(
    harness: Acceptance, tick: CiSettlementTick, clock: Clock, lead: Any
) -> tuple[Any, Any, str, str]:
    """:func:`_covered_until_the_fix_is_submitted`, then the Reviewer
    returns the fix F (``corrections_required``): its review correction,
    on A's issue and branch with ``reviewed_sha`` F, continues A's repair
    lineage. Returns ``(a, b, ci_failure correction, review correction)``."""

    a, b, correction_id = await _covered_until_the_fix_is_submitted(
        harness, tick, clock, lead
    )
    issue_id, fix_sha, pr_number = MERGES["F"]
    clock.advance(7)
    _stage_candidate(harness, issue_id, fix_sha)
    returned = await harness.submit(
        issue_id, sha=fix_sha, pr_number=pr_number, defect=True
    )
    assert returned.state == "corrections_required"
    [review_correction] = harness.database.execute(
        "SELECT correction_id, state FROM lead_corrections "
        "WHERE reviewed_sha = ? AND source != 'ci_failure'",
        (fix_sha,),
    ).fetchall()
    assert review_correction["state"] == "pending"
    return a, b, correction_id, str(review_correction["correction_id"])


@pytest.mark.asyncio
async def test_a_returned_fix_keeps_the_base_repair_covering_the_streak(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Critique finding 2: the fix is returned with an open review
    correction that continues A's repair. The lineage is live, so B stays
    covered on every tick, nothing is registered or routed, and there is
    still exactly one ``ci_failure`` repair lane."""

    clock = Clock(monkeypatch)
    tick, _delivery, lead = _harness(acceptance, clock)
    a, b, correction_id, _review = await _returned_with_a_review_correction(
        acceptance, tick, clock, lead
    )

    clock.advance(1)
    first = await tick.tick_project("demo")
    before = _snapshot(acceptance)
    for report in (first, await tick.tick_project("demo")):
        assert report.covered_by_red_base == ((b.merge_sha, a.merge_sha),)
        assert report.registered_repairs == ()
        assert report.builder_routes == ()
    assert _snapshot(acceptance) == before
    [only] = _corrections(acceptance)
    assert str(only["correction_id"]) == correction_id
    assert acceptance.database.scalar("SELECT COUNT(*) FROM ci_repair_wakes") == 1
    assert acceptance.merger.ci_repair_wake("demo", b.merge_sha) is None


@pytest.mark.asyncio
async def test_a_covered_merge_gets_its_own_repair_once_the_lineage_ends_without_a_fix(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The returned fix's lineage ends without a fix: its review
    correction is resolved by supported recovery (``issue_terminal``), so
    nothing repairs A's base any more and B gets its own repair."""

    clock = Clock(monkeypatch)
    tick, _delivery, lead = _harness(acceptance, clock)
    _a, b, correction_id, review_id = await _returned_with_a_review_correction(
        acceptance, tick, clock, lead
    )
    review = lead.get(review_id)
    with acceptance.database.transaction() as connection:
        resolve_correction_by_recovery_in(
            connection,
            acceptance.events,
            project_key="demo",
            correction_id=review_id,
            issue_id=review.issue_id,
            branch=review.branch,
            reviewed_sha=review.reviewed_sha,
            payload_sha256=review.payload_sha256,
            resolution_reason="issue_terminal",
            corrective_merge_sha=b.merge_sha,
            custody_id=f"issue_terminal:{review.issue_id}",
            now=NOW,
        )
    clock.advance(1)
    report = await tick.tick_project("demo")

    assert report.covered_by_red_base == ()
    assert report.registered_repairs == (b.merge_sha,)
    assert report.builder_routes == (b.merge_sha,)
    stored = json.loads(str(_ledger(acceptance, b.merge_sha)["packet_json"]))
    assert "red_base" not in stored
    assert len(stored["failure_groups"]) == 3
    [released] = _covered_events(acceptance)[1:]
    assert released["merge_sha"] == b.merge_sha
    assert released["covered"] == {} and released["base_merge_sha"] is None
    rows = _corrections(acceptance)
    assert [row["issue_id"] for row in rows] == [MERGES["A"][0], MERGES["B"][0]]
    assert str(rows[0]["correction_id"]) == correction_id


@pytest.mark.asyncio
async def test_a_fix_that_merges_red_raises_its_own_failure(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)
    tick, _delivery, _lead = _harness(acceptance, clock)
    a, b, correction_id = await _covered_until_the_fix_is_submitted(
        acceptance, tick, clock, _lead
    )

    # F merges while B is still covered; its merge is the new head.
    fix = await _merge(acceptance, clock, "F", _red("F", *BASE_JOBS))
    assert acceptance.window.cover_by_red_base("demo", b.merge_sha).fully_covered
    report = await tick.tick_project("demo")

    # F's CI came back red: it superseded B, and its failure is F's own --
    # A's resolved correction no longer covers anything, and nothing is
    # silenced.
    assert report.failed == (fix.merge_sha,)
    assert _ledger(acceptance, b.merge_sha)["state"] == "corrected"
    assert report.covered_by_red_base == ()
    assert report.registered_repairs == (fix.merge_sha,)
    assert report.builder_routes == (fix.merge_sha,)
    stored = json.loads(str(_ledger(acceptance, fix.merge_sha)["packet_json"]))
    assert "red_base" not in stored
    rows = _corrections(acceptance)
    assert [row["issue_id"] for row in rows] == [MERGES["A"][0], MERGES["F"][0]]
    assert str(rows[0]["correction_id"]) == correction_id
    assert {p["reviewed_sha"] for p in json.loads(str(rows[1]["packets_json"]))} == {
        MERGES["F"][1]
    }
    # B never got a correction of its own.
    assert acceptance.merger.ci_repair_wake("demo", b.merge_sha) is None
    assert a.merge_sha != fix.merge_sha


@pytest.mark.asyncio
async def test_a_competing_packet_write_refuses_the_coverage_with_zero_writes(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)
    tick, _delivery, _lead = _harness(acceptance, clock)
    a, _correction_id = await _red_base(acceptance, tick, clock)
    b = await _merge(acceptance, clock, "B", _red("B", *BASE_JOBS))
    # Observe B as failed, but let the coverage walk lose a race: a late
    # authority result rewrites B's packet between the read and the CAS.
    window = acceptance.window
    real_streak = window._red_base_streak

    def racing_streak(project_key: str, merge_sha: str) -> Any:
        streak = real_streak(project_key, merge_sha)
        with acceptance.database.transaction() as connection:
            connection.execute(
                "UPDATE ci_merge_ledger SET packet_json = "
                "json_set(packet_json, '$.pending_authorities', json('[]')) "
                "WHERE merge_sha = ?",
                (merge_sha,),
            )
        return streak

    monkeypatch.setattr(window, "_red_base_streak", racing_streak)
    report = await tick.tick_project("demo")

    assert report.failed == (b.merge_sha,)
    assert report.covered_by_red_base == ()
    assert report.registered_repairs == ()
    assert acceptance.merger.ci_repair_wake("demo", b.merge_sha) is None
    assert _covered_events(acceptance) == []
    assert "red_base" not in json.loads(
        str(_ledger(acceptance, b.merge_sha)["packet_json"])
    )

    # The next pass re-derives from the new packet and records the cover.
    monkeypatch.setattr(window, "_red_base_streak", real_streak)
    retry = await tick.tick_project("demo")
    assert retry.covered_by_red_base == ((b.merge_sha, a.merge_sha),)
    assert len(_corrections(acceptance)) == 1


# ---------------------------------------------------------------------------
# INFRA-578 packet 4: a Merger-routed red base covers later merges too.
# ---------------------------------------------------------------------------

#: One failing job: the red base's repair is routed to the Merger (a CI
#: repair wake), never to the Builder.
MERGER_JOB = "Smoke Tests"


async def _merger_red_base(
    harness: Acceptance, tick: CiSettlementTick, clock: Clock
) -> Any:
    a = await _merge(harness, clock, "A", _red("A", MERGER_JOB))
    report = await tick.tick_project("demo")
    assert report.registered_repairs == (a.merge_sha,)
    assert report.builder_routes == ()
    assert report.delivered_repairs == (a.merge_sha,)
    assert _corrections(harness) == []
    return a


@pytest.mark.asyncio
async def test_a_merger_routed_red_base_covers_later_merges_with_its_one_wake(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fails one job and its repair goes to the Merger. B and C land on
    the red base and fail only that job: both are covered by A's live CI
    repair wake (``red_base.covered`` names it), neither raises a wake or
    a correction, A's wake survives A being superseded, the merge hold
    names the wake as the repair owner, and a replay writes nothing. A
    later green merge settles the run."""

    from hermes_orchestrator.red_run import describe_repair_owners, open_red_rows

    clock = Clock(monkeypatch)
    tick, delivery, _lead = _harness(acceptance, clock)
    a = await _merger_red_base(acceptance, tick, clock)
    [key] = [
        str(group["group_key"])
        for group in acceptance.window.failure_groups("demo", a.merge_sha)
    ]

    covered = []
    for name in ("B", "C"):
        outcome = await _merge(acceptance, clock, name, _red(name, MERGER_JOB))
        report = await tick.tick_project("demo")
        assert report.covered_by_red_base == ((outcome.merge_sha, a.merge_sha),)
        assert report.registered_repairs == ()
        assert report.builder_routes == ()
        assert acceptance.merger.ci_repair_wake("demo", outcome.merge_sha) is None
        stored = json.loads(str(_ledger(acceptance, outcome.merge_sha)["packet_json"]))
        assert stored["red_base"] == {
            "base_merge_sha": a.merge_sha,
            "covered": {key: {"merge_sha": a.merge_sha, "ci_repair_wake": a.merge_sha}},
        }
        covered.append(outcome)

    # Exactly one CI repair wake -- A's, still in the Merger's custody
    # although A itself was superseded -- and no Builder correction.
    assert acceptance.database.scalar("SELECT COUNT(*) FROM ci_repair_wakes") == 1
    assert _ledger(acceptance, a.merge_sha)["state"] == "corrected"
    assert acceptance.merger.ci_repair_wake("demo", a.merge_sha).state in (
        "pending",
        "delivered",
    )
    assert _corrections(acceptance) == []
    assert delivery.dispatched == [a.merge_sha]
    assert f"CI repair wake {a.merge_sha}" in describe_repair_owners(
        acceptance.database, "demo", covered[-1].merge_sha
    )

    before = _snapshot(acceptance)
    replay = await tick.tick_project("demo")
    assert replay.covered_by_red_base == ((covered[-1].merge_sha, a.merge_sha),)
    assert replay.registered_repairs == ()
    assert _snapshot(acceptance)[:5] == before[:5]

    # The Merger's fix lands as an ordinary green merge: the run closes.
    green = await _merge(
        acceptance,
        clock,
        "E",
        CiCheck(outcome="success", reason="all workflows succeeded"),
    )
    report = await tick.tick_project("demo")
    assert report.resolved == (green.merge_sha,)
    assert open_red_rows(acceptance.database, project_key="demo") == []
    for outcome in (a, *covered):
        lineage = acceptance.window.resolve_lineage("demo", outcome.merge_sha)
        assert lineage.terminal == green.merge_sha
        assert lineage.terminal_state == "resolved"


@pytest.mark.asyncio
async def test_a_later_merge_gets_its_own_wake_once_the_base_wake_left_custody(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Merger wake that has left the Merger's custody (escalated) owns
    nothing: the next merge failing the same job registers its own wake."""

    clock = Clock(monkeypatch)
    tick, _delivery, _lead = _harness(acceptance, clock)
    a = await _merger_red_base(acceptance, tick, clock)
    # Retiring is refused while A is still ``failed``; the Merger giving
    # the repair up is an escalation, which also leaves the live states.
    with acceptance.database.transaction() as connection:
        assert acceptance.merger.mark_ci_repair_escalated_in(
            connection, "demo", a.merge_sha, reason="test: Merger gave up"
        )

    b = await _merge(acceptance, clock, "B", _red("B", MERGER_JOB))
    report = await tick.tick_project("demo")

    assert report.covered_by_red_base == ()
    assert report.registered_repairs == (b.merge_sha,)
    wake = acceptance.merger.ci_repair_wake("demo", b.merge_sha)
    assert wake is not None and wake.state in ("pending", "delivered")
    assert "red_base" not in json.loads(
        str(_ledger(acceptance, b.merge_sha)["packet_json"])
    )


# ---------------------------------------------------------------------------
# INFRA-578 packet 2(a): a rework-corrected failure whose lineage died.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_rework_closed_failure_reopens_to_the_merger_when_its_lineage_dies(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fails and goes to the Builder; the rework is admitted
    (``close_failure_for_rework`` -> ``corrected``), then the correction
    ends without a fix (supported recovery, ``issue_terminal``). Nobody
    owns the repair any more, so the next tick reopens A to ``failed``,
    re-arms its CI repair wake and hands it to the Merger; the merge hold
    names that wake. A replay writes nothing."""

    from hermes_orchestrator.manifests import REWORK_READY, CandidateManifest
    from hermes_orchestrator.red_run import describe_repair_owners

    clock = Clock(monkeypatch)
    tick, delivery, lead = _harness(acceptance, clock)
    a, correction_id = await _red_base(acceptance, tick, clock)
    issue_id, candidate_sha, _pr = MERGES["A"]
    rework_sha = "9a" + "3544".ljust(38, "9")
    assert acceptance.window.close_failure_for_rework(
        "demo",
        failed_candidate_sha=candidate_sha,
        rework=CandidateManifest(
            manifest_version=1,
            event_id="evt-rework-1all-3544",
            status=REWORK_READY,
            candidate_sha=rework_sha,
            base_sha="4" * 40,
            branch=f"feature/{issue_id.lower()}",
            linear_issues=(issue_id,),
            changed_files=("src/app.py",),
            verification=(("uv run pytest -q", "passed"),),
            blockers=(),
            created_at="2026-09-25T22:00:00Z",
        ),
        correction_id=correction_id,
    )
    assert _ledger(acceptance, a.merge_sha)["state"] == "corrected"

    # While the correction is open the rework owns the repair: no reopen.
    clock.advance(1)
    live = await tick.tick_project("demo")
    assert live.reopened_failures == ()
    assert _ledger(acceptance, a.merge_sha)["state"] == "corrected"

    correction = lead.get(correction_id)
    with acceptance.database.transaction() as connection:
        resolve_correction_by_recovery_in(
            connection,
            acceptance.events,
            project_key="demo",
            correction_id=correction_id,
            issue_id=correction.issue_id,
            branch=correction.branch,
            reviewed_sha=correction.reviewed_sha,
            payload_sha256=correction.payload_sha256,
            resolution_reason="issue_terminal",
            corrective_merge_sha=a.merge_sha,
            custody_id=f"issue_terminal:{correction.issue_id}",
            now=NOW,
        )

    clock.advance(1)
    report = await tick.tick_project("demo")

    assert report.reopened_failures == (a.merge_sha,)
    row = _ledger(acceptance, a.merge_sha)
    assert row["state"] == "failed"
    assert row["correction_json"] is None
    packet = json.loads(str(row["packet_json"]))
    assert packet["reopened"]["correction_id"] == correction_id
    assert "correction_id" not in packet
    assert report.builder_routes == ()
    assert report.delivered_repairs == (a.merge_sha,)
    wake = acceptance.merger.ci_repair_wake("demo", a.merge_sha)
    assert wake is not None and wake.state in ("pending", "delivered")
    assert a.merge_sha in delivery.dispatched
    assert f"CI repair wake {a.merge_sha}" in describe_repair_owners(
        acceptance.database, "demo", a.merge_sha
    )
    reopened_events = acceptance.database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type = "
        "'ci_merge_ledger.failure_reopened'"
    )
    assert reopened_events == 1

    before = _snapshot(acceptance)
    clock.advance(1)
    replay = await tick.tick_project("demo")
    assert replay.reopened_failures == ()
    assert replay.builder_routes == ()
    assert _snapshot(acceptance)[:5] == before[:5]
    assert (
        acceptance.database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type IN "
            "('ci_merge_ledger.failure_reopened', 'ci_repair.rearmed')"
        )
        == 2
    )


# ---------------------------------------------------------------------------
# INFRA-578 packet 4 (critique B1): a Merger-routed red base that covers
# later merges finishes or hands off its repair through the real CLI.
# ---------------------------------------------------------------------------

#: The Merger's corrective pull request for A's Smoke Tests failure.
CORRECTIVE_PR = 3890
CORRECTIVE_HEAD = "5e" + "3890".ljust(38, "5")
CORRECTIVE_MERGE = "6f" + "3890".ljust(38, "6")
CORRECTIVE_BRANCH = "ci-repair/1all-3544-smoke-tests"


def _cli(
    configured_repo: tuple[Path, Path],
    capsys: pytest.CaptureFixture[str],
    *arguments: str,
) -> tuple[int, dict[str, Any]]:
    from hermes_orchestrator.cli import main as cli_main

    repo_root, state_dir = configured_repo
    capsys.readouterr()
    code = cli_main(
        [
            "--repo-root", str(repo_root), "--state-dir", str(state_dir),
            *arguments, "--json",
        ]
    )  # fmt: skip
    return code, json.loads(capsys.readouterr().out)


def _merger_flow(
    harness: Acceptance,
    tick: CiSettlementTick,
    lead: LeadCorrectionOutbox,
    clock: Clock,
) -> Any:
    """The composed flow the ``ci-repair-merged`` / ``ci-repair-escalate``
    commands open, built from this harness's own collaborators, with the
    REAL ``MergeFlow`` methods bound onto it (as ``tests/test_cli.py``'s
    ``_ci_custody_namespace`` does)."""

    import types

    from hermes_orchestrator.ci_repair_custody import CiRepairCustody
    from hermes_orchestrator.merge_flow import MergeFlow

    namespace = types.SimpleNamespace(
        window=harness.window,
        merger=harness.merger,
        reviews=harness.service,
        outbox=lead,
        database=harness.database,
        ci_settlement=tick,
        custody=CiRepairCustody(
            projects=PROJECTS,
            github=harness.github,
            database=harness.database,
            window=harness.window,
            now=clock,
        ),
        projects=PROJECTS,
    )
    for name in (
        "record_ci_repair_merged",
        "_replayed_ci_repair_merged_receipt_in",
        "_record_ci_repair_merged_transaction",
    ):
        setattr(namespace, name, types.MethodType(getattr(MergeFlow, name), namespace))
    return namespace


def _covered_merger_run(
    configured_repo: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> tuple[Acceptance, CiSettlementTick, LeadCorrectionOutbox, Clock, Any, list[Any]]:
    """A fails Smoke Tests (its repair goes to the Merger); B and C land on
    the red base failing only that job and are covered by A's one wake.
    A is ``corrected`` (superseded) while its wake is still delivered."""

    import asyncio

    import hermes_orchestrator.cli as cli_module

    _repo_root, state_dir = configured_repo
    harness = Acceptance(state_dir)
    clock = Clock(monkeypatch)
    tick, _delivery, lead = _harness(harness, clock)
    flow = _merger_flow(harness, tick, lead, clock)
    monkeypatch.setattr(cli_module, "_open_merge_flow", lambda settings, runtime: flow)
    a = asyncio.run(_merger_red_base(harness, tick, clock))
    covered = []
    for name in ("B", "C"):
        outcome = asyncio.run(_merge(harness, clock, name, _red(name, MERGER_JOB)))
        report = asyncio.run(tick.tick_project("demo"))
        assert report.covered_by_red_base == ((outcome.merge_sha, a.merge_sha),)
        covered.append(outcome)
    assert _ledger(harness, a.merge_sha)["state"] == "corrected"
    assert _ledger(harness, covered[-1].merge_sha)["state"] == "failed"
    assert harness.merger.ci_repair_wake("demo", a.merge_sha).state == "delivered"
    return harness, tick, lead, clock, a, covered


def _red_run_open(harness: Acceptance) -> bool:
    from hermes_orchestrator.red_run import open_red_rows

    held = harness.window.red_run_items(
        "demo", repository=PROJECTS["demo"].github_repo, integration_branch="main"
    )
    return bool(held) or bool(open_red_rows(harness.database, project_key="demo"))


def test_the_merger_records_a_covering_base_repair_through_ci_repair_merged(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``ci-repair-merged --merge-sha A`` (A's wake is the owner the hold
    names) binds the corrective to the red run's newest covered row C,
    marks A's wake ``repaired``, and a replay returns the same receipt
    with zero writes. The corrective's green CI closes the run, so the
    merge hold lifts."""

    import asyncio

    from tests.test_merge import open_pull

    harness, tick, _lead, _clock, a, covered = _covered_merger_run(
        configured_repo, monkeypatch
    )
    try:
        c = covered[-1]
        assert _red_run_open(harness)
        harness.github.full_pulls[CORRECTIVE_PR] = open_pull(
            repository=PROJECTS["demo"].github_repo,
            head_repository=PROJECTS["demo"].github_repo,
            base_repository=PROJECTS["demo"].github_repo,
            number=CORRECTIVE_PR,
            state="closed",
            merged=True,
            mergeable=None,
            merge_commit_sha=CORRECTIVE_MERGE,
            head_sha=CORRECTIVE_HEAD,
            head_ref=CORRECTIVE_BRANCH,
        )
        harness.git.ancestor[(CORRECTIVE_MERGE, "origin/main")] = True
        harness.git.ancestor[(CORRECTIVE_HEAD, CORRECTIVE_MERGE)] = False
        harness.git.trees[CORRECTIVE_MERGE] = "tree-" + CORRECTIVE_HEAD
        harness.git.trees[CORRECTIVE_HEAD] = "tree-" + CORRECTIVE_HEAD
        arguments = (
            "ci-repair-merged", "--project", "demo", "--merge-sha", a.merge_sha,
            "--corrective-merge-sha", CORRECTIVE_MERGE,
            "--corrective-head", CORRECTIVE_HEAD,
            "--pr", str(CORRECTIVE_PR), "--branch", CORRECTIVE_BRANCH,
        )  # fmt: skip

        code, payload = _cli(configured_repo, capsys, *arguments)

        assert code == 0, payload
        assert payload["failed_merge_sha"] == a.merge_sha
        assert payload["bound_merge_sha"] == c.merge_sha
        assert payload["path"] == "failed_wake"
        assert harness.merger.ci_repair_wake("demo", a.merge_sha).state == "repaired"
        bound = _ledger(harness, c.merge_sha)
        assert bound["state"] == "corrected"
        assert json.loads(str(bound["correction_json"])) == {
            "kind": "reviewer_ci_repair",
            "corrective_merge_sha": CORRECTIVE_MERGE,
            "pr_number": CORRECTIVE_PR,
        }
        # A's own row keeps its supersession; it was never re-bound.
        assert json.loads(str(_ledger(harness, a.merge_sha)["correction_json"])) == {
            "kind": "successful_successor",
            "merge_sha": covered[0].merge_sha,
        }

        before = _snapshot(harness)
        replay_code, replay = _cli(configured_repo, capsys, *arguments)
        assert replay_code == 0, replay
        assert replay == payload
        assert _snapshot(harness) == before

        # The corrective merge goes green: the run closes, the hold lifts.
        harness.ci.results[CORRECTIVE_MERGE] = CiCheck(
            outcome="success", reason="all workflows succeeded"
        )
        report = asyncio.run(tick.tick_project("demo"))
        assert CORRECTIVE_MERGE in report.resolved
        assert not _red_run_open(harness)
    finally:
        harness.close()


def test_the_merger_escalates_a_covering_base_through_the_stall_hint(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The stall surface names ``ci-repair-escalate --merge-sha A`` for
    the covered run; running exactly that command escalates A (A's own
    review, never a covered merge's), marks A's wake ``escalated`` and
    delivers one Builder correction that now owns the covered merges'
    repair. A later green merge closes the run, so the hold lifts."""

    import asyncio
    import shlex

    from hermes_orchestrator.stall_surface import build_stall_summary

    harness, tick, _lead, clock, a, covered = _covered_merger_run(
        configured_repo, monkeypatch
    )
    try:
        summary = build_stall_summary(
            harness.database, now=clock.at + timedelta(hours=2)
        )
        [hint] = [stall.hint for stall in summary.stalls if stall.trigger == "ci_red"]
        command = shlex.split(hint)
        assert command[:5] == [
            "ci-repair-escalate", "--project", "demo", "--merge-sha", a.merge_sha,
        ]  # fmt: skip

        code, payload = _cli(configured_repo, capsys, *command)

        assert code == 0, payload
        assert payload["merge_sha"] == a.merge_sha
        assert payload["review_id"] == a.review_id
        assert harness.merger.ci_repair_wake("demo", a.merge_sha).state == "escalated"
        [correction] = _corrections(harness)
        assert str(correction["correction_id"]) == payload["correction_id"]
        assert correction["issue_id"] == MERGES["A"][0]
        packet = json.loads(str(_ledger(harness, a.merge_sha)["packet_json"]))
        assert packet["correction_id"] == payload["correction_id"]
        assert _review_state(harness, a.review_id) == "qa_rejected"
        for outcome in covered:
            assert _review_state(harness, outcome.review_id) == "merged"

        # The next pass: the correction owns the covered head, no new wake.
        clock.advance(1)
        report = asyncio.run(tick.tick_project("demo"))
        assert report.registered_repairs == ()
        assert harness.database.scalar("SELECT COUNT(*) FROM ci_repair_wakes") == 1
        stored = json.loads(str(_ledger(harness, covered[-1].merge_sha)["packet_json"]))
        assert {
            each.get("correction_id") for each in stored["red_base"]["covered"].values()
        } == {payload["correction_id"]}
        assert _red_run_open(harness)

        green = asyncio.run(
            _merge(
                harness,
                clock,
                "E",
                CiCheck(outcome="success", reason="all workflows succeeded"),
            )
        )
        report = asyncio.run(tick.tick_project("demo"))
        assert report.resolved == (green.merge_sha,)
        assert not _red_run_open(harness)
    finally:
        harness.close()


# ---------------------------------------------------------------------------
# INFRA-578 packet 2(b) (critique B2): a failure recorded behind a head
# that already went green.
# ---------------------------------------------------------------------------


async def _failed_behind_a_resolved_head(
    harness: Acceptance, tick: CiSettlementTick, clock: Clock
) -> tuple[Any, Any]:
    """A merges and is still running; D merges after it and goes green
    first; then A's CI fails. A is recorded ``failed`` behind the
    resolved head D (which contains A: D was merged on top of it)."""

    running = CiCheck(outcome="nonterminal", reason="running")
    green = CiCheck(outcome="success", reason="all workflows succeeded")
    a = await _merge(harness, clock, "A", running)
    d = await _merge(harness, clock, "D", green)
    first = await tick.tick_project("demo")
    assert first.resolved == (d.merge_sha,)
    assert _ledger(harness, a.merge_sha)["state"] == "unresolved"
    harness.ci.results[a.merge_sha] = _red("A", MERGER_JOB)
    clock.advance(1)
    second = await tick.tick_project("demo")
    assert second.failed == (a.merge_sha,)
    assert _ledger(harness, a.merge_sha)["state"] == "failed"
    return a, d


def _superseded_by(harness: Acceptance, failed: Any, head: Any) -> None:
    from hermes_orchestrator.red_run import open_red_rows

    row = _ledger(harness, failed.merge_sha)
    assert row["state"] == "corrected"
    assert json.loads(str(row["correction_json"])) == {
        "kind": "successful_successor",
        "merge_sha": head.merge_sha,
    }
    assert _ledger(harness, head.merge_sha)["state"] == "resolved"
    assert open_red_rows(harness.database, project_key="demo") == []
    assert harness.service.recheck_integration_head("demo") == ()
    wake = harness.merger.ci_repair_wake("demo", failed.merge_sha)
    assert wake is None or wake.state not in ("pending", "delivered")


@pytest.mark.asyncio
async def test_a_failure_behind_a_resolved_head_is_superseded_by_the_settle_path(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)
    tick, _delivery, _lead = _harness(acceptance, clock)
    a, d = await _failed_behind_a_resolved_head(acceptance, tick, clock)

    clock.advance(1)
    await tick.tick_project("demo")

    _superseded_by(acceptance, a, d)
    before = _snapshot(acceptance)
    clock.advance(1)
    await tick.tick_project("demo")
    assert _snapshot(acceptance)[:5] == before[:5]


def test_a_failure_behind_a_resolved_head_clears_through_ci_settle_recheck_head(
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The printed clear (``ci-settle --recheck-head``) now clears it: the
    resolved head needs no re-read, and the same command's settlement pass
    supersedes the failure behind it."""

    import asyncio
    import types

    import hermes_orchestrator.cli as cli_module

    _repo_root, state_dir = configured_repo
    harness = Acceptance(state_dir)
    try:
        clock = Clock(monkeypatch)
        tick, _delivery, _lead = _harness(harness, clock)
        monkeypatch.setattr(
            cli_module,
            "_open_merge_flow",
            lambda settings, runtime: types.SimpleNamespace(
                ci_settlement=tick, reviews=harness.service
            ),
        )
        a, d = asyncio.run(_failed_behind_a_resolved_head(harness, tick, clock))

        clock.advance(1)
        code, payload = _cli(
            configured_repo, capsys, "ci-settle", "--project", "demo", "--recheck-head"
        )

        assert code == 0, payload
        assert payload["head_rechecks"] == []
        _superseded_by(harness, a, d)
    finally:
        harness.close()


# ---------------------------------------------------------------------------
# INFRA-578 critique N3: a live escalated-origin custody is a repair in
# flight, never a dead rework.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_rework_closed_failure_under_live_escalated_custody_is_not_reopened(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dead-rework shape of the reopen test above, except an INFRA-375
    escalated-origin ``ci_repair_custody`` row (schema-shaped, its own
    corrective PR and custody id) is live for A: A stays ``corrected``
    and nothing is re-armed. Once the custody is abandoned the ordinary
    reopen runs."""

    from hermes_orchestrator.manifests import REWORK_READY, CandidateManifest

    clock = Clock(monkeypatch)
    tick, _delivery, lead = _harness(acceptance, clock)
    a, correction_id = await _red_base(acceptance, tick, clock)
    issue_id, candidate_sha, _pr = MERGES["A"]
    assert acceptance.window.close_failure_for_rework(
        "demo",
        failed_candidate_sha=candidate_sha,
        rework=CandidateManifest(
            manifest_version=1,
            event_id="evt-rework-1all-3544-custody",
            status=REWORK_READY,
            candidate_sha="9b" + "3544".ljust(38, "8"),
            base_sha="4" * 40,
            branch=f"feature/{issue_id.lower()}",
            linear_issues=(issue_id,),
            changed_files=("src/app.py",),
            verification=(("uv run pytest -q", "passed"),),
            blockers=(),
            created_at="2026-09-25T22:00:00Z",
        ),
        correction_id=correction_id,
    )
    correction = lead.get(correction_id)
    with acceptance.database.transaction() as connection:
        resolve_correction_by_recovery_in(
            connection,
            acceptance.events,
            project_key="demo",
            correction_id=correction_id,
            issue_id=correction.issue_id,
            branch=correction.branch,
            reviewed_sha=correction.reviewed_sha,
            payload_sha256=correction.payload_sha256,
            resolution_reason="issue_terminal",
            corrective_merge_sha=a.merge_sha,
            custody_id=f"issue_terminal:{correction.issue_id}",
            now=NOW,
        )
        connection.execute(
            "INSERT INTO ci_repair_custody(project_key, custody_id, repository, "
            "pr_number, branch, base_branch, head_sha, revision, "
            "custody_revision, aggregate_pr_number, "
            "aggregate_designation_revision, origin_merge_sha, "
            "unresolved_merge_sha, lineage_chain_json, state, "
            "founding_review_id, founding_candidate_sha, merger_thread_id, "
            "merger_generation, intent_state, escalated_wake_merge_sha, "
            "bound_at, bound_by, updated_at) VALUES (?, ?, ?, ?, ?, 'main', ?, "
            "1, 1, ?, 1, ?, ?, ?, 'accepting', ?, ?, 'thr_merger_3544', 1, "
            "'none', ?, ?, 'codex_merger', ?)",
            (
                "demo",
                "c1" + "3544".ljust(30, "c"),
                PROJECTS["demo"].github_repo,
                3895,
                "ci-repair/1all-3544-custody",
                "7a" + "3895".ljust(38, "7"),
                3896,
                a.merge_sha,
                a.merge_sha,
                json.dumps([a.merge_sha]),
                a.review_id,
                candidate_sha,
                a.merge_sha,
                clock.at.isoformat(),
                clock.at.isoformat(),
            ),
        )

    clock.advance(1)
    report = await tick.tick_project("demo")

    assert report.reopened_failures == ()
    assert _ledger(acceptance, a.merge_sha)["state"] == "corrected"

    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE ci_repair_custody SET state = 'abandoned' WHERE pr_number = 3895"
        )
    clock.advance(1)
    reopened = await tick.tick_project("demo")
    assert reopened.reopened_failures == (a.merge_sha,)
