"""INFRA-601 follow-on: folded red-base corrections settle with the head.

Driven through the real ``CiSettlementTick.tick_project`` over the real
``Database``, ``CiWindow``, ``ReviewService``, ``CodexMerger`` and
``LeadCorrectionOutbox`` (the INFRA-578 harness of
:mod:`tests.test_ci_red_base_coverage`).

The PR2 state being replayed: every merge onto the red base filed its own
Builder ``ci_failure`` correction for the SAME failing jobs. INFRA-578's
coverage prevents that for new merges while the base repair is live; the
PR2 rows predate it or were filed while coverage could not be read
(``CiSettlementTick._red_base_coverage`` answers ``None`` on a read error,
and the merge then gets its own repair "exactly as before INFRA-578").
The replay pins that ``None`` so the escalations below are written by the
real Builder route, then lets INFRA-601 fold and settle them.

Every merge has its own issue id, PR number and candidate/merge sha, and
every Date-bearing row is stamped from one mutable clock.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

import hermes_orchestrator.red_run as red_run_module
from hermes_orchestrator.ci_settlement import CiSettlementTick
from hermes_orchestrator.circleci import CiCheck
from hermes_orchestrator.red_run import RED_BASE_FOLDED_PREFIX, red_base_folds
from tests.integration.test_codex_merge_acceptance import (
    Acceptance,
    merge_sha_for,
)
from tests.test_ci_red_base_coverage import (
    BASE_JOBS,
    Clock,
    _corrections,
    _harness,
    _ledger,
    _red,
    _review_state,
    _snapshot,
    _stage_candidate,
)
from tests.test_ci_settlement import acceptance  # noqa: F401 - pytest fixture

#: (issue id, candidate sha, PR number) per merge -- distinct from every
#: other suite's identities. A is the red base; B and C only repeat its
#: jobs (the PR2 1ALL-3685 / 1ALL-3677 shape); D fails one NEW job too;
#: E is the green head that closes the run.
MERGES = {
    "A": ("1ALL-6010", "a0" + "6010".ljust(38, "1"), 6010),
    "B": ("1ALL-3685", "b0" + "3685".ljust(38, "2"), 6011),
    "C": ("1ALL-3677", "c0" + "3677".ljust(38, "3"), 6012),
    "D": ("1ALL-6014", "d0" + "6014".ljust(38, "4"), 6014),
    "E": ("1ALL-6015", "f0" + "6015".ljust(38, "5"), 6015),
}
NEW_JOB = "Contract Tests"


async def _merge(harness: Acceptance, clock: Clock, name: str, check: CiCheck) -> Any:
    issue_id, sha, pr_number = MERGES[name]
    clock.advance(7)
    _stage_candidate(harness, issue_id, sha)
    outcome = await harness.submit(issue_id, sha=sha, pr_number=pr_number)
    assert outcome.state == "merged"
    assert outcome.merge_sha == merge_sha_for(sha)
    harness.ci.results[outcome.merge_sha] = check
    return outcome


def _correction_for(harness: Acceptance, issue_id: str) -> Any:
    [row] = [row for row in _corrections(harness) if row["issue_id"] == issue_id]
    return row


def _correction_state(harness: Acceptance, correction_id: str) -> tuple[str, Any]:
    """The correction's state and its ``lead_correction.resolved`` payload
    (``None`` while unresolved)."""

    state = harness.database.scalar(
        "SELECT state FROM lead_corrections WHERE correction_id = ?",
        (correction_id,),
    )
    resolved = harness.database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'lead_correction.resolved' AND aggregate_id = ?",
        (correction_id,),
    ).fetchall()
    return str(state), (
        None if not resolved else json.loads(str(resolved[-1]["payload_json"]))
    )


def _issue_state(harness: Acceptance, issue_id: str) -> str:
    return str(
        harness.database.scalar(
            "SELECT state FROM admitted_issues WHERE issue_id = ?", (issue_id,)
        )
    )


async def _pr2_red_run(
    harness: Acceptance,
    tick: CiSettlementTick,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    """A red; B, C, D each escalated to the Builder with their own
    correction (coverage unreadable); D also fails a new job."""

    monkeypatch.setattr(
        CiSettlementTick, "_red_base_coverage", lambda self, _p, _m: None
    )
    merged: dict[str, Any] = {}
    for name in ("A", "B", "C", "D"):
        jobs = (*BASE_JOBS, NEW_JOB) if name == "D" else BASE_JOBS
        merged[name] = await _merge(harness, clock, name, _red(name, *jobs))
        report = await tick.tick_project("demo")
        assert report.builder_routes == (merged[name].merge_sha,)
    # Four merges, four Builder corrections, every issue back in development.
    assert [row["issue_id"] for row in _corrections(harness)] == [
        MERGES[name][0] for name in ("A", "B", "C", "D")
    ]
    for name in ("A", "B", "C", "D"):
        assert _issue_state(harness, MERGES[name][0]) == "in_development"
        assert _review_state(harness, merged[name].review_id) == "qa_rejected"
    return merged


@pytest.mark.asyncio
async def test_the_red_run_is_one_repair_unit_and_its_folds_settle_when_green(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = Clock(monkeypatch)
    tick, _delivery, _lead = _harness(acceptance, clock)
    merged = await _pr2_red_run(acceptance, tick, clock, monkeypatch)
    ids = {
        name: str(_correction_for(acceptance, MERGES[name][0])["correction_id"])
        for name in merged
    }

    # One repair unit: A's correction. B and C only repeat A's (and the
    # head D's) groups and are folded; D fails a NEW job and keeps its own.
    folds = red_base_folds(acceptance.database, "demo")
    assert set(folds) == {ids["B"], ids["C"]}
    for name in ("B", "C"):
        fold = folds[ids[name]]
        assert fold.issue_id == MERGES[name][0]
        assert fold.merge_sha == merged[name].merge_sha
        assert fold.unit_merge_sha == merged["A"].merge_sha
        assert fold.unit_owner == f"correction {ids['A']}"
        assert fold.head_merge_sha == merged["D"].merge_sha
        assert fold.green_merge_sha is None
        assert fold.parked_reason.startswith(
            f"{RED_BASE_FOLDED_PREFIX} correction {ids['A']}"
        )
    # While the run is open nothing settles: the head still fails.
    report = await tick.tick_project("demo")
    assert report.settled_folded_corrections == ()
    assert report.folded_settlement_refusals == ()

    green = await _merge(
        acceptance,
        clock,
        "E",
        CiCheck(outcome="success", reason="all workflows succeeded"),
    )
    # The tick that records E resolved closes the run AND settles its
    # folds (correction 62e69fab packet 2): never a tick in between.
    report = await tick.tick_project("demo")

    assert _ledger(acceptance, merged["D"].merge_sha)["state"] == "corrected"
    assert report.settled_folded_corrections == (ids["B"], ids["C"])
    assert report.folded_settlement_refusals == ()
    for name in ("B", "C"):
        state, resolved = _correction_state(acceptance, ids[name])
        assert state == "resolved"
        assert resolved["resolution_reason"] == "red_base_repaired"
        assert resolved["corrective_merge_sha"] == green.merge_sha
        assert resolved["custody_id"] == f"red-base:{green.merge_sha}"
        assert _review_state(acceptance, merged[name].review_id) == "merged"
        assert _issue_state(acceptance, MERGES[name][0]) != "in_development"
        [event] = acceptance.database.execute(
            "SELECT payload_json FROM events WHERE event_type = "
            "'review.ci_reclassified' AND aggregate_id = ?",
            (merged[name].review_id,),
        ).fetchall()
        payload = json.loads(str(event["payload_json"]))
        assert payload["cause"] == "red_base_repaired"
        assert payload["correction_id"] == ids[name]
        assert payload["merge_sha"] == merged[name].merge_sha
    # The unit is left to its own lineage; D's new failure keeps its repair.
    for name in ("A", "D"):
        assert _correction_state(acceptance, ids[name])[0] in {
            "pending",
            "acknowledged",
        }
        assert _review_state(acceptance, merged[name].review_id) == "qa_rejected"
    assert red_base_folds(acceptance.database, "demo") == {}

    # Replay: the next tick writes nothing new for the folds.
    before = _snapshot(acceptance)
    replay = await tick.tick_project("demo")
    assert replay.settled_folded_corrections == ()
    assert replay.folded_settlement_refusals == ()
    assert _snapshot(acceptance) == before


@pytest.mark.asyncio
async def test_a_fold_whose_escalation_moved_refuses_typed_with_zero_writes(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refusal: B's review no longer sits where escalation left it. The
    settlement refuses ``escalation_not_restorable`` for B, writes nothing
    for it, and still settles C."""

    clock = Clock(monkeypatch)
    tick, _delivery, _lead = _harness(acceptance, clock)
    merged = await _pr2_red_run(acceptance, tick, clock, monkeypatch)
    ids = {
        name: str(_correction_for(acceptance, MERGES[name][0])["correction_id"])
        for name in merged
    }
    await _merge(
        acceptance,
        clock,
        "E",
        CiCheck(outcome="success", reason="all workflows succeeded"),
    )
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE reviews SET state = 'merged' WHERE review_id = ?",
            (merged["B"].review_id,),
        )
    b_before = acceptance.database.execute(
        "SELECT * FROM lead_corrections WHERE correction_id = ?", (ids["B"],)
    ).fetchone()
    b_events = acceptance.database.scalar(
        "SELECT COUNT(*) FROM events WHERE aggregate_id IN (?, ?) "
        "AND event_type IN ('review.ci_reclassified', 'lead_correction.resolved')",
        (ids["B"], merged["B"].review_id),
    )

    report = await tick.tick_project("demo")  # records E: the run closes

    assert report.folded_settlement_refusals == (
        (ids["B"], "escalation_not_restorable"),
    )
    assert report.settled_folded_corrections == (ids["C"],)
    assert tuple(
        acceptance.database.execute(
            "SELECT * FROM lead_corrections WHERE correction_id = ?", (ids["B"],)
        ).fetchone()
    ) == tuple(b_before)
    assert (
        acceptance.database.scalar(
            "SELECT COUNT(*) FROM events WHERE aggregate_id IN (?, ?) "
            "AND event_type IN ('review.ci_reclassified', 'lead_correction.resolved')",
            (ids["B"], merged["B"].review_id),
        )
        == b_events
    )
    assert _issue_state(acceptance, MERGES["B"][0]) == "in_development"


