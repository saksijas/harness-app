"""INFRA-384 S4: the repair cap, late failures, reassessment and regroups.

Driven through the real ``CiSettlementTick.tick_project``, the real
``hermes-orchestrator`` CLI handlers (``ci-failure-regroup``,
``hermes-command apply_operator_decision``), and the real ``CiWindow``,
``ReviewService``, ``LeadCorrectionOutbox`` and ``OperatorDecisions``
writers over one ``Database``.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hermes_orchestrator.ci_settlement import CiSettlementTick
from hermes_orchestrator.ci_window import FailureRegroupRefused
from hermes_orchestrator.circleci import CiCheck
from hermes_orchestrator.coordinator_actions import (
    CI_GROUP_HOLD_REFUSED_EVENT,
    CiGroupCapCoordinator,
    ci_group_cap_work_ref,
    ci_late_group_work_ref,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.lead_outbox import (
    group_rework_packet_id,
    rework_packet_state_in,
)
from hermes_orchestrator.manifests import (
    MANIFEST_VERSION,
    REWORK_READY,
    CandidateManifest,
)
from hermes_orchestrator.merge import ProvenMerge
from hermes_orchestrator.operator_decisions import OperatorDecisions
from hermes_orchestrator.subagent_packets import SubagentPackets
from tests.integration.test_codex_merge_acceptance import (
    BASE,
    GOOD,
    NOW,
    PROJECTS,
    REPOSITORY,
    Acceptance,
    merge_sha_for,
)
from tests.test_ci_failure_routing import (
    APP_FAILURE,
    DB_FAILURE,
    _corrections,
    _event_count,
    _failure,
    _routing,
)
from tests.test_ci_settlement import (
    ScriptedStatusPort,
    acceptance,  # noqa: F401 - pytest fixture
)
from tests.test_cli import _register_corrective_merge, base_arguments, invoke
from tests.test_project_work_graph import text_worktree_identity

FIRST_REPAIR_SHA = "5" * 40
SECOND_REPAIR_SHA = "6" * 40
LINT_EVIDENCE = "check Lint run 99 https://example/actions/runs/99 failure"
CAP_CELL = "cell-cap-384"
CAP_SESSION = "38438438-4384-4384-8384-384384384384"


def _repair(merge_sha: str, *, pr_number: int, candidate_sha: str) -> ProvenMerge:
    return ProvenMerge(
        project_key="demo",
        repository=REPOSITORY,
        pr_number=pr_number,
        candidate_sha=candidate_sha,
        candidate_branch=f"feature/eng-9-repair-{pr_number}",
        merge_sha=merge_sha,
        integration_branch="main",
        relation="reviewed_tree_equivalent",
    )


def _packet(harness: Acceptance, merge_sha: str) -> dict[str, Any]:
    return json.loads(
        str(
            harness.database.scalar(
                "SELECT packet_json FROM ci_merge_ledger WHERE merge_sha = ?",
                (merge_sha,),
            )
        )
    )


def _dump(harness: Acceptance) -> tuple[Any, ...]:
    """Every table an S4 operation may write, for zero-write proofs."""

    return tuple(
        tuple(
            tuple(row)
            for row in harness.database.execute(
                f"SELECT * FROM {table} ORDER BY rowid"
            ).fetchall()
        )
        for table in (
            "ci_merge_ledger",
            "events",
            "lead_corrections",
            "subagent_packets",
            "operator_decisions",
            "ci_repair_wakes",
        )
    )


def _packet_ids(harness: Acceptance) -> list[str]:
    return [
        str(row["packet_id"])
        for row in harness.database.execute(
            "SELECT packet_id FROM subagent_packets ORDER BY rowid"
        ).fetchall()
    ]


# --- the repair cap ---------------------------------------------------------


async def _two_surviving_merger_repairs(
    harness: Acceptance, tick: CiSettlementTick, delivery: Any
) -> str:
    """The same group fails the origin merge and two Merger repairs.

    The first repair's failure is kept with the Merger by withholding the
    S3 Builder route for that one tick (as when the route refuses, or a
    repair that predates S3): the Merger's routine repair then merges a
    second repair, and the same group fails again. Answers the group key.
    """

    merged = await harness.submit("ENG-9", sha=GOOD)
    origin = merged.merge_sha
    harness.ci.results[origin] = _failure(APP_FAILURE)
    first = await tick.tick_project("demo")
    assert first.delivered_repairs == (origin,)
    [group] = harness.window.failure_groups("demo", origin)
    key = str(group["group_key"])

    harness.window.bind_reviewer_repair(
        "demo",
        failed_merge_sha=origin,
        corrective=_repair(FIRST_REPAIR_SHA, pr_number=97, candidate_sha="7" * 40),
    )
    harness.ci.results[FIRST_REPAIR_SHA] = _failure(APP_FAILURE)
    route = tick._builder_route_reason
    tick._builder_route_reason = lambda _project, _sha: None  # type: ignore[method-assign]
    try:
        second = await tick.tick_project("demo")
    finally:
        tick._builder_route_reason = route  # type: ignore[method-assign]
    assert second.delivered_repairs == (FIRST_REPAIR_SHA,)
    assert harness.window.surviving_repair_counts("demo", FIRST_REPAIR_SHA) == {key: 1}

    harness.window.bind_reviewer_repair(
        "demo",
        failed_merge_sha=FIRST_REPAIR_SHA,
        corrective=_repair(SECOND_REPAIR_SHA, pr_number=98, candidate_sha="8" * 40),
    )
    harness.ci.results[SECOND_REPAIR_SHA] = _failure(APP_FAILURE)
    assert delivery.dispatched == [origin, FIRST_REPAIR_SHA]
    return key


@pytest.mark.asyncio
async def test_a_group_that_survives_two_repairs_is_held_for_the_coordinator(
    acceptance: Acceptance,  # noqa: F811
    configured_repo: tuple[Path, Path],
) -> None:
    tick, delivery, lead = _routing(acceptance, coordinated=True)
    acceptance.seat_cell(cell_id=CAP_CELL, session_id=CAP_SESSION)
    key = await _two_surviving_merger_repairs(acceptance, tick, delivery)
    dispatched_before = list(delivery.dispatched)

    held = await tick.tick_project("demo")

    [(held_sha, state, decision_id)] = held.coordinator_holds
    assert acceptance.window.surviving_repair_counts("demo", SECOND_REPAIR_SHA) == {
        key: 2
    }
    assert (held_sha, state) == (SECOND_REPAIR_SHA, "filed")
    assert held.builder_routes == ()
    assert held.delivered_repairs == ()
    assert delivery.dispatched == dispatched_before
    wake = acceptance.merger.ci_repair_wake("demo", SECOND_REPAIR_SHA)
    assert wake is not None and wake.state == "pending"
    assert _corrections(acceptance) == []
    decision = acceptance.database.execute(
        "SELECT category, status, issue_id, requesting_role, paused_scope "
        "FROM operator_decisions WHERE decision_id = ?",
        (decision_id,),
    ).fetchone()
    assert tuple(decision) == (
        "coordinator_action",
        "pending",
        "ENG-9",
        "merger",
        ci_group_cap_work_ref(SECOND_REPAIR_SHA),
    )

    # Replay while pending: the same decision, no second one, still held.
    decisions = _event_count(acceptance, "operator_decision.raised")
    again = await tick.tick_project("demo")
    assert again.coordinator_holds == ((SECOND_REPAIR_SHA, "pending", decision_id),)
    assert again.builder_routes == () and again.delivered_repairs == ()
    assert (
        acceptance.database.scalar(
            "SELECT COUNT(*) FROM operator_decisions WHERE paused_scope = ?",
            (ci_group_cap_work_ref(SECOND_REPAIR_SHA),),
        )
        == 1
    )
    assert _event_count(acceptance, "operator_decision.raised") == decisions

    # The clearing command: the existing hermes-command decision intent.
    repo_root, _state = configured_repo
    cleared = invoke(
        [
            "--repo-root",
            str(repo_root),
            "--state-dir",
            str(acceptance.root),
            "hermes-command",
            "--json",
            json.dumps(
                {
                    "intent": "apply_operator_decision",
                    "decision_id": decision_id,
                    "status": "approved",
                    "source_message": "send it to the Builder once more",
                    "answer": "route the capped group to the Builder",
                }
            ),
        ]
    )
    assert cleared.exit_code == 0, cleared.output
    assert json.loads(cleared.stdout)["state"]["status"] == "approved"

    released = await tick.tick_project("demo")

    assert released.coordinator_holds == ()
    assert released.builder_routes == (SECOND_REPAIR_SHA,)
    assert released.delivered_repairs == ()
    assert delivery.dispatched == dispatched_before
    wake = acceptance.merger.ci_repair_wake("demo", SECOND_REPAIR_SHA)
    assert wake is not None and wake.state == "escalated"
    assert f"released by coordinator decision {decision_id}" in str(wake.reason)
    # Reassessment: the fresh merge's evidence under the same group key,
    # with the survival count, in the one Builder correction.
    [correction] = _corrections(acceptance)
    [returned] = lead.fetch(str(correction["correction_id"]))["packets"]
    assert returned["required_correction"].startswith(
        f"Reassess the root cause: failure group {key} failed again after "
        f"2 repair(s); the evidence is from merge {SECOND_REPAIR_SHA}."
    )
    assert returned["evidence"].startswith(f"reviewer repair merge {SECOND_REPAIR_SHA}")
    assert returned["reviewed_sha"] == GOOD


@pytest.mark.asyncio
async def test_an_approved_cap_hold_whose_escalation_refuses_is_not_delivered(
    acceptance: Acceptance,  # noqa: F811
) -> None:
    """INFRA-384 S3 critique finding 3: an approved coordinator-cap hold
    (S4 decision 4 -- the Coordinator explicitly released a capped group
    to the Builder) whose escalation itself then raises must not fall
    through to the Merger's delivery that same pass either.

    An approved hold is no longer returned in ``coordinator_holds`` once
    routed (:meth:`CiSettlementTick._route_to_builder` only keeps a hold
    whose state is NOT ``approved``) -- it becomes an ordinary routing
    refusal instead -- so the delivery loop's skip has to come from
    ``builder_route_refusals``, exactly what this fix adds. Retried, and
    delivered nowhere, until the escalation itself succeeds."""

    tick, delivery, lead = _routing(acceptance, coordinated=True)
    acceptance.seat_cell(cell_id=CAP_CELL, session_id=CAP_SESSION)
    key = await _two_surviving_merger_repairs(acceptance, tick, delivery)
    dispatched_before = list(delivery.dispatched)

    held = await tick.tick_project("demo")
    [(held_sha, state, decision_id)] = held.coordinator_holds
    assert (held_sha, state) == (SECOND_REPAIR_SHA, "filed")

    OperatorDecisions(acceptance.database).apply(
        decision_id=decision_id,
        status="approved",
        source_message="send it to the Builder once more",
    )

    escalate = acceptance.service.escalate_ci_failure_to_builder
    attempts: list[str] = []

    async def refuse_once(*args: Any, **kwargs: Any) -> Any:
        attempts.append(str(args[1] if len(args) > 1 else kwargs["merge_sha"]))
        if len(attempts) == 1:
            raise RuntimeError("simulated builder refusal")
        return await escalate(*args, **kwargs)

    acceptance.service.escalate_ci_failure_to_builder = refuse_once  # type: ignore[method-assign]

    refused = await tick.tick_project("demo")

    # Released by the Coordinator, then refused by the route: no longer
    # a hold at all (approved holds are excluded from coordinator_holds).
    assert refused.coordinator_holds == ()
    assert refused.builder_routes == ()
    assert refused.builder_route_refusals == ((SECOND_REPAIR_SHA, "RuntimeError"),)
    # Withheld from the Merger's delivery this SAME pass too.
    assert refused.delivered_repairs == ()
    assert delivery.dispatched == dispatched_before
    wake = acceptance.merger.ci_repair_wake("demo", SECOND_REPAIR_SHA)
    assert wake is not None and wake.state == "pending"
    assert _corrections(acceptance) == []
    [refusal] = [
        row
        for row in _refusals(acceptance)
        if row.get("merge_sha") == SECOND_REPAIR_SHA
    ]
    assert refusal["code"] == "RuntimeError"
    assert "ci-repair-escalate" in refusal["clearing"]

    # The next tick retries the SAME (still-approved) route and succeeds.
    cleared = await tick.tick_project("demo")

    assert cleared.coordinator_holds == ()
    assert cleared.builder_routes == (SECOND_REPAIR_SHA,)
    assert cleared.delivered_repairs == ()
    assert delivery.dispatched == dispatched_before
    assert attempts == [SECOND_REPAIR_SHA, SECOND_REPAIR_SHA]
    wake = acceptance.merger.ci_repair_wake("demo", SECOND_REPAIR_SHA)
    assert wake is not None and wake.state == "escalated"
    assert f"released by coordinator decision {decision_id}" in str(wake.reason)
    [correction] = _corrections(acceptance)
    [returned] = lead.fetch(str(correction["correction_id"]))["packets"]
    assert returned["required_correction"].startswith(
        f"Reassess the root cause: failure group {key} failed again after "
        f"2 repair(s); the evidence is from merge {SECOND_REPAIR_SHA}."
    )
    # The refusal event is not re-journaled once the route succeeds.
    assert (
        len(
            [
                r
                for r in _refusals(acceptance)
                if r.get("merge_sha") == SECOND_REPAIR_SHA
            ]
        )
        == 1
    )


@pytest.mark.asyncio
async def test_a_capped_failure_without_a_development_cell_stays_held(
    acceptance: Acceptance,  # noqa: F811
) -> None:
    """No cell to file against: the failure is held (never routed past the
    cap) with a typed refusal, and nothing is filed."""

    tick, delivery, _lead = _routing(acceptance, coordinated=True)
    await _two_surviving_merger_repairs(acceptance, tick, delivery)
    with acceptance.database.transaction() as connection:
        connection.execute("DELETE FROM project_cells")

    report = await tick.tick_project("demo")

    assert report.coordinator_holds == (
        (SECOND_REPAIR_SHA, "refused:no_development_cell", None),
    )
    assert report.builder_routes == () and report.delivered_repairs == ()
    assert acceptance.database.scalar("SELECT COUNT(*) FROM operator_decisions") == 0
    assert SECOND_REPAIR_SHA not in delivery.dispatched
    # Finding 7: the stop is journaled ONCE, naming the clearing step.
    [refusal] = _refusals(acceptance)
    assert refusal["code"] == "no_development_cell"
    assert "seat an active development cell for project demo" in refusal["clearing"]
    replay = await tick.tick_project("demo")
    assert replay.coordinator_holds == report.coordinator_holds
    assert len(_refusals(acceptance)) == 1

    # The clearing step works: seat a cell, and the next tick files the hold.
    acceptance.seat_cell(cell_id=CAP_CELL, session_id=CAP_SESSION)
    cleared = await tick.tick_project("demo")
    [(held_sha, state, decision_id)] = cleared.coordinator_holds
    assert (held_sha, state) == (SECOND_REPAIR_SHA, "filed")
    assert decision_id is not None
    assert cleared.builder_routes == () and cleared.delivered_repairs == ()
    assert len(_refusals(acceptance)) == 1


def _refusals(harness: Acceptance) -> list[dict[str, Any]]:
    return [
        json.loads(str(row["payload_json"]))
        for row in harness.database.execute(
            "SELECT payload_json FROM events WHERE event_type = ? ORDER BY sequence",
            (CI_GROUP_HOLD_REFUSED_EVENT,),
        ).fetchall()
    ]


@pytest.mark.asyncio
async def test_a_capped_failure_with_no_issue_is_journaled_and_cleared_by_hand(
    acceptance: Acceptance,  # noqa: F811
    configured_repo: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finding 7: a capped failure whose issue cannot be proven is held
    (never routed, never delivered), journaled once with the clearing
    step, and ``ci-repair-merged`` -- the named step -- clears it."""

    tick, delivery, _lead = _routing(acceptance, coordinated=True)
    acceptance.seat_cell(cell_id=CAP_CELL, session_id=CAP_SESSION)
    await _two_surviving_merger_repairs(acceptance, tick, delivery)
    monkeypatch.setattr(
        acceptance.service, "ci_failure_issue", lambda _project, _sha: None
    )

    report = await tick.tick_project("demo")
    again = await tick.tick_project("demo")

    assert report.coordinator_holds == ((SECOND_REPAIR_SHA, "refused:no_issue", None),)
    assert again.coordinator_holds == report.coordinator_holds
    assert report.builder_routes == again.builder_routes == ()
    assert SECOND_REPAIR_SHA not in delivery.dispatched
    assert acceptance.database.scalar("SELECT COUNT(*) FROM operator_decisions") == 0
    [refusal] = _refusals(acceptance)
    assert refusal["code"] == "no_issue"
    assert (
        f"ci-repair-merged --project demo --merge-sha {SECOND_REPAIR_SHA}"
        in refusal["clearing"]
    )

    # The named clearing step, through the real CLI handler and the real
    # ``MergeFlow.record_ci_repair_merged`` body.
    import hermes_orchestrator.cli as cli_module

    monkeypatch.setattr(
        cli_module, "_open_merge_flow", lambda settings, runtime: _flow(acceptance)
    )
    corrective = "a" * 40
    _register_corrective_merge(
        acceptance,
        number=101,
        head_sha="b" * 40,
        head_ref="feature/eng-9-manual",
        merge_sha=corrective,
    )
    result = invoke(
        [
            *base_arguments(configured_repo),
            "ci-repair-merged",
            "--project",
            "demo",
            "--merge-sha",
            SECOND_REPAIR_SHA,
            "--corrective-merge-sha",
            corrective,
            "--corrective-head",
            "b" * 40,
            "--pr",
            "101",
            "--branch",
            "feature/eng-9-manual",
            "--json",
        ]
    )
    assert result.exit_code == 0, result.output
    wake = acceptance.merger.ci_repair_wake("demo", SECOND_REPAIR_SHA)
    assert wake is not None and wake.state == "repaired"

    cleared = await tick.tick_project("demo")
    assert cleared.coordinator_holds == ()
    assert SECOND_REPAIR_SHA not in delivery.dispatched
    assert len(_refusals(acceptance)) == 1


