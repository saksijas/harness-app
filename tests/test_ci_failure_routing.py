"""INFRA-384 S2+S3: route grouped post-merge CI failures.

S2: a multi-group CI failure becomes ONE ``ci_failure`` correction with one
packet per root-cause group, and the outbox plans one rework packet per
group, ``rework:<correction_id>:<group_key>``.

S3: the periodic ``CiSettlementTick.tick_project`` keeps a single-group
failure on today's Merger routine repair, and hands a multi-group failure
(or a group that survived one Merger repair) to the Builder through
``ci-repair-escalate``'s own transaction. Driven over the real
``Database``, ``CiWindow``, ``ReviewService``, ``CodexMerger`` and
``LeadCorrectionOutbox``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.ci_settlement import CiSettlementTick
from hermes_orchestrator.circleci import CiCheck
from hermes_orchestrator.coordinator_actions import (
    CI_GROUP_HOLD_REFUSED_EVENT,
    ci_group_cap_coordinator,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.lead_outbox import (
    LeadCorrectionOutbox,
    group_rework_packet_id,
    packet_schema_violation,
    packet_to_dict,
    rework_correction_id,
    settle_rework_packet_in,
)
from hermes_orchestrator.merge import ProvenMerge
from hermes_orchestrator.reviews import CiRepairEscalationRefused
from tests.integration.test_codex_merge_acceptance import (
    GOOD,
    NOW,
    PROJECTS,
    REPOSITORY,
    Acceptance,
)
from tests.test_ci_settlement import (
    ClaimingDeliveryPort,
    _lease_row,
    _wire,
    acceptance,  # noqa: F401 - pytest fixture
)
from tests.test_lead_outbox import (
    database,  # noqa: F401 - pytest fixture
    outbox,  # noqa: F401 - pytest fixture
    packet,
    seed_rework_preconditions,
)

WORKFLOW = "pipeline 42 (p-1) workflow build-test (w-1) failed"
APP_FAILURE = "job pytest (1) failed tests/test_app.py AssertionError"
DB_FAILURE = "job pytest (1) failed tests/test_db.py KeyError"
LINT_FAILURE = "job lint (2) failed"
REPAIR_SHA = "5" * 40


def _failure(*lines: str) -> CiCheck:
    return CiCheck(
        outcome="failure",
        reason="workflow build-test failed",
        evidence=(WORKFLOW, *lines),
    )


def _group(key: str, test: str) -> Any:
    return packet(
        required_tests=(test,),
        acceptance_criterion=f"{test} passes",
        group_key=key,
        reproduction=f"python -m pytest {test}",
    )


# --- S2: one correction, one rework packet per group -----------------------


def test_a_multi_group_correction_plans_one_rework_packet_per_group(
    outbox: LeadCorrectionOutbox,  # noqa: F811
    database: Database,  # noqa: F811
    tmp_path: Path,
) -> None:
    lane = seed_rework_preconditions(database, tmp_path)
    groups = (
        _group("aaaaaaaaaaaa", "tests/test_app.py"),
        _group("bbbbbbbbbbbb", "tests/test_db.py"),
    )

    delivered = outbox.deliver("ENG-9", groups, source="ci_failure")

    ids = [group_rework_packet_id("corr-1", g.group_key) for g in groups]
    assert ids == ["rework:corr-1:aaaaaaaaaaaa", "rework:corr-1:bbbbbbbbbbbb"]
    rows = database.execute(
        "SELECT packet_id, state, worktree, red_test, allowed_files_json, "
        "verification_json FROM subagent_packets ORDER BY rowid"
    ).fetchall()
    assert [row["packet_id"] for row in rows] == ids
    for row, group in zip(rows, groups, strict=True):
        assert row["state"] == "planned"
        assert row["worktree"] == lane
        assert row["red_test"] == group.reproduction
        assert json.loads(row["allowed_files_json"]) == list(group.required_tests)
        assert json.loads(row["verification_json"]) == list(group.required_tests)
        assert rework_correction_id(str(row["packet_id"])) == "corr-1"
    queued = json.loads(
        database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'lead_correction.queued'"
        ).fetchone()["payload_json"]
    )
    assert [plan["packet_id"] for plan in queued["rework_packets"]] == ids

    # fetch_correction/ack_correction: the whole record carries both
    # groups, and the strict count + digest confirmation accepts it.
    document = outbox.fetch(delivered.correction_id)
    assert document["declared_count"] == 2
    assert [p["group_key"] for p in document["packets"]] == [
        g.group_key for g in groups
    ]
    assert [p["reproduction"] for p in document["packets"]] == [
        g.reproduction for g in groups
    ]
    acknowledged = outbox.acknowledge(
        delivered.correction_id,
        observed_count=document["declared_count"],
        payload_sha256=document["payload_sha256"],
    )
    assert acknowledged.state == "acknowledged"

    # A replayed plan is a typed, zero-write replay of both packets.
    before = database.scalar("SELECT COUNT(*) FROM events")
    with database.transaction() as connection:
        plans = outbox.plan_rework_packets_in(connection, delivered)
    assert [plan.replayed for plan in plans] == [True, True]
    assert database.scalar("SELECT COUNT(*) FROM subagent_packets") == 2
    assert database.scalar("SELECT COUNT(*) FROM events") == before

    # Settling the correction retires every group packet once.
    with database.transaction() as connection:
        state = settle_rework_packet_in(
            connection,
            outbox._events,
            correction_id="corr-1",
            now=NOW,
            reason="test settle",
        )
    assert state == "rejected"
    assert [
        row["state"]
        for row in database.execute(
            "SELECT state FROM subagent_packets ORDER BY rowid"
        ).fetchall()
    ] == ["rejected", "rejected"]


def test_an_ungrouped_or_single_group_correction_keeps_one_rework_packet(
    outbox: LeadCorrectionOutbox,  # noqa: F811
    database: Database,  # noqa: F811
    tmp_path: Path,
) -> None:
    seed_rework_preconditions(database, tmp_path)
    delivered = outbox.deliver("ENG-9", (_group("cccccccccccc", "test_fix"),))

    assert [
        row["packet_id"]
        for row in database.execute("SELECT packet_id FROM subagent_packets")
    ] == [f"rework:{delivered.correction_id}"]
    # An ungrouped packet's stored form is byte-identical to before.
    assert set(packet_to_dict(packet())) == {
        "severity",
        "repository",
        "branch",
        "pr_number",
        "reviewed_sha",
        "evidence",
        "acceptance_criterion",
        "required_correction",
        "required_tests",
    }


def test_the_stored_packet_schema_admits_only_non_empty_group_fields() -> None:
    stored = packet_to_dict(_group("dddddddddddd", "test_fix"))
    assert packet_schema_violation(stored) is None
    assert packet_schema_violation({**stored, "group_key": ""}) is not None
    assert packet_schema_violation({**stored, "reproduction": 7}) is not None
    assert packet_schema_violation({**stored, "surprise": "x"}) is not None


# --- S3: routing through the real settlement tick ---------------------------


def _routing(
    harness: Acceptance,
    *,
    coordinated: bool = False,
    scratch_root: Any = None,
) -> tuple[CiSettlementTick, Any, Any]:
    """The tick over the harness; ``coordinated`` wires the repair-cap
    Coordinator port with the SAME factory ``build_merge_flow`` uses.
    INFRA-384: ``scratch_root`` (a tmp path) wires the isolated group
    checkouts (created at reservation since INFRA-585 correction
    9c01fce3); it defaults to today's lane-only wiring."""

    _wire(harness)
    lead = LeadCorrectionOutbox(
        database=harness.database,
        events=harness.events,
        project_for_issue=lambda _issue_id: "demo",
        now=lambda: NOW,
        scratch_root=(
            None if scratch_root is None else (lambda _key: scratch_root)
        ),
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
        now=lambda: NOW,
        coordinator=(
            ci_group_cap_coordinator(harness.database, harness.events)
            if coordinated
            else None
        ),
    )
    return tick, delivery, lead


