"""The seat-driven daemon's publication walk, on the PRODUCTION-SHAPED
seat stack.

Every test builds the real flow ``build_claude_merger_stack`` /
``build_codex_merger_stack`` compose (:class:`ProductionShapedFlow`) and
drives the real entry point: the daemon maintenance tick
(``cli._run_daemon``), or -- where a test needs one driver to LIVE
across two ticks (pacing, the deduped failure report) -- the same
``SeatReviewDriver`` the daemon builds, wired the way ``cli.py`` wires
it. The Reviewer seat is NEVER bound in the unbound cases.

The first version of these tests drove ``SeatReviewDriver`` over a bare
``CodexQueueDelivery`` -- a pairing production never builds -- and so
passed while the walk was a no-op on every real seat project
(``ClaudeMergerDelivery`` had no ``publish_pending``).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator import cli
from hermes_orchestrator.candidate_withdrawal import LaneHeadMeasurement
from hermes_orchestrator.claude_merger_delivery import (
    ClaudeMergerDelivery,
    seat_ref_from_active_binding,
)
from hermes_orchestrator.cli import (
    _SEAT_GATE_RUNTIME_LABEL,
    _seat_driven_merger_projects,
)
from hermes_orchestrator.codex_merger import (
    MERGER_RELEASE_HELD_EVENT,
    ContractAwareDelivery,
)
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.github import GitHubError
from hermes_orchestrator.merge_flow import RoutedDelivery
from hermes_orchestrator.merger_session import MergerSession, SeatReviewDriver
from hermes_orchestrator.pull_request_publication import PublicationOutcome
from hermes_orchestrator.system_winddown import (
    execution_allowed,
    request_wind_down,
    system_hold,
)
from tests.integration.test_reviewer_flow_runtime_parity import (
    BASE,
    Candidate,
    ProductionShapedFlow,
    _events_of,
    candidate_sha,
)
from tests.test_cli import invoke
from tests.test_merger_turns import _bind_blocking_alias_for

SLOT_OCCUPIED = "publication_pending:open_pull_request_occupied"
SOMEONE_ELSE = "feature/someone-else"


class OneSlot:
    """GitHub's ONE open pull-request slot, answered the way
    ``PullRequestPublisher.ensure`` answers it: the branch that holds the
    slot is satisfied, every other branch waits
    ``open_pull_request_occupied``, and a free slot goes to whoever asks
    first (``created`` records each pull request opened)."""

    def __init__(self, held_by: str | None) -> None:
        self.held_by = held_by
        self.calls: list[str] = []
        self.created: list[str] = []

    def ensure(self, project_key: str, **request: Any) -> PublicationOutcome:
        head_ref = str(request["head_ref"])
        self.calls.append(head_ref)
        if self.held_by not in (None, head_ref):
            return PublicationOutcome(
                state="pending",
                pr_number=None,
                reason="open_pull_request_occupied",
                publication_id=None,
            )
        if self.held_by is None:
            self.held_by = head_ref
            self.created.append(head_ref)
        return PublicationOutcome(
            state="published", pr_number=None, reason=None, publication_id=None
        )


def _one_slot(
    flow: ProductionShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    *,
    held_by: str | None = SOMEONE_ELSE,
) -> OneSlot:
    slot = OneSlot(held_by)
    monkeypatch.setattr(flow.world.publisher, "ensure", slot.ensure)
    return slot


def _queue(
    flow: ProductionShapedFlow, project_key: str, issue_id: str, index: int
) -> Candidate:
    """``candidate submit`` while the slot is occupied: the candidate
    queues with no pull request of its own."""

    candidate = flow.emit(
        project_key, issue_id, candidate_sha(project_key, index), pr_number=40 + index
    )
    assert candidate.delivery.reason == SLOT_OCCUPIED
    assert flow.wake(candidate)["state"] == "pending"
    return candidate


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 9, 21, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def _seat_driver(
    flow: ProductionShapedFlow,
    clock: Clock,
    *,
    seat_ref_for: Callable[[str], Any] | None = None,
) -> SeatReviewDriver:
    """The daemon's own seat driver (``cli._run_daemon``), kept alive
    across ticks -- ``flow.daemon_tick()`` builds a fresh daemon per
    call, so nothing in-memory (the ``_due`` pacing, the deduped failure
    report) would survive between two of those. ``seat_ref_for`` answers
    ``None`` for a seat that was bound and went away (the channel stays
    ``ready``)."""

    flow.merge_flow.turns.set_system_hold(lambda: system_hold(flow.database))
    return SeatReviewDriver(
        flow.merge_flow,
        _seat_driven_merger_projects(flow.settings, flow.merge_flow),
        seat_ref_for=seat_ref_for
        or seat_ref_from_active_binding(
            flow.merge_flow.merger, flow.database, runtime=_SEAT_GATE_RUNTIME_LABEL
        ),
        events=EventStore(flow.database),
        database=flow.database,
        execution_allowed=lambda: execution_allowed(flow.database),
        now=clock,
    )


def _waits(outcomes: tuple[Any, ...]) -> list[tuple[str, str | None]]:
    return [(outcome.action, outcome.reason) for outcome in outcomes]


@pytest.fixture
def seat_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A seat-driven project whose Reviewer seat is NEVER bound."""

    flow = ProductionShapedFlow(tmp_path, {"alpha": "claude"}, monkeypatch)
    try:
        yield flow
    finally:
        flow.close()


