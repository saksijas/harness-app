"""INFRA-306: the managed Desktop-owner (owner-only) Reviewer path, driven
through INFRA-283's owned review operation
(:meth:`MergerTurnService.advance_owned_wake`) and the ordinary operator
``retry`` entry point (:meth:`MergerTurnService.retry_stalled_wakes_for_issue`).

Every case runs over the real production-shaped merge flow
(``tests.integration.test_fable_ready_acceptance.ProductionShapedFlow``:
real :class:`CodexMerger`, :class:`CodexQueueDelivery`,
:class:`MergerTurnService` and SQLite schema) with NO App Server proof
surface (``rpc_factory=None``), so every start goes through the managed
owner adapter and every admission is proven from its transcript, parsed
by the REAL desktop snapshot parser.

What this file establishes, per INFRA-306 step 2:

* the underlying resume failure, reproduced: a completed, verdictless
  owner turn is never continued by the owned step, and the ordinary
  ``retry`` re-binds the SAME ended turn instead of continuing it
  (``test_resume_failure_*``) -- the gap INFRA-317's explicit
  ``wake-stall-completed-turn`` still owns;
* what the owned step DOES provide on this path: lost-response
  reconciliation, unavailable-owner recovery, concurrent-retry
  exclusion and crash/restart convergence, each with exactly one owner
  start, plus active-turn exclusion and generation fencing. A missing
  response, a timeout, or an absent panel is never treated as idle proof;
* the one idle-proof path INFRA-306 deletes: owner discovery alone
  (a window owns the thread) is never eligibility for the legacy retry
  (``test_owner_presence_alone_is_not_idle_proof_for_the_legacy_retry``).
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.codex_desktop_ipc import (
    OwnerStartOutcome,
    ThreadActivity,
    ThreadTranscript,
    parse_thread_transcript,
)
from hermes_orchestrator.codex_merger import AdmissionProof
from hermes_orchestrator.codex_queue import OWNER_UNREADABLE, CodexQueueDelivery
from hermes_orchestrator.merger_turns import (
    WAKE_ACTION_REFUSED,
    WAKE_ACTION_RELEASED,
    WAKE_ACTION_WAIT,
    WAKE_STAGE_AWAIT_SUBMISSION,
    WakeStepExpectation,
    WakeStepOutcome,
)
from tests.integration.test_fable_ready_acceptance import (
    NOW,
    SHA_A,
    ProductionShapedFlow,
)
from tests.test_codex_merger import FakeRpc

PROJECT = "demo"
ISSUE = "ENG-306"
THREAD = "thr_legacy"
GENERATION = 1
OWNER = "owner-window-1"
#: Owner-started turns begin after the dispatch receipt (``NOW``).
STARTED_MS = int((NOW.timestamp() + 20) * 1000)
BEFORE_MS = int((NOW.timestamp() - 600) * 1000)


def _user_item(item_id: str, text: str) -> dict[str, Any]:
    return {
        "type": "userMessage",
        "id": item_id,
        "content": [{"type": "text", "text": text, "text_elements": []}],
    }


def _turn(
    turn_id: str,
    *,
    status: str,
    started_ms: int,
    items: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "params": {"threadId": THREAD, "input": []},
        "turnId": turn_id,
        "status": status,
        "turnStartedAtMs": started_ms,
        "error": None,
        "items": items,
    }


def _idle_snapshot() -> dict[str, Any]:
    """An idle task with one older, unrelated completed turn."""

    key = "tail:9:local:turn-old"
    return {
        "id": THREAD,
        "resumeState": "resumed",
        "turns": [],
        "requests": [],
        "threadRuntimeStatus": {"type": "idle"},
        "turnHistory": {
            "kind": "canonical",
            "history": {
                "entitiesByKey": {
                    key: _turn(
                        "turn-old",
                        status="completed",
                        started_ms=BEFORE_MS,
                        items=[_user_item("item-old", "older input")],
                    )
                },
                "generation": 9,
                "isComplete": False,
                "islands": [
                    {
                        "id": "tail:9",
                        "entries": [{"key": key, "value": key}],
                        "olderBoundary": {"status": "available"},
                        "newerBoundary": {"status": "exhausted"},
                    }
                ],
            },
        },
    }


class _DesktopOwner:
    """The managed Desktop-owner adapter double.

    ``start`` records the call and, unless ``land_on_start`` is off,
    makes the desktop's reaction visible: a NEW in-progress turn carrying
    exactly the started message. ``start_raises`` models a lost response
    (the turn may have landed, the caller never hears). The transcript
    surface answers with the REAL parser's view of ``snapshot``; ``None``
    is an absent panel / unreadable owner."""

    def __init__(self) -> None:
        self.snapshot: dict[str, Any] | None = _idle_snapshot()
        self.starts: list[tuple[str, str]] = []
        self.start_raises: BaseException | None = None
        self.land_on_start = True
        self.transcript_raises: BaseException | None = None
        self.active: bool | None = False
        self._turns = 0

    async def start(
        self, thread_id: str, message: str, *, cwd: str | None = None
    ) -> OwnerStartOutcome:
        self.starts.append((thread_id, message))
        if self.land_on_start:
            self.land(message)
        if self.start_raises is not None:
            raise self.start_raises
        return OwnerStartOutcome(
            started=True, owner_client_id=OWNER, reason="owner_started"
        )

    def land(self, message: str) -> str:
        """The desktop shows a new in-progress turn carrying ``message``."""

        assert self.snapshot is not None
        self._turns += 1
        turn_id = f"turn-{self._turns}"
        key = f"tail:9:local:{turn_id}"
        history = self.snapshot["turnHistory"]["history"]
        history["entitiesByKey"][key] = _turn(
            turn_id,
            status="inProgress",
            started_ms=STARTED_MS + self._turns,
            items=[_user_item(f"item-{self._turns}", message)],
        )
        history["islands"][0]["entries"].append({"key": key, "value": key})
        self.snapshot["threadRuntimeStatus"] = {"type": "active"}
        return turn_id

    def finish(self, turn_id: str, *, status: str = "completed") -> None:
        """The turn ends on the desktop and the task goes idle -- with no
        provider notification reaching the Harness (owner-only path)."""

        assert self.snapshot is not None
        entity = self.snapshot["turnHistory"]["history"]["entitiesByKey"][
            f"tail:9:local:{turn_id}"
        ]
        entity["status"] = status
        self.snapshot["threadRuntimeStatus"] = {"type": "idle"}

    def foreign_turn(self) -> None:
        """A genuinely running turn carrying some OTHER input."""

        assert self.snapshot is not None
        key = "tail:9:local:turn-foreign"
        history = self.snapshot["turnHistory"]["history"]
        history["entitiesByKey"][key] = _turn(
            "turn-foreign",
            status="inProgress",
            started_ms=STARTED_MS - 5_000,
            items=[_user_item("item-foreign", "someone else's input")],
        )
        history["islands"][0]["entries"].append({"key": key, "value": key})
        self.snapshot["threadRuntimeStatus"] = {"type": "active"}

    async def thread_activity(self, thread_id: str) -> ThreadActivity:
        return ThreadActivity(owner_client_id=OWNER, active=self.active)

    async def thread_transcript(self, thread_id: str) -> ThreadTranscript | None:
        if self.transcript_raises is not None:
            raise self.transcript_raises
        if self.snapshot is None:
            return None
        return parse_thread_transcript(self.snapshot, owner_client_id=OWNER)


async def _instant_sleep(seconds: float) -> None:
    return None


def _owner_only(flow: ProductionShapedFlow, owner: _DesktopOwner) -> None:
    """This host's composition: no App Server proof surface, the managed
    owner adapter both starts turns and exposes the transcript."""

    delivery = flow.delivery
    delivery._rpc_factory = None
    delivery._owner_start = owner
    delivery._admission_wait_seconds = 2.0
    delivery._admission_poll_seconds = 1.0
    delivery._sleep = _instant_sleep


@pytest.fixture
def flow(tmp_path: Path) -> Any:
    harness = ProductionShapedFlow(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


@pytest.fixture
def owner(flow: ProductionShapedFlow) -> _DesktopOwner:
    desktop = _DesktopOwner()
    _owner_only(flow, desktop)
    return desktop


async def _emit(flow: ProductionShapedFlow) -> Any:
    """``candidate submit``'s owner: register the wake and attempt its
    first delivery through the project's delivery owner."""

    await flow.merger.ensure_thread(PROJECT)
    flow.stage(ISSUE, SHA_A, pr_number=306)
    emitted = await flow.emitter.emit(PROJECT, ISSUE, verification=(("t", "ok"),))
    return emitted