def _corrections(harness: Acceptance) -> list[Any]:
    return harness.database.execute(
        "SELECT correction_id, source, packets_json FROM lead_corrections "
        "ORDER BY rowid"
    ).fetchall()


def _review_state(harness: Acceptance, review_id: str) -> str:
    return str(
        harness.database.scalar(
            "SELECT state FROM reviews WHERE review_id = ?", (review_id,)
        )
    )


def _event_count(harness: Acceptance, event_type: str) -> int:
    return int(
        harness.database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = ?", (event_type,)
        )
    )


@pytest.mark.asyncio
async def test_a_single_group_failure_stays_with_the_merger_routine_repair(
    acceptance: Acceptance,  # noqa: F811
) -> None:
    tick, delivery, _outbox = _routing(acceptance)
    merged = await acceptance.submit("ENG-9", sha=GOOD)
    acceptance.ci.results[merged.merge_sha] = _failure(APP_FAILURE)

    report = await tick.tick_project("demo")

    assert report.registered_repairs == (merged.merge_sha,)
    assert report.builder_routes == ()
    assert report.builder_route_refusals == ()
    assert report.delivered_repairs == (merged.merge_sha,)
    assert delivery.dispatched == [merged.merge_sha]
    wake = acceptance.merger.ci_repair_wake("demo", merged.merge_sha)
    assert wake is not None and wake.state == "delivered"
    assert _corrections(acceptance) == []
    assert _review_state(acceptance, merged.review_id) == "merged"


