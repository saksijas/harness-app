"""INFRA-380 (Sept-18 increment): the durable Merger inbox recovers a
channel-scoped ``owner_stale_entry``/``owner_unreadable`` streak without
starving the project queue behind per-candidate operator decisions.

Production-composed over :class:`ProductionShapedFlow` (the same legacy-
upgraded, real-``CodexMerger``/``MergerTurnService``/``CandidateEmitter``
harness ``tests/integration/test_fable_ready_acceptance.py`` uses), with
its delivery adapter re-wired owner-only (``rpc_factory=None``, a managed
owner double carrying a stale desktop-local transcript entry) and the
real Merger coordinator-action hook / wake-admission journal wired in --
exactly the production shape on a host with no App Server proxy socket
(the live INFRA-370 incident this closes). ``MergerSession`` runs the
real channel-scoped recovery (``_attempt_owner_snapshot_recovery``) over
an injected clock and an injected ``open_thread_in_desktop`` recorder.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hermes_orchestrator.ci_window import CircleCiIntakeGate, CiWindow
from hermes_orchestrator.codex_desktop_ipc import (
    OwnerStartOutcome,
    OwnerThreadIdentity,
    ThreadActivity,
    parse_thread_transcript,
)
from hermes_orchestrator.codex_merger import MERGER_MODEL, MERGER_PROVIDER
from hermes_orchestrator.codex_queue import (
    OWNER_STALE_ENTRY,
    OWNER_UNREADABLE,
    CodexQueueDelivery,
)
from hermes_orchestrator.coordinator_actions import (
    merger_delivery_hook,
    pending_coordinator_action,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.emission import CandidateEmitter
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox
from hermes_orchestrator.lead_wakes import LeadTerminalWakes
from hermes_orchestrator.merge import GitHubIntakeGate, IntegrationMerge
from hermes_orchestrator.merge_flow import (
    _merged_candidate_proof,
    wake_admission_journal,
)
from hermes_orchestrator.merger_session import (
    CHANNEL_RECOVERY_ATTEMPTED_EVENT,
    CHANNEL_RECOVERY_ESCALATED_EVENT,
    MergerSession,
)
from hermes_orchestrator.operator_decisions import (
    DecisionOption,
    DecisionRequest,
    OperatorDecisions,
)
from hermes_orchestrator.qa import QaRouter
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.review_intake import CandidateAdmission, CompositeIntakeGate
from hermes_orchestrator.reviews import ReviewService
from hermes_orchestrator.role_packages import RolePackageStore
from hermes_orchestrator.settlement import MergeSettlements
from tests.integration.test_fable_ready_acceptance import (
    BASE,
    FLOW_SEAT,
    ProductionShapedFlow,
    merge_sha_for,
)
from tests.pull_request_ownership_fixtures import every_pull_request_harness_opened
from tests.test_codex_merger import FakeRpc as _SchemaFakeRpc

PROJECT = "demo"
THREAD_ID = "thr_legacy"

#: ``ProductionShapedFlow``'s ``CodexMerger`` uses this fixed clock, so
#: every wake's ``dispatched_at`` is exactly this instant.
DISPATCH = datetime(2026, 8, 28, 12, tzinfo=UTC)
DISPATCH_MS = int(DISPATCH.timestamp() * 1000)
AFTER_MS = DISPATCH_MS + 5_000


async def _instant_sleep(seconds: float) -> None:
    return None


# ---------------------------------------------------------------------------
# Real-shaped native transcript snapshot (parsed by the REAL parser) plus a
# managed owner double combining the admission-start surface
# ``CodexQueueDelivery`` drives (INFRA-318) and the identity/activity/
# transcript surface ``MergerSession``'s owner-snapshot recovery drives
# (INFRA-380 rows D/E) -- the same object production wires as one
# ``OwnerTurnStarter`` over one desktop-owner IPC socket.
# ---------------------------------------------------------------------------


def _user_item(item_id: str, text: str) -> dict[str, Any]:
    return {
        "type": "userMessage",
        "id": item_id,
        "content": [{"type": "text", "text": text, "text_elements": []}],
    }


def _turn(
    turn_id: str | None,
    *,
    status: str = "completed",
    started_ms: int | None = None,
    items: list[dict[str, Any]] | None = None,
    thread_id: str = THREAD_ID,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "params": {"threadId": thread_id, "input": []},
        "turnId": turn_id,
        "status": status,
        "items": items or [],
    }
    if started_ms is not None:
        record["turnStartedAtMs"] = started_ms
    return record


def _snapshot(
    thread_id: str,
    entities: dict[str, dict[str, Any]],
    *,
    runtime: str | None = "idle",
    requests: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "id": thread_id,
        "resumeState": "resumed",
        "turns": [],
        "requests": requests or [],
        "turnHistory": {
            "kind": "canonical",
            "history": {
                "entitiesByKey": entities,
                "generation": 9,
                "isComplete": False,
                "islands": [
                    {
                        "id": "tail:9",
                        "entries": [{"key": k, "value": k} for k in entities],
                        "olderBoundary": {"status": "available"},
                        "newerBoundary": {"status": "exhausted"},
                    }
                ],
            },
        },
    }
    if runtime is not None:
        state["threadRuntimeStatus"] = {"type": runtime}
    return state


class _ManagedOwner:
    """The one managed desktop-owner adapter double.

    Carries one desktop-local optimistic entry (``tail:<n>:local:<uuid>``,
    ``turnId: null``, ``status: "inProgress"``, no items) while the
    runtime is idle and no request is queued -- the exact live-incident
    shape (S1's ``owner_stale_entry``) -- until :meth:`clear_stale_entry`
    (called by the injected ``open_thread_in_desktop`` recorder) removes
    it, mirroring "refreshing the idle task removed the stale cache
    entry".
    """

    def __init__(self, thread_id: str = THREAD_ID, *, cwd: str = "/repo/demo") -> None:
        self.thread_id = thread_id
        self._cwd = cwd
        self._entities: dict[str, dict[str, Any]] = {}
        self._stale_key = "tail:9:local:9c6f6ee1-0000-4444-8888-abcdefabcdef"
        self._entities[self._stale_key] = {"turnId": None, "status": "inProgress"}
        self._runtime: str | None = "idle"
        self._requests: list[dict[str, Any]] = []
        self.starts: list[tuple[str, str]] = []
        self.start_raises: Exception | None = None
        self.on_start: Callable[[str], None] | None = None
        #: ``ThreadActivity``/``OwnerThreadIdentity`` activity: ``False``
        #: (genuinely idle) by default; ``True``/``None`` for the
        #: active/uncertain-backend scenarios.
        self.activity_active: bool | None = False
        #: When set, ``thread_transcript`` returns ``None`` outright
        #: (a totally unreadable native snapshot) instead of the parsed
        #: transcript below.
        self.transcript_unreadable = False
        self.refresh_calls = 0
        self._next_turn = 0

    # -- desktop-local stale entry -----------------------------------

    def clear_stale_entry(self) -> None:
        self._entities.pop(self._stale_key, None)
        self.refresh_calls += 1

    def set_runtime(self, status: str | None) -> None:
        self._runtime = status

    def _cwd_for_thread(self, thread_id: str) -> str | None:
        return self._cwd

    def snapshot(self) -> dict[str, Any]:
        return _snapshot(
            self.thread_id,
            dict(self._entities),
            runtime=self._runtime,
            requests=list(self._requests),
        )

    # -- owner identity / activity (MergerSession.open / recovery) --

    async def thread_identity(self, thread_id: str) -> OwnerThreadIdentity:
        return OwnerThreadIdentity(
            owner_client_id="win-1",
            active=self.activity_active,
            thread_id=thread_id,
            model=MERGER_MODEL,
            provider=MERGER_PROVIDER,
        )

    async def thread_activity(
        self,
        thread_id: str,
        *,
        register: bool = True,
        owner_client_id: str | None = None,
    ) -> ThreadActivity:
        return ThreadActivity(owner_client_id="win-1", active=self.activity_active)

    # -- transcript (CodexQueueDelivery admission proof + recovery re-read)

    async def thread_transcript(
        self, thread_id: str, *, owner_client_id: str | None = None
    ) -> object | None:
        if self.transcript_unreadable:
            return None
        return parse_thread_transcript(self.snapshot(), owner_client_id="win-1")

    # -- start (CodexQueueDelivery's only start) ---------------------

    def admit_new_turn(
        self, message: str, *, turn_id: str | None = None, status: str = "completed"
    ) -> str:
        self._next_turn += 1
        tid = turn_id or f"turn-{self._next_turn}"
        key = f"tail:9:local:{tid}"
        self._entities[key] = _turn(
            tid,
            status=status,
            started_ms=AFTER_MS + self._next_turn,
            items=[_user_item(f"item-{tid}", message)],
            thread_id=self.thread_id,
        )
        return tid

    def auto_admit_on_start(self) -> None:
        self.on_start = lambda message: self.admit_new_turn(message)

    async def start(
        self, thread_id: str, message: str, *, cwd: str | None = None
    ) -> OwnerStartOutcome:
        self.starts.append((thread_id, message))
        if self.on_start is not None:
            self.on_start(message)
        if self.start_raises is not None:
            error, self.start_raises = self.start_raises, None
            raise error
        return OwnerStartOutcome(
            started=True, owner_client_id="win-1", reason="owner_started"
        )


def _opener(
    owner: _ManagedOwner, *, clears: bool = True
) -> tuple[Any, list[tuple[str, str | None]]]:
    calls: list[tuple[str, str | None]] = []

    async def _open(
        thread_id: str, *, cwd: str | None = None, owner_known: bool = False
    ) -> None:
        calls.append((thread_id, cwd))
        if clears:
            owner.clear_stale_entry()

    return _open, calls


class _Clock:
    """Injectable, manually-advanced clock for ``MergerSession``."""

    def __init__(self, start: datetime) -> None:
        self._now = start

    def __call__(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now = self._now + timedelta(seconds=seconds)


# ---------------------------------------------------------------------------
# Production flow: ProductionShapedFlow re-wired owner-only, with the real
# coordinator-action hook and wake-admission journal, plus a ``restart``
# that rebuilds every durable-holding collaborator over a freshly reopened
# ``Database`` handle on the SAME file (never ``build_legacy_database``
# again -- that would wipe the durable state a restart must preserve).
# ---------------------------------------------------------------------------


_SESSION_RPC_CLOSED = object()


class _SessionCapableRpc(_SchemaFakeRpc):
    """The schema-faithful ``CodexMerger`` RPC fake, plus the
    ``start``/``close``/``notifications`` surface ``MergerSession``
    drives as ``flow.rpc`` -- exactly one production ``CodexRpcClient``
    serves both surfaces."""

    def __init__(self) -> None:
        super().__init__()
        self.start_calls = 0
        self.close_calls = 0
        self._queue: asyncio.Queue[object] = asyncio.Queue()

    async def start(self) -> None:
        self.start_calls += 1
        self._queue = asyncio.Queue()

    async def close(self) -> None:
        self.close_calls += 1
        await self._queue.put(_SESSION_RPC_CLOSED)

    async def notifications(self) -> Any:
        while True:
            item = await self._queue.get()
            if item is _SESSION_RPC_CLOSED:
                return
            yield item


class OwnerOnlyProductionFlow(ProductionShapedFlow):
    def __init__(self, tmp_path: Path, owner: _ManagedOwner) -> None:
        super().__init__(tmp_path, legacy=True)
        self.owner = owner
        self._rewire_durables()

    def _wire_owner_only(self) -> None:
        database = self.database
        events = self.events
        decisions = OperatorDecisions(database)
        inbox_wakes = LeadTerminalWakes(database=database, events=events)
        self.delivery._rpc_factory = None
        self.delivery._owner_start = self.owner
        self.delivery._cwd_for_project = lambda project_key: (
            self.projects[project_key].repo_path
            if project_key in self.projects
            else None
        )
        self.delivery._sleep = _instant_sleep
        self.delivery._coordinator_action = merger_delivery_hook(
            database, decisions=decisions, inbox_wakes=inbox_wakes, events=events
        )
        self.delivery._pending_coordinator_action = (
            lambda project_key, issue_id, event_id: pending_coordinator_action(
                database,
                project_key=project_key,
                issue_id=issue_id,
                requesting_role="merger",
                work_ref=event_id,
            )
        )
        self.delivery._journal = wake_admission_journal(database, events)

    def _rewire_durables(self) -> None:
        """(Re)build every collaborator that holds a database/rpc
        reference, using a session-capable rpc (``start``/``close``/
        ``notifications`` -- the surface ``MergerSession`` drives as
        ``flow.rpc``, which the plain schema-faithful
        ``tests.test_codex_merger.FakeRpc`` does not implement -- exactly
        one production ``CodexRpcClient`` serves both surfaces). Called
        once from ``__init__`` and again, over a freshly reopened
        database, from :meth:`restart`."""

        self.rpc = _SessionCapableRpc()
        self.merger = self.new_merger(self.rpc)
        self.window = CiWindow(
            database=self.database,
            status=self.ci,
            # A large ceiling: the CI window backpressure policy
            # (``max_unresolved``) is orthogonal to this suite's own
            # scenario -- nine sequential merges must never be
            # "deferred" behind an unrelated unresolved-CI cap.
            max_unresolved=50,
            now=lambda: self.clock,
        )
        self.qa = QaRouter(database=self.database, events=self.events)
        self.outbox = LeadCorrectionOutbox(
            database=self.database,
            events=self.events,
            project_for_issue=lambda issue_id: self.queue.get(issue_id).project_key,
        )
        self.admission = CandidateAdmission(
            channels=self.merger,
            manifest_root=self.manifest_root,
            branch_head=self._branch_head,
            base_policy=lambda project_key, base_sha: base_sha == BASE,
            intake_gate=CompositeIntakeGate(
                (
                    CircleCiIntakeGate(self.window, corrections=self.outbox),
                    GitHubIntakeGate(
                        projects=self.projects,
                        github=self.github,
                        harness_opened=every_pull_request_harness_opened,
                    ),
                )
            ),
            merged_candidate_proof=_merged_candidate_proof(
                SimpleNamespace(projects=self.projects), self.github
            ),
        )
        self.settlements = MergeSettlements(
            self.database, self.events, now=lambda: self.clock
        )
        self.reviews = ReviewService(
            database=self.database,
            events=self.events,
            projects=self.projects,
            queue=self.queue,
            github=self.github,
            merge=IntegrationMerge(
                projects=self.projects, github=self.github, git=self.git
            ),
            window=self.window,
            linear=self.linear,
            qa=self.qa,
            lead=self.outbox,
            settlements=self.settlements,
            now=lambda: self.clock,
        )
        self.delivery = CodexQueueDelivery(
            channels=self.merger,
            manifest_root=self.manifest_root,
            process_factory=self.processes,
            provenance_gate=self.provenance_store.implementer_blocker,
        )
        self._wire_owner_only()
        self.turns = self.new_turns(self.merger, self.rpc)
        self.emitter = CandidateEmitter(
            projects=self.projects,
            git=self.git_runner,
            manifest_root=self.manifest_root,
            delivery=self.delivery,
            now=lambda: self.clock,
            provenance_store=self.provenance_store,
            implementer_seat=lambda project_key, issue_id: (FLOW_SEAT, 1),
        )

    def restart(self) -> None:
        """Close and reopen the durable database on the SAME file, then
        rebuild every collaborator that holds a database/rpc reference
        -- ``self.owner`` and every static fake (github/git/ci/linear/
        processes/projects) are untouched, exactly like a daemon restart
        never resets the desktop or the App Server binary."""

        path = self.root / "state.db"
        self.database.close()
        self.database = Database.open(path)
        self.events = EventStore(self.database)
        self.queue = QueueService(
            self.database, self.events, {PROJECT}, now=lambda: self.clock
        )
        self.provenance_store = RolePackageStore(self.database)
        self._rewire_durables()


@pytest.fixture
def owner() -> _ManagedOwner:
    double = _ManagedOwner()
    double.auto_admit_on_start()
    return double


@pytest.fixture
def flow(tmp_path: Path, owner: _ManagedOwner) -> Any:
    harness = OwnerOnlyProductionFlow(tmp_path, owner)
    try:
        yield harness
    finally:
        harness.close()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


async def _ready_channel(flow: OwnerOnlyProductionFlow) -> None:
    """Step 1 of every scenario: the legacy channel is proven ready
    through the real RPC-based ``ensure_thread`` (unrelated to the
    owner-only path), exactly like the existing acceptance test's own
    first step."""

    await flow.merger.ensure_thread(PROJECT)
    channel = flow.merger.read_channel(PROJECT)
    assert channel is not None and channel.state == "ready"
    assert (channel.thread_id, channel.generation) == (THREAD_ID, 1)


async def _emit(flow: OwnerOnlyProductionFlow, index: int) -> SimpleNamespace:
    issue_id = f"ENG-{index}"
    sha = f"{index:040x}"
    pr_number = 100 + index
    branch = flow.stage(issue_id, sha, pr_number=pr_number)
    emitted = await flow.emitter.emit(
        PROJECT, issue_id, verification=(("uv run pytest -q", "1 passed"),)
    )
    flow.clock = flow.clock + timedelta(seconds=1)
    return SimpleNamespace(
        issue_id=issue_id,
        sha=sha,
        pr_number=pr_number,
        branch=branch,
        event=emitted.event,
        delivery=emitted.delivery,
    )


async def _emit_many(
    flow: OwnerOnlyProductionFlow, count: int
) -> list[SimpleNamespace]:
    return [await _emit(flow, i) for i in range(1, count + 1)]


async def _settle(flow: OwnerOnlyProductionFlow, candidate: SimpleNamespace) -> None:
    # Re-establish this exact candidate's github/git fake state -- the
    # shared fakes only ever hold ONE candidate's worth of state, exactly
    # like every other candidate-by-candidate use of ``stage()`` in the
    # existing acceptance suite.
    flow.stage(candidate.issue_id, candidate.sha, pr_number=candidate.pr_number)
    outcome = await flow.submit(
        candidate.issue_id,
        candidate.event.event_id,
        candidate.sha,
        flow.verdict(candidate.sha, candidate.branch, candidate.pr_number),
    )
    assert outcome.kind == "merged"
    assert outcome.merge_sha == merge_sha_for(candidate.sha)


def _wake_row(database: Database, event_id: str) -> Any:
    return database.execute(
        "SELECT * FROM wake_deliveries WHERE project_key = ? AND event_id = ?",
        (PROJECT, event_id),
    ).fetchone()


def _wake_rows_ordered(database: Database) -> list[Any]:
    return database.execute(
        "SELECT event_id, state, attempts, admission_kind FROM wake_deliveries "
        "WHERE project_key = ? ORDER BY created_at ASC, event_id ASC",
        (PROJECT,),
    ).fetchall()


def _operator_decision_count(database: Database) -> int:
    return int(database.scalar("SELECT COUNT(*) FROM operator_decisions"))


def _retry_pending_reasons(database: Database) -> list[tuple[str, str]]:
    import json

    rows = database.execute(
        "SELECT correlation_id, payload_json FROM events "
        "WHERE event_type = 'wake_admission.retry_pending' ORDER BY sequence ASC"
    ).fetchall()
    out = []
    for row in rows:
        payload = json.loads(row["payload_json"])
        out.append((str(row["correlation_id"]), str(payload.get("reason"))))
    return out


def _channel_recovery_events(database: Database) -> list[dict[str, Any]]:
    import json

    rows = database.execute(
        "SELECT event_type, payload_json FROM events "
        "WHERE aggregate_type = 'merger_session' "
        "AND aggregate_id = ? ORDER BY sequence ASC",
        (f"merger_channel_recovery:{PROJECT}",),
    ).fetchall()
    out = []
    for row in rows:
        payload = json.loads(row["payload_json"])
        payload["_event_type"] = row["event_type"]
        out.append(payload)
    return out


def _admitted_kinds(database: Database) -> list[str]:
    import json

    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = 'wake_admission.admitted' "
        "ORDER BY sequence ASC"
    ).fetchall()
    return [str(json.loads(row["payload_json"]).get("kind")) for row in rows]


def _make_session(
    flow: OwnerOnlyProductionFlow, clock: _Clock, opener: Any
) -> MergerSession:
    return MergerSession(
        flow,
        (PROJECT,),
        events=flow.events,
        database=flow.database,
        now=clock,
        open_thread_in_desktop=opener,
        catchup_interval=1.0,
    )


async def _tick(session: MergerSession) -> None:
    await session.reopen_if_allowed()
    await session.reconcile("maintenance")


# ---------------------------------------------------------------------------
# 1. nine immutable candidates, one refresh, ordered drain, zero decisions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_nine_candidates_drain_after_one_refresh_with_zero_operator_decisions(
    flow: OwnerOnlyProductionFlow, owner: _ManagedOwner
) -> None:
    await _ready_channel(flow)

    candidates = await _emit_many(flow, 9)

    # -- every candidate refused owner_stale_entry at submit time, zero
    #    operator decisions, attempts incremented, receipts untouched.
    for candidate in candidates:
        assert candidate.delivery.delivered is False
        assert candidate.delivery.reason == OWNER_STALE_ENTRY
    assert _operator_decision_count(flow.database) == 0
    rows = _wake_rows_ordered(flow.database)
    assert [str(r["event_id"]) for r in rows] == [c.event.event_id for c in candidates]
    assert all(r["state"] == "pending" for r in rows)
    assert all(int(r["attempts"]) == 1 for r in rows)
    reasons = _retry_pending_reasons(flow.database)
    assert len(reasons) == 9
    assert all(reason == OWNER_STALE_ENTRY for _, reason in reasons)
    assert {corr for corr, _ in reasons} == {c.event.event_id for c in candidates}
    channel = flow.merger.read_channel(PROJECT)
    assert channel is not None and channel.last_delivery_failure_at is not None

    # -- catch-up: exactly one refresh, then a drain in created_at order,
    #    one start per event, settling each review before the next drains.
    clock = _Clock(flow.clock + timedelta(seconds=5))
    opener, opener_calls = _opener(owner)
    session = _make_session(flow, clock, opener)

    # ONE catch-up tick recovers the channel (one refresh) and releases
    # the oldest candidate in the same tick; settling each review then
    # releases the next one automatically (INFRA-221/INFRA-342 -- a
    # candidate queued behind an unsettled verdict resumes through the
    # real wake path the moment that verdict settles), with no further
    # explicit tick or retry call.
    clock.advance(2.0)
    await _tick(session)
    for index, candidate in enumerate(candidates, start=1):
        row = _wake_row(flow.database, candidate.event.event_id)
        assert row is not None
        assert row["state"] == "delivered", f"candidate {index} did not drain"
        assert row["admission_kind"] == "turn_item"
        assert len(owner.starts) == index
        await _settle(flow, candidate)

    assert opener_calls == [(THREAD_ID, "/repo/demo")]
    assert owner.refresh_calls == 1
    kinds = _admitted_kinds(flow.database)
    assert kinds == ["turn_item"] * 9
    assert _operator_decision_count(flow.database) == 0

    recovery_events = _channel_recovery_events(flow.database)
    recovered = [
        event
        for event in recovery_events
        if event["_event_type"] == CHANNEL_RECOVERY_ATTEMPTED_EVENT
        and event.get("outcome") == "recovered"
    ]
    assert len(recovered) == 1


# ---------------------------------------------------------------------------
# 2. restart between the refresh and the next delivery; a dropped start
#    response is reconciled on retry, never a second start.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_restart_and_dropped_start_response_never_duplicate_admission(
    flow: OwnerOnlyProductionFlow, owner: _ManagedOwner
) -> None:
    await _ready_channel(flow)
    candidates = await _emit_many(flow, 3)
    for candidate in candidates:
        assert candidate.delivery.reason == OWNER_STALE_ENTRY

    clock = _Clock(flow.clock + timedelta(seconds=5))
    opener, opener_calls = _opener(owner)
    session = _make_session(flow, clock, opener)

    # Tick 1: recovers (one refresh) and releases candidate 1 in the
    # same tick.
    clock.advance(2.0)
    await _tick(session)
    row1 = _wake_row(flow.database, candidates[0].event.event_id)
    assert row1["state"] == "delivered"
    assert len(owner.starts) == 1
    assert opener_calls == [(THREAD_ID, "/repo/demo")]

    # Restart between the refresh (already durable) and the next
    # [ordinary, cascaded] delivery: close/reopen the database, rebuild
    # every durable collaborator -- the durable channel-recovery journal
    # and the wake rows both survive on disk.
    flow.restart()

    # Settling candidate 1 on the RESTARTED flow releases candidate 2
    # automatically (INFRA-221/INFRA-342's release-on-settlement path) --
    # still exactly one start, no duplicate wake/event, no re-recovery.
    await _settle(flow, candidates[0])
    row2 = _wake_row(flow.database, candidates[1].event.event_id)
    assert row2["state"] == "delivered"
    assert row2["admission_kind"] == "turn_item"
    assert len(owner.starts) == 2  # no duplicate start for candidate 1
    assert opener_calls == [(THREAD_ID, "/repo/demo")]  # no re-recovery
    assert _wake_row(flow.database, candidates[0].event.event_id)["state"] in (
        "delivered",
        "completed",
    )

    # Dropped start response for candidate 3: settling candidate 2
    # cascades into candidate 3's own delivery attempt, where the
    # desktop accepts the turn but the response is lost. The wake stays
    # pending with its receipt retained; a later retry reconciles the
    # SAME turn with no second start.
    deferred: list[str] = []
    owner.on_start = lambda message: deferred.append(message)
    owner.start_raises = TimeoutError("desktop IPC timed out")

    await _settle(flow, candidates[1])
    row3 = _wake_row(flow.database, candidates[2].event.event_id)
    assert row3["state"] == "pending"
    assert row3["dispatch_key"] is not None
    assert len(owner.starts) == 3

    # The turn the owner actually started becomes visible.
    owner.on_start = None
    owner.start_raises = None
    assert deferred, "the dropped start must still have recorded its message"
    owner.admit_new_turn(deferred[0])

    # Nothing else settles for this project, so an explicit catch-up
    # tick is the retry that reconciles the same turn.
    session = _make_session(flow, clock, opener)
    clock.advance(2.0)
    await _tick(session)
    row3_again = _wake_row(flow.database, candidates[2].event.event_id)
    assert row3_again["state"] == "delivered"
    assert row3_again["admission_kind"] == "turn_item"
    assert len(owner.starts) == 3  # never a second start
    await _settle(flow, candidates[2])


# ---------------------------------------------------------------------------
# 3. an actually active or uncertain backend is never refreshed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_active_backend_never_refreshes_and_stays_pending(
    flow: OwnerOnlyProductionFlow, owner: _ManagedOwner
) -> None:
    await _ready_channel(flow)
    owner.set_runtime("active")
    owner.activity_active = True

    candidates = await _emit_many(flow, 9)
    for candidate in candidates:
        assert candidate.delivery.delivered is False
        assert candidate.delivery.reason == "task_active"

    clock = _Clock(flow.clock + timedelta(seconds=5))
    opener, opener_calls = _opener(owner)
    session = _make_session(flow, clock, opener)

    clock.advance(2.0)
    await _tick(session)

    assert opener_calls == []
    assert owner.refresh_calls == 0
    assert owner.starts == []
    rows = _wake_rows_ordered(flow.database)
    assert len(rows) == 9
    assert all(r["state"] == "pending" for r in rows)
    reasons = {reason for _, reason in _retry_pending_reasons(flow.database)}
    assert reasons == {"task_active"}
    assert _operator_decision_count(flow.database) == 0


@pytest.mark.asyncio
async def test_uncertain_backend_never_refreshes_and_stays_pending(
    flow: OwnerOnlyProductionFlow, owner: _ManagedOwner
) -> None:
    await _ready_channel(flow)
    owner.transcript_unreadable = True
    owner.activity_active = None

    candidates = await _emit_many(flow, 9)
    for candidate in candidates:
        assert candidate.delivery.delivered is False
        assert candidate.delivery.reason == OWNER_UNREADABLE

    clock = _Clock(flow.clock + timedelta(seconds=5))
    opener, opener_calls = _opener(owner)
    session = _make_session(flow, clock, opener)

    clock.advance(2.0)
    await _tick(session)

    # Recovery IS attempted (the streak reason matches), but the
    # inactivity proof itself refuses "uncertain" before ever calling
    # the opener.
    assert opener_calls == []
    assert owner.refresh_calls == 0
    assert owner.starts == []
    rows = _wake_rows_ordered(flow.database)
    assert len(rows) == 9
    assert all(r["state"] == "pending" for r in rows)
    reasons = {reason for _, reason in _retry_pending_reasons(flow.database)}
    assert reasons == {OWNER_UNREADABLE}
    assert _operator_decision_count(flow.database) == 0
    recovery_events = _channel_recovery_events(flow.database)
    assert all(event.get("outcome") != "recovered" for event in recovery_events)


# ---------------------------------------------------------------------------
# 4. refresh never succeeds -> attempts climb to the cap, one escalation;
#    a later successful refresh drains without a restart.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_owner_refresh_never_succeeds_escalates_once_then_recovers(
    flow: OwnerOnlyProductionFlow, owner: _ManagedOwner
) -> None:
    await _ready_channel(flow)
    candidates = await _emit_many(flow, 1)
    assert candidates[0].delivery.reason == OWNER_STALE_ENTRY

    clock = _Clock(flow.clock + timedelta(seconds=5))
    # The opener runs but never clears the stale entry -- recovery keeps
    # failing after every refresh attempt.
    opener, opener_calls = _opener(owner, clears=False)
    session = _make_session(flow, clock, opener)

    # Backoff schedule: 60 * 2**(n-1) between attempt n and n+1, capped
    # at attempt 5 (the escalation).
    deltas = [1.0, 61.0, 121.0, 241.0, 481.0]
    for delta in deltas:
        clock.advance(delta)
        await _tick(session)

    assert len(opener_calls) == 5
    row = _wake_row(flow.database, candidates[0].event.event_id)
    assert row["state"] == "pending"  # queue intact throughout
    assert int(row["attempts"]) == 1  # never delivered, so never re-attempted

    recovery_events = _channel_recovery_events(flow.database)
    attempted = [
        e
        for e in recovery_events
        if e["_event_type"] == CHANNEL_RECOVERY_ATTEMPTED_EVENT
    ]
    escalated = [
        e
        for e in recovery_events
        if e["_event_type"] == CHANNEL_RECOVERY_ESCALATED_EVENT
    ]
    assert [e["attempt"] for e in attempted] == [1, 2, 3, 4, 5]
    assert all(
        e["outcome"] == "refused" and e["reason"] == OWNER_STALE_ENTRY
        for e in attempted
    )
    assert len(escalated) == 1
    assert escalated[0]["attempt"] == 5

    # A later refresh succeeds: the very next attempt (well past the
    # capped backoff) clears the entry and drains without a restart.
    owner_clears_now, more_calls = _opener(owner, clears=True)
    session2 = MergerSession(
        flow,
        (PROJECT,),
        events=flow.events,
        database=flow.database,
        now=clock,
        open_thread_in_desktop=owner_clears_now,
        catchup_interval=1.0,
    )
    clock.advance(3700.0)  # past the 1h cap
    await _tick(session2)

    assert more_calls == [(THREAD_ID, "/repo/demo")]
    row_after = _wake_row(flow.database, candidates[0].event.event_id)
    assert row_after["state"] == "delivered"
    assert row_after["admission_kind"] == "turn_item"
    recovered = [
        e
        for e in _channel_recovery_events(flow.database)
        if e["_event_type"] == CHANNEL_RECOVERY_ATTEMPTED_EVENT
        and e["outcome"] == "recovered"
    ]
    assert len(recovered) == 1


# ---------------------------------------------------------------------------
# 5. an unrelated Builder response-watchdog decision never pauses this
#    inbox.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_unrelated_watchdog_decision_does_not_affect_merger_inbox(
    flow: OwnerOnlyProductionFlow, owner: _ManagedOwner
) -> None:
    await _ready_channel(flow)
    candidates = await _emit_many(flow, 2)
    assert all(c.delivery.reason == OWNER_STALE_ENTRY for c in candidates)

    decisions = OperatorDecisions(flow.database)
    watchdog_request = DecisionRequest(
        issue_id=candidates[0].issue_id,
        project_key=PROJECT,
        cell_id="cell-1",
        session_id="11111111-1111-4111-8111-111111111111",
        requesting_role="response_watchdog",
        question="Lead session has not acknowledged a delivered message.",
        authority_reason=(
            "the response watchdog only ever acts automatically on a "
            "positively classified provider usage-limit rendering"
        ),
        facts=("event_id=evt-watchdog",),
        options=(
            DecisionOption(label="Approve", tradeoffs="re-inspect once more"),
            DecisionOption(label="Reject", tradeoffs="stays for the operator"),
        ),
        recommendation="An operator should inspect the live session's pane.",
        delay_impact="the message stays undelivered until this is resolved",
        paused_scope="cell:cell-1",
        category="response_watchdog_uncertain",
        request_key="response_watchdog:evt-watchdog",
    )
    decision, created = decisions.raise_request(watchdog_request)
    assert created is True
    assert decision.status == "pending"

    blocking = pending_coordinator_action(
        flow.database,
        project_key=PROJECT,
        issue_id=candidates[0].issue_id,
        requesting_role="merger",
        work_ref=candidates[0].event.event_id,
    )
    assert blocking is None

    clock = _Clock(flow.clock + timedelta(seconds=5))
    opener, opener_calls = _opener(owner)
    session = _make_session(flow, clock, opener)

    clock.advance(2.0)
    await _tick(session)
    row1 = _wake_row(flow.database, candidates[0].event.event_id)
    assert row1["state"] == "delivered"
    # Settling candidate 1 releases candidate 2 automatically -- no
    # second explicit tick needed.
    await _settle(flow, candidates[0])
    row2 = _wake_row(flow.database, candidates[1].event.event_id)
    assert row2["state"] == "delivered"
    await _settle(flow, candidates[1])

    assert opener_calls == [(THREAD_ID, "/repo/demo")]
    still_pending = flow.database.execute(
        "SELECT status FROM operator_decisions WHERE decision_id = ?",
        (decision.decision_id,),
    ).fetchone()
    assert still_pending is not None
    assert str(still_pending["status"]) == "pending"
    # Only the watchdog's own row exists in operator_decisions -- the
    # Merger inbox itself never filed one.
    assert _operator_decision_count(flow.database) == 1