def _row(flow: ProductionShapedFlow, event_id: str) -> Any:
    return flow.database.execute(
        "SELECT * FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
        (PROJECT, event_id),
    ).fetchone()


def _step(
    flow: ProductionShapedFlow, event_id: str, **expected: Any
) -> WakeStepOutcome:
    return asyncio.run(
        flow.turns.advance_owned_wake(
            PROJECT,
            event_id,
            expected=WakeStepExpectation(**expected) if expected else None,
        )
    )


def _proof(flow: ProductionShapedFlow, event_id: str) -> AdmissionProof:
    return AdmissionProof.from_json(_row(flow, event_id)["admission_proof_json"])


def _deliver_admitted(flow: ProductionShapedFlow, owner: _DesktopOwner) -> Any:
    emitted = asyncio.run(_emit(flow))
    assert (emitted.delivery.delivered, emitted.delivery.reason) == (
        True,
        "owner_started",
    )
    assert len(owner.starts) == 1
    return emitted.event


# ----------------------------------------------------------------------
# 1. The underlying resume failure, reproduced through the production path
# ----------------------------------------------------------------------


def test_resume_failure_a_completed_owner_turn_never_continues_through_the_owned_step(
    flow: ProductionShapedFlow, owner: _DesktopOwner
) -> None:
    """The Desktop owner ran the admitted turn to completion and went
    idle with no ``submit-review``. No provider notification reaches the
    Harness on the owner-only path, so the owned step truthfully waits
    ``awaiting_submission`` forever: it never infers a verdict, never
    treats the idle task as proof of anything, and never sends a second
    input on its own. This is the shape INFRA-317's explicit continuation
    still owns (INFRA-306 gap G1)."""

    event = _deliver_admitted(flow, owner)
    owner.finish(_proof(flow, event.event_id).turn_id)

    for _ in range(3):
        step = _step(flow, event.event_id, candidate_sha=event.candidate_sha)
        assert (step.stage, step.action, step.reason) == (
            WAKE_STAGE_AWAIT_SUBMISSION,
            WAKE_ACTION_WAIT,
            "awaiting_submission",
        )

    assert _row(flow, event.event_id)["state"] == "delivered"
    assert len(owner.starts) == 1  # never a second input
    assert flow.database.scalar("SELECT COUNT(*) FROM submitted_verdicts") == 0