@pytest.mark.asyncio
async def test_two_groups_route_to_the_builder_as_one_correction_once(
    acceptance: Acceptance,  # noqa: F811
) -> None:
    tick, delivery, lead = _routing(acceptance)
    merged = await acceptance.submit("ENG-9", sha=GOOD)
    acceptance.ci.results[merged.merge_sha] = _failure(APP_FAILURE, DB_FAILURE)
    lease_before = _lease_row(acceptance, "ENG-9")["writer_role"]

    report = await tick.tick_project("demo")

    groups = acceptance.window.failure_groups("demo", merged.merge_sha)
    assert len(groups) == 2
    assert report.registered_repairs == (merged.merge_sha,)
    assert report.builder_routes == (merged.merge_sha,)
    assert report.builder_route_refusals == ()
    # The Merger never received it.
    assert report.delivered_repairs == ()
    assert delivery.calls == []
    wake = acceptance.merger.ci_repair_wake("demo", merged.merge_sha)
    assert wake is not None and wake.state == "escalated"
    assert wake.reason is not None and wake.reason.startswith("ci_failure_groups")
    # Custody moved through the existing escalation: review, issue, lease.
    assert _review_state(acceptance, merged.review_id) == "qa_rejected"
    assert (
        acceptance.database.scalar(
            "SELECT state FROM admitted_issues WHERE issue_id = 'ENG-9'"
        )
        == "in_development"
    )
    assert lease_before == "sol"
    assert _lease_row(acceptance, "ENG-9")["writer_role"] == "builder"
    [row] = _corrections(acceptance)
    assert row["source"] == "ci_failure"
    document = lead.fetch(str(row["correction_id"]))
    assert document["declared_count"] == 2
    assert [p["group_key"] for p in document["packets"]] == [
        g["group_key"] for g in groups
    ]
    assert [p["reproduction"] for p in document["packets"]] == [
        g["reproduction"] for g in groups
    ]
    assert [p["required_tests"] for p in document["packets"]] == [
        g["required_tests"] for g in groups
    ]
    assert all(p["reviewed_sha"] == GOOD for p in document["packets"])

    # Replay: a second tick, and a direct second escalation, produce no
    # second correction and no second handoff.
    escalations = _event_count(acceptance, "review.ci_escalated")
    replay = await tick.tick_project("demo")
    assert replay.builder_routes == ()
    assert replay.delivered_repairs == ()
    assert delivery.calls == []
    with pytest.raises(CiRepairEscalationRefused):
        await acceptance.service.escalate_ci_failure_to_builder(
            "demo",
            merged.merge_sha,
            reason="replay",
            take_wake=lambda _connection: True,
        )
    assert len(_corrections(acceptance)) == 1
    assert _event_count(acceptance, "review.ci_escalated") == escalations == 1