def _flow(harness: Acceptance) -> Any:
    """The ``MergeFlow`` slice ``ci-repair-merged`` runs, over the harness
    (the same binding tests/test_cli.py ``_ci_custody_namespace`` uses)."""

    from types import MethodType

    from hermes_orchestrator.ci_repair_custody import CiRepairCustody
    from hermes_orchestrator.merge_flow import MergeFlow

    namespace = SimpleNamespace(
        window=harness.window,
        merger=harness.merger,
        reviews=harness.service,
        database=harness.database,
        custody=CiRepairCustody(
            projects=PROJECTS,
            github=harness.github,
            database=harness.database,
            window=harness.window,
            now=lambda: NOW,
        ),
    )
    for name in (
        "record_ci_repair_merged",
        "_replayed_ci_repair_merged_receipt_in",
        "_record_ci_repair_merged_transaction",
    ):
        setattr(namespace, name, MethodType(getattr(MergeFlow, name), namespace))
    return namespace


def test_build_merge_flow_wires_the_repair_cap_coordinator(tmp_path: Path) -> None:
    from tests.test_merge_flow import _FakeKeychain, _flow_over

    flow = _flow_over(tmp_path, _FakeKeychain())
    try:
        assert isinstance(flow.ci_settlement._coordinator, CiGroupCapCoordinator)
    finally:
        flow.database.close()