# -- C1: the walk reaches the production delivery adapters -------------------


@pytest.mark.parametrize("seat", ["never_bound", "seat_gone"])
def test_the_unbound_seat_tick_publishes_a_queued_candidate_once_the_slot_frees(
    seat_flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch, seat: str
) -> None:
    """``never_bound``: no channel, so ``register_wake`` hands out no
    claim and the walk changes no row. ``seat_gone`` is the live shape:
    the channel is ``ready`` (real claim tokens) and the seat went away,
    so every walk claims the wake and hands it back."""

    flow = seat_flow
    assert isinstance(flow.turns._delivery, ClaudeMergerDelivery)
    if seat == "seat_gone":
        assert flow.bind_reviewer("alpha").exit_code == 0
    slot = _one_slot(flow, monkeypatch)
    candidate = _queue(flow, "alpha", "ALP-101", 1)
    calls = len(slot.calls)
    clock = Clock()
    driver = _seat_driver(
        flow,
        clock,
        seat_ref_for=(lambda _project: None) if seat == "seat_gone" else None,
    )

    def tick() -> None:
        asyncio.run(driver.tick())
        clock.advance(60)

    tick()

    # Occupied: publication was attempted, nothing was opened, and
    # waiting for the slot counted no attempt.
    assert len(slot.calls) == calls + 1
    assert slot.created == []
    assert flow.wake(candidate)["state"] == "pending"
    assert flow.wake(candidate)["attempts"] == 0

    slot.held_by = None
    tick()

    assert slot.created == [candidate.branch]
    # Still no seat: published, never dispatched.
    assert flow.wake(candidate)["state"] == "pending"
    assert flow.rows("seat_packets") == []

    tick()

    # Once per paced walk on the published head: one ``ensure`` that
    # re-adopts the same pull request, and -- on a ready channel only --
    # one claim handed back.
    assert slot.created == [candidate.branch]
    assert len(slot.calls) == calls + 3
    assert flow.wake(candidate)["claim_token"] is None
    assert flow.wake(candidate)["attempts"] == (2 if seat == "seat_gone" else 0)
    assert _events_of(flow, "merger.seat_tick_failed") == []