@pytest.mark.asyncio
async def test_a_group_that_survives_one_merger_repair_routes_to_the_builder(
    acceptance: Acceptance,  # noqa: F811
) -> None:
    tick, delivery, lead = _routing(acceptance)
    merged = await acceptance.submit("ENG-9", sha=GOOD)
    acceptance.ci.results[merged.merge_sha] = _failure(APP_FAILURE)
    first = await tick.tick_project("demo")
    assert first.delivered_repairs == (merged.merge_sha,)
    [original] = acceptance.window.failure_groups("demo", merged.merge_sha)

    # The Merger's repair merges, and the same group fails on it again.
    acceptance.window.bind_reviewer_repair(
        "demo", failed_merge_sha=merged.merge_sha, corrective=_repair()
    )
    acceptance.ci.results[REPAIR_SHA] = _failure(APP_FAILURE)

    report = await tick.tick_project("demo")

    assert report.registered_repairs == (REPAIR_SHA,)
    assert report.builder_routes == (REPAIR_SHA,)
    assert report.delivered_repairs == ()
    assert delivery.calls == [merged.merge_sha]
    wake = acceptance.merger.ci_repair_wake("demo", REPAIR_SHA)
    assert wake is not None and wake.state == "escalated"
    assert original["group_key"] in str(wake.reason)
    assert "survived" in str(wake.reason)
    # One-group correction, bound to the ORIGIN lane.
    [row] = _corrections(acceptance)
    document = lead.fetch(str(row["correction_id"]))
    assert document["declared_count"] == 1
    [returned] = document["packets"]
    assert returned["branch"] == "feature/eng-9"
    assert returned["reviewed_sha"] == GOOD
    assert returned["evidence"].startswith(f"reviewer repair merge {REPAIR_SHA}")
    assert _review_state(acceptance, merged.review_id) == "qa_rejected"
    # The rebound ledger row keeps its root-cause group.
    stored = json.loads(
        acceptance.database.scalar(
            "SELECT packet_json FROM ci_merge_ledger WHERE merge_sha = ?",
            (REPAIR_SHA,),
        )
    )
    assert stored["group_key"] == original["group_key"]
    assert stored["branch"] == "feature/eng-9"


@pytest.mark.asyncio
async def test_a_new_single_group_on_the_repair_merge_stays_with_the_merger(
    acceptance: Acceptance,  # noqa: F811
) -> None:
    tick, delivery, _outbox = _routing(acceptance)
    merged = await acceptance.submit("ENG-9", sha=GOOD)
    acceptance.ci.results[merged.merge_sha] = _failure(APP_FAILURE)
    await tick.tick_project("demo")
    acceptance.window.bind_reviewer_repair(
        "demo", failed_merge_sha=merged.merge_sha, corrective=_repair()
    )
    acceptance.ci.results[REPAIR_SHA] = _failure(LINT_FAILURE)

    report = await tick.tick_project("demo")

    assert report.builder_routes == ()
    assert report.delivered_repairs == (REPAIR_SHA,)
    assert delivery.dispatched == [merged.merge_sha, REPAIR_SHA]
    assert _corrections(acceptance) == []