# --- late failures -----------------------------------------------------------


def _materialize_rework_lane(harness: Acceptance, lead: Any) -> None:
    """The rework packet preconditions ``seed_rework_preconditions``
    (tests/test_lead_outbox.py) seeds: an active development cell and the
    issue lease at a real directory."""

    harness.seat_cell(cell_id=CAP_CELL, session_id=CAP_SESSION)
    lane = harness.root / "lane-eng-9-384"
    lane.mkdir()
    lead._worktree_identity = text_worktree_identity
    with harness.database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET path = ?, worktree_identity = ? "
            "WHERE issue_id = 'ENG-9' AND state = 'active'",
            (str(lane), text_worktree_identity(str(lane))),
        )


async def _late_failure_setup(
    harness: Acceptance,
) -> tuple[CiSettlementTick, Any, ScriptedStatusPort, str, str]:
    """CircleCI fails APP+DB while GitHub Actions is still running; the
    tick routes the two groups to the Builder as one correction."""

    tick, _delivery, lead = _routing(harness)
    github = ScriptedStatusPort()
    authorities = ("circleci", "github_actions")
    harness.window._github_status = github
    harness.window._ci_policy = lambda _project_key: authorities
    harness.service.ci_policy = lambda _project_key: authorities
    tick._ci_policy = lambda _project_key: authorities
    merged = await harness.submit("ENG-9", sha=GOOD)
    _materialize_rework_lane(harness, lead)
    harness.ci.results[merged.merge_sha] = _failure(APP_FAILURE, DB_FAILURE)
    report = await tick.tick_project("demo")
    assert report.builder_routes == (merged.merge_sha,)
    [row] = _corrections(harness)
    correction_id = str(row["correction_id"])
    assert _packet_ids(harness) == [
        group_rework_packet_id(correction_id, str(g["group_key"]))
        for g in harness.window.failure_groups("demo", merged.merge_sha)
    ]
    stored = _packet(harness, merged.merge_sha)
    assert stored["pending_authorities"] == ["github_actions"]
    assert stored["correction_id"] == correction_id
    return tick, lead, github, merged.merge_sha, correction_id


