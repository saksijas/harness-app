"""INFRA-340 item 3(b): restart/replay recovery at the external
launch/result boundary.

Two independent proofs, each closing and reopening the on-disk
``Database`` between the interrupted phase and its recovery, so nothing
depends on any Python object surviving the simulated restart:

1. ``CodexQueueDelivery.deliver`` -- the receipt-before-invoke idiom
   ``tests/test_codex_queue.py`` already exercises with a monkeypatched
   crash (``test_crash_after_cli_success_leaves_a_recoverable_wake``):
   the durable ``wake_deliveries`` row moves to ``'claimed'`` BEFORE the
   external ``codex queue`` CLI is invoked, so an interruption after
   that receipt (here: a genuine process restart, not merely a
   monkeypatch) still lets a fresh ``CodexMerger``/``CodexQueueDelivery``
   over the reopened database recover and deliver exactly once -- the
   external CLI is never invoked a second time.
2. ``ReviewService.reconcile_missing_outcomes`` -- a verdict settlement
   (``ReviewService.complete_review``) durably merges and records its
   ``review.settled`` receipt, but the receipt is then lost (the
   post-commit projection never happened, or happened in a process life
   this one has no memory of); after a restart, the existing missing-
   outcome recovery repairs it exactly once and is idempotent on a
   second pass.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.acceptance import AcceptanceGates
from hermes_orchestrator.ci_window import CircleCiIntakeGate, CiWindow
from hermes_orchestrator.codex_merger import CodexMerger
from hermes_orchestrator.codex_queue import CodexQueueDelivery
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_assignments import (
    LeadAssignments,
    resolve_originating_seat,
)
from hermes_orchestrator.merge import GitHubIntakeGate, IntegrationMerge
from hermes_orchestrator.qa import QaRouter
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.review_intake import CandidateAdmission, CompositeIntakeGate
from hermes_orchestrator.reviews import ReviewService
from hermes_orchestrator.settlement import MergeSettlements
from tests.integration.test_codex_merge_acceptance import (
    GOOD,
    NOW,
    PROJECTS,
    Acceptance,
    JournalledGitHub,
)
from tests.pull_request_ownership_fixtures import every_pull_request_harness_opened
from tests.test_codex_queue import (
    FakeQueueProcessFactory,
    FakeQueueRpc,
    NullRpc,
    make_merger,
    stored_channel,
    wake_event,
)
from tests.test_reviews import _assign, _settled_rows

_PROMPT_FILE = Path(__file__).resolve().parents[1] / "prompts" / "codex-merger.md"


# ---------------------------------------------------------------------------
# 1. Dispatch/delivery: interrupted after the receipt-before-invoke claim.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delivery_interrupted_after_dispatch_receipt_recovers_once_on_restart(
    tmp_path: Path,
) -> None:
    path = tmp_path / "state.db"
    manifest_root = tmp_path / "manifests"
    manifest_root.mkdir()

    # --- Phase 1: the CLI is invoked and durably claimed; the process --
    # --- dies before the delivery receipt is recorded -------------------
    database = Database.open(path)
    try:
        stored_channel(database)
        event = wake_event(manifest_root)
        merger = make_merger(database, lease_seconds=0.0)
        factory = FakeQueueProcessFactory()
        factory.rpc = FakeQueueRpc()
        delivery = CodexQueueDelivery(
            channels=merger,
            manifest_root=manifest_root,
            process_factory=factory,
            rpc_factory=lambda: factory.rpc,
        )

        def crash(*args: Any, **kwargs: Any) -> bool:
            raise RuntimeError("simulated crash after the CLI exited zero")

        merger.record_wake_delivery_success = crash  # type: ignore[method-assign]

        with pytest.raises(RuntimeError, match="simulated crash"):
            await delivery.deliver("demo", event)

        assert len(factory.calls) == 1
        assert (
            database.scalar(
                "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
            )
            == "claimed"
        )
        before_restart_calls = len(factory.calls)
    finally:
        database.close()

    # --- Phase 2: restart -- fresh Database, fresh CodexMerger/delivery,
    # --- built with the REAL (non-crashing) success recorder ------------
    reopened = Database.open(path)
    try:
        assert (
            reopened.scalar(
                "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
            )
            == "claimed"
        )

        restarted_merger = make_merger(reopened, lease_seconds=0.0)
        recovered_delivery = CodexQueueDelivery(
            channels=restarted_merger,
            manifest_root=manifest_root,
            process_factory=factory,
            rpc_factory=lambda: factory.rpc,
        )

        recovered = await recovered_delivery.deliver("demo", event)

        assert recovered.delivered is True
        assert (
            reopened.scalar(
                "SELECT state FROM wake_deliveries WHERE event_id = 'evt-1'"
            )
            == "delivered"
        )
        # The external CLI is invoked exactly once across the crash AND
        # the restart -- recovery never repeats the dispatch, it only
        # completes the durable receipt for the dispatch that already
        # happened.
        assert len(factory.calls) == before_restart_calls == 1

        # A further recovery pass (e.g. a second restart) is a no-op:
        # nothing left to deliver, nothing left to invoke.
        again_merger = make_merger(reopened, lease_seconds=0.0)
        again_delivery = CodexQueueDelivery(
            channels=again_merger,
            manifest_root=manifest_root,
            process_factory=factory,
            rpc_factory=lambda: factory.rpc,
        )
        idle = await again_delivery.deliver("demo", event)
        # Already delivered: reported as such (never re-invoked), not a
        # second live dispatch.
        assert idle.delivered is True
        assert idle.reason == "duplicate_delivered"
        assert len(factory.calls) == 1
    finally:
        reopened.close()


# ---------------------------------------------------------------------------
# 2. Settlement: the merge is durable but its receipt is lost; restart and
#    recover through ``reconcile_missing_outcomes``.
# ---------------------------------------------------------------------------


def _wire_terminal_outcomes(acceptance: Acceptance) -> ControlOperations:
    """Mirrors ``tests.test_reviews._wire_terminal_outcomes`` -- the same
    post-construction wiring ``merge_flow.build_merge_flow`` applies in
    production -- so ``reconcile_missing_outcomes`` behaves identically
    to the existing, already-verified
    ``test_reconcile_missing_outcomes_repairs_a_crash_before_the_receipt``.
    """

    control_operations = ControlOperations(
        acceptance.database, events=acceptance.events, now=lambda: NOW
    )
    acceptance.service.control_operations = control_operations
    acceptance.service.ci_policy = lambda _project_key: "none"

    def originating_seat(project_key: str, issue_id: str, candidate_sha: str) -> Any:
        return resolve_originating_seat(
            acceptance.database,
            acceptance.assignments,
            project_key,
            issue_id,
            candidate_sha,
        )

    acceptance.service.originating_seat = originating_seat
    return control_operations


def _restart_acceptance(acceptance: Acceptance) -> None:
    """Simulate a daemon restart: physically close the on-disk database
    and reopen it, then rebuild every collaborator that holds a
    connection -- byte-for-byte the same construction
    ``Acceptance.__init__`` performs, so the restarted
    ``acceptance.service`` is exactly what a fresh process would build
    against the same file. In-memory-only fakes (``acceptance.github``,
    ``acceptance.git``, ``acceptance.ci``, ``acceptance.linear``,
    ``acceptance.claude``) carry no database reference and are reused
    unchanged, matching the world outside the database surviving a
    process restart untouched.
    """

    acceptance.database.close()
    acceptance.database = Database.open(acceptance.root / "state.db")
    acceptance.events = EventStore(acceptance.database)
    acceptance.queue = QueueService(
        acceptance.database, acceptance.events, {"demo"}, now=lambda: NOW
    )
    acceptance.merger = CodexMerger(
        rpc=NullRpc(),
        database=acceptance.database,
        projects=PROJECTS,
        prompt_file=_PROMPT_FILE,
        now=lambda: NOW,
    )
    acceptance.window = CiWindow(
        database=acceptance.database,
        status=acceptance.ci,
        max_unresolved=2,
        now=lambda: NOW,
    )
    acceptance.qa = QaRouter(database=acceptance.database, events=acceptance.events)
    acceptance.admission = CandidateAdmission(
        channels=acceptance.merger,
        manifest_root=acceptance.root,
        branch_head=lambda project_key, branch: acceptance.head,
        base_policy=lambda project_key, base_sha: True,
        intake_gate=CompositeIntakeGate(
            (
                CircleCiIntakeGate(acceptance.window),
                GitHubIntakeGate(
                    projects=PROJECTS,
                    github=acceptance.github,
                    harness_opened=every_pull_request_harness_opened,
                ),
            )
        ),
    )
    acceptance.settlements = MergeSettlements(
        acceptance.database, acceptance.events, now=lambda: NOW
    )
    acceptance.gates = AcceptanceGates(
        acceptance.database, events=acceptance.events, now=lambda: NOW
    )
    acceptance.assignments = LeadAssignments(
        acceptance.database, events=acceptance.events, now=lambda: NOW
    )
    acceptance.guarded_github = JournalledGitHub(acceptance.github, acceptance.database)
    acceptance.service = ReviewService(
        database=acceptance.database,
        events=acceptance.events,
        projects=PROJECTS,
        queue=acceptance.queue,
        github=acceptance.guarded_github,
        merge=IntegrationMerge(
            projects=PROJECTS, github=acceptance.guarded_github, git=acceptance.git
        ),
        window=acceptance.window,
        linear=acceptance.linear,
        qa=acceptance.qa,
        lead=acceptance.claude,
        settlements=acceptance.settlements,
        merge_journal=acceptance.guarded_github.journal,
        acceptance=acceptance.gates,
        assignments=acceptance.assignments,
        now=lambda: NOW,
    )
    _wire_terminal_outcomes(acceptance)


@pytest.fixture
def acceptance(tmp_path: Path) -> Any:
    harness = Acceptance(tmp_path)
    try:
        yield harness
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_settlement_receipt_lost_before_restart_is_recovered_exactly_once(
    acceptance: Acceptance,
) -> None:
    _wire_terminal_outcomes(acceptance)
    _assign(acceptance, issue_id="ENG-9")

    outcome = await acceptance.submit("ENG-9", sha=GOOD)
    assert outcome.state == "merged"
    [row] = _settled_rows(acceptance)
    before_restart_events = acceptance.database.scalar("SELECT COUNT(*) FROM events")

    # Simulate the crash: the receipt for this exact settlement was
    # never durably recorded in THIS (hypothetical prior) process life
    # -- the merge itself is genuinely durable (the review row and the
    # merge effect journal already commited), only its projection is
    # missing.
    with acceptance.database.transaction() as connection:
        connection.execute(
            "DELETE FROM control_operations WHERE operation_id = ?",
            (row["operation_id"],),
        )
    assert _settled_rows(acceptance) == []

    # --- Restart: physically close and reopen the database, rebuild ----
    # --- every collaborator, then run the existing recovery -------------
    _restart_acceptance(acceptance)

    after_restart_rows = _settled_rows(acceptance)
    assert after_restart_rows == []  # the restart itself repairs nothing

    repaired = acceptance.service.reconcile_missing_outcomes("demo")

    assert repaired == 1
    rows = _settled_rows(acceptance)
    assert len(rows) == 1
    assert rows[0]["dedup_key"] == "review.settled:review:demo:evt-1"

    # Idempotent, and stable across a SECOND restart: nothing left to
    # repair, nothing duplicated.
    _restart_acceptance(acceptance)
    assert acceptance.service.reconcile_missing_outcomes("demo") == 0
    final_rows = _settled_rows(acceptance)
    assert len(final_rows) == 1
    assert final_rows[0]["operation_id"] == rows[0]["operation_id"]
    assert (
        acceptance.database.scalar("SELECT COUNT(*) FROM events")
        >= before_restart_events
    )
