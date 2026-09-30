"""INFRA-283 slice A: ``MergerTurnService.advance_owned_wake``.

The one owned review/delivery operation is the ``wake_deliveries`` row.
Every case here runs against the production composition of the reviewer
flow parity suite (``build_merge_flow`` over a real ``config/`` tree, the
real schema, a Codex or a Claude-seat stack) and enters through a
production entry point: the service method itself, the ``SeatReviewDriver``
daemon tick, or the two service methods the CLI ``retry`` command calls.

review-contract section 2 cases: normal success, replay no-op, stale
binding refusal, crash between the durable write and the native effect,
competing mutation, and the follow-on step.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.merger_turns import (
    WakeStepExpectation,
    WakeStepOutcome,
)
from tests.integration.test_reviewer_flow_runtime_parity import (
    STACKS,
    Candidate,
    ProductionShapedFlow,
    candidate_sha,
)
from tests.test_merger_turns import _bind_blocking_alias_for


@pytest.fixture(params=STACKS)
def stack(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def flow(
    tmp_path: Path, stack: str, monkeypatch: pytest.MonkeyPatch
) -> Iterator[ProductionShapedFlow]:
    harness = ProductionShapedFlow(tmp_path, {"alpha": stack}, monkeypatch)
    harness.bind_reviewer("alpha")
    try:
        yield harness
    finally:
        harness.close()


def _step(
    flow: ProductionShapedFlow,
    candidate: Candidate,
    **expected: Any,
) -> WakeStepOutcome:
    return asyncio.run(
        flow.turns.advance_owned_wake(
            candidate.project_key,
            candidate.event.event_id,
            expected=WakeStepExpectation(**expected) if expected else None,
        )
    )


def _wake_step_events(flow: ProductionShapedFlow) -> list[object]:
    """The step journals nothing of its own (critique I-2): each
    delegated transition's own events stand alone."""

    return flow.database.execute(
        "SELECT 1 FROM events WHERE event_type = 'wake.step'"
    ).fetchall()


def _admit(flow: ProductionShapedFlow, stack: str, candidate: Candidate) -> None:
    """Drive a fresh candidate to a proven admission THROUGH the step:
    Codex proves it inside the dispatching delivery at emit; a Claude
    seat's ``packet-fetch`` is reconciled by the step's
    ``reconcile_receipt`` stage."""

    if stack == "claude":
        assert flow.seat_receives(candidate.project_key) != []
        step = _step(flow, candidate, state="pending")
        assert (step.stage, step.action) == ("reconcile_receipt", "admitted")
    assert flow.wake(candidate)["state"] == "delivered"


# ---------------------------------------------------------------------------
# normal success + replay no-op
# ---------------------------------------------------------------------------


def test_each_stage_advances_through_its_existing_transition(
    flow: ProductionShapedFlow, stack: str
) -> None:
    candidate = flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    channel = flow.channel("alpha")

    if stack == "claude":
        # The packet is published but not yet fetched: the step waits,
        # writing nothing, and never re-sends.
        before = flow.snapshot()
        waiting = _step(flow, candidate)
        assert (waiting.stage, waiting.action, waiting.reason) == (
            "reconcile_receipt",
            "wait",
            "seat_receipt_pending",
        )
        assert flow.snapshot() == before
    _admit(flow, stack, candidate)
    assert flow.transport_inputs(candidate) == 1

    assert flow.wake(candidate)["thread_id"] == channel.thread_id
    assert _wake_step_events(flow) == []

    # Delivered, no verdict yet: waiting on the reviewer, zero writes --
    # and the identical call again is the identical no-op.
    before = flow.snapshot()
    for _ in range(2):
        step = _step(flow, candidate)
        assert (step.stage, step.action, step.reason) == (
            "await_submission",
            "wait",
            "awaiting_submission",
        )
    assert flow.snapshot() == before

    assert flow.submit(candidate).kind == "merged"
    # A settled wake owes no step: typed refusal, zero writes.
    settled = flow.snapshot()
    done = _step(flow, candidate)
    assert (done.action, done.reason) == ("refused", "state:completed")
    assert flow.snapshot() == settled
    assert flow.transport_inputs(candidate) == 1
    assert len(flow.world.github.merge_calls) == 1