@pytest.mark.asyncio
async def test_a_late_authority_failure_joins_the_existing_correction_once(
    acceptance: Acceptance,  # noqa: F811
) -> None:
    tick, lead, github, merge_sha, correction_id = await _late_failure_setup(acceptance)
    before_keys = [
        g["group_key"] for g in acceptance.window.failure_groups("demo", merge_sha)
    ]
    # Still running: nothing changes.
    quiet = await tick.tick_project("demo")
    assert quiet.late_failures == ()

    github.results[merge_sha] = CiCheck(
        outcome="failure", reason="check Lint failure", evidence=(LINT_EVIDENCE,)
    )
    report = await tick.tick_project("demo")

    assert report.late_failures == (merge_sha,)
    assert report.builder_routes == () and report.delivered_repairs == ()
    groups = acceptance.window.failure_groups("demo", merge_sha)
    keys = [str(g["group_key"]) for g in groups]
    assert keys[:2] == before_keys and len(keys) == 3
    late_key = keys[2]
    assert groups[2]["failure_signature"]["authority"] == "github_actions"
    stored = _packet(acceptance, merge_sha)
    assert "pending_authorities" not in stored
    assert stored["correction_id"] == correction_id
    # The same correction, one more group packet; never a second correction.
    assert [str(r["correction_id"]) for r in _corrections(acceptance)] == [
        correction_id
    ]
    assert group_rework_packet_id(correction_id, late_key) in _packet_ids(acceptance)
    [event] = acceptance.database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'ci_failure_groups.late_failure_reconciled'"
    ).fetchall()
    payload = json.loads(str(event["payload_json"]))
    assert payload["added_group_keys"] == [late_key]
    assert payload["correction_id"] == correction_id
    assert lead.get(correction_id).state == "pending"

    # Replay: the authority reports the same failure again; zero writes.
    snapshot = _dump(acceptance)
    replay = await tick.tick_project("demo")
    assert replay.late_failures == ()
    assert _dump(acceptance) == snapshot