def test_resume_failure_the_ordinary_retry_rebinds_the_same_ended_turn(
    flow: ProductionShapedFlow, owner: _DesktopOwner
) -> None:
    """The ordinary operator ``retry`` (the only non-ritual exit) proves
    the task idle through the owner's authoritative activity snapshot,
    stalls the wake and redelivers it through the owned step -- but the
    retained dispatch receipt still names the ENDED exact turn, so the
    delivery reconciles that same turn as the admission again. The wake
    returns to ``delivered`` bound to the consumed turn, with no new input
    and no new turn: the Reviewer is never resumed. No duplicate input is
    ever sent (the safety property holds); continuation simply does not
    happen without INFRA-317's receipt-retiring transition."""

    event = _deliver_admitted(flow, owner)
    first = _proof(flow, event.event_id)
    owner.finish(first.turn_id)

    results = asyncio.run(flow.turns.retry_stalled_wakes_for_issue(PROJECT, ISSUE))

    assert [(r.retried, r.delivered, r.reason) for r in results] == [
        (True, True, "reconciled_admitted")
    ]
    assert len(owner.starts) == 1  # no continuation input was ever sent
    assert _row(flow, event.event_id)["state"] == "delivered"
    again = _proof(flow, event.event_id)
    assert (again.turn_id, again.item_id) == (first.turn_id, first.item_id)
    # And the owned step is back to waiting on the same ended turn.
    step = _step(flow, event.event_id)
    assert (step.action, step.reason) == (WAKE_ACTION_WAIT, "awaiting_submission")


# ----------------------------------------------------------------------
# 2. What the owned step provides on the owner-only path
# ----------------------------------------------------------------------


