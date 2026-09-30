"""INFRA-339 packet 1 (Sol correction 03f54358): the Merger half of the
exact coordinator-action dependency.

A coordinator action is an exact durable dependency of the wake that
requested it: no delivery, redelivery, settlement, or next-candidate
release for that exact ``event_id`` may pass while the matching
decision is pending, and only resolution of that EXACT decision
releases the exact work once. These tests reproduce the evidenced hole
end to end with real collaborators:

* :class:`~hermes_orchestrator.codex_queue.CodexQueueDelivery` (real,
  over a real :class:`~hermes_orchestrator.codex_merger.CodexMerger`)
  -- the actual entry point every fresh admission, redelivery, and
  recovery path shares.
* :class:`~hermes_orchestrator.merger_turns.MergerTurnService` (real,
  wired with the minimal collaborator doubles the paths under test
  actually reach -- never a full acceptance-flow harness, since every
  scenario here proves a HOLD: the pre-check returns before admission,
  external approval discovery, or a real merge is ever attempted).
* :class:`~hermes_orchestrator.decision_inbox.DecisionInbox` (real,
  over real :class:`~hermes_orchestrator.operator_decisions.
  OperatorDecisions` / :class:`~hermes_orchestrator.lead_wakes.
  LeadTerminalWakes`) -- the exact production resolution path, wired
  with the ``continue_merger_event`` hand-off this correction adds.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest

from hermes_orchestrator.cells import DEVELOPMENT_LANE
from hermes_orchestrator.codex_merger import CodexMerger
from hermes_orchestrator.codex_queue import CodexQueueDelivery
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.coordinator_actions import (
    merger_delivery_hook,
    request_merger_coordinator_action,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.decision_inbox import DecisionInbox
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_wakes import LeadTerminalWakes
from hermes_orchestrator.manifests import (
    MANIFEST_VERSION,
    CandidateManifest,
    WakeEvent,
    wake_event_for,
    write_manifest,
)
from hermes_orchestrator.merge_flow import (
    _pending_merger_coordinator_action,
    merger_event_continuation,
)
from hermes_orchestrator.merger_turns import (
    MERGER_COORDINATOR_ACTION_HELD_EVENT,
    CodexThreadReports,
    MergerTurnService,
    _Submission,
)
from hermes_orchestrator.operator_decisions import DecisionRefused, OperatorDecisions
from hermes_orchestrator.review_intake import CandidateRejected
from tests.test_codex_queue import (
    BASE,
    FakeQueueProcessFactory,
    FakeQueueRpc,
    NullRpc,
    make_merger,
    stored_channel,
)

NOW = datetime(2026, 8, 28, tzinfo=UTC)
SESSION_ID = UUID("44444444-4444-4444-8444-444444444444")

CANDIDATE_A = "1" * 40
CANDIDATE_B = "3" * 40
CANDIDATE_S = "4" * 40


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def manifest_root(tmp_path: Path) -> Path:
    root = tmp_path / "manifests"
    root.mkdir()
    return root


def seed_cell(database: Database, *, project_key: str = "demo") -> None:
    """The active development cell ``request_merger_coordinator_action``
    resolves as its (context-only) addressing lane."""

    stamp = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at, lane_role) "
            "VALUES (?, ?, 'active', ?, ?, ?, ?, ?)",
            (
                "cell-dev",
                project_key,
                "max-a",
                str(SESSION_ID),
                stamp,
                stamp,
                DEVELOPMENT_LANE,
            ),
        )


def manifest_for(event_id: str, candidate_sha: str, issue_id: str) -> CandidateManifest:
    return CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=event_id,
        status="FABLE_READY",
        candidate_sha=candidate_sha,
        base_sha=BASE,
        branch=f"feature/{issue_id.lower()}",
        linear_issues=(issue_id,),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "1 passed"),),
        blockers=(),
        created_at="2026-08-28T12:00:00+00:00",
    )


def wake_event_for_issue(
    root: Path, *, event_id: str, candidate_sha: str, issue_id: str
) -> WakeEvent:
    """Like ``tests.test_codex_queue.wake_event``, but with an explicit,
    independent ``issue_id`` -- these tests deliberately keep two
    concurrent wakes on DIFFERENT issues, so
    ``MergerTurnService._reconcile_superseded_wake`` (same-issue-only)
    never comes into play between them."""

    manifest = manifest_for(event_id, candidate_sha, issue_id)
    path = root / f"{event_id}.json"
    if not path.exists():
        write_manifest(root, manifest, head_sha=candidate_sha)
    return wake_event_for(manifest, path)


def make_delivery(
    database: Database,
    manifest_root: Path,
    merger: CodexMerger,
    factory: FakeQueueProcessFactory,
    *,
    events: EventStore,
    decisions: OperatorDecisions,
    wakes: LeadTerminalWakes,
) -> CodexQueueDelivery:
    return CodexQueueDelivery(
        channels=merger,
        manifest_root=manifest_root,
        process_factory=factory,
        rpc_factory=lambda: factory.rpc,
        coordinator_action=merger_delivery_hook(
            database, decisions=decisions, inbox_wakes=wakes, events=events
        ),
        # INFRA-339 packet 1: the exact-dependency pre-check under test,
        # wired to the SAME shared reader ``merge_flow.build_merge_flow``
        # uses in production.
        pending_coordinator_action=(
            lambda project_key, issue_id, event_id: _pending_merger_coordinator_action(
                database, project_key, issue_id, event_id
            )
        ),
    )


class _StubReviews:
    """The minimal ``ReviewService`` surface these paths ever touch: the
    transactional-lead-port constructor guard, ``resume_settlements``
    (called at the top of every ``handle_turn``), and
    ``is_descendant_candidate`` (the superseded-wake reconciliation
    ``outstanding_wake`` runs before returning, defensively -- these
    tests keep concurrent wakes on distinct issues so it is never
    actually invoked). Every other ``ReviewService`` surface is
    deliberately unreachable on a path under test: the exact-dependency
    pre-checks return before admission, external approval discovery,
    or a real merge is ever attempted.
    """

    lead_supports_transactional_delivery = True

    async def resume_settlements(self, project_key: str | None = None) -> None:
        return None

    def is_descendant_candidate(self, *args: Any, **kwargs: Any) -> bool:
        return False


class _DryRunOnlyAdmission:
    """``CandidateAdmission`` double: only ``validate_only`` (the purely
    advisory drift-hint dry run ``release_next_candidate`` runs once
    nothing -- including a pending coordinator action -- holds it) is
    ever reached on these paths. A call to anything else (the
    credentialed ``admit``) would mean a real settlement was attempted,
    which none of these tests exercise."""

    def validate_only(self, *args: Any, **kwargs: Any) -> Any:
        raise CandidateRejected("no drift hint in this fake harness")

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(
            f"admission.{name} must never be reached by these tests"
        )


def make_turns(
    database: Database,
    merger: CodexMerger,
    delivery: CodexQueueDelivery,
    manifest_root: Path,
) -> MergerTurnService:
    return MergerTurnService(
        database=database,
        projects={
            "demo": ProjectConfig(
                linear_team="infrastructure",
                repo_path=Path("/repo/demo"),
                integration_branch="main",
                github_repo="j-paterson/demo",
            )
        },
        merger=merger,
        admission=_DryRunOnlyAdmission(),  # type: ignore[arg-type]
        reviews=_StubReviews(),  # type: ignore[arg-type]
        reports=CodexThreadReports(NullRpc()),  # type: ignore[arg-type]
        github=object(),  # type: ignore[arg-type]
        lead=object(),  # type: ignore[arg-type]
        window=object(),  # type: ignore[arg-type]
        manifest_root=manifest_root,
        now=lambda: NOW,
        delivery=delivery,
        # INFRA-339 packet 1: the SAME shared reader wired into
        # ``delivery`` above -- see ``merge_flow.build_merge_flow``'s
        # own identical wiring.
        pending_coordinator_action=(
            lambda project_key, issue_id, event_id: _pending_merger_coordinator_action(
                database, project_key, issue_id, event_id
            )
        ),
    )


def _held_event_count(database: Database) -> int:
    return int(
        database.execute(
            "SELECT COUNT(*) AS n FROM events WHERE event_type = ?",
            (MERGER_COORDINATOR_ACTION_HELD_EVENT,),
        ).fetchone()["n"]
    )


@pytest.mark.asyncio
async def test_manifest_invalid_refusal_repair_release_and_resolution_continue_once(
    database: Database, manifest_root: Path
) -> None:
    """End-to-end reproduction of the evidenced hole, now fixed:

    a manifest_invalid refusal files a pending merger coordinator
    action; repairing the manifest must NOT let the next real
    ``deliver`` (nor ``release_next_candidate``/``recover_outstanding``)
    race ahead of resolution; resolving the EXACT decision releases the
    EXACT event exactly once; a duplicate resolve, a foreign decision,
    and a stale repeat trigger all do nothing further.
    """

    seed_cell(database)
    merger = make_merger(database, project_key="demo")
    stored_channel(database)
    events = EventStore(database)
    decisions = OperatorDecisions(database, now=lambda: NOW)
    wakes = LeadTerminalWakes(database=database, events=events, now=lambda: NOW)

    factory = FakeQueueProcessFactory()
    factory.rpc = FakeQueueRpc()
    delivery = make_delivery(
        database, manifest_root, merger, factory,
        events=events, decisions=decisions, wakes=wakes,
    )
    turns = make_turns(database, merger, delivery, manifest_root)

    event_a = wake_event_for_issue(
        manifest_root, event_id="evt-a", candidate_sha=CANDIDATE_A, issue_id="ENG-100"
    )
    event_b = wake_event_for_issue(
        manifest_root, event_id="evt-b", candidate_sha=CANDIDATE_B, issue_id="ENG-200"
    )

    # A takes the reviewer; B is queued durably behind it ('pending').
    delivered_a = await delivery.deliver("demo", event_a)
    assert delivered_a.delivered is True
    queued_b = await delivery.deliver("demo", event_b)
    assert queued_b.delivered is False and queued_b.reason == "candidate_queued"

    # B's manifest goes mutable (its read-only bit is lost -- e.g. an
    # external chmod) before its own release is ever attempted: the
    # real production refusal this correction's evidence reproduced.
    # ``write_manifest`` publishes read-only (mode 0o444); this changes
    # ONLY the mode, never the file's content, inode, size, or mtime --
    # otherwise the immutable-identity check ``register_wake`` itself
    # runs (a DIFFERENT, and in this codebase terminal, "event_conflict"
    # refusal) would trip instead of the one this test targets.
    manifest_path = Path(event_b.manifest_path)
    manifest_path.chmod(0o644)

    refused = await delivery.deliver("demo", event_b)
    assert refused.delivered is False and refused.reason == "manifest_invalid"
    decision_id = _pending_merger_coordinator_action(
        database, "demo", "ENG-200", "evt-b"
    )
    assert decision_id is not None

    # Repair the manifest -- the underlying blocker is gone, but the
    # coordinator action is still pending.
    manifest_path.chmod(0o444)

    # The exact hole this correction closes: a real ``deliver`` must
    # refuse with the exact-dependency reason, sending nothing, rather
    # than racing the repaired manifest ahead of resolution.
    still_blocked = await delivery.deliver("demo", event_b)
    assert still_blocked.delivered is False
    assert still_blocked.reason == "coordinator_action_pending"
    assert factory.calls == [factory.calls[0]]  # only A was ever sent

    # Free A's slot; B is now the oldest pending candidate.
    assert merger.release_delivered_wake("demo", "evt-a", outcome="deferred")

    held = await turns.release_next_candidate("demo")
    assert held is None
    assert _held_event_count(database) == 1
    # Calling again while still pending changes nothing (dedup by
    # decision, and B's row -- and reviewer ordering -- stays exactly
    # as it was: the queue never advances past it).
    held_again = await turns.release_next_candidate("demo")
    assert held_again is None
    assert _held_event_count(database) == 1

    outcomes = await turns.recover_outstanding(("demo",))
    assert outcomes == ()
    assert len(factory.calls) == 1

    # Resolve the EXACT decision through the real production path.
    scheduled: list[asyncio.Task[None]] = []

    def continue_merger_event(project_key: str, event_id: str) -> None:
        scheduled.append(
            asyncio.ensure_future(turns.recover_outstanding((project_key,)))
        )

    inbox = DecisionInbox(
        database,
        decisions=decisions,
        wakes=wakes,
        events=events,
        now=lambda: NOW,
        continue_merger_event=continue_merger_event,
    )

    result = inbox.resolve(
        decision_id,
        status="approved",
        answer="manifest repaired",
        source_message="operator: retry",
        next_action="retry",
    )
    assert result.woke is False  # a Merger resolution wakes no lane
    assert len(scheduled) == 1
    await asyncio.gather(*scheduled)

    assert (
        _pending_merger_coordinator_action(database, "demo", "ENG-200", "evt-b")
        is None
    )
    assert len(factory.calls) == 2
    assert factory.messages()[-1] == event_b.render(1)

    # Duplicate resolve of the SAME decision: refused, zero further
    # continuations.
    with pytest.raises(DecisionRefused):
        inbox.resolve(
            decision_id,
            status="approved",
            answer="again",
            source_message="operator: again",
        )
    assert len(scheduled) == 1
    assert len(factory.calls) == 2

    # A foreign decision -- an unrelated coordinator action for a
    # different (synthetic) event -- must resolve independently and
    # never touch B a second time.
    foreign = request_merger_coordinator_action(
        database,
        decisions=decisions,
        inbox_wakes=wakes,
        events=events,
        project_key="demo",
        issue_id="ENG-999",
        event_id="evt-ghost",
        reason="manifest_invalid",
        detail="synthetic unrelated blocker",
        thread_id="thr_stored",
        generation=1,
    )
    inbox.resolve(
        foreign.decision_id,
        status="approved",
        answer="unrelated",
        source_message="operator: unrelated",
    )
    assert len(scheduled) == 2
    await asyncio.gather(*scheduled[-1:])
    assert len(factory.calls) == 2  # nothing new was sent for B

    # A stale/repeat trigger naming the already-released exact event is
    # a safe no-op: idempotent, no phantom second delivery.
    continue_merger_event("demo", "evt-b")
    await asyncio.gather(*scheduled[-1:])
    assert len(factory.calls) == 2


@pytest.mark.asyncio
async def test_settle_wake_holds_a_pending_coordinator_action(
    database: Database, manifest_root: Path
) -> None:
    """The settlement entry every direct submission and every recovery
    path converges on (``_settle_wake``) must skip/hold -- with zero
    writes -- an event whose EXACT coordinator action is pending, and
    lift the hold the instant that exact decision resolves."""

    seed_cell(database)
    merger = make_merger(database, project_key="demo")
    stored_channel(database)
    events = EventStore(database)
    decisions = OperatorDecisions(database, now=lambda: NOW)
    wakes = LeadTerminalWakes(database=database, events=events, now=lambda: NOW)

    factory = FakeQueueProcessFactory()
    factory.rpc = FakeQueueRpc()
    delivery = make_delivery(
        database, manifest_root, merger, factory,
        events=events, decisions=decisions, wakes=wakes,
    )
    turns = make_turns(database, merger, delivery, manifest_root)

    event = wake_event_for_issue(
        manifest_root, event_id="evt-s", candidate_sha=CANDIDATE_S, issue_id="ENG-400"
    )
    delivered = await delivery.deliver("demo", event)
    assert delivered.delivered is True

    request = request_merger_coordinator_action(
        database,
        decisions=decisions,
        inbox_wakes=wakes,
        events=events,
        project_key="demo",
        issue_id="ENG-400",
        event_id="evt-s",
        reason="manifest_invalid",
        detail="settlement-time hold under test",
        thread_id="thr_stored",
        generation=1,
    )

    channel = merger.read_channel("demo")
    assert channel is not None
    project = ProjectConfig(
        linear_team="infrastructure",
        repo_path=Path("/repo/demo"),
        integration_branch="main",
        github_repo="j-paterson/demo",
    )
    submission = _Submission(
        event_id="evt-s",
        project_key="demo",
        issue_id="ENG-400",
        candidate_sha=CANDIDATE_S,
        reviewed_thread_id="thr_stored",
        reviewed_generation=1,
        verdict_json="{}",
        state="submitted",
        result_json=None,
    )

    outcome = await turns._settle_wake(
        project, "demo", channel, event, "delivered", submitted=submission
    )
    assert outcome.kind == "coordinator_action_pending"
    assert request.decision_id in outcome.reason

    # Non-settling: the caller's own terminal write is a no-op, and the
    # held journal is written exactly once per decision even across a
    # second, identical settlement attempt.
    assert turns._record_settled("evt-s", outcome) is False
    outcome_again = await turns._settle_wake(
        project, "demo", channel, event, "delivered", submitted=submission
    )
    assert outcome_again.kind == "coordinator_action_pending"
    assert _held_event_count(database) == 1

    decisions.resolve(
        request.decision_id,
        status="approved",
        answer="resolved for this test",
        source_message="operator: resolve",
    )
    assert (
        _pending_merger_coordinator_action(database, "demo", "ENG-400", "evt-s")
        is None
    )


def test_merger_event_continuation_runs_the_ordinary_release_pass(
    database: Database, manifest_root: Path
) -> None:
    """``merge_flow.merger_event_continuation`` -- the callback
    ``decision_inbox.DecisionInbox`` is wired with in production --
    actually drives the real ``recover_outstanding`` release pass, both
    inside a running loop (scheduled) and with none running (run to
    completion)."""

    async def scenario() -> None:
        seed_cell(database)
        merger = make_merger(database, project_key="demo")
        stored_channel(database)
        events = EventStore(database)
        decisions = OperatorDecisions(database, now=lambda: NOW)
        wakes = LeadTerminalWakes(database=database, events=events, now=lambda: NOW)
        factory = FakeQueueProcessFactory()
        factory.rpc = FakeQueueRpc()
        delivery = make_delivery(
            database, manifest_root, merger, factory,
            events=events, decisions=decisions, wakes=wakes,
        )
        turns = make_turns(database, merger, delivery, manifest_root)

        # A takes the reviewer so C is durably queued ('pending') behind
        # it -- ``recover_outstanding`` can only ever release a wake
        # that already has a durable row (a fresh, never-registered
        # admission refused ``manifest_invalid`` has none to release).
        event_a = wake_event_for_issue(
            manifest_root,
            event_id="evt-a2",
            candidate_sha=CANDIDATE_A,
            issue_id="ENG-499",
        )
        event = wake_event_for_issue(
            manifest_root,
            event_id="evt-c",
            candidate_sha=CANDIDATE_B,
            issue_id="ENG-500",
        )
        assert (await delivery.deliver("demo", event_a)).delivered is True
        queued = await delivery.deliver("demo", event)
        assert queued.reason == "candidate_queued"

        manifest_path = Path(event.manifest_path)
        manifest_path.chmod(0o644)
        refused = await delivery.deliver("demo", event)
        assert refused.reason == "manifest_invalid"
        decision_id = _pending_merger_coordinator_action(
            database, "demo", "ENG-500", "evt-c"
        )
        assert decision_id is not None
        manifest_path.chmod(0o444)
        assert merger.release_delivered_wake("demo", "evt-a2", outcome="deferred")

        continuation = merger_event_continuation(turns)
        before = asyncio.all_tasks()
        continuation("demo", "evt-c")  # still pending: schedules a no-op
        await asyncio.gather(*(asyncio.all_tasks() - before))
        assert factory.calls == [factory.calls[0]]  # only A was ever sent

        decisions.resolve(
            decision_id, status="approved", answer="ok", source_message="operator"
        )
        before = asyncio.all_tasks()
        continuation("demo", "evt-c")
        # Inside a running loop this only schedules the task; let it run.
        await asyncio.gather(*(asyncio.all_tasks() - before))
        assert len(factory.calls) == 2
        assert factory.messages()[-1] == event.render(1)

    asyncio.run(scenario())