@pytest.mark.asyncio
async def test_a_late_read_against_a_changed_failure_writes_nothing(
    acceptance: Acceptance,  # noqa: F811
) -> None:
    """The packet changed between the provider read and the CAS (a
    competing regroup): the merge is refused with zero writes and the
    next tick reads again."""

    tick, _lead, github, merge_sha, _correction_id = await _late_failure_setup(
        acceptance
    )
    github.results[merge_sha] = CiCheck(
        outcome="failure", reason="check Lint failure", evidence=(LINT_EVIDENCE,)
    )
    [item] = acceptance.window.late_failure_candidates("demo")
    read = acceptance.window.read_late_failures("demo", item)
    assert read is not None
    other = Database.open(acceptance.root / "state.db")
    try:
        with other.transaction() as connection:
            connection.execute(
                "UPDATE ci_merge_ledger SET packet_json = "
                "json_set(packet_json, '$.competing', 1) WHERE merge_sha = ?",
                (merge_sha,),
            )
    finally:
        other.close()
    snapshot = _dump(acceptance)

    with acceptance.database.transaction() as connection:
        outcome = acceptance.window.merge_late_failures_in(connection, "demo", read)

    assert outcome is None
    assert _dump(acceptance) == snapshot
    # The next tick reads the current packet and reconciles it.
    report = await tick.tick_project("demo")
    assert report.late_failures == (merge_sha,)


# --- Builder merge/split ----------------------------------------------------


def _regroup(
    configured_repo: tuple[Path, Path],
    merge_sha: str,
    correction_id: str,
    expected: list[str],
    *operation: str,
    reason: str = "one root cause: the fixture loader",
) -> tuple[int, dict[str, Any]]:
    result = invoke(
        [
            *base_arguments(configured_repo),
            "ci-failure-regroup",
            "--project",
            "demo",
            "--merge-sha",
            merge_sha,
            "--correction-id",
            correction_id,
            "--expected-groups",
            ",".join(expected),
            *operation,
            "--reason",
            reason,
            "--json",
        ]
    )
    return result.exit_code, json.loads(result.stdout)