@pytest.mark.asyncio
async def test_a_competing_merger_claim_at_the_custody_cas_rolls_the_route_back(
    acceptance: Acceptance,  # noqa: F811
) -> None:
    """The Merger's deliverer claims the wake between the routing decision
    and the handoff transaction. The wake CAS (``undelivered_only``) loses,
    the whole escalation rolls back -- no review, issue, lease, correction
    or event write -- and the wake stays with the Merger.

    INFRA-384 S3 critique finding 3: the refused sha (``missing_wake``) is
    ALSO withheld from this tick's own Merger delivery loop -- the same
    pass never even attempts ``deliver_ci_repair`` for it -- so the
    competing claim this test injected is left exactly as the race set
    it, for whichever delivery already holds it to finish."""

    tick, delivery, _outbox = _routing(acceptance)
    merged = await acceptance.submit("ENG-9", sha=GOOD)
    acceptance.ci.results[merged.merge_sha] = _failure(APP_FAILURE, DB_FAILURE)
    issue_before = acceptance.database.scalar(
        "SELECT state FROM admitted_issues WHERE issue_id = 'ENG-9'"
    )
    lease_before = tuple(_lease_row(acceptance, "ENG-9"))

    decide = tick._builder_route_reason

    def decide_then_compete(project_key: str, merge_sha: str) -> str | None:
        reason = decide(project_key, merge_sha)
        other = Database.open(acceptance.root / "state.db")
        try:
            with other.transaction() as connection:
                connection.execute(
                    "UPDATE ci_repair_wakes SET claim_token = 'competing', "
                    "claim_expires_at = '2999-01-01T00:00:00+00:00' "
                    "WHERE merge_sha = ? AND state = 'pending'",
                    (merge_sha,),
                )
        finally:
            other.close()
        return reason

    tick._builder_route_reason = decide_then_compete  # type: ignore[method-assign]
    report = await tick.tick_project("demo")

    assert report.builder_routes == ()
    assert report.builder_route_refusals == ((merged.merge_sha, "missing_wake"),)
    assert _review_state(acceptance, merged.review_id) == "merged"
    assert (
        acceptance.database.scalar(
            "SELECT state FROM admitted_issues WHERE issue_id = 'ENG-9'"
        )
        == issue_before
    )
    assert tuple(_lease_row(acceptance, "ENG-9")) == lease_before
    assert _corrections(acceptance) == []
    assert _event_count(acceptance, "review.ci_escalated") == 0
    assert _event_count(acceptance, "lead_correction.queued") == 0
    assert _event_count(acceptance, "ci_repair.escalated") == 0
    wake = acceptance.merger.ci_repair_wake("demo", merged.merge_sha)
    assert wake is not None
    assert (wake.state, wake.claim_token) == ("pending", "competing")
    # Withheld from the Merger's delivery this pass too: never attempted.
    assert delivery.calls == []
    assert delivery.claims_taken == []


def _errored_pipeline(number: int) -> CiCheck:
    # circleci.py's check(): the fallback shape a terminally errored
    # pipeline produces (no workflow/job evidence line at all).
    return CiCheck(
        outcome="failure",
        reason=f"pipeline {number} errored before workflows ran",
        evidence=(
            f"pipeline {number} ({number}-pipeline-id) state errored "
            "(configuration or setup error)",
        ),
    )


@pytest.mark.asyncio
async def test_an_errored_pipeline_that_survives_one_repair_routes_to_the_builder(
    acceptance: Acceptance,  # noqa: F811
) -> None:
    """CircleCI's errored-pipeline reason embeds the pipeline number
    (circleci.py's ``check()``). Without normalising the fallback
    signature (INFRA-384 correction 804a4112 packet 4), the repair merge's
    recurrence would get a fresh group_key and the survive-once route to
    the Builder would never fire."""

    tick, delivery, lead = _routing(acceptance)
    merged = await acceptance.submit("ENG-9", sha=GOOD)
    acceptance.ci.results[merged.merge_sha] = _errored_pipeline(42)
    first = await tick.tick_project("demo")
    assert first.delivered_repairs == (merged.merge_sha,)
    [original] = acceptance.window.failure_groups("demo", merged.merge_sha)

    # The Merger's repair merges, and the same root cause errors again --
    # with a different pipeline number.
    acceptance.window.bind_reviewer_repair(
        "demo", failed_merge_sha=merged.merge_sha, corrective=_repair()
    )
    acceptance.ci.results[REPAIR_SHA] = _errored_pipeline(99)

    report = await tick.tick_project("demo")

    assert report.registered_repairs == (REPAIR_SHA,)
    assert report.builder_routes == (REPAIR_SHA,)
    assert report.delivered_repairs == ()
    assert delivery.calls == [merged.merge_sha]
    wake = acceptance.merger.ci_repair_wake("demo", REPAIR_SHA)
    assert wake is not None and wake.state == "escalated"
    assert original["group_key"] in str(wake.reason)
    assert "survived" in str(wake.reason)
    [row] = _corrections(acceptance)
    document = lead.fetch(str(row["correction_id"]))
    assert document["declared_count"] == 1
    stored = json.loads(
        acceptance.database.scalar(
            "SELECT packet_json FROM ci_merge_ledger WHERE merge_sha = ?",
            (REPAIR_SHA,),
        )
    )
    assert stored["group_key"] == original["group_key"]