def test_the_codex_stack_forwards_the_publication_step_to_its_queue_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-404's ``_admission_catchup`` publication step calls
    ``publication_still_waits`` on the Codex stack's turn service, whose
    delivery is ``ContractAwareDelivery``: without a forward there the
    step was inert in production wiring."""

    flow = ProductionShapedFlow(tmp_path, {"alpha": "codex"}, monkeypatch)
    try:
        assert isinstance(flow.turns._delivery, ContractAwareDelivery)
        slot = _one_slot(flow, monkeypatch)
        candidate = _queue(flow, "alpha", "ALP-101", 1)
        calls = len(slot.calls)
        traffic = len(flow.world.appserver.channel_rpc.requests)

        assert asyncio.run(flow.turns.publication_still_waits("alpha")) is True
        assert len(slot.calls) == calls + 1

        slot.held_by = None
        assert asyncio.run(flow.turns.publication_still_waits("alpha")) is False

        assert slot.created == [candidate.branch]
        assert flow.wake(candidate)["state"] == "pending"
        # Publication is GitHub + SQLite: the App Server heard nothing.
        assert len(flow.world.appserver.channel_rpc.requests) == traffic
    finally:
        flow.close()


def test_the_codex_catch_up_is_paced_while_the_app_server_is_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Through ``MergerSession._admission_catchup``, the entry point the
    daemon's maintenance tick calls, with the App Server unreachable and
    a READY channel. The head is published on the first pass after the
    slot frees; the failed open that follows must not leave the project
    unpaced -- one walk (one ``ensure``, one claim handed back, one
    ``rpc.start``) per catch-up interval, not one per tick."""

    flow = ProductionShapedFlow(tmp_path, {"alpha": "codex"}, monkeypatch)
    try:
        assert flow.bind_reviewer("alpha").exit_code == 0
        slot = _one_slot(flow, monkeypatch)
        candidate = _queue(flow, "alpha", "ALP-101", 1)
        starts: list[str] = []

        async def unreachable() -> None:
            starts.append("start")
            raise ConnectionError("app server is down")

        # The flow's bounded RPC double has no connection to start.
        monkeypatch.setattr(flow.merge_flow.rpc, "start", unreachable, raising=False)
        clock = Clock()
        session = MergerSession(
            flow.merge_flow,
            ("alpha",),
            events=EventStore(flow.database),
            database=flow.database,
            now=clock,
        )
        calls = len(slot.calls)

        # Occupied: the project is dropped before the App Server opens.
        asyncio.run(session._admission_catchup())
        assert (len(slot.calls), starts) == (calls + 1, [])
        assert flow.wake(candidate)["attempts"] == 0

        slot.held_by = None
        clock.advance(60)
        asyncio.run(session._admission_catchup())
        clock.advance(30)
        asyncio.run(session._admission_catchup())

        assert slot.created == [candidate.branch]
        assert (len(slot.calls), len(starts)) == (calls + 2, 1)
        assert flow.wake(candidate)["attempts"] == 1

        clock.advance(30)
        asyncio.run(session._admission_catchup())

        assert slot.created == [candidate.branch]
        assert (len(slot.calls), len(starts)) == (calls + 3, 2)
        assert flow.wake(candidate)["state"] == "pending"
        assert flow.wake(candidate)["claim_token"] is None
        assert flow.wake(candidate)["attempts"] == 2
    finally:
        flow.close()


def test_a_mixed_topology_routes_the_walk_to_the_unbound_seat_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    flow = ProductionShapedFlow(
        tmp_path, {"alpha": "codex", "beta": "claude"}, monkeypatch
    )
    try:
        assert isinstance(flow.turns._delivery, RoutedDelivery)
        slot = _one_slot(flow, monkeypatch)
        candidate = _queue(flow, "beta", "BET-201", 1)
        slot.held_by = None

        flow.daemon_tick()

        assert slot.created == [candidate.branch]
        assert flow.wake(candidate)["state"] == "pending"
        assert _events_of(flow, "merger.seat_tick_failed") == []
    finally:
        flow.close()