def test_lost_response_is_reconciled_by_the_owned_step_without_a_second_start(
    flow: ProductionShapedFlow, owner: _DesktopOwner
) -> None:
    """The owner admitted the turn but its response was lost AND the turn
    was not yet visible inside the attempt's bounded window: the receipt
    is retained, the wake stays pending. A timeout is never idle proof,
    so no step may start again; once the turn is visible the owned step
    reconciles it as this receipt's admission."""

    owner.land_on_start = False
    owner.start_raises = TimeoutError("desktop IPC timed out")
    emitted = asyncio.run(_emit(flow))
    event = emitted.event
    assert emitted.delivery.delivered is False
    assert len(owner.starts) == 1
    row = _row(flow, event.event_id)
    assert row["state"] == "pending" and row["dispatch_key"] is not None

    # Still not visible: the step waits under the retained receipt.
    step = _step(flow, event.event_id, state="pending")
    assert step.action in (WAKE_ACTION_RELEASED, WAKE_ACTION_WAIT)
    assert _row(flow, event.event_id)["state"] == "pending"
    assert len(owner.starts) == 1

    owner.start_raises = None
    landed = owner.land(event.render(GENERATION))

    step = _step(flow, event.event_id, state="pending")

    assert step.action == WAKE_ACTION_RELEASED
    assert getattr(step.result, "delivered", None) is True
    assert _row(flow, event.event_id)["state"] == "delivered"
    assert _proof(flow, event.event_id).turn_id == landed
    assert len(owner.starts) == 1


@pytest.mark.parametrize("unavailable", ["absent_panel", "read_raises", "read_timeout"])
def test_an_unavailable_owner_is_never_idle_proof_and_recovers_with_one_start(
    flow: ProductionShapedFlow, owner: _DesktopOwner, unavailable: str
) -> None:
    """An absent panel, a failing read or a timed-out read is uncertainty:
    no start, no receipt, the wake stays pending and actionable. When the
    owner is readable again the owned step starts exactly once."""

    saved = owner.snapshot
    if unavailable == "absent_panel":
        owner.snapshot = None
    elif unavailable == "read_raises":
        owner.transcript_raises = RuntimeError("desktop IPC unavailable")
    else:
        owner.transcript_raises = TimeoutError("desktop IPC read timed out")
    emitted = asyncio.run(_emit(flow))
    event = emitted.event

    assert (emitted.delivery.delivered, emitted.delivery.reason) == (
        False,
        OWNER_UNREADABLE,
    )
    step = _step(flow, event.event_id, state="pending")
    assert getattr(step.result, "delivered", False) is False
    assert owner.starts == []
    row = _row(flow, event.event_id)
    assert row["state"] == "pending" and row["dispatch_key"] is None

    owner.snapshot = saved
    owner.transcript_raises = None

    step = _step(flow, event.event_id, state="pending")

    assert step.action == WAKE_ACTION_RELEASED
    assert getattr(step.result, "delivered", None) is True
    assert _row(flow, event.event_id)["state"] == "delivered"
    assert len(owner.starts) == 1


def test_concurrent_owned_steps_start_the_owner_at_most_once(
    flow: ProductionShapedFlow, owner: _DesktopOwner
) -> None:
    """Two retries of the same pending wake racing (daemon tick and CLI
    ``retry``) share the one ``pending -> claimed`` compare-and-set: one
    owner start, one admission, and the loser writes nothing."""

    owner.snapshot = None  # the first attempt at emit finds no owner
    event = asyncio.run(_emit(flow)).event
    owner.snapshot = _idle_snapshot()

    async def race() -> list[WakeStepOutcome]:
        return list(
            await asyncio.gather(
                flow.turns.advance_owned_wake(
                    PROJECT, event.event_id, expected=WakeStepExpectation("pending")
                ),
                flow.turns.advance_owned_wake(
                    PROJECT, event.event_id, expected=WakeStepExpectation("pending")
                ),
            )
        )

    steps = asyncio.run(race())

    assert len(owner.starts) == 1
    assert _row(flow, event.event_id)["state"] == "delivered"
    delivered = [s for s in steps if getattr(s.result, "delivered", False) is True]
    assert len(delivered) == 1
    # Replaying after the winner is a no-op: the wake is outstanding and
    # waits for the Reviewer's own submission.
    step = _step(flow, event.event_id)
    assert (step.action, step.reason) == (WAKE_ACTION_WAIT, "awaiting_submission")
    assert len(owner.starts) == 1