@pytest.mark.asyncio
async def test_a_refused_builder_escalation_is_withheld_from_the_merger_this_pass(
    acceptance: Acceptance,  # noqa: F811
) -> None:
    """INFRA-384 S3 critique finding 3: a two-group failure ``_route_to_
    builder`` selected for the Builder, whose escalation raises (a lost
    review CAS, a missing wake, a lease race), must not fall through to
    the Merger's OWN delivery in the SAME pass -- that would hand the
    Merger a wake this tick already decided belongs to the Builder, and
    once the Merger binds a ``thread_id`` to it, it is stuck there
    (``test_a_reopened_merger_wake_is_never_routed_to_the_builder``).
    Retried and delivered nowhere until the escalation itself succeeds,
    and the refusal is journaled once, naming ``ci-repair-escalate``."""

    tick, delivery, _outbox = _routing(acceptance, coordinated=True)
    merged = await acceptance.submit("ENG-9", sha=GOOD)
    acceptance.ci.results[merged.merge_sha] = _failure(APP_FAILURE, DB_FAILURE)
    escalate = acceptance.service.escalate_ci_failure_to_builder
    attempts: list[str] = []

    async def refuse_once(*args: Any, **kwargs: Any) -> Any:
        attempts.append(str(args[1] if len(args) > 1 else kwargs["merge_sha"]))
        if len(attempts) == 1:
            raise RuntimeError("simulated builder refusal")
        return await escalate(*args, **kwargs)

    acceptance.service.escalate_ci_failure_to_builder = refuse_once  # type: ignore[method-assign]

    first = await tick.tick_project("demo")

    assert first.builder_routes == ()
    assert first.builder_route_refusals == ((merged.merge_sha, "RuntimeError"),)
    # Withheld from the Merger's delivery this SAME pass too.
    assert first.delivered_repairs == ()
    assert delivery.calls == []
    wake = acceptance.merger.ci_repair_wake("demo", merged.merge_sha)
    assert wake is not None
    assert (wake.state, wake.thread_id, wake.claim_token) == ("pending", None, None)
    # The refusal is journaled once, naming the clearing command.
    [event] = acceptance.database.execute(
        "SELECT aggregate_id, payload_json FROM events WHERE event_type = ?",
        (CI_GROUP_HOLD_REFUSED_EVENT,),
    ).fetchall()
    payload = json.loads(event["payload_json"])
    assert (event["aggregate_id"], payload["code"]) == (
        merged.merge_sha,
        "RuntimeError",
    )
    assert "ci-repair-escalate" in payload["clearing"]

    # The next tick retries the SAME route -- this time it succeeds.
    second = await tick.tick_project("demo")

    assert second.builder_routes == (merged.merge_sha,)
    assert second.builder_route_refusals == ()
    assert second.delivered_repairs == ()
    assert delivery.calls == []
    assert attempts == [merged.merge_sha, merged.merge_sha]
    wake = acceptance.merger.ci_repair_wake("demo", merged.merge_sha)
    assert wake is not None and wake.state == "escalated"
    [row] = _corrections(acceptance)
    assert row["source"] == "ci_failure"
    # The refusal event was not re-journaled once the route succeeded.
    assert (
        acceptance.database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = ?",
            (CI_GROUP_HOLD_REFUSED_EVENT,),
        )
        == 1
    )