@pytest.mark.asyncio
async def test_a_fold_that_changes_under_the_write_lock_is_skipped_with_zero_writes(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Competing mutation: the fold is re-derived on the settlement's own
    transaction. When it no longer matches the read (a competing merge or
    recovery moved the run in between) nothing is written for it."""

    clock = Clock(monkeypatch)
    tick, _delivery, _lead = _harness(acceptance, clock)
    await _pr2_red_run(acceptance, tick, clock, monkeypatch)
    await _merge(
        acceptance,
        clock,
        "E",
        CiCheck(outcome="success", reason="all workflows succeeded"),
    )
    with monkeypatch.context() as held:
        # The green tick's own fold settlement fails soft, so the folds
        # are still there for the settlement driven directly below.
        held.setattr(
            CiSettlementTick, "_settle_folded_red_base", lambda self, _p: ((), ())
        )
        await tick.tick_project("demo")
    real = red_run_module.red_base_folds
    calls = {"n": 0}

    def moving(reader: Any, project_key: str) -> Any:
        calls["n"] += 1
        folds = real(reader, project_key)
        return folds if calls["n"] == 1 else {}

    monkeypatch.setattr(red_run_module, "red_base_folds", moving)
    before = _snapshot(acceptance)

    settled, refusals = acceptance.service.settle_folded_red_base_corrections("demo")

    assert (settled, refusals) == ((), ())
    assert calls["n"] == 3  # one read, one re-proof per fold
    assert _snapshot(acceptance) == before


@pytest.mark.asyncio
async def test_the_green_recording_tick_settles_the_folds_before_any_selection(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Correction 62e69fab packet 2: the tick that records the green head
    also settles the closed run's folds. A ``graph_snapshot`` taken right
    after that one tick selects no fold's rework packet: there is no tick
    in which a fold has lost its park but is not yet settled."""

    from hermes_orchestrator.scheduler import graph_snapshot
    from tests.test_infra_601_pr2_replay import (
        LIMIT,
        PROJECT,
        _merge_green,
        _pr2,
        _rework_nodes,
    )

    clock, ids = await _pr2(acceptance, monkeypatch)
    ci = ids["ci"]
    tick = ids["tick"]
    folded = ("B", "C", "F")
    graph, selection = graph_snapshot(
        acceptance.database, PROJECT, now=clock(), slot_limit=LIMIT
    )
    for name in folded:
        nodes = _rework_nodes(graph, ci[name])
        assert nodes, name
        assert not {node.node_id for node in nodes} & set(selection.selected)

    green = await _merge_green(acceptance, clock)
    report = await tick.tick_project(PROJECT)
    graph, selection = graph_snapshot(
        acceptance.database, PROJECT, now=clock(), slot_limit=LIMIT
    )

    for name in folded:
        for node in _rework_nodes(graph, ci[name]):
            assert node.node_id not in selection.selected, name
            assert node.node_id not in graph.eligible, name
    assert report.settled_folded_corrections == tuple(ci[name] for name in folded)
    assert report.folded_settlement_refusals == ()
    assert red_base_folds(acceptance.database, PROJECT) == {}
    for name in folded:
        state, resolved = _correction_state(acceptance, ci[name])
        assert state == "resolved"
        assert resolved["corrective_merge_sha"] == green


@pytest.mark.asyncio
async def test_the_intake_gate_that_records_the_green_settles_the_folds(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Critique I1: candidate intake (``CircleCiIntakeGate.validate`` ->
    ``CiWindow.reconcile_event``) records greens too. The next candidate's
    intake records the green head that closes the run and, wired as
    ``merge_flow`` wires it, settles the closed run's folds in that same
    call -- no ci-settle tick in between -- so the following slot-refill
    sweep offers no fold."""

    from hermes_orchestrator.ci_window import CircleCiIntakeGate
    from hermes_orchestrator.lead_wakes import LeadTerminalWakes
    from hermes_orchestrator.review_intake import CompositeIntakeGate
    from tests.test_infra_601_pr2_replay import (
        LIMIT,
        PROJECT,
        _merge_green,
        _pr2,
    )

    clock, ids = await _pr2(acceptance, monkeypatch)
    ci = ids["ci"]
    folded = ("B", "C", "F")
    green = await _merge_green(acceptance, clock)
    # Not yet recorded: nothing has reconciled the green merge.
    assert set(red_base_folds(acceptance.database, PROJECT)) == {
        ci[name] for name in folded
    }
    ordered = acceptance.admission._intake_gate._gates
    acceptance.admission._intake_gate = CompositeIntakeGate(
        (
            CircleCiIntakeGate(
                acceptance.window,
                settle_folds=acceptance.service.settle_folded_red_base_corrections,
            ),
            *ordered[1:],
        )
    )

    # The next candidate's intake is the ONLY thing that runs.
    issue_id, sha, pr_number = ("1ALL-6099", "e9" + "6099".ljust(38, "7"), 6099)
    clock.advance(3)
    _stage_candidate(acceptance, issue_id, sha)
    event, _branch, _number = acceptance.prepare(issue_id, sha, pr_number=pr_number)
    acceptance.admission.admit(PROJECT, event, received_generation=1)

    assert red_base_folds(acceptance.database, PROJECT) == {}
    for name in folded:
        state, resolved = _correction_state(acceptance, ci[name])
        assert state == "resolved", name
        assert resolved["resolution_reason"] == "red_base_repaired"
        assert resolved["corrective_merge_sha"] == green

    serial = iter(f"wake-601-i1-{index}" for index in range(1, 100))
    wakes = LeadTerminalWakes(
        database=acceptance.database,
        events=acceptance.events,
        now=clock,
        ids=lambda: next(serial),
    )
    offered = wakes.commit_slot_refill(PROJECT, slot_limit=LIMIT)
    assert offered
    for wake in offered:
        assert not any(ci[name] in wake.turn_key for name in folded), wake.turn_key