def test_crash_after_the_owner_start_converges_after_restart_with_one_start(
    flow: ProductionShapedFlow, owner: _DesktopOwner
) -> None:
    """The process dies inside the owner start (after the durable receipt,
    before any answer). A fresh process -- new merger, delivery and turn
    service over the same database -- reconciles the landed turn through
    the owned step with no second start."""

    owner.start_raises = RuntimeError("process killed mid-start")
    owner.land_on_start = False
    event = asyncio.run(_emit(flow)).event
    assert len(owner.starts) == 1
    assert _row(flow, event.event_id)["dispatch_key"] is not None
    owner.start_raises = None
    landed = owner.land(event.render(GENERATION))

    # Restart: nothing in memory survives; only the durable rows do.
    rpc = FakeRpc()
    merger = flow.new_merger(rpc)
    flow.merger = merger
    flow.delivery = CodexQueueDelivery(
        channels=merger,
        manifest_root=flow.manifest_root,
        process_factory=flow.processes,
        rpc_factory=None,
        owner_start=owner,
        provenance_gate=flow.provenance_store.implementer_blocker,
        admission_wait_seconds=2.0,
        admission_poll_seconds=1.0,
        sleep=_instant_sleep,
    )
    flow.turns = flow.new_turns(merger, rpc)

    step = _step(flow, event.event_id, state="pending")

    assert step.action == WAKE_ACTION_RELEASED
    assert getattr(step.result, "reason", None) == "reconciled_admitted"
    assert _row(flow, event.event_id)["state"] == "delivered"
    assert _proof(flow, event.event_id).turn_id == landed
    assert len(owner.starts) == 1


def test_active_turn_exclusion_holds_through_the_owned_step(
    flow: ProductionShapedFlow, owner: _DesktopOwner
) -> None:
    """A genuinely running foreign turn owns the task: the owned step
    never starts over it, and starts once the task is idle."""

    owner.foreign_turn()
    event = asyncio.run(_emit(flow)).event
    assert owner.starts == []

    step = _step(flow, event.event_id, state="pending")
    assert getattr(step.result, "delivered", False) is False
    assert owner.starts == []
    assert _row(flow, event.event_id)["state"] == "pending"

    owner.finish("turn-foreign")
    step = _step(flow, event.event_id, state="pending")

    assert getattr(step.result, "delivered", None) is True
    assert len(owner.starts) == 1


def test_generation_fencing_refuses_a_stale_binding_with_zero_writes(
    flow: ProductionShapedFlow, owner: _DesktopOwner
) -> None:
    """A caller that read an older Reviewer generation is refused before
    any write or owner read."""

    event = _deliver_admitted(flow, owner)
    before = flow.database.scalar("SELECT COUNT(*) FROM events")
    row_before = dict(_row(flow, event.event_id))

    step = _step(flow, event.event_id, thread_id=THREAD, generation=GENERATION + 1)

    assert (step.action, step.reason) == (WAKE_ACTION_REFUSED, "binding_mismatch")
    assert flow.database.scalar("SELECT COUNT(*) FROM events") == before
    assert dict(_row(flow, event.event_id)) == row_before
    assert len(owner.starts) == 1


# ----------------------------------------------------------------------
# 3. The deleted idle-proof path: owner presence is not idleness
# ----------------------------------------------------------------------


class _DiscoveryOnlyOwner:
    """An owner adapter that can only say WHICH window owns the thread --
    no authoritative activity snapshot, no transcript."""

    def __init__(self) -> None:
        self.starts: list[tuple[str, str]] = []

    async def discover_owner(self, thread_id: str) -> str | None:
        return OWNER

    async def start(
        self, thread_id: str, message: str, *, cwd: str | None = None
    ) -> OwnerStartOutcome:
        self.starts.append((thread_id, message))
        return OwnerStartOutcome(True, OWNER, "owner_started")


def test_owner_presence_alone_is_not_idle_proof_for_the_legacy_retry(
    flow: ProductionShapedFlow, owner: _DesktopOwner
) -> None:
    """Sol 32f98837: a window owns the thread while its turn runs, too.
    With only owner discovery available, the legacy delivered wake is not
    eligible for the ordinary retry -- and the standalone App Server
    ``thread/read``/``thread/resume`` fallback is never consulted for a
    Desktop-owned thread either (INFRA-187)."""

    event = _deliver_admitted(flow, owner)
    discovery = _DiscoveryOnlyOwner()
    flow.delivery._owner_start = discovery
    reads_before = flow.rpc.methods.count("thread/read")
    resumes_before = flow.rpc.methods.count("thread/resume")

    results = asyncio.run(flow.turns.retry_stalled_wakes_for_issue(PROJECT, ISSUE))

    assert results == ()
    assert _row(flow, event.event_id)["state"] == "delivered"
    assert discovery.starts == []
    assert flow.rpc.methods.count("thread/read") == reads_before
    assert flow.rpc.methods.count("thread/resume") == resumes_before