def _repair() -> ProvenMerge:
    return ProvenMerge(
        project_key="demo",
        repository=REPOSITORY,
        pr_number=99,
        candidate_sha="9" * 40,
        candidate_branch="feature/eng-9-repair",
        merge_sha=REPAIR_SHA,
        integration_branch="main",
        relation="reviewed_tree_equivalent",
    )


@pytest.mark.asyncio
async def test_a_reopened_merger_wake_is_never_routed_to_the_builder(
    acceptance: Acceptance,  # noqa: F811
) -> None:
    """INFRA-384 critique finding 1: a wake the Merger already received
    (bound to a ``thread_id``) must never be routed to the Builder --
    checked BEFORE the route even asks how many root-cause groups the
    failure now has -- even after a seat rotation reopens it to
    'pending' for the new binding.

    Built directly on the ledger (rather than through a late-authority
    read, which this fake CI port does not model): a single-group
    failure is delivered to the Merger normally, then its stored ledger
    packet grows a second root-cause group exactly as ``CiWindow.
    read_late_failures`` would. Two groups would otherwise be an
    immediate Builder route (S3) -- proving the ``thread_id`` guard,
    not the group count or a refusal (see S3 critique finding 3,
    ``test_a_refused_builder_escalation_is_withheld_from_the_merger_
    this_pass``), is what keeps it off the Builder."""

    tick, delivery, _outbox = _routing(acceptance)
    merged = await acceptance.submit("ENG-9", sha=GOOD)
    acceptance.ci.results[merged.merge_sha] = _failure(APP_FAILURE)

    first = await tick.tick_project("demo")
    assert first.builder_routes == ()
    assert first.builder_route_refusals == ()
    assert first.delivered_repairs == (merged.merge_sha,)
    wake = acceptance.merger.ci_repair_wake("demo", merged.merge_sha)
    assert wake is not None
    assert (wake.state, wake.thread_id) == ("delivered", "thr_stored")

    # A late second root-cause group joins the stored failure while the
    # wake stays with the Merger it already reached.
    row = acceptance.database.execute(
        "SELECT packet_json FROM ci_merge_ledger WHERE project_key = 'demo' "
        "AND merge_sha = ?",
        (merged.merge_sha,),
    ).fetchone()
    decoded = json.loads(str(row["packet_json"]))
    second_group = {
        **decoded,
        "group_key": "cccccccccccc",
        "reproduction": "python -m pytest tests/test_db.py",
    }
    updated = dict(decoded)
    updated["failure_groups"] = [dict(decoded), second_group]
    acceptance.database.execute(
        "UPDATE ci_merge_ledger SET packet_json = ? WHERE project_key = 'demo' "
        "AND merge_sha = ?",
        (json.dumps(updated), merged.merge_sha),
    )
    assert len(acceptance.window.failure_groups("demo", merged.merge_sha)) == 2

    # The Merger seat rotates to a new ready binding.
    with acceptance.database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET thread_id = 'thr_new', generation = 2 "
            "WHERE project_key = 'demo'"
        )
    delivery.thread_id, delivery.generation = "thr_new", 2

    second = await tick.tick_project("demo")

    assert second.reopened_repairs == (merged.merge_sha,)
    assert second.builder_routes == ()
    assert second.builder_route_refusals == ()
    assert second.delivered_repairs == (merged.merge_sha,)
    wake = acceptance.merger.ci_repair_wake("demo", merged.merge_sha)
    assert wake is not None
    assert (wake.state, wake.thread_id, wake.generation) == ("delivered", "thr_new", 2)
    assert _corrections(acceptance) == []
    assert _review_state(acceptance, merged.review_id) == "merged"
    assert _event_count(acceptance, "ci_repair.escalated") == 0