@pytest.fixture
def regroup_cli(
    acceptance: Acceptance,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> Acceptance:
    import hermes_orchestrator.cli as cli_module

    monkeypatch.setattr(
        cli_module,
        "_open_merge_flow",
        lambda settings, runtime: SimpleNamespace(
            reviews=acceptance.service, database=acceptance.database
        ),
    )
    return acceptance


@pytest.mark.asyncio
async def test_the_builder_merges_then_splits_groups_journaled_and_idempotent(
    regroup_cli: Acceptance,
    configured_repo: tuple[Path, Path],
) -> None:
    harness = regroup_cli
    tick, _delivery, lead = _routing(harness)
    merged = await harness.submit("ENG-9", sha=GOOD)
    _materialize_rework_lane(harness, lead)
    merge_sha = merged.merge_sha
    harness.ci.results[merge_sha] = _failure(APP_FAILURE, DB_FAILURE)
    await tick.tick_project("demo")
    [row] = _corrections(harness)
    correction_id = str(row["correction_id"])
    original = harness.window.failure_groups("demo", merge_sha)
    app, db = [str(g["group_key"]) for g in original]
    union = list(dict.fromkeys(t for g in original for t in g["required_tests"]))

    # Merge: both groups become one, journaled, planned under the correction.
    code, merged_out = _regroup(
        configured_repo,
        merge_sha,
        correction_id,
        [app, db],
        "--merge",
        app,
        "--merge",
        db,
    )
    assert code == 0, merged_out
    assert merged_out["before_keys"] == [app, db]
    assert merged_out["replayed"] is False
    [joined] = merged_out["after_keys"]
    [group] = harness.window.failure_groups("demo", merge_sha)
    assert group["member_keys"] == sorted([app, db])
    assert group["required_tests"] == union
    assert any("tests/test_app.py" in t for t in union)
    assert any("tests/test_db.py" in t for t in union)
    assert group_rework_packet_id(correction_id, joined) in _packet_ids(harness)
    # Finding 3: the replaced groups' packets are retired in the same
    # transaction; only the live group's packet is left to work.
    assert _planned(harness) == [group_rework_packet_id(correction_id, joined)]
    assert _event_count(harness, "subagent_packet.retired") == 2
    [event] = harness.database.execute(
        "SELECT correlation_id, payload_json FROM events "
        "WHERE event_type = 'ci_failure_groups.regrouped'"
    ).fetchall()
    assert event["correlation_id"] == correction_id
    journal = json.loads(str(event["payload_json"]))
    assert journal["operation"] == "merge"
    assert (journal["before_keys"], journal["after_keys"]) == ([app, db], [joined])
    assert journal["created_keys"] == [joined]
    assert len(_corrections(harness)) == 1

    # Replay of the exact request: typed success, zero writes.
    snapshot = _dump(harness)
    code, replayed = _regroup(
        configured_repo,
        merge_sha,
        correction_id,
        [app, db],
        "--merge",
        app,
        "--merge",
        db,
    )
    assert code == 0 and replayed["replayed"] is True
    assert replayed["after_keys"] == [joined]
    assert _dump(harness) == snapshot

    # Split the merged group: its first required test apart from the rest.
    rest = ",".join(str(index) for index in range(1, len(union)))
    code, split_out = _regroup(
        configured_repo,
        merge_sha,
        correction_id,
        [joined],
        "--split",
        joined,
        "--part",
        "0",
        "--part",
        rest,
        reason="two causes after all",
    )
    assert code == 0, split_out
    parts = split_out["after_keys"]
    assert len(parts) == 2 and joined not in parts
    groups = harness.window.failure_groups("demo", merge_sha)
    assert [g["required_tests"] for g in groups] == [union[:1], union[1:]]
    assert all(g["parent_key"] == joined for g in groups)
    assert _event_count(harness, "ci_failure_groups.regrouped") == 2
    for part in parts:
        assert group_rework_packet_id(correction_id, part) in _packet_ids(harness)
    assert _planned(harness) == [
        group_rework_packet_id(correction_id, part) for part in parts
    ]
    assert _event_count(harness, "subagent_packet.retired") == 3
    # The failure's groups are now the split parts (no repair survived).
    assert set(harness.window.surviving_repair_counts("demo", merge_sha)) == set(parts)


@pytest.mark.asyncio
async def test_a_stale_or_foreign_regroup_is_refused_with_zero_writes(
    regroup_cli: Acceptance,
    configured_repo: tuple[Path, Path],
) -> None:
    harness = regroup_cli
    tick, _delivery, _lead = _routing(harness)
    merged = await harness.submit("ENG-9", sha=GOOD)
    merge_sha = merged.merge_sha
    harness.ci.results[merge_sha] = _failure(APP_FAILURE, DB_FAILURE)
    await tick.tick_project("demo")
    [row] = _corrections(harness)
    correction_id = str(row["correction_id"])
    app, db = [
        str(g["group_key"]) for g in harness.window.failure_groups("demo", merge_sha)
    ]
    snapshot = _dump(harness)

    stale = _regroup(
        configured_repo,
        merge_sha,
        correction_id,
        [app],
        "--merge",
        app,
        "--merge",
        db,
    )
    foreign = _regroup(
        configured_repo,
        merge_sha,
        "corr-not-this-one",
        [app, db],
        "--merge",
        app,
        "--merge",
        db,
    )
    unknown = _regroup(
        configured_repo,
        "0" * 40,
        correction_id,
        [app, db],
        "--merge",
        app,
        "--merge",
        db,
    )
    invalid = _regroup(
        configured_repo,
        merge_sha,
        correction_id,
        [app, db],
        "--split",
        app,
        "--part",
        "0",
    )

    assert stale == (1, {"error": stale[1]["error"], "code": "stale_groups"})
    assert foreign[0] == 1 and foreign[1]["code"] == "correction_mismatch"
    assert unknown[0] == 1 and unknown[1]["code"] == "ledger_not_failed"
    assert invalid[0] == 1 and invalid[1]["code"] == "invalid_regroup"
    assert _dump(harness) == snapshot


@pytest.mark.asyncio
async def test_a_regroup_that_loses_the_packet_cas_rolls_back(
    acceptance: Acceptance,  # noqa: F811
) -> None:
    """A competing writer changes the stored packet between the regroup's
    identity checks and its compare-and-set: ``competing_mutation``, and
    the whole transaction (packet plans included) rolls back."""

    tick, _delivery, _lead = _routing(acceptance)
    merged = await acceptance.submit("ENG-9", sha=GOOD)
    merge_sha = merged.merge_sha
    acceptance.ci.results[merge_sha] = _failure(APP_FAILURE, DB_FAILURE)
    await tick.tick_project("demo")
    [row] = _corrections(acceptance)
    correction_id = str(row["correction_id"])
    app, db = [
        str(g["group_key"]) for g in acceptance.window.failure_groups("demo", merge_sha)
    ]
    snapshot = _dump(acceptance)

    class CompetingConnection:
        """Forwards to the real connection; a competing write lands just
        before the regroup's CAS UPDATE (same transaction, so it is rolled
        back with the refusal)."""

        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def execute(self, sql: str, params: Any = ()) -> Any:
            if sql.startswith("UPDATE ci_merge_ledger SET packet_json = ?"):
                self._inner.execute(
                    "UPDATE ci_merge_ledger SET packet_json = "
                    "json_set(packet_json, '$.competing', 1) WHERE merge_sha = ?",
                    (merge_sha,),
                )
            return self._inner.execute(sql, params)

    with (
        pytest.raises(FailureRegroupRefused) as refused,
        acceptance.database.transaction() as connection,
    ):
        acceptance.window.regroup_failure_in(
            CompetingConnection(connection),
            "demo",
            merge_sha,
            correction_id=correction_id,
            expected_keys=(app, db),
            merge=(app, db),
            reason="one root cause",
        )

    assert refused.value.code == "competing_mutation"
    assert _dump(acceptance) == snapshot


# --- critique findings 2-5 ---------------------------------------------------


def _planned(harness: Acceptance) -> list[str]:
    return [
        str(row["packet_id"])
        for row in harness.database.execute(
            "SELECT packet_id FROM subagent_packets WHERE state = 'planned' "
            "ORDER BY rowid"
        ).fetchall()
    ]


def _lint_failure() -> CiCheck:
    return CiCheck(
        outcome="failure", reason="check Lint failure", evidence=(LINT_EVIDENCE,)
    )


def _two_authorities(
    harness: Acceptance, tick: CiSettlementTick
) -> ScriptedStatusPort:
    github = ScriptedStatusPort()
    authorities = ("circleci", "github_actions")
    harness.window._github_status = github
    harness.window._ci_policy = lambda _project_key: authorities
    harness.service.ci_policy = lambda _project_key: authorities
    tick._ci_policy = lambda _project_key: authorities
    return github


@pytest.mark.asyncio
async def test_a_late_group_on_a_delivered_merger_wake_is_noticed_not_counted(
    acceptance: Acceptance,  # noqa: F811
) -> None:
    """Finding 2, through the tick: CircleCI fails APP while GitHub
    Actions is still running and the Merger receives the failure; GitHub
    then fails Lint. The late group joins the SAME failure, the Merger
    keeps custody, the Coordinator gets one notice -- and when Lint fails
    again on the Merger's repair, that is NOT a group surviving a Merger
    repair (the Merger never got a chance at it), so it stays with the
    Merger instead of going to the Builder."""

    tick, delivery, _lead = _routing(acceptance, coordinated=True)
    acceptance.seat_cell(cell_id=CAP_CELL, session_id=CAP_SESSION)
    github = _two_authorities(acceptance, tick)
    merged = await acceptance.submit("ENG-9", sha=GOOD)
    origin = merged.merge_sha
    acceptance.ci.results[origin] = _failure(APP_FAILURE)
    first = await tick.tick_project("demo")
    assert first.delivered_repairs == (origin,)
    wake = acceptance.merger.ci_repair_wake("demo", origin)
    assert wake is not None and wake.state == "delivered"
    thread_id = wake.thread_id
    assert thread_id is not None

    github.results[origin] = _lint_failure()
    late = await tick.tick_project("demo")

    assert late.late_failures == (origin,)
    [(noticed, state, decision_id)] = late.late_group_notices
    assert (noticed, state) == (origin, "filed")
    decision = acceptance.database.execute(
        "SELECT category, status, issue_id, requesting_role, paused_scope "
        "FROM operator_decisions WHERE decision_id = ?",
        (decision_id,),
    ).fetchone()
    assert tuple(decision) == (
        "coordinator_action",
        "pending",
        "ENG-9",
        "merger",
        ci_late_group_work_ref(origin),
    )
    assert late.builder_routes == () and _corrections(acceptance) == []
    wake = acceptance.merger.ci_repair_wake("demo", origin)
    assert wake is not None
    assert (wake.state, wake.thread_id) == ("delivered", thread_id)
    groups = acceptance.window.failure_groups("demo", origin)
    assert [g.get("late") for g in groups] == [None, True]
    lint_key = str(groups[1]["group_key"])

    # Replay: nothing new to reconcile, so no second notice.
    again = await tick.tick_project("demo")
    assert again.late_failures == () and again.late_group_notices == ()
    assert acceptance.database.scalar(
        "SELECT COUNT(*) FROM operator_decisions"
    ) == 1

    # The Merger's repair merges; Lint fails on it again.
    acceptance.window.bind_reviewer_repair(
        "demo",
        failed_merge_sha=origin,
        corrective=_repair(FIRST_REPAIR_SHA, pr_number=97, candidate_sha="7" * 40),
    )
    acceptance.ci.results[FIRST_REPAIR_SHA] = CiCheck(
        outcome="success", reason="workflow build-test passed"
    )
    github.results[FIRST_REPAIR_SHA] = _lint_failure()
    repaired = await tick.tick_project("demo")

    assert acceptance.window.surviving_repair_counts(
        "demo", FIRST_REPAIR_SHA
    ) == {lint_key: 0}
    assert repaired.builder_routes == ()
    assert repaired.delivered_repairs == (FIRST_REPAIR_SHA,)
    assert delivery.dispatched == [origin, FIRST_REPAIR_SHA]


@pytest.mark.asyncio
async def test_a_late_group_packet_notifies_the_lead(
    acceptance: Acceptance,  # noqa: F811
) -> None:
    """Finding 5: packets added to an existing correction wake the lead
    through the outbox's own notify path, once."""

    tick, lead, github, merge_sha, correction_id = await _late_failure_setup(
        acceptance
    )
    seen: list[str] = []
    lead.subscribe(lambda correction: seen.append(correction.correction_id))
    github.results[merge_sha] = _lint_failure()

    report = await tick.tick_project("demo")
    replay = await tick.tick_project("demo")

    assert report.late_failures == (merge_sha,)
    assert replay.late_failures == ()
    assert seen == [correction_id]
    # A Builder correction's late group is never a Merger notice.
    assert report.late_group_notices == ()


@pytest.mark.asyncio
async def test_a_regroup_over_an_in_flight_packet_is_refused_with_zero_writes(
    regroup_cli: Acceptance,
    configured_repo: tuple[Path, Path],
) -> None:
    """Finding 3: a regroup that would replace a group whose rework packet
    the lead already reserved is refused (``packet_in_flight``) before any
    write. Finding 5: the correction's packet state is the aggregate --
    the SECOND packet's reservation, not the first packet's ``planned``."""

    harness = regroup_cli
    tick, _delivery, lead = _routing(harness)
    merged = await harness.submit("ENG-9", sha=GOOD)
    _materialize_rework_lane(harness, lead)
    merge_sha = merged.merge_sha
    harness.ci.results[merge_sha] = _failure(APP_FAILURE, DB_FAILURE)
    await tick.tick_project("demo")
    [row] = _corrections(harness)
    correction_id = str(row["correction_id"])
    app, db = [
        str(g["group_key"]) for g in harness.window.failure_groups("demo", merge_sha)
    ]
    with harness.database.transaction() as connection:
        assert rework_packet_state_in(connection, correction_id) == "planned"
    SubagentPackets(harness.database, events=harness.events, now=lambda: NOW).reserve(
        group_rework_packet_id(correction_id, db),
        session_id=CAP_SESSION,
        tool_use_id="toolu_384_in_flight",
    )
    with harness.database.transaction() as connection:
        assert rework_packet_state_in(connection, correction_id) == "reserved"
    snapshot = _dump(harness)

    code, refused = _regroup(
        configured_repo,
        merge_sha,
        correction_id,
        [app, db],
        "--merge",
        app,
        "--merge",
        db,
    )

    assert code == 1 and refused["code"] == "packet_in_flight", refused
    assert group_rework_packet_id(correction_id, db) in refused["error"]
    assert _dump(harness) == snapshot


@pytest.mark.asyncio
async def test_a_fable_rework_that_fails_again_reaches_the_cap(
    acceptance: Acceptance,  # noqa: F811
) -> None:
    """Finding 4, through a REAL Builder rework (no route stub): the
    Merger's repair fails the same group, so it goes to the Builder; the
    Builder's rework is bound to the failure (``close_failure_for_rework``)
    and merges; it fails the same group again -- the second surviving
    repair -- and the cap holds it for the Coordinator."""

    tick, delivery, _lead = _routing(acceptance, coordinated=True)
    acceptance.seat_cell(cell_id=CAP_CELL, session_id=CAP_SESSION)
    merged = await acceptance.submit("ENG-9", sha=GOOD)
    origin = merged.merge_sha
    acceptance.ci.results[origin] = _failure(APP_FAILURE)
    first = await tick.tick_project("demo")
    assert first.delivered_repairs == (origin,)
    [group] = acceptance.window.failure_groups("demo", origin)
    key = str(group["group_key"])

    acceptance.window.bind_reviewer_repair(
        "demo",
        failed_merge_sha=origin,
        corrective=_repair(FIRST_REPAIR_SHA, pr_number=97, candidate_sha="7" * 40),
    )
    acceptance.ci.results[FIRST_REPAIR_SHA] = _failure(APP_FAILURE)
    routed = await tick.tick_project("demo")
    assert routed.builder_routes == (FIRST_REPAIR_SHA,)
    assert routed.delivered_repairs == ()
    [row] = _corrections(acceptance)
    correction_id = str(row["correction_id"])

    # The Builder's rework is admitted -- which binds it to the failure
    # it corrects (``close_failure_for_rework``, as merger_turns does) --
    # and merges under that exact wake event.
    rework_sha = "9" * 40
    rework = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=f"evt-{acceptance._events + 1}",
        status=REWORK_READY,
        candidate_sha=rework_sha,
        base_sha=BASE,
        branch="feature/eng-9",
        linear_issues=("ENG-9",),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "passed"),),
        blockers=(),
        created_at=NOW.isoformat(),
    )
    assert acceptance.window.close_failure_for_rework(
        "demo",
        failed_candidate_sha=GOOD,
        rework=rework,
        correction_id=correction_id,
    )
    reworked = await acceptance.submit("ENG-9", sha=rework_sha, pr_number=15)
    assert reworked.state == "merged"
    rework_merge = merge_sha_for(rework_sha)
    acceptance.ci.results[rework_merge] = _failure(APP_FAILURE)

    held = await tick.tick_project("demo")

    assert acceptance.window.surviving_repair_counts("demo", rework_merge) == {
        key: 2
    }
    [(held_sha, state, decision_id)] = held.coordinator_holds
    assert (held_sha, state) == (rework_merge, "filed")
    assert decision_id is not None
    assert held.builder_routes == () and held.delivered_repairs == ()
    assert rework_merge not in delivery.dispatched