# ---------------------------------------------------------------------------
# stale binding / stale identity: typed refusal, zero writes
# ---------------------------------------------------------------------------


def test_a_stale_expectation_is_refused_before_any_write(
    flow: ProductionShapedFlow, stack: str
) -> None:
    candidate = flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    _admit(flow, stack, candidate)
    wake = flow.wake(candidate)
    assert wake["thread_id"] is not None

    before = flow.snapshot()
    refusals = [
        (dict(thread_id="thr-retired"), "binding_mismatch"),
        (dict(generation=int(wake["generation"]) + 1), "binding_mismatch"),
        (dict(candidate_sha="f" * 40), "candidate_changed"),
        (dict(state="pending"), "state_changed"),
    ]
    for expected, reason in refusals:
        step = _step(flow, candidate, **expected)
        assert (step.stage, step.action, step.reason) == ("none", "refused", reason)
    unknown = asyncio.run(flow.turns.advance_owned_wake("alpha", "no-such-event"))
    assert (unknown.action, unknown.reason) == ("refused", "unknown_wake")
    assert flow.snapshot() == before


# ---------------------------------------------------------------------------
# crash between the durable write and the native effect
# ---------------------------------------------------------------------------


def test_restart_after_the_seat_fetched_admits_without_resending(
    flow: ProductionShapedFlow, stack: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The packet was durably written and the seat really fetched it (the
    native effect), then the daemon died before committing admission. A
    fresh process's step admits it from the receipt -- no second packet
    -- and the review settles once."""

    if stack != "claude":
        pytest.skip("the seat receipt is the Claude stack's native effect")
    candidate = flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    assert flow.seat_receives("alpha") != []
    assert flow.wake(candidate)["state"] == "pending"

    restarted = flow.restart(monkeypatch)
    try:
        step = _step(restarted, candidate, state="pending")
        assert (step.stage, step.action) == ("reconcile_receipt", "admitted")
        assert restarted.wake(candidate)["state"] == "delivered"
        assert restarted.transport_inputs(candidate) == 1
        assert restarted.submit(candidate).kind == "merged"
        assert restarted.transport_inputs(candidate) == 1
        assert len(restarted.world.github.merge_calls) == 1
    finally:
        restarted.close()


# ---------------------------------------------------------------------------
# competing mutation
# ---------------------------------------------------------------------------


def test_a_competing_writer_that_moved_the_row_first_wins_alone(
    flow: ProductionShapedFlow, stack: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second process (its own connection and service objects) advances
    the stalled wake first. The first process's step, still pinned to
    the ``stalled`` it read, is refused with zero writes: one retry, one
    delivery, one journal fact."""

    candidate = flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    _admit(flow, stack, candidate)
    _stall(flow)
    inputs = flow.transport_inputs(candidate)

    rival = ProductionShapedFlow(
        flow.root, flow.topology, monkeypatch, world=flow.world
    )
    try:
        if stack == "claude":
            _assert_seat_stack_retry_refused(rival, candidate)
            return
        won = _step(rival, candidate, state="stalled")
    finally:
        rival.close()
    assert (won.stage, won.action) == ("retry", "retried")
    assert won.result.retried is True

    before = flow.snapshot()
    lost = _step(flow, candidate, state="stalled")
    assert (lost.action, lost.reason) == ("refused", "state_changed")
    assert flow.snapshot() == before
    assert flow.transport_inputs(candidate) <= inputs + 1


def _assert_seat_stack_retry_refused(
    flow: ProductionShapedFlow, candidate: Candidate
) -> None:
    """A Claude-seat stack has no owner endpoint to start a retried turn
    on: ``retry_stalled_wake`` refuses before its CAS, so the retry stage
    waits with that reason and writes nothing -- the stalled row stays
    for the operator."""

    before = flow.snapshot()
    step = _step(flow, candidate, state="stalled")
    assert (step.stage, step.action) == ("retry", "wait")
    assert step.result.retried is False
    assert flow.snapshot() == before
    assert flow.wake(candidate)["state"] == "stalled"


def _stall(flow: ProductionShapedFlow) -> None:
    """Mark the outstanding wake ``stalled`` through the production
    transition ``handle_turn`` uses for a turn that ended unverdicted."""

    outstanding = flow.turns.outstanding_wake("alpha")
    assert outstanding is not None
    event, state = outstanding
    channel = flow.channel("alpha")
    outcome = flow.turns._mark_wake_stalled("alpha", event, channel, state)
    assert outcome.kind == "stalled"


# ---------------------------------------------------------------------------
# follow-on step
# ---------------------------------------------------------------------------


def test_the_follow_on_step_releases_the_candidate_queued_behind(
    flow: ProductionShapedFlow, stack: str
) -> None:
    first = flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    _admit(flow, stack, first)
    second = flow.emit("alpha", "ALP-102", candidate_sha("alpha", 2), pr_number=42)
    assert flow.wake(second)["state"] == "pending"
    assert flow.wake(second)["dispatch_key"] is None

    # The reviewer is held by ``first``: the pinned release refuses and
    # nothing is written for either identity.
    before = flow.snapshot()
    held = _step(flow, second, state="pending")
    assert (held.stage, held.action, held.reason) == (
        "deliver",
        "refused",
        "candidate_changed",
    )
    assert held.result.actual_event_id is None
    assert flow.snapshot() == before

    assert flow.submit(first).kind == "merged"
    # The settlement freed the reviewer and released ``second`` through
    # the ordinary release walk; the step picks it up from its row.
    assert flow.wake(second)["dispatch_key"] is not None
    _admit_if_pending(flow, stack, second)
    step = _step(flow, second)
    assert (step.stage, step.reason) == ("await_submission", "awaiting_submission")
    assert flow.submit(second).kind == "merged"
    assert flow.transport_inputs(second) == 1
    assert len(flow.world.github.merge_calls) == 2


def test_the_deliver_step_releases_once_the_channel_is_ready(
    tmp_path: Path, stack: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A candidate submitted while no reviewer channel exists stays
    ``pending`` and undispatched. The step waits on it with zero writes;
    once the reviewer binds, the step releases it through
    ``release_next_candidate`` pinned to it -- once."""

    flow = ProductionShapedFlow(tmp_path, {"alpha": stack}, monkeypatch)
    try:
        candidate = flow.emit(
            "alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41
        )
        assert candidate.delivery.reason == "channel_unavailable"
        before = flow.snapshot()
        waiting = _step(flow, candidate, state="pending")
        assert (waiting.stage, waiting.action, waiting.reason) == (
            "deliver",
            "wait",
            "channel_unavailable",
        )
        assert flow.snapshot() == before

        assert flow.bind_reviewer("alpha").exit_code == 0
        released = _step(flow, candidate, state="pending")
        assert (released.stage, released.action) == ("deliver", "released")
        assert released.result.event_id == candidate.event.event_id
        assert _wake_step_events(flow) == []
        assert flow.transport_inputs(candidate) == 1

        _admit_if_pending(flow, stack, candidate)
        assert flow.submit(candidate).kind == "merged"
        assert flow.transport_inputs(candidate) == 1
        assert len(flow.world.github.merge_calls) == 1
    finally:
        flow.close()


def _admit_if_pending(
    flow: ProductionShapedFlow, stack: str, candidate: Candidate
) -> None:
    if flow.wake(candidate)["state"] == "pending":
        _admit(flow, stack, candidate)
    assert flow.wake(candidate)["state"] == "delivered"


# ---------------------------------------------------------------------------
# entry points: the daemon tick and the CLI retry service methods
# ---------------------------------------------------------------------------


def test_the_seat_daemon_tick_advances_the_head_through_the_step(
    flow: ProductionShapedFlow, stack: str
) -> None:
    if stack != "claude":
        pytest.skip("SeatReviewDriver drives only seat projects")
    candidate = flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    assert flow.seat_receives("alpha") != []

    flow.daemon_tick()

    assert flow.wake(candidate)["state"] == "delivered"
    flow.daemon_tick()
    assert flow.wake(candidate)["state"] == "delivered"
    assert flow.transport_inputs(candidate) == 1
    assert _wake_step_events(flow) == []


def test_cli_retry_retries_a_stalled_wake_through_the_step(
    flow: ProductionShapedFlow, stack: str
) -> None:
    candidate = flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
    _admit(flow, stack, candidate)
    _stall(flow)

    if stack == "claude":
        _assert_seat_stack_retry_refused(flow, candidate)
        return
    (result,) = asyncio.run(
        flow.turns.retry_stalled_wakes_for_issue("alpha", "ALP-101")
    )

    assert result.event_id == candidate.event.event_id
    assert result.retried is True
    assert flow.wake(candidate)["state"] != "stalled"


def test_cli_pending_redelivery_admits_a_fetched_packet_without_resending(
    flow: ProductionShapedFlow, stack: str
) -> None:
    if stack != "claude":
        pytest.skip("a Codex wake is admitted inside emit")
    candidate = flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)

    before = flow.snapshot()
    (waiting,) = asyncio.run(
        flow.turns.redeliver_pending_wakes_for_issue("alpha", "ALP-101")
    )
    assert (waiting.redelivered, waiting.delivered, waiting.reason) == (
        False,
        False,
        "seat_receipt_pending",
    )
    assert flow.snapshot() == before

    assert flow.seat_receives("alpha") != []
    (admitted,) = asyncio.run(
        flow.turns.redeliver_pending_wakes_for_issue("alpha", "ALP-101")
    )
    assert (admitted.redelivered, admitted.delivered, admitted.reason) == (
        True,
        True,
        "admitted",
    )
    assert flow.wake(candidate)["state"] == "delivered"
    assert flow.transport_inputs(candidate) == 1


def test_cli_retry_of_a_graph_blocked_wake_never_delivers_the_one_behind(
    tmp_path: Path, stack: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critique I-1: ``retry ALP-101`` is issue-scoped. ALP-101's pending
    wake is blocked by a real work-graph prerequisite and ALP-102's is
    queued behind it. The daemon's release walk would step over the
    head and deliver ALP-102; the CLI retry must not. It reports
    ALP-101 skipped with the delivery's own ``graph_blocked`` reason and
    touches nothing of ALP-102's -- no claim, no dispatch, no input."""

    flow = ProductionShapedFlow(tmp_path, {"alpha": stack}, monkeypatch)
    try:
        head = flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1), pr_number=41)
        behind = flow.emit("alpha", "ALP-102", candidate_sha("alpha", 2), pr_number=42)
        assert head.delivery.reason == "channel_unavailable"
        assert behind.delivery.reason == "channel_unavailable"
        _bind_blocking_alias_for(flow.database, project_key="alpha", issue_id="ALP-101")
        assert flow.bind_reviewer("alpha").exit_code == 0
        behind_before = dict(flow.wake(behind))

        (skipped,) = asyncio.run(
            flow.turns.redeliver_pending_wakes_for_issue("alpha", "ALP-101")
        )

        assert (
            skipped.event_id,
            skipped.redelivered,
            skipped.delivered,
            skipped.reason,
        ) == (head.event.event_id, False, False, "graph_blocked")
        assert dict(flow.wake(behind)) == behind_before
        assert flow.wake(behind)["state"] == "pending"
        assert flow.wake(behind)["dispatch_key"] is None
        assert flow.transport_inputs(behind) == 0
        assert flow.wake(head)["state"] == "pending"
        assert flow.transport_inputs(head) == 0
        assert flow.rows("seat_packets") == []
    finally:
        flow.close()