def test_the_oldest_queued_candidate_publishes_first_and_only_one_at_a_time(
    seat_flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    flow = seat_flow
    slot = _one_slot(flow, monkeypatch)
    first = _queue(flow, "alpha", "ALP-101", 1)
    second = _queue(flow, "alpha", "ALP-102", 2)
    slot.held_by = None

    flow.daemon_tick()
    flow.daemon_tick()

    assert slot.created == [first.branch]

    slot.held_by = second.branch  # the first was reviewed and merged
    flow.daemon_tick()

    assert slot.created == [first.branch]
    assert slot.calls[-1] == second.branch


# -- I4: the step is paced like every other seat-tick retry ------------------


def test_two_ticks_inside_the_retry_interval_make_one_publication_attempt(
    seat_flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    flow = seat_flow
    slot = _one_slot(flow, monkeypatch)
    candidate = _queue(flow, "alpha", "ALP-101", 1)
    clock = Clock()
    driver = _seat_driver(flow, clock)
    calls = len(slot.calls)

    first = asyncio.run(driver.tick())
    clock.advance(30)
    second = asyncio.run(driver.tick())

    assert len(slot.calls) == calls + 1
    assert ("waiting", "publication_pending") in _waits(first)
    assert ("waiting", "channel_not_ready") in _waits(second)

    clock.advance(30)
    asyncio.run(driver.tick())

    assert len(slot.calls) == calls + 2
    assert slot.created == []
    assert flow.wake(candidate)["state"] == "pending"


# -- T1: a raising walk is the ordinary deduped failed-step report -----------


def test_a_raising_walk_is_one_deduped_failed_step_and_settlement_still_ran(
    seat_flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A GitHub failure INSIDE publication never raises (``_publication_
    refusal`` turns it into a typed ``publication_pending:<error>``
    result). What can raise is the walk itself -- and ``_tick_project``
    already isolates every step, so it needs no guard of its own."""

    flow = seat_flow
    slot = _one_slot(flow, monkeypatch)
    _queue(flow, "alpha", "ALP-101", 1)
    clock = Clock()
    driver = _seat_driver(flow, clock)

    async def raising(project_key: str) -> bool:
        raise GitHubError("credentials expired")

    monkeypatch.setattr(flow.turns, "publication_still_waits", raising)
    calls = len(slot.calls)

    first = asyncio.run(driver.tick())
    clock.advance(120)
    second = asyncio.run(driver.tick())

    assert ("recovered", None) in _waits(first)
    assert ("failed", "review:GitHubError") in _waits(first)
    assert ("failed", "review:GitHubError") in _waits(second)
    assert len(_events_of(flow, "merger.seat_tick_failed")) == 1
    assert len(slot.calls) == calls


def test_an_empty_queue_never_reaches_the_walk_and_writes_nothing(
    seat_flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    flow = seat_flow
    slot = _one_slot(flow, monkeypatch)
    driver = _seat_driver(flow, Clock())
    asyncio.run(driver.tick())  # the once-per-process restart sweep
    connection = flow.database._connection
    changes = connection.total_changes

    outcomes = asyncio.run(driver.tick())

    assert _waits(outcomes) == []
    assert connection.total_changes == changes
    assert slot.calls == []


# -- I1/I2: a head that cannot be attempted never starves the queue ----------


@pytest.mark.parametrize("seat", ["unbound", "bound"])
def test_a_graph_blocked_head_is_stepped_over(
    seat_flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch, seat: str
) -> None:
    """The head is blocked by a REAL work-graph prerequisite edge. With
    no seat the publication-only walk steps over it and publishes the
    second candidate; with a seat the release walk does the same and
    dispatches it. The blocked head keeps its row and its place."""

    flow = seat_flow
    if seat == "bound":
        assert flow.bind_reviewer("alpha").exit_code == 0
    slot = _one_slot(flow, monkeypatch)
    head = _queue(flow, "alpha", "ALP-101", 1)
    behind = _queue(flow, "alpha", "ALP-102", 2)
    store, _alias, prerequisite = _bind_blocking_alias_for(
        flow.database, project_key="alpha", issue_id="ALP-101"
    )
    slot.held_by = None

    flow.daemon_tick()

    assert slot.created == [behind.branch]
    assert flow.wake(head)["state"] == "pending"
    # Stepping over claimed nothing, and the READY channel's inline
    # submit handed its occupied-slot claim back uncounted: the wake
    # stays ``attempts = 0``, which is what ``candidate-withdraw``
    # requires.
    assert flow.wake(head)["attempts"] == 0
    packets = flow.rows("seat_packets")
    if seat == "bound":
        (packet,) = packets
        assert flow.wake(behind)["dispatch_key"] == packet["dispatch_key"]
    else:
        assert packets == []
    assert _events_of(flow, "merger.seat_tick_failed") == []

    if seat == "unbound":
        # The head is tried FIRST again once its prerequisite clears.
        store.set_state(prerequisite, "done")
        assert flow.merger.next_releasable_candidate("alpha").event_id == (
            head.event.event_id
        )


def _retire_the_seat(flow: ProductionShapedFlow, project_key: str) -> None:
    """The seat died while its channel stayed bound and READY -- the
    exact durable shape ``seat_ref_from_active_binding`` reads as
    ``seat_unbound``: the channel's cell has no ACTIVE ``worker_
    bindings`` row. Written the way ``WorkerBindings.retire_in``
    (``work_claims.py:538-590``) writes it: the production path that
    retires a cell's active binding with NO successor row, because the
    cell is simply done. It is reached when a start never confirms
    (``cells.py:4890`` ``_fail_unconfirmed_start``) and from
    ``project_decommission._retire_binding`` (``:1043-1055``).
    A seat ROTATION cannot leave this shape: ``ClaudeCodeSeatAdapter.
    rotate`` (``claude_seat_adapter.py:686``) retires the active row and
    INSERTS a successor at ``generation + 1`` in the same transaction
    (``:738``), so the cell always keeps an active binding. The resolver
    under test is the real one, against a state a real retirement
    leaves."""

    thread_id = flow.channel(project_key).thread_id
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired', retired_at = ?, "
            "retired_reason = 'seat_died' WHERE cell_id = ? AND state = 'active'",
            ("2026-09-21T12:00:00+00:00", thread_id),
        )


def test_every_waiter_behind_a_graph_blocked_head_is_attempted_in_one_tick(
    seat_flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-414 acceptance criterion 4, in the shape the stall was
    observed in: N pending wakes, the head blocked by a real work-graph
    prerequisite edge, the channel not ready and the pull-request slot
    still OCCUPIED. One tick attempts publication for all N-1 waiters
    behind the head -- the walk steps over the head and keeps going
    instead of stopping there, which is what left the live queue
    stalled.

    ``test_a_graph_blocked_head_is_stepped_over`` above covers the head
    with the slot FREE, where the walk stops at the first candidate it
    publishes; only an occupied slot makes every waiter visible.
    """

    flow = seat_flow
    # The premise: no ``bind_reviewer`` here, so the channel is not
    # ready and no wake is ever claimed -- which is what keeps every
    # ``attempts`` at 0 below.
    assert flow.merger.read_channel("alpha") is None
    slot = _one_slot(flow, monkeypatch)
    candidates = [
        _queue(flow, "alpha", f"ALP-10{index}", index) for index in range(1, 6)
    ]
    _bind_blocking_alias_for(flow.database, project_key="alpha", issue_id="ALP-101")
    calls = len(slot.calls)

    flow.daemon_tick()

    assert slot.calls[calls:] == [candidate.branch for candidate in candidates[1:]]
    # The slot never freed, so nothing was opened and every wake -- the
    # blocked head included -- keeps its row and its place.
    assert slot.created == []
    assert [flow.wake(candidate)["state"] for candidate in candidates] == (
        ["pending"] * len(candidates)
    )
    assert flow.wake(candidates[0])["attempts"] == 0
    assert _events_of(flow, "merger.seat_tick_failed") == []


def test_a_ready_channel_whose_seat_died_claims_publishes_and_hands_back(
    seat_flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-414 acceptance criterion 1 on the LIVE shape: the channel
    is READY (so the walk really claims each wake and hands it back when
    no seat can take it) rather than never bound (where
    ``register_wake`` hands out no claim at all, as in most tests here).
    The queue still drains: one publication when the slot frees, and
    only one however many ticks follow.

    INFRA-431 splits the two hand-backs this test walks through. The
    occupied-slot hand-back is the candidate waiting its turn and counts
    no attempt; the hand-back AFTER publication -- there is no seat to
    dispatch to -- is a failed delivery and still counts one. Both
    claims are proven taken and released by ``claim_token`` returning to
    ``None`` with the publisher asked once per wake.
    """

    flow = seat_flow
    assert flow.bind_reviewer("alpha").exit_code == 0
    slot = _one_slot(flow, monkeypatch)
    first = _queue(flow, "alpha", "ALP-101", 1)
    second = _queue(flow, "alpha", "ALP-102", 2)
    _retire_the_seat(flow, "alpha")
    assert flow.channel("alpha").state == "ready"
    clock = Clock()
    driver = _seat_driver(flow, clock)
    before = [flow.wake(first)["attempts"], flow.wake(second)["attempts"]]
    calls = len(slot.calls)

    occupied = asyncio.run(driver.tick())

    assert ("waiting", "publication_pending") in _waits(occupied)
    # Claimed and handed back -- the publisher was asked for each wake
    # and the claim is gone again -- with both counters standing still:
    # an occupied slot is not an attempted delivery (INFRA-431).
    assert len(slot.calls) == calls + 2
    assert [flow.wake(first)["attempts"], flow.wake(second)["attempts"]] == before
    assert [flow.wake(first)["claim_token"], flow.wake(second)["claim_token"]] == [
        None,
        None,
    ]
    assert slot.created == []

    slot.held_by = None
    clock.advance(61)
    freed = asyncio.run(driver.tick())

    assert slot.created == [first.branch]
    # Published, never dispatched: there is no seat to hand it to.
    assert ("waiting", "seat_unbound") in _waits(freed)
    assert flow.wake(first)["state"] == "pending"
    assert flow.wake(first)["claim_token"] is None
    # THIS hand-back is a real failed delivery and still counts one.
    assert flow.wake(first)["attempts"] == before[0] + 1
    assert flow.rows("seat_packets") == []

    for _ in range(3):
        clock.advance(61)
        asyncio.run(driver.tick())

    assert slot.created == [first.branch]
    assert _events_of(flow, "merger.seat_tick_failed") == []


def test_a_system_hold_costs_the_walk_one_iteration_not_ten(
    seat_flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A system hold is GLOBAL: no candidate behind a held head can be
    released either, so the release walk stops at the head (one
    ``release_held`` event, not one per queued candidate). The seat tick
    itself does not run at all while execution is held."""

    flow = seat_flow
    slot = _one_slot(flow, monkeypatch)
    _queue(flow, "alpha", "ALP-101", 1)
    _queue(flow, "alpha", "ALP-102", 2)
    slot.held_by = None
    calls = len(slot.calls)
    request_wind_down(
        flow.database,
        events=EventStore(flow.database),
        actor="operator",
        reason="shift over",
    )

    flow.daemon_tick()
    assert flow.tick("alpha") is None

    assert len(slot.calls) == calls
    assert len(_events_of(flow, MERGER_RELEASE_HELD_EVENT)) == 1


def test_a_same_issue_pair_is_one_branch_one_pull_request_and_one_live_wake(
    seat_flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two queued wakes of ONE issue (a candidate and its descendant
    resubmission) are two ``event_id`` rows -- the walk's skip list keys
    on ``event_id`` -- over ONE branch, hence one pull request. The walk
    never has to choose between them: the tick's descendant-supersession
    scan (INFRA-389, ``outstanding_wake``) retires the obsolete older
    wake to ``completed``, and the walk publishes the branch once, for
    the newer wake."""

    flow = seat_flow
    slot = _one_slot(flow, monkeypatch)
    older = _queue(flow, "alpha", "ALP-101", 1)
    newer = flow.emit("alpha", "ALP-101", candidate_sha("alpha", 1, 2), pr_number=41)
    assert newer.delivery.reason == SLOT_OCCUPIED
    flow.world.git.ancestor[(older.sha, newer.sha)] = True
    assert older.branch == newer.branch
    assert older.event.event_id != newer.event.event_id
    slot.held_by = None
    calls = len(slot.calls)

    flow.daemon_tick()

    assert slot.created == [newer.branch]
    assert len(slot.calls) == calls + 1
    assert [flow.wake(wake)["state"] for wake in (older, newer)] == [
        "completed",
        "pending",
    ]
    assert _events_of(flow, "merger.seat_tick_failed") == []


# -- waiting for the slot is not a delivery attempt --------------------------


class _LaneAtBase:
    """``candidate-withdraw``'s read-only git probe: the Builder has put
    its lane back on the restored head."""

    def measure(
        self, path: str, branch: str, remote: str, repo_path: str
    ) -> LaneHeadMeasurement:
        return LaneHeadMeasurement(
            local_branch=branch, local_head=BASE, remote_head=BASE, tree_clean=True
        )


def _withdraw(
    flow: ProductionShapedFlow,
    monkeypatch: pytest.MonkeyPatch,
    candidate: Candidate,
) -> Any:
    """The Builder's real ``hermes-orchestrator candidate-withdraw``.

    ``ProductionShapedFlow`` builds its emitter without the lease port,
    so the Builder -> Reviewer custody hand-over ``candidate submit``
    makes is made here first, by the same ``WorktreeLeases`` call."""

    (lease,) = flow.rows(
        "worktree_leases", "WHERE issue_id = ?", (candidate.issue_id,)
    )
    lease = flow.leases.transfer_writer(
        str(lease["lease_id"]),
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref=f"reviewer:{candidate.project_key}",
        observed_head=candidate.sha,
        tree_clean=True,
        submitted_candidate_sha=candidate.sha,
    )
    monkeypatch.setattr(cli, "GitLaneHeadProbe", _LaneAtBase)
    return invoke(
        [
            "--repo-root",
            str(flow.root),
            "--state-dir",
            str(flow.state_dir),
            "candidate-withdraw",
            "--project",
            candidate.project_key,
            "--issue",
            candidate.issue_id,
            "--event",
            candidate.event.event_id,
            "--sha",
            candidate.sha,
            "--lease",
            lease.lease_id,
            "--writer-ref",
            str(lease.writer_ref),
            "--writer-generation",
            str(lease.writer_generation),
            "--restored-head",
            BASE,
            "--reason",
            "queued behind an open pull request; withdrawn by its Builder",
            "--json",
        ]
    )


def _redeliveries(flow: ProductionShapedFlow, candidate: Candidate) -> int:
    """The scorecard's own number, through ``baseline-scorecard``."""

    result = invoke(
        [
            "--repo-root",
            str(flow.root),
            "--state-dir",
            str(flow.state_dir),
            "baseline-scorecard",
            "--project",
            candidate.project_key,
            "--issue",
            candidate.issue_id,
            "--json",
        ]
    )
    assert result.exit_code == 0, result.stderr
    return int(json.loads(result.stdout)["recovery"]["wake_delivery_redeliveries"])


@pytest.mark.parametrize("seat", ["bound", "seat_gone"])
def test_a_candidate_waiting_for_the_slot_counts_no_attempt_and_stays_withdrawable(
    seat_flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch, seat: str
) -> None:
    """A READY channel claims the wake before it asks GitHub for the
    slot. An occupied slot hands that claim back WITHOUT counting an
    attempt -- at the inline ``candidate submit`` and on every paced
    pass after it (the bound seat's release walk; the publication walk
    when the seat went away) -- so the Builder can still take its merely
    queued candidate back, and the scorecard counts no redelivery."""

    flow = seat_flow
    assert flow.bind_reviewer("alpha").exit_code == 0
    slot = _one_slot(flow, monkeypatch)
    candidate = _queue(flow, "alpha", "ALP-101", 1)
    behind = _queue(flow, "alpha", "ALP-102", 2)
    assert flow.wake(candidate)["attempts"] == 0
    clock = Clock()
    driver = _seat_driver(
        flow,
        clock,
        seat_ref_for=(lambda _project: None) if seat == "seat_gone" else None,
    )
    calls = len(slot.calls)

    for _ in range(4):
        asyncio.run(driver.tick())
        clock.advance(60)

    assert len(slot.calls) == calls + 8  # four passes, both candidates asked
    assert slot.created == []
    for wake in (candidate, behind):
        assert flow.wake(wake)["state"] == "pending"
        assert flow.wake(wake)["attempts"] == 0
        assert flow.wake(wake)["claim_token"] is None
    assert _redeliveries(flow, candidate) == 0

    result = _withdraw(flow, monkeypatch, candidate)

    assert result.exit_code == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["kind"] == "withdrawn"
    assert flow.wake(candidate)["state"] == "rejected"
    assert flow.wake(behind)["state"] == "pending"


@pytest.mark.parametrize("failure", ["github_error", "pending_for_another_reason"])
def test_a_publication_that_really_failed_still_counts_its_attempt(
    seat_flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    flow = seat_flow
    assert flow.bind_reviewer("alpha").exit_code == 0
    slot = _one_slot(flow, monkeypatch)
    candidate = _queue(flow, "alpha", "ALP-101", 1)
    assert flow.wake(candidate)["attempts"] == 0

    def failing(project_key: str, **request: Any) -> PublicationOutcome:
        slot.calls.append(str(request["head_ref"]))
        if failure == "github_error":
            raise GitHubError("bad gateway")
        return PublicationOutcome(
            state="pending",
            pr_number=None,
            reason="publication_attempt_unconfirmed",
            publication_id=None,
        )

    monkeypatch.setattr(flow.world.publisher, "ensure", failing)
    clock = Clock()
    driver = _seat_driver(flow, clock, seat_ref_for=lambda _project: None)

    for expected in (1, 2):
        asyncio.run(driver.tick())
        clock.advance(60)
        assert flow.wake(candidate)["state"] == "pending"
        assert flow.wake(candidate)["attempts"] == expected

    result = _withdraw(flow, monkeypatch, candidate)
    assert result.exit_code == 1
    assert json.loads(result.stdout)["reason_code"] == "wake_attempted"
    assert _redeliveries(flow, candidate) == 1
