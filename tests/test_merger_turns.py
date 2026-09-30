"""Verify Merger turn handling outside the full acceptance flow."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.circleci import CiCheck
from hermes_orchestrator.codex_merger import (
    MERGER_GRAPH_BLOCKED_EVENT,
    MERGER_RELEASE_HELD_PROJECT_PAUSED_EVENT,
    ChannelRecoveryRefused,
    CodexMerger,
)
from hermes_orchestrator.codex_rpc import RpcNotification
from hermes_orchestrator.config import ProjectConfig
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import IssueState
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.git import GitVerifier, SubprocessGitRunner
from hermes_orchestrator.github import MergeEffectJournal
from hermes_orchestrator.graph_lifecycle import bind_node
from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox
from hermes_orchestrator.manifests import (
    MANIFEST_VERSION,
    CandidateManifest,
    WakeEvent,
    read_manifest_snapshot,
    wake_event_for,
    write_manifest,
)
from hermes_orchestrator.merge import IntegrationMerge
from hermes_orchestrator.merge_flow import (
    CIRCLECI_KEYCHAIN_SERVICE,
    GITHUB_KEYCHAIN_SERVICE,
    DeferredCollaborator,
)
from hermes_orchestrator.merger_turns import (
    ADVANCE_CORRECTIONS_RETURNED,
    ADVANCE_EVIDENCE_RECORDED,
    MERGE_WINDOW_WAITING,
    MERGE_WINDOW_WAITING_EVENT,
    MERGER_RELEASE_HELD_EVENT,
    CodexThreadReports,
    MergerTurnService,
    ReleaseOutcome,
    ReleaseSkipped,
    SelfReviewSubmissionRejected,
    SubmissionRejected,
    _settlement_ready_verdict_json,
)
from hermes_orchestrator.project_work_graph import (
    WorkGraphStore,
    issue_node_id,
    roadmap_node_id,
)
from hermes_orchestrator.qa import QaRouter
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.residual_completion import ResidualDecision
from hermes_orchestrator.residual_dispositions import (
    FollowUpSpec,
    ResidualDispositionStore,
    scope_transfer_event_id,
)
from hermes_orchestrator.review_custody import ReviewCustodyActive
from hermes_orchestrator.review_intake import AdmittedCandidate
from hermes_orchestrator.reviews import (
    REVIEW_SOURCE,
    AdvanceEvidenceConflict,
    ReviewService,
    ReworkSettlementBlocked,
    VerdictRecoveryRefused,
)
from hermes_orchestrator.settlement import (
    REVOKED_FOR_REWORK,
    MergeSettlements,
    SettlementConflict,
)
from hermes_orchestrator.system_winddown import (
    advance_wind_down,
    complete_resume,
    request_resume,
    request_wind_down,
)
from hermes_orchestrator.verdicts import (
    IDLE_TERMINAL_REPORT,
    VerdictBinding,
    VerdictError,
    parse_verdict,
)
from hermes_orchestrator.worktrees import (
    CleanupBlocked,
    WorktreeLeaseInput,
    WorktreeLeases,
)
from tests.integration.test_fable_ready_acceptance import (
    BASE,
    FLOW_SEAT,
    NOW,
    POST_DISPATCH_CREATED_AT,
    REPOSITORY,
    SHA_A,
    SHA_B,
    SHA_C,
    ProductionShapedFlow,
    merge_sha_for,
)
from tests.pull_request_ownership_fixtures import every_pull_request_harness_opened
from tests.test_codex_merger import FakeRpc, _Clock
from tests.test_merge import open_pull, open_summary
from tests.test_project_work_graph import seed_issue


class ScriptedRpc:
    """Distinct canned responses per method, for the paginated report read."""

    def __init__(self, results: dict[str, Any]) -> None:
        self.results = results
        self.calls: list[tuple[str, dict[str, Any] | None]] = []

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        self.calls.append((method, params))
        if method not in self.results:
            raise AssertionError(f"unexpected method {method!r}")
        return self.results[method]


class _AdmittingRpc:
    """Wraps ``ProductionShapedFlow``'s own bounded queue/start double
    (``_FlowQueueRpc``) with the admission-proof surface INFRA-303 Gap 2
    added (``thread/turns/list`` / ``thread/items/list``) -- a surface
    that double predates and answers with a bare ``{}`` for, which the
    admission probe must never read as "cannot tell" (fail-closed
    toward "active"/"unverifiable"). Every other method, including the
    existing ``thread/queue/list`` synthesis from the last queued
    message, delegates unchanged.

    Reads ``flow.delivery._owner_start`` at REQUEST time (never at
    construction): by the time the admission probe queries turn
    history, the currently-wired owner probe has already appended its
    call, so this reports a thread whose newest turn already carries
    that exact envelope as a ``userMessage`` -- exactly what a real
    owner-started turn would leave behind. With no owner probe wired,
    or one that has not started anything yet, the thread is reported
    idle and turn-history-empty, matching a genuinely fresh thread.
    """

    def __init__(self, flow: Any) -> None:
        self._flow = flow

    async def start(self) -> None:
        await self._flow.queue_rpc.start()

    async def request(
        self, method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        owner = self._flow.delivery._owner_start
        # Prefer a double's own ``admitted`` list (populated only for a
        # start it reports as genuinely successful); fall back to
        # ``starts`` for the doubles that always succeed and never
        # needed the distinction.
        starts = getattr(owner, "admitted", None)
        if starts is None:
            starts = getattr(owner, "starts", None)
        if method == "thread/turns/list":
            if starts:
                return {
                    "data": [
                        {
                            "id": "turn-1",
                            "status": "completed",
                            "createdAt": POST_DISPATCH_CREATED_AT,
                        }
                    ]
                }
            return {"data": []}
        if method == "thread/items/list":
            if starts:
                _, message = starts[-1]
                item = {
                    "type": "userMessage",
                    "text": message,
                    "id": "item-1",
                    "createdAt": POST_DISPATCH_CREATED_AT,
                }
                return {"data": [{"item": item}]}
            return {"data": []}
        return await self._flow.queue_rpc.request(method, params, timeout)

    async def close(self) -> None:
        await self._flow.queue_rpc.close()


@pytest.fixture
def flow(tmp_path: Path) -> Any:
    harness = ProductionShapedFlow(tmp_path)
    # INFRA-303 Gap 2: ``_FlowQueueRpc`` (tests/integration/
    # test_fable_ready_acceptance.py) predates the admission-proof
    # surface and answers unknown methods with a bare ``{}`` -- which
    # the activity check and admission probe must never mistake for
    # real turn history. Wrap it so those methods answer with a
    # well-formed, correctly-idle shape instead of weakening the
    # production code to tolerate a malformed one.
    harness.delivery._rpc_factory = lambda: _AdmittingRpc(harness)
    # Keep the bounded owner-start admission probe fast and real-wall-
    # clock-free for the (many) scenarios in this file that deliberately
    # exercise "nothing ever landed" -- a real ``asyncio.sleep`` here
    # would otherwise cost the full default 15s window per such case.
    harness.delivery._admission_wait_seconds = 2.0
    harness.delivery._admission_poll_seconds = 1.0

    async def _no_sleep(seconds: float) -> None:
        return None

    harness.delivery._sleep = _no_sleep
    try:
        yield harness
    finally:
        harness.close()


@pytest.mark.asyncio
async def test_thread_reports_read_the_last_agent_message_only() -> None:
    # INFRA-187: ``latest_report`` must never ask ``thread/read`` for full
    # turn history (that is exactly what produced the 1.3 MB / 189-turn
    # oversized-line failure on the live Merger thread) -- it reads
    # metadata only, then pages the newest turn and its items.
    rpc = ScriptedRpc(
        {
            "thread/read": {"thread": {"id": "thr"}},
            "thread/turns/list": {
                "data": [
                    {"id": "turn-2", "status": "completed", "items": []},
                ]
            },
            "thread/items/list": {
                "data": [
                    {
                        "turnId": "turn-2",
                        "item": {"type": "agentMessage", "text": "  final  "},
                    },
                    {
                        "turnId": "turn-2",
                        "item": {"type": "commandExecution", "text": "ignored"},
                    },
                ],
                "nextCursor": None,
            },
        }
    )
    assert await CodexThreadReports(rpc).latest_report("thr") == "  final  "
    assert rpc.calls == [
        ("thread/read", {"threadId": "thr", "includeTurns": False}),
        (
            "thread/turns/list",
            {"threadId": "thr", "limit": 1, "sortDirection": "desc"},
        ),
        ("thread/items/list", {"threadId": "thr", "turnId": "turn-2"}),
    ]
    # Never the deprecated full-history hydration.
    assert all(
        not (method == "thread/read" and params and params.get("includeTurns"))
        for method, params in rpc.calls
    )


@pytest.mark.asyncio
async def test_thread_reports_never_request_full_history_even_when_oversized() -> None:
    """A scripted RPC whose ``thread/read`` would exceed the oversized-line
    bound if ``includeTurns`` were ever True is never asked for turns that
    way -- proving the paginated path is the only one exercised."""

    class _RefusingFullHistoryRpc:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any] | None]] = []

        async def request(
            self, method: str, params: dict[str, Any] | None, timeout: float
        ) -> dict[str, Any]:
            self.calls.append((method, params))
            if method == "thread/read":
                assert params is not None
                if params.get("includeTurns"):
                    raise AssertionError(
                        "oversized JSONL line: full-history hydration requested"
                    )
                return {"thread": {"id": "thr"}}
            if method == "thread/turns/list":
                return {"data": [{"id": "turn-1", "status": "completed"}]}
            if method == "thread/items/list":
                return {
                    "data": [
                        {
                            "turnId": "turn-1",
                            "item": {"type": "agentMessage", "text": "ok"},
                        }
                    ],
                    "nextCursor": None,
                }
            raise AssertionError(f"unexpected method {method!r}")

    rpc = _RefusingFullHistoryRpc()
    assert await CodexThreadReports(rpc).latest_report("thr") == "ok"
    assert ("thread/read", {"threadId": "thr", "includeTurns": True}) not in rpc.calls


@pytest.mark.asyncio
async def test_thread_reports_page_items_until_the_last_agent_message() -> None:
    """A multi-page ``thread/items/list`` response is fully collected
    before the last ``agentMessage`` in the turn is chosen."""

    rpc = ScriptedRpc({"thread/read": {"thread": {"id": "thr"}}})
    pages = [
        {
            "data": [
                {
                    "turnId": "turn-9",
                    "item": {"type": "agentMessage", "text": "page one"},
                }
            ],
            "nextCursor": "cursor-2",
        },
        {
            "data": [
                {
                    "turnId": "turn-9",
                    "item": {"type": "agentMessage", "text": "  page two  "},
                }
            ],
            "nextCursor": None,
        },
    ]

    async def request(
        method: str, params: dict[str, Any] | None, timeout: float
    ) -> dict[str, Any]:
        rpc.calls.append((method, params))
        if method == "thread/read":
            return rpc.results["thread/read"]
        if method == "thread/turns/list":
            return {"data": [{"id": "turn-9", "status": "completed"}]}
        if method == "thread/items/list":
            return pages.pop(0)
        raise AssertionError(f"unexpected method {method!r}")

    rpc.request = request  # type: ignore[method-assign]
    assert await CodexThreadReports(rpc).latest_report("thr") == "  page two  "
    item_list_calls = [call for call in rpc.calls if call[0] == "thread/items/list"]
    assert item_list_calls == [
        ("thread/items/list", {"threadId": "thr", "turnId": "turn-9"}),
        (
            "thread/items/list",
            {"threadId": "thr", "turnId": "turn-9", "cursor": "cursor-2"},
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "results",
    [
        {"thread/read": {}},
        {"thread/read": {"thread": {"id": "thr"}}, "thread/turns/list": {"data": []}},
        {
            "thread/read": {"thread": {"id": "thr"}},
            "thread/turns/list": {
                "data": [{"id": "turn-1", "status": "inProgress"}]
            },
        },
        {
            "thread/read": {"thread": {"id": "thr"}},
            "thread/turns/list": {
                "data": [{"id": "turn-1", "status": "completed"}]
            },
            "thread/items/list": {
                "data": [
                    {
                        "turnId": "turn-1",
                        "item": {"type": "userMessage", "text": "x"},
                    }
                ],
                "nextCursor": None,
            },
        },
        {
            "thread/read": {"thread": {"id": "thr"}},
            "thread/turns/list": {
                "data": [{"id": "turn-1", "status": "completed"}]
            },
            "thread/items/list": {
                "data": [
                    {
                        "turnId": "turn-1",
                        "item": {"type": "agentMessage", "text": "   "},
                    }
                ],
                "nextCursor": None,
            },
        },
    ],
)
async def test_thread_reports_without_a_completed_agent_message_are_none(
    results: dict[str, Any],
) -> None:
    assert await CodexThreadReports(ScriptedRpc(results)).latest_report("thr") is None


@pytest.mark.asyncio
async def test_turn_requires_a_ready_channel(flow: ProductionShapedFlow) -> None:
    outcome = await flow.turns.handle_turn("demo")
    assert outcome.kind == "channel_unavailable"
    with pytest.raises(ValueError, match="unknown project"):
        await flow.turns.handle_turn("nope")


@pytest.mark.asyncio
async def test_notifications_route_only_known_thread_turns(
    flow: ProductionShapedFlow,
) -> None:
    await flow.merger.ensure_thread("demo")
    ignored = await flow.turns.on_notification(RpcNotification("item/completed", {}))
    assert ignored is None
    assert (
        await flow.turns.on_notification(
            RpcNotification("turn/completed", {"threadId": "thr_other"})
        )
        is None
    )
    routed = await flow.turns.on_notification(
        RpcNotification("turn/completed", {"threadId": "thr_legacy"})
    )
    assert routed is not None and routed.kind == "no_outstanding_wake"


@pytest.mark.asyncio
async def test_full_window_keeps_the_approved_wake_waiting_and_redrives_it(
    flow: ProductionShapedFlow,
) -> None:
    """An approval that meets a full merge window is a WAIT, not a verdict:
    the wake stays 'delivered', the verdict 'submitted', nothing merges, and
    the ordinary re-drive (``handle_turn``) merges it once the committed
    ledger has room -- with no fresh event and no resubmission. It used to
    go terminal ('deferred' wake, 'settled' verdict, no review row and no
    settlement row), which no periodic reader selects."""

    await flow.merger.ensure_thread("demo")
    for issue, sha, number in (("ENG-9", SHA_A, 14), ("ENG-11", SHA_B, 16)):
        branch = flow.stage(issue, sha, pr_number=number)
        emitted = await flow.emitter.emit(
            "demo", issue, verification=(("t", "ok"),)
        )
        settled = await flow.turns.submit_review(
            "demo",
            **_submission(
                emitted.event.event_id, issue, sha,
                flow.verdict(sha, branch, number),
            ),
        )
        assert settled.kind == "merged"
    assert len(flow.window.unresolved_items("demo")) == 2

    branch = flow.stage("ENG-12", SHA_C, pr_number=17)
    emitted = await flow.emitter.emit("demo", "ENG-12", verification=(("t", "ok"),))
    waiting = await flow.turns.submit_review(
        "demo",
        **_submission(
            emitted.event.event_id, "ENG-12", SHA_C, flow.verdict(SHA_C, branch, 17)
        ),
    )
    assert waiting.kind == MERGE_WINDOW_WAITING
    assert "no resubmission is needed" in waiting.reason
    assert len(flow.github.merge_calls) == 2

    def durable() -> tuple[str, str]:
        wake = flow.database.execute(
            "SELECT state FROM wake_deliveries WHERE event_id = ?",
            (emitted.event.event_id,),
        ).fetchone()
        verdict = flow.database.execute(
            "SELECT state FROM submitted_verdicts WHERE event_id = ?",
            (emitted.event.event_id,),
        ).fetchone()
        return str(wake["state"]), str(verdict["state"])

    assert durable() == ("delivered", "submitted")
    assert flow.turns.outstanding_wake("demo") == (emitted.event, "delivered")

    def waits() -> int:
        return int(
            flow.database.execute(
                "SELECT COUNT(*) FROM events WHERE event_type = ?",
                (MERGE_WINDOW_WAITING_EVENT,),
            ).fetchone()[0]
        )

    assert waits() == 1

    # Still full: both re-drive entries are harmless no-ops.
    assert (await flow.turns.handle_turn("demo")).kind == MERGE_WINDOW_WAITING
    assert await flow.turns.resume_graph_blocked_settlements(("demo",)) == ()
    assert durable() == ("delivered", "submitted")
    assert len(flow.github.merge_calls) == 2
    assert waits() == 1

    # The CI settlement tick's own read resolves one prior merge ...
    flow.clock = flow.clock.replace(minute=30)
    flow.ci.results[merge_sha_for(SHA_A)] = CiCheck(outcome="success", reason="ok")
    flow.window.reconcile_at_intake("demo")
    assert flow.window.has_capacity("demo")

    # ... and the NEXT periodic pass merges the waiting candidate: the same
    # event, the same persisted verdict.
    (merged,) = await flow.turns.resume_graph_blocked_settlements(("demo",))
    assert merged.kind == "merged"
    assert merged.event_id == emitted.event.event_id
    assert durable() == ("completed", "settled")
    assert [c["expected_head_sha"] for c in flow.github.merge_calls] == [
        SHA_A, SHA_B, SHA_C,
    ]
    assert [item.merge_sha for item in flow.window.unresolved_items("demo")] == [
        merge_sha_for(SHA_B),
        merge_sha_for(SHA_C),
    ]
    assert await flow.turns.resume_graph_blocked_settlements(("demo",)) == ()
    assert len(flow.github.merge_calls) == 3
    # Every settlement above came from a persisted submission; the thread
    # was never pulled as a verdict source.
    assert "thread/read" not in flow.rpc.methods


@pytest.mark.asyncio
async def test_raised_cap_keeps_merging_past_the_old_hard_coded_window(
    tmp_path: Path,
) -> None:
    """INFRA-508: ``max_unresolved_ci_merges`` used to be a hard-coded
    ``Literal[2]``, so a third merge whose predecessors' CI had not yet
    resolved always went ``MERGE_WINDOW_WAITING`` (see the test directly
    above). With the cap raised -- exactly what an operator now sets in
    ``config/policies.yaml`` -- a fourth approved verdict, on top of
    three still-unresolved merges, still merges immediately through the
    SAME production entry point (``MergerTurnService.submit_review``,
    gated by ``CiWindow.has_capacity``)."""

    flow = ProductionShapedFlow(tmp_path, max_unresolved=8)
    try:
        await flow.merger.ensure_thread("demo")
        candidates = (
            ("ENG-9", SHA_A, 14),
            ("ENG-11", SHA_B, 16),
            ("ENG-12", SHA_C, 17),
            ("ENG-13", "d4" * 20, 18),
        )
        for issue, sha, number in candidates:
            branch = flow.stage(issue, sha, pr_number=number)
            emitted = await flow.emitter.emit(
                "demo", issue, verification=(("t", "ok"),)
            )
            settled = await flow.turns.submit_review(
                "demo",
                **_submission(
                    emitted.event.event_id, issue, sha,
                    flow.verdict(sha, branch, number),
                ),
            )
            # Every prior merge's CI is still unresolved (the fake CI
            # status port never reports success in this test) -- exactly
            # the "3+ merges of unresolved CI" the cap must tolerate.
            assert settled.kind == "merged", (issue, settled.kind, settled.reason)
        assert len(flow.window.unresolved_items("demo")) == len(candidates)
        assert flow.window.has_capacity("demo")
        assert len(flow.github.merge_calls) == len(candidates)
    finally:
        flow.close()


@pytest.mark.asyncio
async def test_completed_report_without_submission_is_non_settling(
    flow: ProductionShapedFlow,
) -> None:
    # Sol a9cc6d5f required test 1: a completed thread report with no
    # submitted_verdicts row does not settle and does not consume the
    # wake — even a fully mergeable report is never pulled as a verdict.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    flow.report(flow.verdict(SHA_A, branch, 14))

    outcome = await flow.turns.handle_turn("demo")

    assert outcome.kind == "awaiting_submission"
    assert outcome.event_id == emitted.event.event_id
    assert flow.turns.outstanding_wake("demo") == (emitted.event, "delivered")
    assert _submitted_rows(flow) == []
    assert flow.github.merge_calls == []
    assert "thread/read" not in flow.rpc.methods

    # INFRA-223 recurrence: the turn-completed NOTIFICATION path (unlike
    # a direct handle_turn call with no notification) can prove the turn
    # itself has ended, from the notification alone — never from the
    # thread report above, which stays completely unread. With no
    # submitted verdict for the exact outstanding wake, this durably
    # marks it 'stalled' and releases it, instead of staying an
    # observation the daemon holds the App Server open over forever.
    routed = await flow.turns.on_notification(
        RpcNotification("turn/completed", {"threadId": "thr_legacy"})
    )
    assert routed is not None and routed.kind == "stalled"
    assert routed.event_id == emitted.event.event_id
    assert flow.turns.outstanding_wake("demo") is None
    assert flow.database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = ?",
        (emitted.event.event_id,),
    ) == "stalled"
    assert _submitted_rows(flow) == []
    assert flow.github.merge_calls == []
    assert "thread/read" not in flow.rpc.methods


@pytest.mark.asyncio
async def test_turn_completed_without_verdict_marks_wake_stalled_and_releases_helper(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-223 recurrence: a Sol turn that completes with no structured
    # verdict (``submit_review`` never called) must not leave its wake
    # 'delivered' forever, holding the bounded helper attached to an
    # idle task. This proves the CAS + journaled event + outcome half of
    # that fix; MergerSession's release of the App Server itself is
    # proven separately in tests/test_merger_session.py.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    flow.report(flow.verdict(SHA_A, branch, 14))
    existing = flow.events.list_after(0)
    baseline = existing[-1].sequence if existing else 0

    outcome = await flow.turns.on_notification(
        RpcNotification("turn/completed", {"threadId": "thr_legacy"})
    )

    assert outcome is not None
    assert outcome.kind == "stalled"
    assert outcome.event_id == emitted.event.event_id
    assert outcome.issue_id == "ENG-9"
    row = flow.database.execute(
        "SELECT state, thread_id, generation FROM wake_deliveries "
        "WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()
    assert (row["state"], row["thread_id"], row["generation"]) == (
        "stalled",
        "thr_legacy",
        1,
    )
    journaled = [
        record
        for record in flow.events.list_after(baseline)
        if record.event_type == "merger.turn_stalled"
    ]
    assert len(journaled) == 1
    payload = journaled[0].payload
    assert payload["project_key"] == "demo"
    assert payload["issue_id"] == "ENG-9"
    assert payload["thread_id"] == "thr_legacy"
    assert payload["reason"] == "turn completed without a structured verdict"
    assert "retry_hint" in payload
    # Never a verdict: no review, no submitted_verdicts row, and the
    # thread was never even read.
    assert _submitted_rows(flow) == []
    assert _review_count(flow) == 0
    assert "thread/read" not in flow.rpc.methods


@pytest.mark.asyncio
async def test_stalled_wake_is_not_outstanding(flow: ProductionShapedFlow) -> None:
    # A 'stalled' wake must never surface as outstanding again — the
    # scan MergerSession.review_active relies on is limited to exactly
    # 'admitted'/'delivered', by construction, and this pins it.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    flow.report(flow.verdict(SHA_A, branch, 14))

    outcome = await flow.turns.on_notification(
        RpcNotification("turn/completed", {"threadId": "thr_legacy"})
    )

    assert outcome is not None and outcome.kind == "stalled"
    assert flow.turns.outstanding_wake("demo") is None
    assert flow.turns.has_pending_submission("demo") is False
    assert flow.turns.stalled_wakes("demo") == (emitted.event,)


@pytest.mark.asyncio
async def test_active_turn_is_never_marked_stalled(
    flow: ProductionShapedFlow,
) -> None:
    # A wake whose turn is still active must never be stalled: neither a
    # turn-started notification, nor a completed/interrupted notification
    # for a DIFFERENT thread or generation, decides "no longer active"
    # for THIS wake.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    flow.report(flow.verdict(SHA_A, branch, 14))

    # An unrelated method name is not a turn-ended signal at all.
    started = await flow.turns.on_notification(
        RpcNotification("turn/started", {"threadId": "thr_legacy"})
    )
    assert started is None
    assert flow.turns.outstanding_wake("demo") == (emitted.event, "delivered")

    # A completed/interrupted notification for a DIFFERENT thread never
    # matches this project's channel and is routed nowhere.
    elsewhere = await flow.turns.on_notification(
        RpcNotification("turn/completed", {"threadId": "thr_someone_else"})
    )
    assert elsewhere is None
    assert flow.turns.outstanding_wake("demo") == (emitted.event, "delivered")

    # A completed/interrupted notification for the RIGHT thread but a
    # generation the wake was never bound to (a stale binding) must
    # leave this exact wake untouched — its own recorded binding never
    # matches, so it is not the "exact outstanding wake of that
    # thread/generation" this notification names.
    assert (
        flow.turns._wake_binding_matches(
            "demo",
            emitted.event.event_id,
            state="delivered",
            thread_id="thr_legacy",
            generation=99,
        )
        is False
    )
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET generation = 99 "
            "WHERE project_key = 'demo' AND thread_id = 'thr_legacy'"
        )
    stale_generation = await flow.turns.on_notification(
        RpcNotification("turn/completed", {"threadId": "thr_legacy"})
    )
    assert stale_generation is not None
    assert stale_generation.kind == "awaiting_submission"
    row = flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()
    assert str(row["state"]) == "delivered"


@pytest.mark.asyncio
async def test_requeue_stalled_wake_cas_is_exactly_once_and_refuses_non_stalled(
    flow: ProductionShapedFlow,
) -> None:
    # Pins the durable CAS half of retry_stalled_wake in isolation, via
    # the private helper it is built on -- no delivery adapter involved.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    flow.report(flow.verdict(SHA_A, branch, 14))

    # A non-stalled wake (still 'delivered') refuses.
    assert flow.turns._requeue_stalled_wake("demo", emitted.event.event_id) is None

    outcome = await flow.turns.on_notification(
        RpcNotification("turn/completed", {"threadId": "thr_legacy"})
    )
    assert outcome is not None and outcome.kind == "stalled"
    existing = flow.events.list_after(0)
    baseline = existing[-1].sequence if existing else 0

    retried = flow.turns._requeue_stalled_wake("demo", emitted.event.event_id)

    assert retried == emitted.event
    row = flow.database.execute(
        "SELECT state, claim_token, claim_expires_at FROM wake_deliveries "
        "WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()
    assert (row["state"], row["claim_token"], row["claim_expires_at"]) == (
        "pending",
        None,
        None,
    )
    journaled = [
        record
        for record in flow.events.list_after(baseline)
        if record.event_type == "merger.turn_retry_requested"
    ]
    assert len(journaled) == 1
    assert journaled[0].payload["project_key"] == "demo"
    assert journaled[0].payload["issue_id"] == "ENG-9"

    # Refuses a second retry of the same, now-'pending', row.
    assert flow.turns._requeue_stalled_wake("demo", emitted.event.event_id) is None
    # And a wake that was never stalled at all.
    assert flow.turns._requeue_stalled_wake("demo", "no-such-event") is None


@pytest.mark.asyncio
async def test_retry_stalled_wake_redelivers_through_the_production_entry_point(
    flow: ProductionShapedFlow,
) -> None:
    # Sol correction 538f1b4e: the supported live retry must actually
    # re-deliver the exact wake through the existing queue path -- this
    # exercises retry_stalled_wake end to end, through the SAME delivery
    # adapter (flow.delivery / flow.processes) release_next_candidate
    # uses, not merely a state reset.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    assert emitted.delivery.delivered is True
    flow.report(flow.verdict(SHA_A, branch, 14))

    outcome = await flow.turns.on_notification(
        RpcNotification("turn/completed", {"threadId": "thr_legacy"})
    )
    assert outcome is not None and outcome.kind == "stalled"
    assert _wake_states(flow)[emitted.event.event_id] == "stalled"
    assert flow.processes.messages() == [emitted.event.render(1)]
    existing = flow.events.list_after(0)
    baseline = existing[-1].sequence if existing else 0

    result = await flow.turns.retry_stalled_wake("demo", emitted.event.event_id)

    assert result.event_id == emitted.event.event_id
    assert result.issue_id == "ENG-9"
    assert result.retried is True
    assert result.delivered is True
    # INFRA-303 Gap 2: the durable dispatch receipt from the original
    # delivery still names this exact thread/generation/input, and the
    # downstream queue still proves it landed -- so the retry reconciles
    # from that receipt instead of re-invoking, exactly as
    # ``deliver_ci_repair``'s own receipt-before-invoke precedent
    # requires. The envelope appears exactly ONCE, never a duplicate
    # send for the same input.
    assert result.reason == "reconciled_admitted"
    assert flow.processes.messages() == [emitted.event.render(1)]
    assert _wake_states(flow)[emitted.event.event_id] == "delivered"
    assert flow.turns.outstanding_wake("demo") == (emitted.event, "delivered")
    journaled = [
        record
        for record in flow.events.list_after(baseline)
        if record.event_type == "merger.turn_retry_requested"
    ]
    assert len(journaled) == 1

    # Idempotent: a repeated retry of the now-'delivered' wake is a
    # true no-op -- no second CAS, no second delivery.
    second = await flow.turns.retry_stalled_wake("demo", emitted.event.event_id)
    assert (second.retried, second.delivered) == (False, False)
    assert second.reason == "not_stalled"
    assert flow.processes.messages() == [emitted.event.render(1)]
    assert [
        record
        for record in flow.events.list_after(baseline)
        if record.event_type == "merger.turn_retry_requested"
    ] == journaled

    # And a wake that was never stalled at all.
    never = await flow.turns.retry_stalled_wake("demo", "no-such-event")
    assert (never.retried, never.delivered, never.reason) == (
        False,
        False,
        "not_stalled",
    )


@pytest.mark.asyncio
async def test_retry_is_issue_scoped(flow: ProductionShapedFlow) -> None:
    # retry_stalled_wakes_for_issue touches only its own issue's stalled
    # wake(s); a stalled wake for a DIFFERENT issue in the same project
    # is left completely untouched.
    await flow.merger.ensure_thread("demo")
    branch_a = flow.stage("ENG-9", SHA_A, pr_number=14)
    first = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    flow.report(flow.verdict(SHA_A, branch_a, 14))
    first_stalled = await flow.turns.on_notification(
        RpcNotification("turn/completed", {"threadId": "thr_legacy"})
    )
    assert first_stalled is not None and first_stalled.kind == "stalled"
    assert flow.turns.outstanding_wake("demo") is None

    # The reviewer is free again (a 'stalled' wake never holds it), so a
    # second, different-issue candidate is delivered straight away.
    branch_b = flow.stage("ENG-11", SHA_B, pr_number=16)
    second = await flow.emitter.emit("demo", "ENG-11", verification=(("t", "ok"),))
    assert second.delivery.delivered is True
    flow.report(flow.verdict(SHA_B, branch_b, 16))
    second_stalled = await flow.turns.on_notification(
        RpcNotification("turn/completed", {"threadId": "thr_legacy"})
    )
    assert second_stalled is not None and second_stalled.kind == "stalled"

    stalled_ids = {event.event_id for event in flow.turns.stalled_wakes("demo")}
    assert stalled_ids == {first.event.event_id, second.event.event_id}

    results = await flow.turns.retry_stalled_wakes_for_issue("demo", "ENG-9")

    assert [result.event_id for result in results] == [first.event.event_id]
    assert results[0].retried is True
    remaining_stalled = {
        event.event_id for event in flow.turns.stalled_wakes("demo")
    }
    assert remaining_stalled == {second.event.event_id}
    assert _wake_states(flow)[second.event.event_id] == "stalled"
    assert _wake_states(flow)[first.event.event_id] != "stalled"


@pytest.mark.asyncio
async def test_redeliver_pending_wakes_recovers_an_owner_start_failed_wake(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-187: OwnerTurnStarter.start can fail (owner_not_found) BEFORE
    # the wake is ever bound to a thread/generation --
    # record_wake_attempt_failed resets the row to 'pending' with
    # thread_id/generation left NULL. That row is invisible to
    # outstanding_wake (admitted/delivered only) and stalled_wakes
    # ('stalled' only); redeliver_pending_wakes_for_issue is the one
    # supported recovery, through the exact same delivery adapter.
    from hermes_orchestrator.codex_desktop_ipc import OwnerStartOutcome

    class _Owner:
        def __init__(self, outcomes: list[OwnerStartOutcome]) -> None:
            self._outcomes = outcomes
            self.starts: list[tuple[str, str]] = []
            # INFRA-303 Gap 2: only a start the double ITSELF reports as
            # successful counts as downstream admission evidence for the
            # admission-proof RPC wrapper (``_AdmittingRpc``) below -- a
            # transport call that returned ``started=False`` must never
            # be read as "something landed".
            self.admitted: list[tuple[str, str]] = []

        async def start(
            self, thread_id: str, message: str, *, cwd: str | None = None
        ) -> OwnerStartOutcome:
            self.starts.append((thread_id, message))
            outcome = self._outcomes.pop(0)
            if outcome.started:
                self.admitted.append((thread_id, message))
            return outcome

    await flow.merger.ensure_thread("demo")
    flow.stage("ENG-19", SHA_A, pr_number=24)
    owner = _Owner(
        [
            OwnerStartOutcome(
                False,
                None,
                "owner_not_found: no desktop window owns the thread",
                # Sol C05: mirrors the real ``OwnerTurnStarter.start``,
                # which reports ``refused=True`` for exactly this case --
                # the owner discovery itself proved no window owns the
                # thread, so no turn can have landed. This is the one
                # send-time outcome that clears the receipt, which is
                # what makes the retry below provably safe to resend.
                refused=True,
            )
        ]
    )
    flow.delivery._owner_start = owner

    emitted = await flow.emitter.emit("demo", "ENG-19", verification=(("t", "ok"),))
    assert emitted.delivery.delivered is False
    # Sol C05: an authoritative owner refusal is the outer reason itself
    # -- no bounded probe ever runs, since there is nothing downstream to
    # find. The underlying refusal is still carried, verbatim, in
    # ``policy_reason``.
    assert emitted.delivery.reason == "owner_start_refused"
    assert emitted.delivery.policy_reason is not None
    assert emitted.delivery.policy_reason.startswith("owner_not_found")

    row = flow.database.execute(
        "SELECT state, thread_id, generation, attempts FROM wake_deliveries "
        "WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()
    assert (row["state"], row["thread_id"], row["generation"]) == (
        "pending",
        None,
        None,
    )
    assert row["attempts"] == 1

    # Invisible to every existing retry surface.
    assert flow.turns.outstanding_wake("demo") is None
    assert flow.turns.stalled_wakes("demo") == ()
    assert await flow.turns.retry_stalled_wakes_for_issue("demo", "ENG-19") == ()

    owner._outcomes.append(OwnerStartOutcome(True, "window-1", "owner_started"))
    results = await flow.turns.redeliver_pending_wakes_for_issue("demo", "ENG-19")

    assert len(results) == 1
    result = results[0]
    assert result.event_id == emitted.event.event_id
    assert result.issue_id == "ENG-19"
    assert result.redelivered is True
    assert result.delivered is True
    assert owner.starts[-1] == ("thr_legacy", emitted.event.render(1))

    row2 = flow.database.execute(
        "SELECT state, thread_id, generation FROM wake_deliveries "
        "WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()
    assert row2["state"] == "delivered"
    assert row2["thread_id"] == "thr_legacy"
    assert flow.turns.outstanding_wake("demo") == (emitted.event, "delivered")

    # Idempotent: a second call for the now-bound wake is a pure no-op.
    assert await flow.turns.redeliver_pending_wakes_for_issue("demo", "ENG-19") == ()


@pytest.mark.asyncio
async def test_redeliver_pending_wakes_never_jumps_an_older_pending_wake(
    flow: ProductionShapedFlow,
) -> None:
    # One-candidate ordering: redelivering a NEWER issue's failed-to-bind
    # wake must never jump ahead of an OLDER pending wake for the same
    # project, even though the reviewer is free and nothing at the
    # registration layer blocks the newer one on its own.
    from hermes_orchestrator.codex_desktop_ipc import OwnerStartOutcome

    class _Owner:
        def __init__(self) -> None:
            self._outcomes: list[OwnerStartOutcome] = []
            self.starts: list[tuple[str, str]] = []
            self.admitted: list[tuple[str, str]] = []

        async def start(
            self, thread_id: str, message: str, *, cwd: str | None = None
        ) -> OwnerStartOutcome:
            self.starts.append((thread_id, message))
            outcome = self._outcomes.pop(0)
            if outcome.started:
                self.admitted.append((thread_id, message))
            return outcome

    await flow.merger.ensure_thread("demo")
    owner = _Owner()
    flow.delivery._owner_start = owner

    # Sol C05: ``refused=True`` mirrors the real ``OwnerTurnStarter.start``
    # for "owner_not_found" -- the authoritative refusal that clears the
    # receipt, so the redelivery below is provably safe to resend rather
    # than reconciling from a still-live, unproven receipt.
    owner._outcomes.append(
        OwnerStartOutcome(False, None, "owner_not_found: a", refused=True)
    )
    flow.stage("ENG-20", SHA_A, pr_number=25)
    older = await flow.emitter.emit("demo", "ENG-20", verification=(("t", "ok"),))
    assert older.delivery.delivered is False

    owner._outcomes.append(
        OwnerStartOutcome(False, None, "owner_not_found: b", refused=True)
    )
    flow.stage("ENG-21", SHA_B, pr_number=26)
    newer = await flow.emitter.emit("demo", "ENG-21", verification=(("t", "ok"),))
    assert newer.delivery.delivered is False

    starts_before = list(owner.starts)
    owner._outcomes.append(OwnerStartOutcome(True, "window-1", "owner_started"))
    skipped = await flow.turns.redeliver_pending_wakes_for_issue("demo", "ENG-21")

    assert len(skipped) == 1
    assert skipped[0].event_id == newer.event.event_id
    assert skipped[0].redelivered is False
    assert skipped[0].delivered is False
    assert owner.starts == starts_before  # never invoked -- no jump ahead

    # The older wake redelivers normally, through the SAME adapter.
    results = await flow.turns.redeliver_pending_wakes_for_issue("demo", "ENG-20")
    assert results[0].event_id == older.event.event_id
    assert results[0].redelivered is True
    assert results[0].delivered is True
    assert owner.starts == [*starts_before, ("thr_legacy", older.event.render(1))]


class _IdleOwnerProbe:
    """Fake owner-routed activity probe: always reports the exact task
    loaded and idle -- the sole authority ``reconcile_uncertain_channel``
    needs on the owner path (INFRA-187 generation-140). Also implements
    ``start`` (always succeeding) so the SAME fake can sit as
    ``flow.delivery._owner_start`` for a test that also exercises a real
    delivery attempt after recovery.

    ``before_return`` (delayed-review correction), when given, runs from
    inside ``thread_activity`` immediately before it returns -- letting a
    test simulate a concurrent mutation landing during exactly the await
    ``reconcile_uncertain_channel`` performs between its own pre-await
    reads and the final in-transaction recheck."""

    def __init__(
        self,
        owner_client_id: str = "win-1",
        *,
        before_return: Any = None,
    ) -> None:
        self._owner_client_id = owner_client_id
        self._before_return = before_return
        self.calls: list[str] = []
        self.starts: list[tuple[str, str]] = []

    async def thread_activity(self, thread_id: str) -> Any:
        from hermes_orchestrator.codex_desktop_ipc import ThreadActivity

        self.calls.append(thread_id)
        if self._before_return is not None:
            self._before_return()
        return ThreadActivity(owner_client_id=self._owner_client_id, active=False)

    async def start(
        self, thread_id: str, message: str, *, cwd: str | None = None
    ) -> Any:
        from hermes_orchestrator.codex_desktop_ipc import OwnerStartOutcome

        self.starts.append((thread_id, message))
        return OwnerStartOutcome(True, self._owner_client_id, "owner_started")


def _mark_channel_uncertain(flow: ProductionShapedFlow) -> None:
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET state = 'uncertain' "
            "WHERE project_key = 'demo'"
        )


@pytest.mark.asyncio
async def test_reconcile_uncertain_channel_recovers_via_composition(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-187: MergerTurnService.reconcile_uncertain_channel composes
    # its own conflict checks with CodexMerger.resolve_uncertain_channel,
    # gathering the owner probe the same way
    # ``_legacy_unsubmitted_wake_for_issue`` does.
    await flow.merger.ensure_thread("demo")
    _mark_channel_uncertain(flow)
    probe = _IdleOwnerProbe()
    flow.delivery._owner_start = probe

    channel = await flow.turns.reconcile_uncertain_channel(
        "demo", expected_thread_id="thr_legacy", expected_generation=1
    )

    assert channel.state == "ready"
    assert channel.thread_id == "thr_legacy"
    assert channel.generation == 1
    assert probe.calls == ["thr_legacy"]


@pytest.mark.asyncio
async def test_reconcile_uncertain_channel_refuses_on_verdict_outstanding(
    flow: ProductionShapedFlow,
) -> None:
    await flow.merger.ensure_thread("demo")
    _mark_channel_uncertain(flow)
    _insert_submitted_verdict(
        flow,
        event_id="evt-outstanding",
        issue_id="ENG-9",
        sha=SHA_A,
        created_at=NOW,
    )
    flow.delivery._owner_start = _IdleOwnerProbe()

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await flow.turns.reconcile_uncertain_channel(
            "demo", expected_thread_id="thr_legacy", expected_generation=1
        )

    assert excinfo.value.reason == "verdict_outstanding"
    assert (
        flow.database.scalar(
            "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
        )
        == "uncertain"
    )


@pytest.mark.asyncio
async def test_reconcile_uncertain_channel_refuses_a_pending_wake_with_no_lease(
    flow: ProductionShapedFlow,
) -> None:
    await flow.merger.ensure_thread("demo")
    _mark_channel_uncertain(flow)
    _insert_wake(
        flow,
        event_id="evt-pending-1",
        issue_id="ENG-9",
        sha=SHA_A,
        state="pending",
        created_at=NOW,
    )
    flow.delivery._owner_start = _IdleOwnerProbe()

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await flow.turns.reconcile_uncertain_channel(
            "demo", expected_thread_id="thr_legacy", expected_generation=1
        )

    assert excinfo.value.reason == "queue_lease_inconsistent"
    assert (
        flow.database.scalar(
            "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
        )
        == "uncertain"
    )


@pytest.mark.asyncio
async def test_reconcile_uncertain_channel_refuses_a_wake_not_writer_held_by_sol(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    # A lease exists but its writer is still fable (never transferred) --
    # ``writer_role == "sol"`` fails.
    await flow.merger.ensure_thread("demo")
    _mark_channel_uncertain(flow)
    _insert_wake(
        flow,
        event_id="evt-pending-1",
        issue_id="ENG-9",
        sha=SHA_A,
        state="pending",
        created_at=NOW,
    )
    leases = WorktreeLeases(flow.database, flow.events)
    leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="ENG-9",
            repo_path=str(tmp_path / "repo"),
            path=str(tmp_path / "lane-eng-9"),
            branch="feature/eng-9",
            remote="origin",
        )
    )
    flow.delivery._owner_start = _IdleOwnerProbe()

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await flow.turns.reconcile_uncertain_channel(
            "demo", expected_thread_id="thr_legacy", expected_generation=1
        )

    assert excinfo.value.reason == "queue_lease_inconsistent"


@pytest.mark.asyncio
async def test_reconcile_uncertain_channel_refuses_a_wake_with_a_stale_writer_ref(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    # writer_role == "sol" but writer_ref names a DIFFERENT task or
    # generation than the one being recovered -- the exact writer_ref
    # comparison is the canonical check (never writer_generation, the
    # lease's own unrelated transfer counter).
    await flow.merger.ensure_thread("demo")
    _mark_channel_uncertain(flow)
    _insert_wake(
        flow,
        event_id="evt-pending-1",
        issue_id="ENG-9",
        sha=SHA_A,
        state="pending",
        created_at=NOW,
    )
    branch = f"feature/{'eng-9'}"
    leases = WorktreeLeases(flow.database, flow.events)
    _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-9", branch=branch, sha=SHA_A
    )
    # _register_and_hand_over_to_sol stamps "thr_legacy:1" -- overwrite
    # it to a different generation to prove the exact-ref comparison.
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET writer_ref = 'thr_legacy:99' "
            "WHERE issue_id = 'ENG-9'"
        )
    flow.delivery._owner_start = _IdleOwnerProbe()

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await flow.turns.reconcile_uncertain_channel(
            "demo", expected_thread_id="thr_legacy", expected_generation=1
        )

    assert excinfo.value.reason == "queue_lease_inconsistent"


@pytest.mark.asyncio
async def test_reconcile_uncertain_channel_recovers_with_a_matching_sol_lease(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    # The positive case: a pending wake backed by a live lease whose
    # writer is exactly this channel (role sol, exact writer_ref) is not
    # a conflict at all.
    await flow.merger.ensure_thread("demo")
    _mark_channel_uncertain(flow)
    _insert_wake(
        flow,
        event_id="evt-pending-1",
        issue_id="ENG-9",
        sha=SHA_A,
        state="pending",
        created_at=NOW,
    )
    leases = WorktreeLeases(flow.database, flow.events)
    _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-9", branch="feature/eng-9", sha=SHA_A
    )
    flow.delivery._owner_start = _IdleOwnerProbe()

    channel = await flow.turns.reconcile_uncertain_channel(
        "demo", expected_thread_id="thr_legacy", expected_generation=1
    )

    assert channel.state == "ready"


@pytest.mark.asyncio
async def test_reconcile_uncertain_channel_refuses_a_wake_with_a_mismatched_candidate(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    # INFRA-187 delayed-review correction: role == "sol" and writer_ref
    # match exactly, but the live lease's own submitted_candidate_sha
    # (SHA_B) differs from the pending wake's candidate_sha (SHA_A) --
    # e.g. a rework push superseded the candidate the lease was
    # transferred for. Role/writer_ref alone must never be treated as
    # sufficient; the channel must refuse and stay untouched.
    await flow.merger.ensure_thread("demo")
    _mark_channel_uncertain(flow)
    _insert_wake(
        flow,
        event_id="evt-pending-1",
        issue_id="ENG-9",
        sha=SHA_A,
        state="pending",
        created_at=NOW,
    )
    leases = WorktreeLeases(flow.database, flow.events)
    _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-9", branch="feature/eng-9", sha=SHA_B
    )
    flow.delivery._owner_start = _IdleOwnerProbe()

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await flow.turns.reconcile_uncertain_channel(
            "demo", expected_thread_id="thr_legacy", expected_generation=1
        )

    assert excinfo.value.reason == "queue_lease_inconsistent"
    assert (
        flow.database.scalar(
            "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
        )
        == "uncertain"
    )


def _dump_table(flow: ProductionShapedFlow, table: str) -> list[dict[str, Any]]:
    """Every row of ``table``, in a stable order, as plain dicts -- for
    exact before/after row-equivalence assertions."""

    return [
        dict(row)
        for row in flow.database.execute(
            f"SELECT * FROM {table} ORDER BY rowid"
        ).fetchall()
    ]


@pytest.mark.asyncio
async def test_reconcile_uncertain_channel_recheck_catches_a_barrier_race(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    # Delayed-review correction: the PRE-await queue/lease check passes
    # (role, writer_ref, and candidate_sha all match), but the lease is
    # mutated concurrently -- from inside the owner probe's own await,
    # the exact window between that pre-await read and the final
    # in-transaction CAS -- so the recovery must still refuse via the
    # ``_recheck_conflicts`` hook re-run atomically with the write.
    # Everything else in the database must be untouched by the refusal:
    # only the fixture's own intentional lease mutation may differ.
    await flow.merger.ensure_thread("demo")
    _mark_channel_uncertain(flow)
    _insert_wake(
        flow,
        event_id="evt-pending-1",
        issue_id="ENG-9",
        sha=SHA_A,
        state="pending",
        created_at=NOW,
    )
    leases = WorktreeLeases(flow.database, flow.events)
    _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-9", branch="feature/eng-9", sha=SHA_A
    )

    mutated_leases_snapshot: list[dict[str, Any]] = []

    def _mutate_lease_mid_flight() -> None:
        with flow.database.transaction() as connection:
            connection.execute(
                "UPDATE worktree_leases SET writer_ref = 'thr_legacy:99' "
                "WHERE issue_id = 'ENG-9'"
            )
        mutated_leases_snapshot.extend(_dump_table(flow, "worktree_leases"))

    probe = _IdleOwnerProbe(before_return=_mutate_lease_mid_flight)
    flow.delivery._owner_start = probe

    before = {
        table: _dump_table(flow, table)
        for table in (
            "reviewer_channels",
            "wake_deliveries",
            "submitted_verdicts",
            "events",
        )
    }

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await flow.turns.reconcile_uncertain_channel(
            "demo", expected_thread_id="thr_legacy", expected_generation=1
        )

    assert excinfo.value.reason == "queue_lease_inconsistent"
    # The probe's own await genuinely ran -- this is not a pre-await
    # rejection.
    assert probe.calls == ["thr_legacy"]
    for table, rows in before.items():
        assert _dump_table(flow, table) == rows, table
    # worktree_leases differs from `before` ONLY by the fixture's own
    # intentional mutation -- nothing further changed once that
    # mutation landed (no CAS write, no expired-claim requeue row).
    assert _dump_table(flow, "worktree_leases") == mutated_leases_snapshot


@pytest.mark.asyncio
async def test_reconcile_uncertain_channel_refuses_identity_drift_for_a_direct_turn_id(
    flow: ProductionShapedFlow,
) -> None:
    # PR2 correction: a direct human-prompted Sol turn id existing in
    # the app is NOT the durable channel task -- identity must never be
    # inferred from it. Supplying it as the expected thread refuses
    # exactly like any other identity mismatch, and mutates nothing.
    await flow.merger.ensure_thread("demo")
    _mark_channel_uncertain(flow)
    flow.delivery._owner_start = _IdleOwnerProbe()

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await flow.turns.reconcile_uncertain_channel(
            "demo",
            expected_thread_id="01a07a81-eeee-7eee-eeee-eeeeeeeeeeee",
            expected_generation=1,
        )

    assert excinfo.value.reason == "identity_drift"
    row = flow.database.execute(
        "SELECT thread_id, generation, state FROM reviewer_channels "
        "WHERE project_key = 'demo'"
    ).fetchone()
    assert (row["thread_id"], row["generation"], row["state"]) == (
        "thr_legacy",
        1,
        "uncertain",
    )


@pytest.mark.asyncio
async def test_reconcile_uncertain_channel_permits_the_expected_held_event(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    # generation-140 correction: the exact candidate under review when
    # the channel went uncertain is not a conflicting reviewer hold --
    # composition forwards ``expected_held_event_id`` verbatim to the
    # merger method, which re-verifies the full ownership invariant
    # (binding + live sol-owned lease with the matching candidate)
    # before exempting it.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    assert emitted.delivery.delivered is True

    leases = WorktreeLeases(flow.database, flow.events)
    flow.reviews.lease_transfer = leases
    # INFRA-312 (Sol correction ddee37b7): the confined root a stranded
    # lease's reviewer-fix mapping proof reads the immutable successor
    # manifest from -- ``ProductionShapedFlow`` builds ``ReviewService``
    # without it, so it is wired here exactly like ``lease_transfer``.
    flow.reviews.manifest_root = flow.manifest_root
    _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-9", branch=branch, sha=SHA_A
    )

    _mark_channel_uncertain(flow)
    flow.delivery._owner_start = _IdleOwnerProbe()

    channel = await flow.turns.reconcile_uncertain_channel(
        "demo",
        expected_thread_id="thr_legacy",
        expected_generation=1,
        expected_held_event_id=emitted.event.event_id,
    )

    assert channel.state == "ready"


@pytest.mark.asyncio
async def test_reconcile_uncertain_channel_refuses_a_different_held_event(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))

    leases = WorktreeLeases(flow.database, flow.events)
    flow.reviews.lease_transfer = leases
    # INFRA-312 (Sol correction ddee37b7): the confined root a stranded
    # lease's reviewer-fix mapping proof reads the immutable successor
    # manifest from -- ``ProductionShapedFlow`` builds ``ReviewService``
    # without it, so it is wired here exactly like ``lease_transfer``.
    flow.reviews.manifest_root = flow.manifest_root
    _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-9", branch=branch, sha=SHA_A
    )

    # A second, unrelated delivered wake also holds the reviewer, and is
    # never named as the expected hold.
    _insert_wake(
        flow,
        event_id="evt-other",
        issue_id="ENG-20",
        sha=SHA_B,
        state="delivered",
        created_at=NOW,
    )

    _mark_channel_uncertain(flow)
    flow.delivery._owner_start = _IdleOwnerProbe()

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await flow.turns.reconcile_uncertain_channel(
            "demo",
            expected_thread_id="thr_legacy",
            expected_generation=1,
            expected_held_event_id=emitted.event.event_id,
        )

    assert excinfo.value.reason == "reviewer_held"


@pytest.mark.asyncio
async def test_redeliver_pending_wakes_reports_channel_unavailable_before_recovery(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    # PR2 live shape (generation-140): a wake registered while the
    # channel was already 'uncertain' never gets a claim at all --
    # attempts stays 0 -- invisible to every other retry surface.
    # redeliver_pending_wakes_for_issue must still surface it truthfully
    # (never silently drop it, never attempt delivery with nowhere to
    # deliver it) both before and through the new explicit recovery.
    await flow.merger.ensure_thread("demo")
    channel = flow.merger.read_channel("demo")
    assert channel is not None
    thread_id, generation = channel.thread_id, channel.generation

    _mark_channel_uncertain(flow)

    flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    assert emitted.delivery.delivered is False
    assert emitted.delivery.reason == "channel_unavailable"

    row = flow.database.execute(
        "SELECT state, thread_id, generation, attempts FROM wake_deliveries "
        "WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()
    assert (
        row["state"],
        row["thread_id"],
        row["generation"],
        row["attempts"],
    ) == ("pending", None, None, 0)

    # An older, superseded terminal wake for the same issue must never
    # be selected or described as delivered.
    _insert_wake(
        flow,
        event_id="evt-superseded",
        issue_id="ENG-9",
        sha=SHA_C,
        state="completed",
        created_at=NOW - timedelta(minutes=5),
    )

    # BEFORE recovery: retry reports channel_unavailable, attempted False.
    before = await flow.turns.redeliver_pending_wakes_for_issue("demo", "ENG-9")
    assert len(before) == 1
    assert before[0].event_id == emitted.event.event_id
    assert before[0].redelivered is False
    assert before[0].delivered is False
    assert before[0].reason == "channel_unavailable"

    # Recovery: exact same thread/generation, fake idle owner.
    leases = WorktreeLeases(flow.database, flow.events)
    lease = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="ENG-9",
            repo_path=str(tmp_path / "repo"),
            path=str(tmp_path / "lane-eng-9"),
            branch="feature/eng-9",
            remote="origin",
        )
    )
    leases.transfer_writer(
        lease.lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref=f"{thread_id}:{generation}",
        observed_head=SHA_A,
        tree_clean=True,
        submitted_candidate_sha=SHA_A,
    )
    probe = _IdleOwnerProbe()
    flow.delivery._owner_start = probe

    recovered = await flow.turns.reconcile_uncertain_channel(
        "demo", expected_thread_id=thread_id, expected_generation=generation
    )
    assert recovered.state == "ready"

    # AFTER recovery: retry actually attempts delivery through the real
    # adapter (the same one-candidate/claim path every other delivery
    # uses, so a double delivery of the same wake is impossible).
    after = await flow.turns.redeliver_pending_wakes_for_issue("demo", "ENG-9")
    assert len(after) == 1
    assert after[0].event_id == emitted.event.event_id
    assert after[0].redelivered is True
    assert after[0].delivered is True
    assert len(probe.starts) == 1

    row2 = flow.database.execute(
        "SELECT state, thread_id, generation FROM wake_deliveries "
        "WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()
    assert (row2["state"], row2["thread_id"], row2["generation"]) == (
        "delivered",
        thread_id,
        generation,
    )

    # The superseded terminal event is untouched throughout.
    superseded = flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-superseded'"
    ).fetchone()
    assert superseded["state"] == "completed"

    # Idempotent: a second call for the now-bound, already-delivered
    # wake is a pure no-op -- no duplicate delivery, owner-start is
    # never invoked again.
    assert await flow.turns.redeliver_pending_wakes_for_issue("demo", "ENG-9") == ()
    assert len(probe.starts) == 1


@pytest.mark.asyncio
async def test_retry_queued_while_channel_not_ready_is_picked_up_at_next_boundary(
    flow: ProductionShapedFlow,
) -> None:
    # A retry issued while no reviewer channel is ready (e.g. an
    # operator hermes-command with no live App Server session open)
    # still durably requeues the exact wake; it is not lost. The next
    # startup/intake recovery boundary -- recover_outstanding, exactly
    # as MergerSession.startup runs it -- picks up that same pending
    # wake through release_next_candidate and delivers it for real.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    flow.report(flow.verdict(SHA_A, branch, 14))
    outcome = await flow.turns.on_notification(
        RpcNotification("turn/completed", {"threadId": "thr_legacy"})
    )
    assert outcome is not None and outcome.kind == "stalled"

    # No live session open: the reviewer channel is not 'ready'.
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET state = 'pending' "
            "WHERE project_key = 'demo'"
        )

    result = await flow.turns.retry_stalled_wake("demo", emitted.event.event_id)

    assert result.retried is True
    assert result.delivered is False
    assert _wake_states(flow)[emitted.event.event_id] == "pending"
    # Not redelivered yet -- the channel was not ready to receive it.
    assert flow.processes.messages() == [emitted.event.render(1)]

    # A live session opens (as MergerSession.open would before running
    # startup recovery): the channel becomes ready again.
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE reviewer_channels SET state = 'ready' "
            "WHERE project_key = 'demo'"
        )

    # INFRA-221: nothing outstanding yet, so recover_outstanding takes
    # the release_next_candidate branch for "demo" and appends no
    # per-project outcome for it -- the release itself is the effect.
    boundary_outcomes = await flow.turns.recover_outstanding(("demo",))

    assert boundary_outcomes == ()
    assert _wake_states(flow)[emitted.event.event_id] == "delivered"
    assert flow.turns.outstanding_wake("demo") == (emitted.event, "delivered")
    # INFRA-303 Gap 2: the durable receipt from the original delivery
    # still names this exact thread/generation/input and is still
    # proven downstream, so the boundary recovery reconciles from it
    # instead of a second, duplicate ``codex queue`` invoke.
    assert flow.processes.messages() == [emitted.event.render(1)]


@pytest.mark.asyncio
async def test_stalled_never_infers_a_verdict(flow: ProductionShapedFlow) -> None:
    # Even an explicit, fully-approving report sitting on the thread must
    # never become a review or a submitted_verdicts row once the turn
    # that produced it ends without an explicit submit_review call.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    flow.report(flow.verdict(SHA_A, branch, 14))

    outcome = await flow.turns.on_notification(
        RpcNotification("turn/completed", {"threadId": "thr_legacy"})
    )

    assert outcome is not None
    assert outcome.kind == "stalled"
    assert outcome.event_id == emitted.event.event_id
    assert _submitted_rows(flow) == []
    assert _review_count(flow) == 0
    assert flow.github.merge_calls == []
    assert flow.outbox.pending("demo") == ()
    assert "thread/read" not in flow.rpc.methods


@pytest.mark.asyncio
async def test_startup_recovery_without_submission_leaves_wake_outstanding(
    flow: ProductionShapedFlow,
) -> None:
    # Sol a9cc6d5f required test 2: startup recovery with no submitted
    # verdict leaves the wake outstanding; only a later explicit
    # submission settles it.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-10", SHA_A, pr_number=15)
    emitted = await flow.emitter.emit("demo", "ENG-10", verification=(("t", "ok"),))
    flow.report(flow.verdict(SHA_A, branch, 15))

    outcomes = await flow.turns.recover_outstanding()

    assert [outcome.kind for outcome in outcomes] == ["awaiting_submission"]
    assert outcomes[0].event_id == emitted.event.event_id
    assert flow.turns.outstanding_wake("demo") == (emitted.event, "delivered")
    assert _submitted_rows(flow) == []
    assert flow.github.merge_calls == []
    assert "thread/read" not in flow.rpc.methods

    settled = await flow.turns.submit_review(
        "demo",
        **_submission(
            emitted.event.event_id, "ENG-10", SHA_A, flow.verdict(SHA_A, branch, 15)
        ),
    )
    assert settled.kind == "merged"
    assert "thread/read" not in flow.rpc.methods


def _submission(
    event_id: str, issue_id: str, sha: str, document: str
) -> dict[str, Any]:
    return {
        "issue_id": issue_id,
        "event_id": event_id,
        "candidate_sha": sha,
        "reviewed_thread_id": "thr_legacy",
        "reviewed_generation": 1,
        "verdict_json": document,
    }


class _StoredVerdictJson(str):
    """A durable ``verdict_json`` string that compares JSON-semantically.

    INFRA-200: ``submit_review`` now persists the NORMALIZED envelope --
    ``ReviewVerdict.verdict_json``, the durable value plus the
    ``label``/``reviewer_fix`` markers, key-sorted -- not the raw
    ``flow.verdict(...)`` text every existing assertion in this module
    was written to compare byte-for-byte. Stripping those two additive
    marker keys (the identical transformation
    ``merger_turns._settlement_ready_verdict_json`` applies before
    re-parsing a durable row) and then comparing PARSED JSON, rather than
    raw bytes, keeps every one of this module's ~30 existing
    ``_submitted_rows(flow) == [...]`` assertions meaningful and
    unchanged -- key order was never part of what they asserted, only
    the document's content. The dedicated
    ``test_submitted_verdict_persists_normalized_verdict_json`` reads the
    raw column directly to prove the marker keys really are there.
    """

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, str):
            return NotImplemented
        try:
            mine = json.loads(_settlement_ready_verdict_json(str(self)))
            theirs = json.loads(_settlement_ready_verdict_json(other))
        except json.JSONDecodeError:
            return str(self) == other
        return bool(mine == theirs)

    def __hash__(self) -> int:
        return hash(str(self))


def _submitted_rows(flow: ProductionShapedFlow) -> list[tuple[str, str, str]]:
    rows = flow.database.execute(
        "SELECT event_id, state, verdict_json FROM submitted_verdicts "
        "ORDER BY created_at ASC, rowid ASC"
    ).fetchall()
    return [
        (r["event_id"], r["state"], _StoredVerdictJson(r["verdict_json"]))
        for r in rows
    ]


def _turn_provenance_partial(flow: ProductionShapedFlow, sha: str) -> None:
    """Stage a HISTORICAL partial row by rewriting the write-once row
    directly -- the one way a reviewed candidate can now carry partial
    provenance, since the store never records one for review."""

    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE candidate_provenance SET implementer_seat_id = NULL, "
            "implementer_generation = NULL, implementer_package_hash = NULL, "
            "capture_state = 'partial' WHERE candidate_sha = ?",
            (sha,),
        )


def _review_count(flow: ProductionShapedFlow) -> int:
    return int(flow.database.scalar("SELECT count(*) FROM reviews"))


@pytest.mark.asyncio
async def test_bound_submission_persists_once_and_settles_corrections(
    flow: ProductionShapedFlow,
) -> None:
    # Required test 1: a bound Sol submission with exact project, issue,
    # event, candidate SHA, thread, and generation persists exactly once
    # and immediately settles corrections_required routing.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-10", SHA_A, pr_number=15)
    emitted = await flow.emitter.emit("demo", "ENG-10", verification=(("t", "ok"),))
    document = flow.verdict(SHA_A, branch, 15, defect=True)

    outcome = await flow.turns.submit_review(
        "demo", **_submission(emitted.event.event_id, "ENG-10", SHA_A, document)
    )

    assert outcome.kind == "corrections_required", outcome
    assert outcome.event_id == emitted.event.event_id
    assert _submitted_rows(flow) == [
        (emitted.event.event_id, "settled", document)
    ]
    pending = flow.outbox.pending("demo")
    assert len(pending) == 1
    assert pending[0].issue_id == "ENG-10"
    assert pending[0].reviewed_sha == SHA_A
    assert pending[0].source == REVIEW_SOURCE
    assert flow.github.merge_calls == []
    # The verdict came from the explicit submission, never a thread pull.
    assert "thread/read" not in flow.rpc.methods


@pytest.mark.asyncio
async def test_submit_review_refuses_self_review_with_zero_writes(
    flow: ProductionShapedFlow,
) -> None:
    """INFRA-393 design section (c) O6: the submission refuses, before
    any persistence, when the reviewing channel's own thread is the
    exact cell that implemented this candidate -- the reviewing seat
    must remain independent of the seat that built the candidate. A
    disjoint identity space (Codex's opaque thread ids, this fixture's
    ordinary shape) never collides on its own; this rewrites the
    write-once ``candidate_provenance`` row directly (mirroring this
    module's own ``_turn_provenance_partial`` technique) to stage the
    one collision this check exists to catch."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-10", SHA_A, pr_number=15)
    emitted = await flow.emitter.emit("demo", "ENG-10", verification=(("t", "ok"),))
    document = flow.verdict(SHA_A, branch, 15, defect=True)
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE candidate_provenance SET implementer_seat_id = ?, "
            "implementer_generation = 1 WHERE candidate_sha = ?",
            ("thr_legacy", SHA_A),
        )
    reviews_before = _review_count(flow)
    corrections_before = len(flow.outbox.pending("demo"))

    with pytest.raises(SelfReviewSubmissionRejected) as excinfo:
        await flow.turns.submit_review(
            "demo", **_submission(emitted.event.event_id, "ENG-10", SHA_A, document)
        )

    assert excinfo.value.reason_code == "self_review_refused"
    assert _review_count(flow) == reviews_before
    assert len(flow.outbox.pending("demo")) == corrections_before
    assert _submitted_rows(flow) == []


@pytest.mark.asyncio
async def test_submit_review_refuses_a_shared_session_whatever_the_generations(
    flow: ProductionShapedFlow,
) -> None:
    """INFRA-393 I2a: the reviewing seat's active binding is resolved by
    its CELL. Its worker generation (7) is not the channel's generation,
    exactly as after a ``reviewer-seat rotate`` onto another cell -- and
    the implementer's session is still refused, with zero writes."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-10", SHA_A, pr_number=15)
    emitted = await flow.emitter.emit("demo", "ENG-10", verification=(("t", "ok"),))
    document = flow.verdict(SHA_A, branch, 15, defect=True)
    channel = flow.merger.read_channel("demo")
    assert channel is not None and channel.generation != 7
    with flow.database.transaction() as connection:
        for binding_id, cell_id, generation in (
            ("wb-implementer", "cell-implementer", 1),
            ("wb-reviewer", channel.thread_id, 7),
        ):
            connection.execute(
                "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
                "session_id, profile_alias, state, bound_at) VALUES "
                "(?, ?, ?, 'sess-shared', 'max-a', 'active', "
                "'2026-09-20T12:00:00+00:00')",
                (binding_id, cell_id, generation),
            )
        connection.execute(
            "UPDATE candidate_provenance SET implementer_seat_id = "
            "'cell-implementer', implementer_generation = 1 "
            "WHERE candidate_sha = ?",
            (SHA_A,),
        )
    reviews_before = _review_count(flow)

    with pytest.raises(SelfReviewSubmissionRejected) as excinfo:
        await flow.turns.submit_review(
            "demo", **_submission(emitted.event.event_id, "ENG-10", SHA_A, document)
        )

    assert excinfo.value.reason_code == "self_review_refused"
    assert _review_count(flow) == reviews_before
    assert _submitted_rows(flow) == []


#: The advisory stat columns INFRA-411 removed from every blocking
#: comparison. They are still written, and never read as authority.
_IDENTITY_COLUMNS = (
    "manifest_device",
    "manifest_inode",
    "manifest_size",
    "manifest_mtime_ns",
    "manifest_mode",
)


def _stored_identity(
    flow: ProductionShapedFlow, event_id: str
) -> tuple[Any, ...]:
    """The advisory stat columns the wake row records for ``event_id``."""

    row = flow.database.execute(
        "SELECT " + ", ".join(_IDENTITY_COLUMNS) + " FROM wake_deliveries "
        "WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    return tuple(row)


def _replace_same_bytes(path: Path) -> None:
    """Republish the manifest byte-for-byte at a NEW inode with a new
    mtime -- exactly what restoring or relocating the state directory
    does to every manifest it holds."""

    content = path.read_bytes()
    replacement = path.with_name(path.name + ".tmp")
    replacement.write_bytes(content)
    replacement.chmod(0o444)
    path.chmod(0o644)
    path.unlink()
    replacement.rename(path)


def _wake_row(flow: ProductionShapedFlow, event_id: str) -> tuple[Any, ...]:
    """The WHOLE ``wake_deliveries`` row, for zero-write proofs."""

    row = flow.database.execute(
        "SELECT * FROM wake_deliveries WHERE event_id = ?", (event_id,)
    ).fetchone()
    return tuple(row)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "drift",
    [
        # INFRA-411 acceptance: the reboot case. The filesystem's
        # st_dev shifted by one (16777231 -> 16777232) under an
        # otherwise byte-identical manifest, and settlement-time
        # admission refused ``admission_race`` with no supported way to
        # clear it.
        "manifest_device",
        # And the same defect class on every other stat column:
        # restoring or relocating the state directory keeps the content,
        # the size and the mode, usually keeps the mtime, and NEVER
        # keeps the inode.
        "manifest_inode",
        "manifest_size",
        "manifest_mtime_ns",
        "manifest_mode",
        # The realistic shape of that restore: the manifest file itself
        # is rewritten byte-for-byte at a new inode with a new mtime,
        # under a delivered wake whose stored columns still name the old
        # file.
        "same_bytes_new_inode",
    ],
)
async def test_settlement_admission_settles_through_every_stat_drift(
    flow: ProductionShapedFlow, drift: str
) -> None:
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    assert flow.turns.outstanding_wake("demo") == (emitted.event, "delivered")
    if drift == "same_bytes_new_inode":
        _replace_same_bytes(Path(emitted.event.manifest_path))
    else:
        with flow.database.transaction() as connection:
            connection.execute(
                f"UPDATE wake_deliveries SET {drift} = {drift} + 1 "
                "WHERE project_key = 'demo' AND event_id = ?",
                (emitted.event.event_id,),
            )
    stale = _stored_identity(flow, emitted.event.event_id)

    outcome = await flow.turns.submit_review(
        "demo",
        **_submission(
            emitted.event.event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14)
        ),
    )

    # Admission and settlement both completed with no operator action.
    assert outcome.kind == "merged", outcome
    assert flow.database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = ?",
        (emitted.event.event_id,),
    ) == "completed"
    assert flow.github.merge_calls[-1]["expected_head_sha"] == SHA_A
    assert _submitted_rows(flow) == [
        (emitted.event.event_id, "settled", flow.verdict(SHA_A, branch, 14))
    ]
    # Nothing repaired the advisory columns; nothing needed to.
    assert _stored_identity(flow, emitted.event.event_id) == stale


@pytest.mark.asyncio
async def test_settlement_still_fails_closed_on_a_content_change(
    flow: ProductionShapedFlow,
) -> None:
    """INFRA-411: deleting the stat terms changes nothing here. A
    manifest whose BYTES changed under a delivered wake still fails
    closed on the registered content digest -- the one blocking identity
    term -- and the refusal writes NOTHING: not one column of the wake
    row, not one event, no verdict, no merge."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    assert flow.turns.outstanding_wake("demo") == (emitted.event, "delivered")
    path = Path(emitted.event.manifest_path)
    path.chmod(0o644)
    path.write_text(path.read_text() + "\n")
    path.chmod(0o444)
    wake_before = _wake_row(flow, emitted.event.event_id)
    events_before = int(flow.database.scalar("SELECT count(*) FROM events"))

    with pytest.raises(SubmissionRejected, match="digest"):
        await flow.turns.submit_review(
            "demo",
            **_submission(
                emitted.event.event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14)
            ),
        )

    # Zero writes: the WHOLE wake row is byte-for-byte what it was --
    # no state, no claim token, not even ``updated_at`` -- and the event
    # log did not grow by one row.
    assert _wake_row(flow, emitted.event.event_id) == wake_before
    assert int(flow.database.scalar("SELECT count(*) FROM events")) == events_before
    assert flow.github.merge_calls == []
    assert _submitted_rows(flow) == []
    assert _review_count(flow) == 0


@pytest.mark.asyncio
async def test_identical_duplicate_submission_is_idempotent(
    flow: ProductionShapedFlow,
) -> None:
    # Required test 2: the same exact submission returns the same result
    # and produces no duplicate review, correction, projection, or merge.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-10", SHA_A, pr_number=15)
    emitted = await flow.emitter.emit("demo", "ENG-10", verification=(("t", "ok"),))
    document = flow.verdict(SHA_A, branch, 15, defect=True)
    submission = _submission(emitted.event.event_id, "ENG-10", SHA_A, document)

    first = await flow.turns.submit_review("demo", **submission)
    reviews = _review_count(flow)
    corrections = len(flow.outbox.pending("demo"))
    projections = list(flow.linear.targets)

    second = await flow.turns.submit_review("demo", **submission)

    assert second == first
    assert _submitted_rows(flow) == [
        (emitted.event.event_id, "settled", document)
    ]
    assert _review_count(flow) == reviews
    assert len(flow.outbox.pending("demo")) == corrections
    assert flow.linear.targets == projections
    assert flow.github.merge_calls == []


@pytest.mark.asyncio
async def test_unbound_stale_or_conflicting_submissions_fail_closed(
    flow: ProductionShapedFlow,
) -> None:
    # Required test 3: wrong project, issue, event, SHA, thread,
    # generation, stale wake, malformed verdict, or conflicting duplicate
    # fails closed before settlement, with no side effects.
    await flow.merger.ensure_thread("demo")

    # Stale: no outstanding wake exists at all yet.
    early = _submission("evt-none", "ENG-9", SHA_A, "{}")
    with pytest.raises(SubmissionRejected):
        await flow.turns.submit_review("demo", **early)

    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    document = flow.verdict(SHA_A, branch, 14)
    good = _submission(emitted.event.event_id, "ENG-9", SHA_A, document)

    rejected: list[dict[str, Any]] = [
        {**good, "issue_id": "ENG-999"},
        {**good, "event_id": "evt-other"},
        {**good, "candidate_sha": SHA_B},
        {**good, "reviewed_thread_id": "thr_other"},
        {**good, "reviewed_generation": 2},
        {**good, "verdict_json": "not json"},
        {**good, "verdict_json": "PAUSED_NO_ELIGIBLE_WORK"},
        {**good, "verdict_json": IDLE_TERMINAL_REPORT},
        {**good, "verdict_json": flow.verdict(SHA_B, branch, 14)},
    ]
    for submission in rejected:
        with pytest.raises(SubmissionRejected):
            await flow.turns.submit_review("demo", **submission)
    with pytest.raises(SubmissionRejected):
        await flow.turns.submit_review("nope", **good)

    assert _submitted_rows(flow) == []
    assert _review_count(flow) == 0
    assert flow.outbox.pending("demo") == ()
    assert flow.github.merge_calls == []
    assert flow.turns.outstanding_wake("demo") == (emitted.event, "delivered")

    # Conflicting duplicate: same event, different verdict bytes.
    assert (await flow.turns.submit_review("demo", **good)).kind == "merged"
    conflicting = {**good, "verdict_json": flow.verdict(SHA_A, branch, 14, defect=True)}
    with pytest.raises(SubmissionRejected):
        await flow.turns.submit_review("demo", **conflicting)
    assert _submitted_rows(flow) == [
        (emitted.event.event_id, "settled", document)
    ]
    assert len(flow.github.merge_calls) == 1
    assert flow.outbox.pending("demo") == ()


@pytest.mark.asyncio
async def test_approved_submission_enters_the_guarded_merge_transition(
    flow: ProductionShapedFlow,
) -> None:
    # Required test 4: an approved verdict immediately enters the existing
    # guarded merge transition (corrections_required routing of the durable
    # correction path is proven in the corrections settlement test above).
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))

    outcome = await flow.turns.submit_review(
        "demo",
        **_submission(
            emitted.event.event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14)
        ),
    )

    assert outcome.kind == "merged"
    assert outcome.merge_sha == merge_sha_for(SHA_A)
    assert flow.github.merge_calls[-1]["expected_head_sha"] == SHA_A
    assert [item.merge_sha for item in flow.window.unresolved_items("demo")] == [
        merge_sha_for(SHA_A)
    ]
    row = flow.database.execute("SELECT state FROM wake_deliveries").fetchone()
    assert row["state"] == "completed"
    assert _submitted_rows(flow) == [
        (emitted.event.event_id, "settled", flow.verdict(SHA_A, branch, 14))
    ]


@pytest.mark.asyncio
async def test_review_approves_a_candidate_whose_pr_was_created_by_publication(
    flow: ProductionShapedFlow,
) -> None:
    """INFRA-381: the Merger's approval-eligibility discovery
    (``_approval_ineligibility_reason``) finds a pull request created by
    ``PullRequestPublisher.ensure`` -- the durable per-candidate
    publication path this issue adds to ``CodexQueueDelivery.deliver``
    -- exactly as it would one created by hand. Approval never depends
    on which caller created the pull request, only on GitHub's own
    state at the exact reviewed head."""

    import types

    from hermes_orchestrator.github import PullPublicationJournal, PullRequest
    from hermes_orchestrator.pull_request_publication import PullRequestPublisher

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    # ``stage`` hand-seeds a pull request as already existing on GitHub;
    # erase it -- this candidate's pull request is created through the
    # real publication path below, never pre-staged as already there.
    flow.github.open_pulls = ()
    flow.github.full_pulls = {}

    def _create_pull_request(
        self: Any,
        repository: str,
        *,
        head_ref: str,
        base_ref: str,
        head_sha: str,
        title: str,
        body: str,
    ) -> PullRequest:
        pull = PullRequest(
            repository=repository,
            number=14,
            state="open",
            draft=False,
            merged=False,
            # GitHub has since computed mergeability (as it would by the
            # time a review actually runs) -- the create response itself
            # carrying ``mergeable=None`` is a create-time identity
            # concern the publisher already re-verifies elsewhere, not
            # what this test is proving.
            mergeable=True,
            merge_commit_sha=None,
            head_sha=head_sha,
            head_ref=head_ref,
            head_repository=repository,
            base_ref=base_ref,
            base_repository=repository,
        )
        self.full_pulls[14] = pull
        self.open_pulls = (
            open_summary(
                number=14, head_sha=head_sha, head_ref=head_ref, base_ref=base_ref
            ),
        )
        return pull

    # ``FakeGitHub`` (``tests/test_merge.py``) has no
    # ``create_pull_request`` of its own -- it never needed one before
    # INFRA-381. Attaching one directly to the SAME shared instance
    # every other flow collaborator (admission, reviews, merge) already
    # holds a reference to keeps this a genuine end-to-end proof, not a
    # parallel double.
    flow.github.create_pull_request = types.MethodType(  # type: ignore[method-assign]
        _create_pull_request, flow.github
    )

    publisher = PullRequestPublisher(
        github=flow.github,
        journal=PullPublicationJournal(flow.database),
        custody_resolver=lambda project_key, **_: None,
        harness_opened=every_pull_request_harness_opened,
    )
    outcome = publisher.ensure(
        "demo",
        repository=REPOSITORY,
        head_ref=branch,
        head_sha=SHA_A,
        base_ref="main",
        first_event_id="evt-pub-1",
        title="ENG-9: candidate",
        body="Automated candidate publication.",
    )
    assert outcome.state == "published"
    assert outcome.pr_number == 14

    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))

    outcome_verdict = await flow.turns.submit_review(
        "demo",
        **_submission(
            emitted.event.event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14)
        ),
    )

    assert outcome_verdict.kind == "merged"
    assert outcome_verdict.merge_sha == merge_sha_for(SHA_A)


@pytest.mark.asyncio
async def test_publication_discovers_an_already_merged_pull_and_review_reconciles_it(
    flow: ProductionShapedFlow,
) -> None:
    """INFRA-381 P2: a merged exact-head pull satisfies publication
    exactly like an open one -- ``PullRequestPublisher.ensure`` completes
    the durable journal with that pull's OWN number (state ``reused``),
    never a fresh create against an already-integrated head -- and the
    ALREADY-SHIPPED externally-integrated reconciliation this unblocks
    (the same one ``test_already_merged_pull_reconciles_without_a_second_
    merge`` proves at the review boundary) then runs unchanged through
    the production ``submit_review`` entry point: ``merged`` outcome,
    ``"externally merged; reconciled"`` reason, and zero merge calls."""

    from hermes_orchestrator.github import PullPublicationJournal
    from hermes_orchestrator.pull_request_publication import PullRequestPublisher

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    merge_sha = merge_sha_for(SHA_A)
    # The pull request is ALREADY merged on GitHub before publication
    # ever runs -- e.g. it was created and merged by another path
    # entirely, or a stale identity from a prior submission -- and
    # publication must discover, not create, it.
    flow.github.full_pulls = {
        14: open_pull(
            number=14,
            head_sha=SHA_A,
            head_ref=branch,
            state="closed",
            merged=True,
            merge_commit_sha=merge_sha,
        )
    }
    flow.github.open_pulls = ()
    flow.git.ancestor[(merge_sha, "origin/main")] = True
    flow.git.trees[merge_sha] = "tree-" + SHA_A

    publisher = PullRequestPublisher(
        github=flow.github,
        journal=PullPublicationJournal(flow.database),
        custody_resolver=lambda project_key, **_: None,
        harness_opened=every_pull_request_harness_opened,
    )
    outcome = publisher.ensure(
        "demo",
        repository=REPOSITORY,
        head_ref=branch,
        head_sha=SHA_A,
        base_ref="main",
        first_event_id="evt-pub-merged-1",
        title="ENG-9: candidate",
        body="Automated candidate publication.",
    )
    assert outcome.state == "reused"
    assert outcome.pr_number == 14
    assert flow.github.list_calls == []

    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))

    outcome_verdict = await flow.turns.submit_review(
        "demo",
        **_submission(
            emitted.event.event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14)
        ),
    )

    assert outcome_verdict.kind == "merged"
    assert outcome_verdict.merge_sha == merge_sha
    assert "externally merged; reconciled" in outcome_verdict.reason
    assert flow.github.merge_calls == []


def _stored_verdict_json(flow: ProductionShapedFlow, event_id: str) -> dict[str, Any]:
    row = flow.database.execute(
        "SELECT verdict_json FROM submitted_verdicts WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    assert row is not None
    return dict(json.loads(row["verdict_json"]))


@pytest.mark.asyncio
async def test_submitted_verdict_persists_normalized_verdict_json(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-200 follow-up A: submit_review persists ReviewVerdict.
    # verdict_json (the normalized envelope -- durable value plus the
    # label/reviewer_fix markers) into submitted_verdicts.verdict_json,
    # not the raw pre-parse string, so the durable row retains the
    # original reviewer-facing label alongside the value every existing
    # read path uses.
    await flow.merger.ensure_thread("demo")

    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    document = json.loads(flow.verdict(SHA_A, branch, 14))
    document["verdict"] = "ACCEPT_WITH_REVIEWER_FIX"
    outcome = await flow.turns.submit_review(
        "demo",
        **_submission(
            emitted.event.event_id, "ENG-9", SHA_A, json.dumps(document)
        ),
    )
    assert outcome.kind == "merged", outcome
    stored = _stored_verdict_json(flow, emitted.event.event_id)
    assert stored["verdict"] == "approved"
    assert stored["label"] == "ACCEPT_WITH_REVIEWER_FIX"
    assert stored["reviewer_fix"] is True

    # A plain "approved" submission (no reviewer-fix label) stores
    # label == "approved" and carries no reviewer_fix marker at all.
    branch2 = flow.stage("ENG-10", SHA_B, pr_number=15)
    emitted2 = await flow.emitter.emit("demo", "ENG-10", verification=(("t", "ok"),))
    outcome2 = await flow.turns.submit_review(
        "demo",
        **_submission(
            emitted2.event.event_id, "ENG-10", SHA_B,
            flow.verdict(SHA_B, branch2, 15),
        ),
    )
    assert outcome2.kind == "merged", outcome2
    stored2 = _stored_verdict_json(flow, emitted2.event.event_id)
    assert stored2["verdict"] == "approved"
    assert stored2["label"] == "approved"
    assert "reviewer_fix" not in stored2


@pytest.mark.asyncio
async def test_interleaved_opposing_submission_settles_exactly_once(
    flow: ProductionShapedFlow,
) -> None:
    # Sol a9cc6d5f required test 3: interleave turn-completed handling
    # with an opposing valid submit-review and prove exactly one
    # settlement, from the persisted document. The old race window —
    # observation reading no pending submission, then awaiting the
    # thread report — is armed as a trap: any thread/read fires the
    # conflicting submission mid-await, so if observation ever reopens
    # that window the stale approved report would settle after the
    # opposing verdict and the assertions below would catch the double
    # settlement.
    #
    # INFRA-223 recurrence: observing a turn-completed notification for
    # the exact outstanding wake, with no submitted verdict, no longer
    # waits forever for a possibly-never-arriving submission — it
    # durably marks the wake 'stalled' (never a verdict) and releases
    # it. That is a STRONGER form of "never settle from an inferred
    # thread report", not a weaker one: a submission racing in afterward
    # for that exact stalled event_id is refused outright, and only an
    # explicit retry_stalled_wake can make it settleable again.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    opposing = flow.verdict(SHA_A, branch, 14, defect=True)
    flow.report(flow.verdict(SHA_A, branch, 14))
    fired: list[Any] = []

    async def fire(method: str) -> None:
        if method == "thread/read" and not fired:
            fired.append(
                await flow.turns.submit_review(
                    "demo",
                    **_submission(
                        emitted.event.event_id, "ENG-9", SHA_A, opposing
                    ),
                )
            )

    flow.rpc.on_request = fire

    observed = await flow.turns.on_notification(
        RpcNotification("turn/completed", {"threadId": "thr_legacy"})
    )

    # Observation never opened the window: no report await, no trap —
    # and the wake is stalled, not silently left outstanding forever.
    assert observed is not None and observed.kind == "stalled"
    assert fired == [] and "thread/read" not in flow.rpc.methods
    assert flow.turns.outstanding_wake("demo") is None
    assert _submitted_rows(flow) == []

    # A submission for the now-stalled event is refused outright: no
    # verdict — opposing or otherwise — can settle a stalled wake
    # without an explicit retry_stalled_wake first.
    with pytest.raises(SubmissionRejected):
        await flow.turns.submit_review(
            "demo",
            **_submission(emitted.event.event_id, "ENG-9", SHA_A, opposing),
        )
    assert _submitted_rows(flow) == []
    assert flow.github.merge_calls == []
    assert "thread/read" not in flow.rpc.methods


@pytest.mark.asyncio
async def test_crash_after_submission_resumes_the_exact_document(
    flow: ProductionShapedFlow,
) -> None:
    # Sol a9cc6d5f required test 4: a crash between the exactly-once
    # persist and settlement completion resumes that exact document on
    # the next observation, without pulling the thread.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-11", SHA_B, pr_number=16)
    emitted = await flow.emitter.emit("demo", "ENG-11", verification=(("t", "ok"),))
    document = flow.verdict(SHA_B, branch, 16)
    with flow.database.transaction() as connection:
        connection.execute(
            "INSERT INTO submitted_verdicts("
            "event_id, project_key, issue_id, candidate_sha, "
            "reviewed_thread_id, reviewed_generation, verdict_json, state, "
            "created_at, updated_at) "
            "VALUES (?, 'demo', 'ENG-11', ?, 'thr_legacy', 1, ?, 'submitted', "
            "'2026-08-28T12:00:00+00:00', '2026-08-28T12:00:00+00:00')",
            (emitted.event.event_id, SHA_B, document),
        )
    # No thread/read response is armed: the stored document alone settles.

    resumed = await flow.turns.handle_turn("demo")

    assert resumed.kind == "merged"
    assert resumed.merge_sha == merge_sha_for(SHA_B)
    assert _submitted_rows(flow) == [
        (emitted.event.event_id, "settled", document)
    ]
    assert len(flow.github.merge_calls) == 1
    assert "thread/read" not in flow.rpc.methods


def _persist_submitted_row(
    flow: ProductionShapedFlow,
    event_id: str,
    issue_id: str,
    sha: str,
    document: str,
) -> None:
    """A submission durably persisted, then the process died pre-settlement."""

    with flow.database.transaction() as connection:
        connection.execute(
            "INSERT INTO submitted_verdicts("
            "event_id, project_key, issue_id, candidate_sha, "
            "reviewed_thread_id, reviewed_generation, verdict_json, state, "
            "created_at, updated_at) "
            "VALUES (?, 'demo', ?, ?, 'thr_legacy', 1, ?, 'submitted', "
            "'2026-08-28T12:00:00+00:00', '2026-08-28T12:00:00+00:00')",
            (event_id, issue_id, sha, document),
        )


def _replace_channel_durably(flow: ProductionShapedFlow) -> None:
    """The durable half of a reviewer-channel replacement: new thread,
    incremented generation, installed NON-ready (INFRA-303, Sol correction
    0bbc3600 C05). Enough on its own for a race hook that only needs the
    binding to have changed underneath a submission."""

    flow.merger.begin_replacement(
        "demo",
        expected_thread_id="thr_legacy",
        expected_generation=1,
        reason="reviewer channel rotated",
    )
    flow.merger.complete_replacement(
        "demo",
        expected_thread_id="thr_legacy",
        expected_generation=1,
        new_thread_id="thr_new",
    )


async def _replace_channel(flow: ProductionShapedFlow) -> None:
    """Replace the reviewer channel and prove the replacement's identity so
    it becomes ready -- exactly the production ``sol_task_reconcile``
    sequence (INFRA-303, Sol correction 0bbc3600 C05)."""

    _replace_channel_durably(flow)
    await flow.merger.configure_adopted_thread("demo", expected_thread_id="thr_new")


@pytest.mark.asyncio
async def test_channel_replacement_leaves_persisted_submission_non_settling(
    flow: ProductionShapedFlow,
) -> None:
    # Sol 743338e2 required test 1: persist a valid submission, replace
    # the reviewer channel with a new generation, run recovery, and
    # assert zero review, merge, correction, or wake-completion effects.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    document = flow.verdict(SHA_A, branch, 14)
    _persist_submitted_row(flow, emitted.event.event_id, "ENG-9", SHA_A, document)
    await _replace_channel(flow)

    outcomes = await flow.turns.recover_outstanding()

    assert [outcome.kind for outcome in outcomes] == ["stale_submission"]
    assert outcomes[0].event_id == emitted.event.event_id
    # The row stays 'submitted': non-settling, awaiting the new binding.
    assert _submitted_rows(flow) == [
        (emitted.event.event_id, "submitted", document)
    ]
    assert _review_count(flow) == 0
    assert flow.github.merge_calls == []
    assert flow.outbox.pending("demo") == ()
    assert flow.linear.targets == []
    assert flow.turns.outstanding_wake("demo") == (emitted.event, "delivered")
    # The refusal is stable across repeated recovery: still no effects.
    again = await flow.turns.recover_outstanding()
    assert [outcome.kind for outcome in again] == ["stale_submission"]
    assert _submitted_rows(flow) == [
        (emitted.event.event_id, "submitted", document)
    ]
    assert flow.turns.outstanding_wake("demo") == (emitted.event, "delivered")


@pytest.mark.asyncio
async def test_replacement_binding_submission_supersedes_and_settles_once(
    flow: ProductionShapedFlow,
) -> None:
    # Sol 743338e2 required test 2: after the stale refusal, a submission
    # from the replacement thread/generation supersedes the stale row via
    # the UPDATE-if-stale CAS and settles exactly once — settling its own
    # document, never the stale approved evidence.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    stale_document = flow.verdict(SHA_A, branch, 14)
    _persist_submitted_row(
        flow, emitted.event.event_id, "ENG-9", SHA_A, stale_document
    )
    await _replace_channel(flow)
    stale = await flow.turns.recover_outstanding()
    assert [outcome.kind for outcome in stale] == ["stale_submission"]
    # The wake is re-delivered to the replacement channel: register_wake
    # reopens the stale delivery atomically and delivery re-binds it.
    redelivered = await flow.delivery.deliver("demo", emitted.event)
    assert redelivered.delivered is True
    assert (redelivered.thread_id, redelivered.generation) == ("thr_new", 2)

    fresh_document = flow.verdict(SHA_A, branch, 14, defect=True)
    fresh = {
        **_submission(emitted.event.event_id, "ENG-9", SHA_A, fresh_document),
        "reviewed_thread_id": "thr_new",
        "reviewed_generation": 2,
    }
    outcome = await flow.turns.submit_review("demo", **fresh)

    assert outcome.kind == "corrections_required", outcome
    assert _submitted_rows(flow) == [
        (emitted.event.event_id, "settled", fresh_document)
    ]
    pending = flow.outbox.pending("demo")
    assert len(pending) == 1
    assert pending[0].reviewed_sha == SHA_A
    # Exactly once: the stale approved document never merged, and the
    # identical duplicate from the current binding replays the result.
    assert flow.github.merge_calls == []
    duplicate = await flow.turns.submit_review("demo", **fresh)
    assert duplicate == outcome
    assert len(flow.outbox.pending("demo")) == 1
    assert flow.github.merge_calls == []


@pytest.mark.asyncio
async def test_replacement_racing_persistence_persists_no_stale_identity(
    flow: ProductionShapedFlow,
) -> None:
    # Sol 743338e2 required test 3 (first interleaving): the channel is
    # replaced between submission validation and persistence, via an
    # injected hook on the persistence seam. The binding-conditioned
    # persist stores nothing, so no stale identity exists to settle.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    document = flow.verdict(SHA_A, branch, 14)
    original = flow.turns._persist_submission

    def replace_then_persist(**kwargs: Any) -> Any:
        _replace_channel_durably(flow)
        return original(**kwargs)

    flow.turns._persist_submission = replace_then_persist  # type: ignore[method-assign]
    with pytest.raises(SubmissionRejected, match="replaced while persisting"):
        await flow.turns.submit_review(
            "demo",
            **_submission(emitted.event.event_id, "ENG-9", SHA_A, document),
        )

    assert _submitted_rows(flow) == []
    assert _review_count(flow) == 0
    assert flow.github.merge_calls == []
    assert flow.outbox.pending("demo") == ()
    assert flow.turns.outstanding_wake("demo") == (emitted.event, "delivered")
    # Recovery finds nothing submitted: the stale identity cannot settle.
    # The replacement becomes ready only through its identity proof
    # (INFRA-303 C05), exactly as production's sol_task_reconcile does.
    flow.turns._persist_submission = original  # type: ignore[method-assign]
    await flow.merger.configure_adopted_thread("demo", expected_thread_id="thr_new")
    outcomes = await flow.turns.recover_outstanding()
    assert [outcome.kind for outcome in outcomes] == ["awaiting_submission"]


@pytest.mark.asyncio
async def test_replacement_after_persistence_refuses_direct_settlement(
    flow: ProductionShapedFlow,
) -> None:
    # Sol 743338e2 required test 3 (second interleaving): the channel is
    # replaced after the exactly-once persist but before the direct
    # settlement. The settlement-entry revalidation refuses; the row
    # stays 'submitted' and nothing settles from the stale identity.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    document = flow.verdict(SHA_A, branch, 14)
    original = flow.turns._persist_submission

    def persist_then_replace(**kwargs: Any) -> Any:
        persisted = original(**kwargs)
        _replace_channel_durably(flow)
        return persisted

    flow.turns._persist_submission = persist_then_replace  # type: ignore[method-assign]
    outcome = await flow.turns.submit_review(
        "demo",
        **_submission(emitted.event.event_id, "ENG-9", SHA_A, document),
    )

    assert outcome.kind == "stale_submission"
    assert _submitted_rows(flow) == [
        (emitted.event.event_id, "submitted", document)
    ]
    assert _review_count(flow) == 0
    assert flow.github.merge_calls == []
    assert flow.outbox.pending("demo") == ()
    assert flow.turns.outstanding_wake("demo") == (emitted.event, "delivered")


async def _approved_settlement(
    flow: ProductionShapedFlow, issue_id: str, sha: str, branch: str, number: int
) -> Any:
    """An approved review + settlement durably bound to generation 1."""

    from hermes_orchestrator.verdicts import VerdictBinding, parse_verdict

    emitted = await flow.emitter.emit("demo", issue_id, verification=(("t", "ok"),))
    admitted = flow.admission.admit("demo", emitted.event, received_generation=1)
    verdict = parse_verdict(
        flow.verdict(sha, branch, number),
        expected=VerdictBinding(
            repository="j-paterson/demo",
            branch=branch,
            reviewed_sha=sha,
        ),
    ).with_pr_number(number)
    record = await flow.reviews.record_verdict(admitted, issue_id, verdict)
    return emitted, record


@pytest.mark.asyncio
async def test_handle_turn_boundary_refuses_the_stale_settlement(
    flow: ProductionShapedFlow,
) -> None:
    # Sol 165f5ee6 packet 3 required test 2 (intake recovery): an
    # approved generation-1 settlement whose wake already completed is
    # re-driven by handle_turn's boundary resume after the channel is
    # replaced — the settlement-claim fence refuses, the row stays
    # recorded, and nothing crosses the GitHub boundary.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-3", SHA_C, pr_number=16)
    emitted, record = await _approved_settlement(flow, "ENG-3", SHA_C, branch, 16)
    assert flow.merger.complete_admitted_wake("demo", emitted.event.event_id)
    await _replace_channel(flow)

    boundary = await flow.turns.handle_turn("demo")

    assert boundary.kind == "no_outstanding_wake"
    settlement = flow.settlements.get(record.review_id)
    assert settlement.state == "recorded"
    assert (settlement.thread_id, settlement.thread_generation) == ("thr_legacy", 1)
    assert flow.github.merge_calls == []
    assert _review_count(flow) == 1
    review_state = flow.database.scalar(
        "SELECT state FROM reviews WHERE review_id = ?", (record.review_id,)
    )
    assert str(review_state) == "approved"
    # The refusal is stable across repeated boundaries.
    again = await flow.turns.handle_turn("demo")
    assert again.kind == "no_outstanding_wake"
    assert flow.settlements.get(record.review_id).state == "recorded"
    assert flow.github.merge_calls == []


@pytest.mark.asyncio
async def test_fresh_generation_submission_supersedes_the_stale_settlement(
    flow: ProductionShapedFlow,
) -> None:
    # Sol 165f5ee6 packet 3 required test 4: generation-1 approval and
    # settlement survive a crash; the channel is replaced; every
    # recovery refuses; then a fresh generation-2 submission supersedes
    # both stale rows (submitted verdict and settlement binding) and
    # settles exactly once.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    document = flow.verdict(SHA_A, branch, 14)
    emitted, record = await _approved_settlement(flow, "ENG-9", SHA_A, branch, 14)
    _persist_submitted_row(flow, emitted.event.event_id, "ENG-9", SHA_A, document)
    await _replace_channel(flow)

    outcomes = await flow.turns.recover_outstanding()
    assert [outcome.kind for outcome in outcomes] == ["stale_submission"]
    assert flow.settlements.get(record.review_id).state == "recorded"
    assert flow.github.merge_calls == []

    fresh = {
        **_submission(emitted.event.event_id, "ENG-9", SHA_A, document),
        "reviewed_thread_id": "thr_new",
        "reviewed_generation": 2,
    }
    outcome = await flow.turns.submit_review("demo", **fresh)

    assert outcome.kind == "merged"
    assert outcome.merge_sha == merge_sha_for(SHA_A)
    assert len(flow.github.merge_calls) == 1
    settlement = flow.settlements.get(record.review_id)
    assert settlement.state == "settled"
    assert (settlement.thread_id, settlement.thread_generation) == ("thr_new", 2)
    assert _submitted_rows(flow) == [
        (emitted.event.event_id, "settled", document)
    ]
    # Exactly once: an identical duplicate replays the settled result.
    duplicate = await flow.turns.submit_review("demo", **fresh)
    assert duplicate == outcome
    assert len(flow.github.merge_calls) == 1


@pytest.mark.asyncio
async def test_duplicates_idempotent_only_for_the_current_binding(
    flow: ProductionShapedFlow,
) -> None:
    # Sol 743338e2 required test 4: identical duplicate submissions are
    # idempotent only while their thread/generation is still the current
    # binding; after replacement the exact same bytes fail closed.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    document = flow.verdict(SHA_A, branch, 14)
    submission = _submission(emitted.event.event_id, "ENG-9", SHA_A, document)

    first = await flow.turns.submit_review("demo", **submission)
    assert first.kind == "merged"
    second = await flow.turns.submit_review("demo", **submission)
    assert second == first
    assert len(flow.github.merge_calls) == 1

    await _replace_channel(flow)
    with pytest.raises(SubmissionRejected, match="reviewer-channel binding"):
        await flow.turns.submit_review("demo", **submission)
    assert len(flow.github.merge_calls) == 1
    assert _submitted_rows(flow) == [
        (emitted.event.event_id, "settled", document)
    ]


def _no_discoverable_pull(flow: ProductionShapedFlow) -> None:
    """Model 'no pull request exists for the exact reviewed head'.

    INFRA-217: discovery is overridden to find nothing while the staged
    open summary stays in place — the harness's branch-head fake reads
    ``open_pulls``, so clearing the stores would break admission's
    branch-head check rather than model a missing pull request.
    """

    flow.github.discover_override = lambda *args: None


@pytest.mark.asyncio
async def test_no_pull_request_settles_corrections_required_with_pr_number_zero(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-202 (a), rebased on INFRA-217 discovery: Fable pushes a clean
    # candidate with no pull request; Sol may still return
    # corrections_required without having opened one yet. Settlement
    # binds the derived pr_number 0, delivers the packet to the lead
    # outbox with pr_number 0, and completes the wake.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    document = flow.verdict(SHA_A, branch, 0, defect=True)
    _no_discoverable_pull(flow)

    outcome = await flow.turns.submit_review(
        "demo", **_submission(emitted.event.event_id, "ENG-9", SHA_A, document)
    )

    assert outcome.kind == "corrections_required", outcome
    assert _submitted_rows(flow) == [
        (emitted.event.event_id, "settled", document)
    ]
    pending = flow.outbox.pending("demo")
    assert len(pending) == 1
    assert pending[0].pr_number == 0
    row = flow.database.execute("SELECT state FROM wake_deliveries").fetchone()
    assert row["state"] == "completed"
    assert flow.github.merge_calls == []


@pytest.mark.asyncio
async def test_no_pull_request_refuses_an_approved_verdict(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-202 (b), rebased on INFRA-217: an approved verdict requires a
    # DISCOVERED pull request (open or merged) at the exact reviewed
    # head. The refusal happens before any persistence — no submitted
    # row, no merge call, the wake left outstanding — so a corrected
    # retry starts clean.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    document = flow.verdict(SHA_A, branch, 0)
    _no_discoverable_pull(flow)

    with pytest.raises(
        SubmissionRejected,
        match="approval requires a pull request at the exact reviewed head",
    ):
        await flow.turns.submit_review(
            "demo", **_submission(emitted.event.event_id, "ENG-9", SHA_A, document)
        )

    assert _submitted_rows(flow) == []
    assert flow.github.merge_calls == []
    assert flow.turns.outstanding_wake("demo") == (emitted.event, "delivered")


@pytest.mark.asyncio
async def test_exactly_one_matching_pr_still_binds_its_number(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-202 (c): exactly one open pull request whose head matches the
    # candidate still binds that number, unchanged from prior behavior.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))

    outcome = await flow.turns.submit_review(
        "demo",
        **_submission(
            emitted.event.event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14)
        ),
    )

    assert outcome.kind == "merged"
    assert outcome.merge_sha == merge_sha_for(SHA_A)


@pytest.mark.asyncio
async def test_mismatched_head_or_ambiguous_discovery_rejects_before_persistence(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-217: a pull request whose head does not match the reviewed
    # candidate is simply NOT discovered (approval then refuses before
    # persistence), and two pull requests sharing the exact head fail
    # closed as ambiguous discovery — in both cases nothing durable is
    # written and the wake stays outstanding.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))

    # Mismatched head: the only PR's head is not the reviewed SHA.
    flow.github.open_pulls = (
        open_summary(number=14, head_sha=SHA_B, head_ref=branch),
    )
    flow.github.full_pulls = {
        14: open_pull(number=14, head_sha=SHA_B, head_ref=branch)
    }
    with pytest.raises(
        SubmissionRejected,
        match="approval requires a pull request at the exact reviewed head",
    ):
        await flow.turns.submit_review(
            "demo",
            **_submission(
                emitted.event.event_id, "ENG-9", SHA_A,
                flow.verdict(SHA_A, branch, 14),
            ),
        )
    assert _submitted_rows(flow) == []

    # Ambiguous: two pull requests at the exact reviewed head.
    flow.github.open_pulls = (
        open_summary(number=14, head_sha=SHA_A, head_ref=branch),
        open_summary(number=15, head_sha=SHA_A, head_ref=branch),
    )
    flow.github.full_pulls = {}
    with pytest.raises(
        SubmissionRejected, match="pull-request discovery failed"
    ):
        await flow.turns.submit_review(
            "demo",
            **_submission(
                emitted.event.event_id, "ENG-9", SHA_A,
                flow.verdict(SHA_A, branch, 14),
            ),
        )
    assert _submitted_rows(flow) == []
    assert flow.github.merge_calls == []
    assert flow.turns.outstanding_wake("demo") == (emitted.event, "delivered")


@pytest.mark.asyncio
async def test_has_pending_submission_true_only_while_a_submitted_row_exists(
    flow: ProductionShapedFlow,
) -> None:
    """INFRA-198 P1: the read-only helper MergerSession.review_active uses.

    True only for a project with a durable submitted_verdicts row still in
    state 'submitted'; false with no row, for a different project, and
    once the row is settled.
    """

    assert flow.turns.has_pending_submission("demo") is False

    now = flow.clock.isoformat()
    flow.database.execute(
        "INSERT INTO submitted_verdicts(event_id, project_key, issue_id, "
        "candidate_sha, reviewed_thread_id, reviewed_generation, "
        "verdict_json, state, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'submitted', ?, ?)",
        ("evt-pending-1", "demo", "ENG-1", SHA_A, "thr", 1, "{}", now, now),
    )

    assert flow.turns.has_pending_submission("demo") is True
    assert flow.turns.has_pending_submission("other-project") is False

    flow.database.execute(
        "UPDATE submitted_verdicts SET state = 'settled' WHERE event_id = ?",
        ("evt-pending-1",),
    )

    assert flow.turns.has_pending_submission("demo") is False


@pytest.mark.asyncio
async def test_stale_settled_wake_is_reconciled_before_selection(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-216 rework R2: an admitted/delivered wake whose review is
    # already 'merged' and whose merge settlement is already 'settled'
    # (the wake row missed its terminal transition — crash after
    # settlement, or an externally reconciled merge) must be reconciled
    # to the normal 'completed' vocabulary during intake selection, so
    # it can never mask the genuinely outstanding wake behind it.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    settled = await flow.turns.submit_review(
        "demo",
        **_submission(
            emitted.event.event_id, "ENG-9", SHA_A,
            flow.verdict(SHA_A, branch, 14),
        ),
    )
    assert settled.kind == "merged"
    # Preconditions for the reconciliation predicate, both durable.
    assert flow.database.execute(
        "SELECT state FROM reviews WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()["state"] == "merged"
    assert flow.database.execute(
        "SELECT state FROM merge_settlements WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()["state"] == "settled"
    completed = flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()["state"]

    for stale_state in ("delivered", "admitted"):
        # Simulate the missed terminal transition.
        flow.database.execute(
            "UPDATE wake_deliveries SET state = ? WHERE event_id = ?",
            (stale_state, emitted.event.event_id),
        )
        outstanding = flow.turns.outstanding_wake("demo")
        assert outstanding is None  # nothing else pending: stale row consumed
        row = flow.database.execute(
            "SELECT state FROM wake_deliveries WHERE event_id = ?",
            (emitted.event.event_id,),
        ).fetchone()
        # Byte-identical vocabulary to a cleanly settled wake's terminal state.
        assert row["state"] == completed == "completed"

    # The genuinely outstanding wake behind the stale row surfaces in
    # the SAME pass. The fresh candidate is emitted first, while the
    # settled row is terminal and the reviewer is free (INFRA-221 would
    # otherwise hold it durably queued behind the simulated stale row),
    # and only then is the stale row put back to mask it.
    flow.stage("ENG-11", SHA_B, pr_number=16)
    fresh = await flow.emitter.emit("demo", "ENG-11", verification=(("t", "ok"),))
    assert fresh.delivery.delivered is True
    flow.database.execute(
        "UPDATE wake_deliveries SET state = 'delivered' WHERE event_id = ?",
        (emitted.event.event_id,),
    )
    outstanding = flow.turns.outstanding_wake("demo")
    assert outstanding is not None
    event, state = outstanding
    assert (event.event_id, state) == (fresh.event.event_id, "delivered")
    # Idempotent: a second pass neither rewrites nor re-journals.
    events_after_first = flow.database.execute(
        "SELECT COUNT(*) AS n FROM events "
        "WHERE event_type = 'wake_delivery.reconciled_complete'",
    ).fetchone()["n"]
    again = flow.turns.outstanding_wake("demo")
    assert again is not None and again[0].event_id == fresh.event.event_id
    assert flow.database.execute(
        "SELECT COUNT(*) AS n FROM events "
        "WHERE event_type = 'wake_delivery.reconciled_complete'",
    ).fetchone()["n"] == events_after_first
    assert events_after_first >= 1


@pytest.mark.asyncio
async def test_pending_merged_descendant_retires_itself_and_stale_parent(
    flow: ProductionShapedFlow,
) -> None:
    """A recovered merge clears both queue rows without another review."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_B, pr_number=14)
    newer = await flow.emitter.emit(
        "demo", "ENG-9", verification=(("t", "ok"),)
    )
    settled = await flow.turns.submit_review(
        "demo",
        **_submission(
            newer.event.event_id,
            "ENG-9",
            SHA_B,
            flow.verdict(SHA_B, branch, 14),
        ),
    )
    assert settled.kind == "merged"

    older_at = flow.clock - timedelta(minutes=5)
    newer_at = flow.clock.isoformat()
    flow.database.execute(
        "UPDATE wake_deliveries SET state = 'pending', created_at = ?, "
        "updated_at = ? WHERE event_id = ?",
        (newer_at, newer_at, newer.event.event_id),
    )
    _insert_wake(
        flow,
        event_id="evt-old",
        issue_id="ENG-9",
        sha=SHA_A,
        state="delivered",
        created_at=older_at,
    )
    flow.git.ancestor[(SHA_A, SHA_B)] = True

    assert flow.turns.outstanding_wake("demo") is None
    rows = flow.database.execute(
        "SELECT event_id, state FROM wake_deliveries ORDER BY created_at"
    ).fetchall()
    assert [(row["event_id"], row["state"]) for row in rows] == [
        ("evt-old", "completed"),
        (newer.event.event_id, "completed"),
    ]


@pytest.mark.asyncio
async def test_partially_settled_wake_is_never_reconciled(
    flow: ProductionShapedFlow,
) -> None:
    # Fail-closed: merged review WITHOUT a settled settlement (and the
    # missing-rows case) leaves the stale row untouched and selected,
    # exactly as before INFRA-216 R2.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    settled = await flow.turns.submit_review(
        "demo",
        **_submission(
            emitted.event.event_id, "ENG-9", SHA_A,
            flow.verdict(SHA_A, branch, 14),
        ),
    )
    assert settled.kind == "merged"
    flow.database.execute(
        "UPDATE wake_deliveries SET state = 'delivered' WHERE event_id = ?",
        (emitted.event.event_id,),
    )
    flow.database.execute(
        "UPDATE merge_settlements SET state = 'merging' WHERE event_id = ?",
        (emitted.event.event_id,),
    )
    outstanding = flow.turns.outstanding_wake("demo")
    assert outstanding is not None
    assert outstanding[0].event_id == emitted.event.event_id
    assert flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()["state"] == "delivered"

    # Missing both rows entirely: a plain freshly delivered wake is
    # selected untouched.
    flow.database.execute(
        "DELETE FROM merge_settlements WHERE event_id = ?",
        (emitted.event.event_id,),
    )
    flow.database.execute(
        "DELETE FROM reviews WHERE event_id = ?", (emitted.event.event_id,)
    )
    outstanding = flow.turns.outstanding_wake("demo")
    assert outstanding is not None
    assert outstanding[0].event_id == emitted.event.event_id


def _durable_review_rows(flow: ProductionShapedFlow) -> dict[str, int]:
    """Every durable row an ineligible approval must NOT have written."""

    return {
        "submitted_verdicts": int(
            flow.database.scalar("SELECT count(*) FROM submitted_verdicts")
        ),
        "reviews": int(flow.database.scalar("SELECT count(*) FROM reviews")),
        "merge_settlements": int(
            flow.database.scalar("SELECT count(*) FROM merge_settlements")
        ),
        "completed_wakes": int(
            flow.database.scalar(
                "SELECT count(*) FROM wake_deliveries WHERE state = 'completed'"
            )
        ),
    }


@pytest.mark.asyncio
async def test_closed_unmerged_pull_rejects_before_persistence_then_retry_succeeds(
    flow: ProductionShapedFlow,
) -> None:
    # Sol correction 6e1bfe60 required test 1: a closed-unmerged
    # exact-head pull is DISCOVERED but is not approval-eligible. Before
    # the correction the approval persisted here and the merge driver
    # rejected it later, consuming the wake so the corrected retry
    # conflicted. Now it rejects before any durable write, and the
    # corrected retry for the SAME wake succeeds once an eligible pull
    # exists.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    flow.github.full_pulls = {
        14: open_pull(
            number=14, head_sha=SHA_A, head_ref=branch, state="closed", merged=False
        )
    }
    before = _durable_review_rows(flow)

    with pytest.raises(SubmissionRejected, match="closed and unmerged"):
        await flow.turns.submit_review(
            "demo",
            **_submission(
                emitted.event.event_id, "ENG-9", SHA_A,
                flow.verdict(SHA_A, branch, 14),
            ),
        )

    assert _durable_review_rows(flow) == before
    assert flow.github.merge_calls == []
    assert flow.turns.outstanding_wake("demo") == (emitted.event, "delivered")

    # Sol opens an eligible pull; the corrected retry for the same wake
    # settles normally.
    flow.github.full_pulls = {
        14: open_pull(number=14, head_sha=SHA_A, head_ref=branch)
    }
    retry = await flow.turns.submit_review(
        "demo",
        **_submission(
            emitted.event.event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14)
        ),
    )
    assert retry.kind == "merged"


@pytest.mark.asyncio
async def test_wrong_base_pull_rejects_before_persistence_then_succeeds(
    flow: ProductionShapedFlow,
) -> None:
    # Required test 2: an exact-head pull targeting a non-integration
    # base is ineligible before persistence; once an exact
    # same-repository pull targeting main exists, the retry succeeds.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    flow.github.full_pulls = {
        14: open_pull(
            number=14, head_sha=SHA_A, head_ref=branch, base_ref="release/next"
        )
    }
    before = _durable_review_rows(flow)

    with pytest.raises(SubmissionRejected, match="integration branch"):
        await flow.turns.submit_review(
            "demo",
            **_submission(
                emitted.event.event_id, "ENG-9", SHA_A,
                flow.verdict(SHA_A, branch, 14),
            ),
        )

    assert _durable_review_rows(flow) == before
    assert flow.github.merge_calls == []

    flow.github.full_pulls = {
        14: open_pull(number=14, head_sha=SHA_A, head_ref=branch)
    }
    retry = await flow.turns.submit_review(
        "demo",
        **_submission(
            emitted.event.event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14)
        ),
    )
    assert retry.kind == "merged"


@pytest.mark.asyncio
async def test_foreign_head_repository_rejects_before_persistence(
    flow: ProductionShapedFlow,
) -> None:
    # Required test 3: a fork head is ineligible even when branch and
    # SHA match exactly.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    flow.github.full_pulls = {
        14: open_pull(
            number=14,
            head_sha=SHA_A,
            head_ref=branch,
            head_repository="someone-else/demo",
        )
    }
    before = _durable_review_rows(flow)

    with pytest.raises(SubmissionRejected, match="same-repository"):
        await flow.turns.submit_review(
            "demo",
            **_submission(
                emitted.event.event_id, "ENG-9", SHA_A,
                flow.verdict(SHA_A, branch, 14),
            ),
        )

    assert _durable_review_rows(flow) == before
    assert flow.github.merge_calls == []


@pytest.mark.asyncio
async def test_open_same_repository_pull_targeting_main_merges_normally(
    flow: ProductionShapedFlow,
) -> None:
    # Required test 4: the eligible open case is unchanged.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))

    outcome = await flow.turns.submit_review(
        "demo",
        **_submission(
            emitted.event.event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14)
        ),
    )

    assert outcome.kind == "merged"
    assert outcome.merge_sha == merge_sha_for(SHA_A)


@pytest.mark.asyncio
async def test_corrections_required_still_settles_with_no_pull_request(
    flow: ProductionShapedFlow,
) -> None:
    # Required test 6: corrections never require a pull request, and the
    # derived internal PR identity stays zero.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    document = flow.verdict(SHA_A, branch, 0, defect=True)
    _no_discoverable_pull(flow)

    outcome = await flow.turns.submit_review(
        "demo", **_submission(emitted.event.event_id, "ENG-9", SHA_A, document)
    )

    assert outcome.kind == "corrections_required"
    pending = flow.outbox.pending("demo")
    assert len(pending) == 1
    assert pending[0].pr_number == 0
    assert flow.github.merge_calls == []


# INFRA-212: a corrections_required submission must validate, persist and
# settle from Sol's own Codex workspace, where no credential is readable
# at all. The live defect was a Keychain read (`security` exited 44)
# during composition; these tests hold the whole submission path to the
# stronger rule -- not one credential read anywhere.

LINEAR_KEYCHAIN_SERVICE = "hermes-orchestrator-linear"


class _CredentialUnavailable(RuntimeError):
    """The live sandbox failure: ``security`` exits 44 on every read."""


@dataclass
class _RefusingKeychain:
    """A credential reader that RECORDS then REFUSES every read.

    Any read at all is therefore visible to the assertions below, and
    any code that depends on one fails loudly instead of degrading.
    """

    reads: list[tuple[str, str]] = field(default_factory=list)

    def read(self, service: str, account: str) -> str:
        self.reads.append((service, account))
        raise _CredentialUnavailable(f"security exited 44 reading {service}")


def _forward(proxy: Any, name: str) -> Callable[..., Any]:
    def call(*args: Any, **kwargs: Any) -> Any:
        return getattr(proxy, name)(*args, **kwargs)

    return call


def _refuse_credentials(flow: ProductionShapedFlow) -> _RefusingKeychain:
    """Put every credentialed entry point behind the PRODUCTION proxy.

    Each of GitHub, CircleCI and Linear is replaced by the real
    :class:`DeferredCollaborator` over a keychain that refuses, which is
    exactly the shape ``build_merge_flow`` / ``cli._open_merge_flow``
    compose in the Codex workspace: nothing is read while the graph is
    built, and the first genuine USE of a collaborator reads the
    credential and fails closed. The harness's fakes keep their plain
    data attributes (the branch-head probe reads ``open_pulls``), so only
    the credentialed calls are affected.
    """

    keychain = _RefusingKeychain()
    github = DeferredCollaborator(
        lambda: keychain.read(GITHUB_KEYCHAIN_SERVICE, "default")
    )
    circleci = DeferredCollaborator(
        lambda: keychain.read(CIRCLECI_KEYCHAIN_SERVICE, "default")
    )
    linear = DeferredCollaborator(
        lambda: keychain.read(LINEAR_KEYCHAIN_SERVICE, "default")
    )
    for name in (
        "merge",
        "list_open_pulls",
        "get_pull_request",
        "discover_pull_request",
    ):
        setattr(flow.github, name, _forward(github, name))
    flow.ci.check = _forward(circleci, "check")
    flow.linear.project = _forward(linear, "project")
    return keychain


def _pending_linear_effects(flow: ProductionShapedFlow) -> list[str]:
    return [
        str(row["effect_id"])
        for row in flow.database.execute(
            "SELECT effect_id FROM external_effects "
            "WHERE adapter = 'linear' AND state = 'pending' "
            "ORDER BY effect_id"
        ).fetchall()
    ]


@pytest.mark.asyncio
async def test_corrections_submission_settles_without_any_credential_read(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-212 required test 1: the exact live case. Sol submits a
    # corrections_required verdict from a workspace where GitHub,
    # CircleCI and Linear are all unreadable; the submission must still
    # validate the exact event, issue, candidate SHA, thread, generation,
    # manifest and verdict, persist once, settle, and deliver the
    # correction durably -- without one credential read.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-10", SHA_A, pr_number=15)
    emitted = await flow.emitter.emit("demo", "ENG-10", verification=(("t", "ok"),))
    document = flow.verdict(SHA_A, branch, 15, defect=True)
    keychain = _refuse_credentials(flow)

    outcome = await flow.turns.submit_review(
        "demo", **_submission(emitted.event.event_id, "ENG-10", SHA_A, document)
    )

    assert keychain.reads == []
    assert outcome.kind == "corrections_required", outcome
    assert outcome.event_id == emitted.event.event_id
    assert _submitted_rows(flow) == [
        (emitted.event.event_id, "settled", document)
    ]
    # Durable correction delivery is unchanged and is what actually
    # returns the work to the lead.
    pending = flow.outbox.pending("demo")
    assert len(pending) == 1
    assert pending[0].issue_id == "ENG-10"
    assert pending[0].reviewed_sha == SHA_A
    assert pending[0].source == REVIEW_SOURCE
    row = flow.database.execute("SELECT state FROM wake_deliveries").fetchone()
    assert row["state"] == "completed"
    # The Linear status move is never silently skipped: it is journaled
    # as a durable pending effect for the next recovery boundary.
    review_id = f"review:demo:{emitted.event.event_id}"
    assert _pending_linear_effects(flow) == [
        f"linear:ENG-10:corrections:{review_id}"
    ]


@pytest.mark.asyncio
async def test_credential_free_corrections_preserve_every_refusal(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-212 required test 2: the preserved behaviours still hold on
    # the credential-free path -- stale generation refused, conflicting
    # submission refused, exact duplicate idempotent, and the durable
    # correction delivered exactly once.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-10", SHA_A, pr_number=15)
    emitted = await flow.emitter.emit("demo", "ENG-10", verification=(("t", "ok"),))
    document = flow.verdict(SHA_A, branch, 15, defect=True)
    submission = _submission(emitted.event.event_id, "ENG-10", SHA_A, document)
    keychain = _refuse_credentials(flow)

    # Stale generation (and a stale thread) refuse before any write.
    for stale in (
        {**submission, "reviewed_generation": 2},
        {**submission, "reviewed_thread_id": "thr_other"},
    ):
        with pytest.raises(SubmissionRejected):
            await flow.turns.submit_review("demo", **stale)
    assert _submitted_rows(flow) == []

    first = await flow.turns.submit_review("demo", **submission)
    assert first.kind == "corrections_required"

    # Exact duplicate is idempotent: same result, no second review,
    # correction, or projection.
    reviews = _review_count(flow)
    corrections = len(flow.outbox.pending("demo"))
    effects = _pending_linear_effects(flow)
    second = await flow.turns.submit_review("demo", **submission)
    assert second == first
    assert _review_count(flow) == reviews
    assert len(flow.outbox.pending("demo")) == corrections
    assert _pending_linear_effects(flow) == effects

    # A conflicting verdict for the same wake event fails closed.
    conflicting = {
        **submission, "verdict_json": flow.verdict(SHA_A, branch, 15)
    }
    with pytest.raises(
        SubmissionRejected, match="conflicting verdict submission"
    ):
        await flow.turns.submit_review("demo", **conflicting)

    assert keychain.reads == []
    assert _submitted_rows(flow) == [
        (emitted.event.event_id, "settled", document)
    ]
    assert flow.github.merge_calls == []


@pytest.mark.asyncio
async def test_approved_submission_still_refuses_without_credentials(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-212 required test 3: an approval genuinely needs GitHub, so
    # it must still fail closed -- loudly, at the point of use, with zero
    # durable writes -- rather than settle while skipping the external
    # effect.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-10", SHA_A, pr_number=15)
    emitted = await flow.emitter.emit("demo", "ENG-10", verification=(("t", "ok"),))
    keychain = _refuse_credentials(flow)

    with pytest.raises(_CredentialUnavailable):
        await flow.turns.submit_review(
            "demo",
            **_submission(
                emitted.event.event_id, "ENG-10", SHA_A,
                flow.verdict(SHA_A, branch, 15),
            ),
        )

    assert keychain.reads == [(GITHUB_KEYCHAIN_SERVICE, "default")]
    assert _submitted_rows(flow) == []
    assert _review_count(flow) == 0
    assert flow.outbox.pending("demo") == ()
    assert flow.turns.outstanding_wake("demo") == (emitted.event, "delivered")


@pytest.mark.asyncio
async def test_pending_return_projection_replays_at_the_next_boundary(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-212: the deferred Linear projection is not lost. Once a
    # credentialed boundary is reachable again, the same idempotent
    # projection is replayed from the durable pending row that the
    # credential-free settlement left behind.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-10", SHA_A, pr_number=15)
    emitted = await flow.emitter.emit("demo", "ENG-10", verification=(("t", "ok"),))
    keychain = _refuse_credentials(flow)
    await flow.turns.submit_review(
        "demo",
        **_submission(
            emitted.event.event_id, "ENG-10", SHA_A,
            flow.verdict(SHA_A, branch, 15, defect=True),
        ),
    )
    review_id = f"review:demo:{emitted.event.event_id}"
    effect_id = f"linear:ENG-10:corrections:{review_id}"
    assert _pending_linear_effects(flow) == [effect_id]
    assert keychain.reads == []

    # A live projector is available again at the next recovery boundary.
    del flow.linear.project
    replayed = await flow.reviews.reconcile_returned_projections("demo")

    assert replayed == (effect_id,)
    assert flow.linear.targets == [("ENG-10", "In Development", "operator")]
    assert _pending_linear_effects(flow) == []


@pytest.mark.asyncio
async def test_already_merged_pull_reconciles_without_a_second_merge(
    flow: ProductionShapedFlow,
) -> None:
    # Required test 5: an exact same-repository pull targeting main that
    # is ALREADY merged is eligible (merged, not open) and converges
    # through the existing reconciliation — never a second merge
    # mutation against GitHub.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    merge_sha = merge_sha_for(SHA_A)
    flow.github.full_pulls = {
        14: open_pull(
            number=14,
            head_sha=SHA_A,
            head_ref=branch,
            state="closed",
            merged=True,
            merge_commit_sha=merge_sha,
        )
    }
    # A merged pull is gone from GitHub's open list and its branch is
    # deleted, so the harness's branch-head probe resolves to "" — the
    # real post-merge condition. Admission is excused ONLY by the
    # production merged-candidate proof the flow wires (INFRA-217); no
    # private attribute is patched.
    flow.github.open_pulls = ()
    flow.git.ancestor[(merge_sha, "origin/main")] = True
    flow.git.trees[merge_sha] = "tree-" + SHA_A

    outcome = await flow.turns.submit_review(
        "demo",
        **_submission(
            emitted.event.event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14)
        ),
    )

    assert outcome.kind == "merged"
    assert outcome.merge_sha == merge_sha
    assert "externally merged; reconciled" in outcome.reason
    assert flow.github.merge_calls == []

def _insert_wake(
    flow: ProductionShapedFlow,
    *,
    event_id: str,
    issue_id: str,
    sha: str,
    state: str,
    created_at: datetime,
    status: str = "FABLE_READY",
) -> None:
    """Insert one raw ``wake_deliveries`` row for INFRA-218 S2 fixtures.

    Bypasses the real emission/admission machinery -- irrelevant to
    ``outstanding_wake``'s own supersession scan -- and lets a test place
    two candidate rows for the SAME issue directly, with an explicit
    ``created_at`` ordering.
    """

    branch = f"feature/{issue_id.lower()}"
    stamp = created_at.isoformat()
    flow.database.execute(
        "INSERT INTO wake_deliveries("
        "project_key, event_id, status, issue_id, candidate_sha, base_sha, "
        "branch, manifest_path, manifest_digest, manifest_device, "
        "manifest_inode, manifest_size, manifest_mtime_ns, manifest_mode, "
        "state, thread_id, generation, claim_token, claim_expires_at, "
        "attempts, created_at, updated_at"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, "
        "NULL, NULL, 0, ?, ?)",
        (
            "demo",
            event_id,
            status,
            issue_id,
            sha,
            BASE,
            branch,
            f"{event_id}.json",
            hashlib.sha256(event_id.encode()).hexdigest(),
            1,
            1,
            1,
            1,
            0o644,
            state,
            stamp,
            stamp,
        ),
    )


def _insert_submitted_verdict(
    flow: ProductionShapedFlow,
    *,
    event_id: str,
    issue_id: str,
    sha: str,
    created_at: datetime,
) -> None:
    """Insert a raw LIVE ``submitted_verdicts`` row (state 'submitted')."""

    stamp = created_at.isoformat()
    flow.database.execute(
        "INSERT INTO submitted_verdicts(event_id, project_key, issue_id, "
        "candidate_sha, reviewed_thread_id, reviewed_generation, "
        "verdict_json, state, created_at, updated_at) VALUES "
        "(?, 'demo', ?, ?, 'thr_legacy', 1, '{}', 'submitted', ?, ?)",
        (event_id, issue_id, sha, stamp, stamp),
    )


def _reconciled_events(flow: ProductionShapedFlow) -> list[dict[str, Any]]:
    rows = flow.database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'wake_delivery.reconciled_complete' "
        "ORDER BY sequence ASC"
    ).fetchall()
    return [json.loads(r["payload_json"]) for r in rows]


@pytest.mark.asyncio
async def test_newer_descendant_supersedes_obsolete_unreviewed_wake(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-218 S2 clause 1: a newer proven-descendant candidate for the
    # SAME issue supersedes an older, unreviewed (never submitted) wake,
    # so a stale wake can never hold intake -- the newer wake surfaces as
    # outstanding in the SAME pass, with one supersession event journaled.
    older = flow.clock
    newer = flow.clock + timedelta(minutes=5)
    flow.git.ancestor[(SHA_A, SHA_B)] = True
    _insert_wake(
        flow, event_id="evt-old", issue_id="ENG-9", sha=SHA_A,
        state="delivered", created_at=older,
    )
    _insert_wake(
        flow, event_id="evt-new", issue_id="ENG-9", sha=SHA_B,
        state="delivered", created_at=newer,
    )

    outstanding = flow.turns.outstanding_wake("demo")

    assert outstanding is not None
    event, state = outstanding
    assert (event.event_id, state) == ("evt-new", "delivered")
    retired = flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-old'"
    ).fetchone()
    assert retired["state"] == "completed"
    events = _reconciled_events(flow)
    assert len(events) == 1
    assert events[0]["issue_id"] == "ENG-9"
    assert events[0]["candidate_sha"] == SHA_A
    assert "superseded" in events[0]["reason"]


@pytest.mark.asyncio
async def test_different_issues_never_supersede_each_other(
    flow: ProductionShapedFlow,
) -> None:
    # A newer, provably-descendant candidate for a DIFFERENT issue must
    # never retire another issue's wake.
    older = flow.clock
    newer = flow.clock + timedelta(minutes=5)
    flow.git.ancestor[(SHA_A, SHA_B)] = True
    _insert_wake(
        flow, event_id="evt-old", issue_id="ENG-9", sha=SHA_A,
        state="delivered", created_at=older,
    )
    _insert_wake(
        flow, event_id="evt-new", issue_id="ENG-11", sha=SHA_B,
        state="delivered", created_at=newer,
    )

    outstanding = flow.turns.outstanding_wake("demo")

    assert outstanding is not None
    event, state = outstanding
    assert (event.event_id, state) == ("evt-old", "delivered")
    assert flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-old'"
    ).fetchone()["state"] == "delivered"
    assert _reconciled_events(flow) == []


@pytest.mark.asyncio
async def test_older_wake_with_a_live_submitted_verdict_is_never_retired(
    flow: ProductionShapedFlow,
) -> None:
    # Fail closed: a live 'submitted' verdict (awaiting settlement) makes
    # the older wake NOT obsolete, even though a proven descendant exists
    # for the same issue -- it must never be retired.
    older = flow.clock
    newer = flow.clock + timedelta(minutes=5)
    flow.git.ancestor[(SHA_A, SHA_B)] = True
    _insert_wake(
        flow, event_id="evt-old", issue_id="ENG-9", sha=SHA_A,
        state="delivered", created_at=older,
    )
    _insert_submitted_verdict(
        flow, event_id="evt-old", issue_id="ENG-9", sha=SHA_A, created_at=older,
    )
    _insert_wake(
        flow, event_id="evt-new", issue_id="ENG-9", sha=SHA_B,
        state="delivered", created_at=newer,
    )

    outstanding = flow.turns.outstanding_wake("demo")

    assert outstanding is not None
    event, state = outstanding
    assert (event.event_id, state) == ("evt-old", "delivered")
    assert flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-old'"
    ).fetchone()["state"] == "delivered"
    assert _reconciled_events(flow) == []


@pytest.mark.asyncio
async def test_non_descendant_newer_candidate_retires_nothing(
    flow: ProductionShapedFlow,
) -> None:
    # No proof of descendance -- unrelated or divergent history -- means
    # no supersession, even though the older wake is unreviewed.
    older = flow.clock
    newer = flow.clock + timedelta(minutes=5)
    flow.git.ancestor[(SHA_A, SHA_B)] = False
    _insert_wake(
        flow, event_id="evt-old", issue_id="ENG-9", sha=SHA_A,
        state="delivered", created_at=older,
    )
    _insert_wake(
        flow, event_id="evt-new", issue_id="ENG-9", sha=SHA_B,
        state="delivered", created_at=newer,
    )

    outstanding = flow.turns.outstanding_wake("demo")

    assert outstanding is not None
    event, state = outstanding
    assert (event.event_id, state) == ("evt-old", "delivered")
    assert flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-old'"
    ).fetchone()["state"] == "delivered"
    assert _reconciled_events(flow) == []


@pytest.mark.asyncio
async def test_supersession_reconciliation_is_idempotent(
    flow: ProductionShapedFlow,
) -> None:
    # A second `outstanding_wake` call retires nothing more and journals
    # nothing more than the first.
    older = flow.clock
    newer = flow.clock + timedelta(minutes=5)
    flow.git.ancestor[(SHA_A, SHA_B)] = True
    _insert_wake(
        flow, event_id="evt-old", issue_id="ENG-9", sha=SHA_A,
        state="delivered", created_at=older,
    )
    _insert_wake(
        flow, event_id="evt-new", issue_id="ENG-9", sha=SHA_B,
        state="delivered", created_at=newer,
    )

    first = flow.turns.outstanding_wake("demo")
    events_after_first = _reconciled_events(flow)

    second = flow.turns.outstanding_wake("demo")
    events_after_second = _reconciled_events(flow)

    assert first is not None and second is not None
    assert first[0].event_id == second[0].event_id == "evt-new"
    assert len(events_after_first) == 1
    assert events_after_second == events_after_first


@pytest.mark.asyncio
async def test_newer_descendant_supersedes_a_correction_completed_wake(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-218 S2, the second obsolete branch (lead-added at
    # integration: the packet's five required tests exercised only the
    # 'unreviewed' and live-submitted branches). A wake whose review
    # returned corrections is equally obsolete once a newer proven
    # descendant candidate exists for the SAME issue, so it is retired
    # with the same terminal vocabulary and reason wording.
    older = flow.clock
    newer = flow.clock + timedelta(minutes=5)
    flow.git.ancestor[(SHA_A, SHA_B)] = True
    _insert_wake(
        flow, event_id="evt-old", issue_id="ENG-9", sha=SHA_A,
        state="delivered", created_at=older,
    )
    _insert_wake(
        flow, event_id="evt-new", issue_id="ENG-9", sha=SHA_B,
        state="delivered", created_at=newer,
    )
    stamp = older.isoformat()
    # A correction-completed wake is one whose verdict was submitted and
    # settled as corrections_required — so both rows exist, and the
    # 'unreviewed' branch (no submitted verdict at all) must NOT claim it.
    flow.database.execute(
        "INSERT INTO submitted_verdicts("
        "event_id, project_key, issue_id, candidate_sha, "
        "reviewed_thread_id, reviewed_generation, verdict_json, state, "
        "created_at, updated_at) "
        "VALUES ('evt-old', 'demo', 'ENG-9', ?, 'thr_legacy', 1, '{}', "
        "'settled', ?, ?)",
        (SHA_A, stamp, stamp),
    )
    flow.database.execute(
        "INSERT INTO reviews("
        "review_id, project_key, issue_id, event_id, repository, branch, "
        "pr_number, reviewed_sha, state, merge_sha, reason, "
        "projection_json, created_at, updated_at"
        ") VALUES (?, 'demo', 'ENG-9', 'evt-old', ?, 'feature/eng-9', "
        "0, ?, 'corrections_required', NULL, NULL, NULL, ?, ?)",
        ("review:demo:evt-old", "j-paterson/demo", SHA_A, stamp, stamp),
    )

    outstanding = flow.turns.outstanding_wake("demo")

    assert outstanding is not None
    event, state = outstanding
    assert (event.event_id, state) == ("evt-new", "delivered")
    retired = flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-old'"
    ).fetchone()
    assert retired["state"] == "completed"
    events = _reconciled_events(flow)
    assert len(events) == 1
    assert "superseded" in events[0]["reason"]
    assert "correction-completed" in events[0]["reason"]


# -- INFRA-381 correction e60dcbc8 packet 1: descendant supersession over --
# -- 'pending'/'publication_refused' wakes, and the FIFO consequence -------


@pytest.mark.asyncio
async def test_newer_pending_descendant_supersedes_an_obsolete_older_pending_wake(
    flow: ProductionShapedFlow,
) -> None:
    # Extends INFRA-218 S2 to a pair that were NEVER delivered at all: a
    # stale, unreviewed 'pending' candidate A queued behind another
    # issue's turn, superseded by a freshly submitted, also-still-
    # 'pending' proven-descendant candidate B for the SAME issue. Neither
    # is ever "the" outstanding wake (that vocabulary stays admitted/
    # delivered-only), but A is retired past all the same.
    older = flow.clock
    newer = flow.clock + timedelta(minutes=5)
    flow.git.ancestor[(SHA_A, SHA_B)] = True
    _insert_wake(
        flow, event_id="evt-old", issue_id="ENG-9", sha=SHA_A,
        state="pending", created_at=older,
    )
    _insert_wake(
        flow, event_id="evt-new", issue_id="ENG-9", sha=SHA_B,
        state="pending", created_at=newer,
    )

    outstanding = flow.turns.outstanding_wake("demo")

    assert outstanding is None
    retired = flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-old'"
    ).fetchone()
    assert retired["state"] == "completed"
    survivor = flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-new'"
    ).fetchone()
    assert survivor["state"] == "pending"
    events = _reconciled_events(flow)
    assert len(events) == 1
    assert events[0]["candidate_sha"] == SHA_A
    assert "superseded" in events[0]["reason"]


@pytest.mark.asyncio
async def test_newer_pending_descendant_supersedes_a_publication_refused_wake(
    flow: ProductionShapedFlow,
) -> None:
    # The exact defect INFRA-381 correction e60dcbc8 packet 1 fixes:
    # candidate A's pull-request publication was durably refused
    # (``'publication_refused'``, never plain ``'pending'``), and a
    # corrected, proven-descendant candidate B is then submitted for the
    # SAME issue while still 'pending' (not yet delivered). A is
    # retired, freeing the FIFO for B with no operator retry.
    older = flow.clock
    newer = flow.clock + timedelta(minutes=5)
    flow.git.ancestor[(SHA_A, SHA_B)] = True
    _insert_wake(
        flow, event_id="evt-refused", issue_id="ENG-9", sha=SHA_A,
        state="publication_refused", created_at=older,
    )
    _insert_wake(
        flow, event_id="evt-corrected", issue_id="ENG-9", sha=SHA_B,
        state="pending", created_at=newer,
    )

    outstanding = flow.turns.outstanding_wake("demo")

    assert outstanding is None
    retired = flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-refused'"
    ).fetchone()
    assert retired["state"] == "completed"
    events = _reconciled_events(flow)
    assert len(events) == 1
    assert events[0]["candidate_sha"] == SHA_A
    assert events[0]["issue_id"] == "ENG-9"

    # The FIFO consequence: 'evt-refused' is gone from 'pending', so the
    # corrected candidate is releasable with no operator retry and no
    # arbitrary skip -- it is simply now the queue's own oldest row.
    releasable = flow.merger.next_releasable_candidate("demo")
    assert releasable is not None
    assert releasable.event_id == "evt-corrected"


@pytest.mark.asyncio
async def test_publication_refused_wake_with_no_descendant_is_never_retired(
    flow: ProductionShapedFlow,
) -> None:
    # Fail closed: a lone 'publication_refused' row with no proven
    # descendant candidate for its issue is never touched -- it is not
    # "the" outstanding wake, but it is not silently completed either.
    _insert_wake(
        flow, event_id="evt-refused", issue_id="ENG-9", sha=SHA_A,
        state="publication_refused", created_at=flow.clock,
    )

    outstanding = flow.turns.outstanding_wake("demo")

    assert outstanding is None
    row = flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = 'evt-refused'"
    ).fetchone()
    assert row["state"] == "publication_refused"
    assert _reconciled_events(flow) == []
    # And it never blocks an unrelated issue's own pending candidate.
    _insert_wake(
        flow, event_id="evt-other", issue_id="ENG-11", sha=SHA_B,
        state="pending", created_at=flow.clock + timedelta(minutes=1),
    )
    releasable = flow.merger.next_releasable_candidate("demo")
    assert releasable is not None
    assert releasable.event_id == "evt-other"


# -- INFRA-221: one candidate at the reviewer at a time -------------------


def _wake_states(flow: ProductionShapedFlow) -> dict[str, str]:
    rows = flow.database.execute(
        "SELECT event_id, state FROM wake_deliveries"
    ).fetchall()
    return {str(row["event_id"]): str(row["state"]) for row in rows}


async def _first_delivered_second_queued(
    flow: ProductionShapedFlow,
) -> tuple[Any, Any, str]:
    """Deliver ENG-9, then emit ENG-11 behind its unsettled verdict."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    first = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    assert first.delivery.delivered is True
    flow.stage("ENG-11", SHA_B, pr_number=16)
    second = await flow.emitter.emit("demo", "ENG-11", verification=(("t", "ok"),))
    # Restore the first candidate's GitHub staging: it is still the one
    # candidate at the reviewer, and it is the one that settles next.
    flow.stage("ENG-9", SHA_A, pr_number=14)
    return first, second, branch


@pytest.mark.asyncio
async def test_second_candidate_stays_queued_while_a_verdict_is_unsettled(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-221 required test 1: with a candidate delivered and its
    # verdict UNSETTLED, emitting a second candidate leaves the second
    # durably QUEUED and never delivers it into the reviewer thread.
    first, second, _branch = await _first_delivered_second_queued(flow)

    assert second.delivery.delivered is False
    assert second.delivery.reason == "candidate_queued"
    states = _wake_states(flow)
    assert states[first.event.event_id] == "delivered"
    assert states[second.event.event_id] == "pending"
    assert flow.database.execute(
        "SELECT thread_id, generation FROM wake_deliveries WHERE event_id = ?",
        (second.event.event_id,),
    ).fetchone()["thread_id"] is None
    # Only the first candidate was ever rendered into the thread, and the
    # first candidate is still the one outstanding wake.
    assert flow.processes.messages() == [first.event.render(1)]
    assert flow.turns.outstanding_wake("demo") == (first.event, "delivered")

    # Observation is non-settling and releases nothing.
    assert (await flow.turns.handle_turn("demo")).kind == "awaiting_submission"
    assert flow.processes.messages() == [first.event.render(1)]
    assert _wake_states(flow)[second.event.event_id] == "pending"


@pytest.mark.asyncio
async def test_settled_verdict_releases_and_wakes_the_queued_candidate_once(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-221 required test 2: once the first verdict is durably
    # SETTLED, the queued candidate is released and woken exactly once,
    # through the same delivery path, with no polling turn and no
    # operator message.
    first, second, branch = await _first_delivered_second_queued(flow)
    # Nothing was woken for the queued candidate before settlement.
    assert flow.processes.messages() == [first.event.render(1)]

    settled = await flow.turns.submit_review(
        "demo",
        **_submission(
            first.event.event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14)
        ),
    )

    assert settled.kind == "merged"
    states = _wake_states(flow)
    assert states[first.event.event_id] == "completed"
    assert states[second.event.event_id] == "delivered"
    assert flow.processes.messages() == [
        first.event.render(1),
        second.event.render(1),
    ]
    assert flow.turns.outstanding_wake("demo") == (second.event, "delivered")
    # Exactly once: no later boundary re-wakes the released candidate.
    assert (await flow.turns.handle_turn("demo")).kind == "awaiting_submission"
    assert [o.kind for o in await flow.turns.recover_outstanding()] == [
        "awaiting_submission"
    ]
    assert flow.processes.messages() == [
        first.event.render(1),
        second.event.render(1),
    ]


@pytest.mark.asyncio
async def test_failed_settlement_keeps_the_candidate_current_and_releases_none(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-221 required test 3: fail closed. A refused submission and a
    # persisted submission whose settlement refuses both leave the FIRST
    # candidate current, and nothing is released.
    first, second, branch = await _first_delivered_second_queued(flow)

    with pytest.raises(SubmissionRejected):
        await flow.turns.submit_review(
            "demo",
            **_submission(first.event.event_id, "ENG-9", SHA_A, "{}"),
        )

    states = _wake_states(flow)
    assert states[first.event.event_id] == "delivered"
    assert states[second.event.event_id] == "pending"
    assert flow.processes.messages() == [first.event.render(1)]

    # A durably submitted verdict whose settlement refuses (the reviewer
    # channel was replaced) is ambiguous, not settled: the row stays
    # 'submitted', the candidate stays current, nothing is released.
    document = flow.verdict(SHA_A, branch, 14)
    _persist_submitted_row(flow, first.event.event_id, "ENG-9", SHA_A, document)
    await _replace_channel(flow)

    outcomes = await flow.turns.recover_outstanding()

    assert [outcome.kind for outcome in outcomes] == ["stale_submission"]
    assert _submitted_rows(flow) == [
        (first.event.event_id, "submitted", document)
    ]
    assert _review_count(flow) == 0
    states = _wake_states(flow)
    assert states[first.event.event_id] == "delivered"
    assert states[second.event.event_id] == "pending"
    assert flow.processes.messages() == [first.event.render(1)]
    assert flow.turns.outstanding_wake("demo") == (first.event, "delivered")


@pytest.mark.asyncio
async def test_restart_reopens_the_same_candidate_and_never_skips_it(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-221 required test 4: restart replays the exact candidate that
    # is current; the queued candidate behind it is never advanced to.
    first, second, branch = await _first_delivered_second_queued(flow)

    restarted_merger = flow.new_merger(flow.rpc)
    restarted = flow.new_turns(restarted_merger, flow.rpc)
    outcomes = await restarted.recover_outstanding()

    assert [outcome.kind for outcome in outcomes] == ["awaiting_submission"]
    assert outcomes[0].event_id == first.event.event_id
    assert restarted.outstanding_wake("demo") == (first.event, "delivered")
    assert _wake_states(flow)[second.event.event_id] == "pending"
    assert flow.processes.messages() == [first.event.render(1)]

    # The exact completed verdict for the reopened candidate settles, and
    # only then does the queued candidate advance.
    settled = await restarted.submit_review(
        "demo",
        **_submission(
            first.event.event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14)
        ),
    )
    assert settled.kind == "merged"
    assert _wake_states(flow)[second.event.event_id] == "delivered"
    assert restarted.outstanding_wake("demo") == (second.event, "delivered")


# -- INFRA-444: advance review evidence for a still-queued candidate ------
#
# 'clear' evidence reuses the EXISTING ``events`` table (never a second
# review store): a ``review.advance_evidence`` event, keyed by
# (project_key, wake event_id, candidate_sha). A ``corrections_required``
# finding is delivered straight to the ordinary ``reviews`` row and never
# touches the events table at all -- see ``ReviewService.
# record_advance_clear_evidence_in``'s own module note.


def _advance_clear_payload(
    flow: ProductionShapedFlow, event_id: str, candidate_sha: str
) -> dict[str, Any] | None:
    return flow.reviews.read_advance_clear_evidence(
        project_key="demo", event_id=event_id, candidate_sha=candidate_sha
    )


def _advance_evidence_event_count(flow: ProductionShapedFlow) -> int:
    row = flow.database.execute(
        "SELECT COUNT(*) AS n FROM events WHERE event_type = "
        "'review.advance_evidence'"
    ).fetchone()
    return int(row["n"])


@pytest.mark.asyncio
async def test_advance_review_records_clear_evidence_without_touching_the_slot(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-444 required test 1: a candidate queued behind another
    # candidate's unsettled verdict can receive advance review evidence
    # WITHOUT ever holding the publication slot -- the reviewer's
    # outstanding wake, the queued wake's own state, and every render
    # into the reviewer thread are all completely unaffected.
    first, second, _branch = await _first_delivered_second_queued(flow)
    second_branch = f"feature/{second.event.issue_id.lower()}"

    outcome = await flow.turns.advance_review(
        "demo",
        **_submission(
            second.event.event_id,
            "ENG-11",
            SHA_B,
            flow.verdict(SHA_B, second_branch, 0),
        ),
    )

    assert outcome.kind == ADVANCE_EVIDENCE_RECORDED
    states = _wake_states(flow)
    assert states[first.event.event_id] == "delivered"
    assert states[second.event.event_id] == "pending"
    assert flow.turns.outstanding_wake("demo") == (first.event, "delivered")
    assert flow.processes.messages() == [first.event.render(1)]
    assert flow.github.merge_calls == []
    assert flow.outbox.pending("demo") == ()
    payload = _advance_clear_payload(flow, second.event.event_id, SHA_B)
    assert payload is not None
    assert (payload["candidate_sha"], payload["base_sha"]) == (SHA_B, BASE)
    # No second review store: the reviews table has no row at all for a
    # 'clear' finding.
    assert flow.database.execute(
        "SELECT COUNT(*) AS n FROM reviews WHERE issue_id = 'ENG-11'"
    ).fetchone()["n"] == 0


@pytest.mark.asyncio
async def test_advance_review_returns_corrections_without_the_candidate_ever_taking_the_slot(  # noqa: E501
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-444 required test 2 (the acceptance criterion, verbatim): a
    # corrections_required finding is returned to the lead FROM advance
    # review, and the candidate never takes the slot -- its wake goes
    # straight from 'pending' to 'rejected', never through
    # 'claimed'/'delivered'/'admitted', and the slot owner (the first
    # candidate) is completely undisturbed.
    first, second, _branch = await _first_delivered_second_queued(flow)
    second_branch = f"feature/{second.event.issue_id.lower()}"

    outcome = await flow.turns.advance_review(
        "demo",
        **_submission(
            second.event.event_id,
            "ENG-11",
            SHA_B,
            flow.verdict(SHA_B, second_branch, 0, defect=True),
        ),
    )

    assert outcome.kind == ADVANCE_CORRECTIONS_RETURNED
    states = _wake_states(flow)
    assert states[first.event.event_id] == "delivered"
    assert states[second.event.event_id] == "rejected"
    assert flow.turns.outstanding_wake("demo") == (first.event, "delivered")
    assert flow.processes.messages() == [first.event.render(1)]
    assert flow.github.merge_calls == []

    pending = flow.outbox.pending("demo")
    assert len(pending) == 1
    assert pending[0].issue_id == "ENG-11"
    assert pending[0].reviewed_sha == SHA_B

    # The corrections path never touches the events-based 'clear' store.
    assert _advance_clear_payload(flow, second.event.event_id, SHA_B) is None

    review_row = flow.database.execute(
        "SELECT state, pr_number FROM reviews WHERE issue_id = ?", ("ENG-11",)
    ).fetchone()
    assert (review_row["state"], review_row["pr_number"]) == (
        "corrections_required", 0,
    )

    # The queue's own return-to-lead is unchanged from the ordinary
    # corrections_required path -- it runs at the next recovery
    # boundary exactly like every other corrections return.
    await flow.reviews.resume_settlements("demo")
    assert flow.linear.targets[-1] == ("ENG-11", "In Development", "operator")


@pytest.mark.asyncio
async def test_advance_review_replay_is_idempotent(
    flow: ProductionShapedFlow,
) -> None:
    # Duplicate/replay (review-contract case): an identical resubmission
    # writes nothing new and returns the same recorded outcome.
    _first, second, _branch = await _first_delivered_second_queued(flow)
    second_branch = f"feature/{second.event.issue_id.lower()}"
    kwargs = _submission(
        second.event.event_id,
        "ENG-11",
        SHA_B,
        flow.verdict(SHA_B, second_branch, 0),
    )

    first_outcome = await flow.turns.advance_review("demo", **kwargs)
    second_outcome = await flow.turns.advance_review("demo", **kwargs)

    assert first_outcome.kind == second_outcome.kind == ADVANCE_EVIDENCE_RECORDED
    assert _advance_evidence_event_count(flow) == 1
    assert _wake_states(flow)[second.event.event_id] == "pending"


@pytest.mark.asyncio
async def test_advance_review_refuses_a_wake_that_already_holds_the_slot(
    flow: ProductionShapedFlow,
) -> None:
    # Stale/refused input (review-contract case): a fresh 'clear' finding
    # requires the exact wake to be durably queued ('pending') -- the
    # current slot owner submits through submit-review instead. Zero
    # writes.
    first, _second, branch = await _first_delivered_second_queued(flow)

    with pytest.raises(SubmissionRejected):
        await flow.turns.advance_review(
            "demo",
            **_submission(
                first.event.event_id, "ENG-9", SHA_A,
                flow.verdict(SHA_A, branch, 0),
            ),
        )

    assert _wake_states(flow)[first.event.event_id] == "delivered"
    assert _advance_evidence_event_count(flow) == 0


@pytest.mark.asyncio
async def test_advance_review_refuses_conflicting_clear_evidence_for_the_same_identity(
    flow: ProductionShapedFlow,
) -> None:
    # Competing mutation (review-contract case), exercised directly
    # against the identity/conflict check itself
    # (``ReviewService.record_advance_clear_evidence_in``): a second,
    # DIFFERENT payload for the exact same (event, candidate sha) is
    # refused, zero further writes -- the identity is permanently bound
    # to whichever finding was recorded first. (Through the real
    # ``advance_review`` entry point, two 'clear' calls for the same
    # candidate always carry byte-identical content -- the document is
    # fully determined by the admitted identity -- so this proves the
    # conflict guard directly, the same way other identity checks in
    # this module are proven at the method that owns them.)
    _first, second, _branch = await _first_delivered_second_queued(flow)
    event_id = second.event.event_id

    with flow.database.transaction() as connection:
        payload, fresh = flow.reviews.record_advance_clear_evidence_in(
            connection,
            project_key="demo",
            issue_id="ENG-11",
            event_id=event_id,
            candidate_sha=SHA_B,
            base_sha=BASE,
            changed_files=("src/app.py",),
            reviewer_thread_id="thr_legacy",
            reviewer_generation=1,
            verdict_json='{"verdict":"approved"}',
        )
    assert fresh is True

    with (
        pytest.raises(AdvanceEvidenceConflict),
        flow.database.transaction() as connection,
    ):
        flow.reviews.record_advance_clear_evidence_in(
            connection,
            project_key="demo",
            issue_id="ENG-11",
            event_id=event_id,
            candidate_sha=SHA_B,
            base_sha=BASE,
            changed_files=("src/app.py",),
            reviewer_thread_id="thr_legacy",
            reviewer_generation=1,
            verdict_json='{"verdict":"approved","note":"different"}',
        )

    replayed = flow.reviews.read_advance_clear_evidence(
        project_key="demo", event_id=event_id, candidate_sha=SHA_B
    )
    assert replayed == payload
    assert _advance_evidence_event_count(flow) == 1


@pytest.mark.asyncio
async def test_advance_review_corrections_required_supersedes_a_prior_clear_finding(
    flow: ProductionShapedFlow,
) -> None:
    # LOW-MED: a 'clear' finding is never in the way of a LATER
    # corrections_required finding for the exact same still-pending
    # wake -- the Reviewer looked again and found something. 'clear' and
    # corrections_required live in two different stores with no shared
    # identity, so this needs no special-case reconciliation code at
    # all.
    first, second, _branch = await _first_delivered_second_queued(flow)
    second_branch = f"feature/{second.event.issue_id.lower()}"

    clear_outcome = await flow.turns.advance_review(
        "demo",
        **_submission(
            second.event.event_id, "ENG-11", SHA_B,
            flow.verdict(SHA_B, second_branch, 0),
        ),
    )
    assert clear_outcome.kind == ADVANCE_EVIDENCE_RECORDED
    assert _wake_states(flow)[second.event.event_id] == "pending"

    corrections_outcome = await flow.turns.advance_review(
        "demo",
        **_submission(
            second.event.event_id, "ENG-11", SHA_B,
            flow.verdict(SHA_B, second_branch, 0, defect=True),
        ),
    )

    assert corrections_outcome.kind == ADVANCE_CORRECTIONS_RETURNED
    assert _wake_states(flow)[second.event.event_id] == "rejected"
    assert flow.turns.outstanding_wake("demo") == (first.event, "delivered")
    pending = flow.outbox.pending("demo")
    assert len(pending) == 1
    assert pending[0].issue_id == "ENG-11"
    review_row = flow.database.execute(
        "SELECT state FROM reviews WHERE issue_id = 'ENG-11'"
    ).fetchone()
    assert review_row["state"] == "corrections_required"
    # The prior 'clear' event is untouched -- still there, still
    # readable, visible provenance rather than erased history.
    assert _advance_clear_payload(flow, second.event.event_id, SHA_B) is not None


@pytest.mark.asyncio
async def test_advance_review_refuses_evidence_that_is_already_stale_on_arrival(
    flow: ProductionShapedFlow,
) -> None:
    # MED: "evidence is refused as stale" applies at RECORD time too --
    # a 'clear' finding is refused outright, zero writes, when the
    # project's local integration branch has already moved under one of
    # the candidate's own touched files since its base.
    _first, second, _branch = await _first_delivered_second_queued(flow)
    second_branch = f"feature/{second.event.issue_id.lower()}"
    moved_sha = "5" * 40
    flow.git_runner.responses.update(
        {
            ("rev-parse", "--verify", "origin/main^{commit}"): moved_sha + "\n",
            ("merge-base", "--is-ancestor", BASE, moved_sha): "",
            ("diff", "--name-status", "--no-renames", BASE, moved_sha): (
                "M\tsrc/app.py\n"
            ),
        }
    )

    with pytest.raises(SubmissionRejected, match="stale"):
        await flow.turns.advance_review(
            "demo",
            **_submission(
                second.event.event_id, "ENG-11", SHA_B,
                flow.verdict(SHA_B, second_branch, 0),
            ),
        )

    assert _advance_evidence_event_count(flow) == 0
    assert _wake_states(flow)[second.event.event_id] == "pending"


@pytest.mark.asyncio
async def test_advance_review_refuses_when_the_event_already_has_an_approved_review(
    flow: ProductionShapedFlow,
) -> None:
    # P2 (merger correction ca0959ed): a review already exists for this
    # exact event_id but is NOT an advance-review corrections replay of
    # this exact candidate -- here, the slot review already
    # approved/merged. Refused outright with a typed reason, zero row
    # changes -- never handed blind to record_verdict_in's own generic
    # identity mismatch, which would otherwise surface as a raw,
    # unhandled ValueError.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    settled = await flow.submit(
        "ENG-9", emitted.event.event_id, SHA_A, flow.verdict(SHA_A, branch, 14)
    )
    assert settled.kind == "merged"
    before = flow.database.execute(
        "SELECT state, pr_number FROM reviews WHERE issue_id = 'ENG-9'"
    ).fetchone()

    with pytest.raises(SubmissionRejected):
        await flow.turns.advance_review(
            "demo",
            **_submission(
                emitted.event.event_id, "ENG-9", SHA_A,
                flow.verdict(SHA_A, branch, 0, defect=True),
            ),
        )

    after = flow.database.execute(
        "SELECT state, pr_number FROM reviews WHERE issue_id = 'ENG-9'"
    ).fetchone()
    assert (after["state"], after["pr_number"]) == (
        before["state"], before["pr_number"],
    )
    assert flow.outbox.pending("demo") == ()


@pytest.mark.asyncio
async def test_advance_review_maps_a_refused_lease_handback_to_a_typed_refusal(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    # P2 (merger correction ca0959ed): a refused sol -> fable lease
    # handback (ReworkSettlementBlocked, raised inside
    # record_verdict_in) must never surface as a raw traceback from
    # advance-review -- mapped to SubmissionRejected, zero row changes.
    first, second, _branch = await _first_delivered_second_queued(flow)
    second_branch = f"feature/{second.event.issue_id.lower()}"

    leases = WorktreeLeases(flow.database, flow.events)
    # Registered and handed to sol at a DIFFERENT sha (SHA_A) than the
    # one this advance-review verdict reviews (SHA_B): the
    # unchanged-return CAS then refuses, exactly like
    # ``test_rework_settlement_rolls_back_when_the_lease_return_is_
    # refused`` above.
    lease_id = _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-11", branch=second_branch, sha=SHA_A
    )
    reviews = _reviews_with_lease_transfer(flow, leases)
    turns = _turns_with_reviews(flow, reviews)

    with pytest.raises(SubmissionRejected):
        await turns.advance_review(
            "demo",
            **_submission(
                second.event.event_id, "ENG-11", SHA_B,
                flow.verdict(SHA_B, second_branch, 0, defect=True),
            ),
        )

    assert _wake_states(flow)[second.event.event_id] == "pending"
    assert flow.database.execute(
        "SELECT COUNT(*) AS n FROM reviews WHERE issue_id = 'ENG-11'"
    ).fetchone()["n"] == 0
    assert flow.outbox.pending("demo") == ()
    assert leases.get(lease_id).writer_role == "reviewer"
    assert flow.turns.outstanding_wake("demo") == (first.event, "delivered")


def _git_env() -> dict[str, str]:
    return {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "PATH": "/usr/bin:/bin",
    }


def _git_repo(repo: Path) -> Callable[..., str]:
    env = _git_env()

    def git(*args: str) -> str:
        completed = subprocess.run(
            ("git", *args), cwd=repo, env=env, capture_output=True, text=True,
            check=True,
        )
        return completed.stdout.strip()

    return git


def test_advance_evidence_staleness_proves_against_the_fetched_remote(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    # INFRA-444 (merger correction ca0959ed, P1): "evidence is refused as
    # stale ... when main changed under the files it touches" must be
    # proven against the FETCHED remote, never a possibly-stale LOCAL
    # branch ref -- a live incident: a checkout can sit arbitrarily far
    # behind origin, under- and over-reporting staleness either way. An
    # upstream repository and a REAL clone of it: the clone's own local
    # `main` never advances past the clone point for the rest of this
    # test, deliberately, so a pass here is proof the probe fetched and
    # compared against ``origin/main``, not the stale local ref.
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    up = _git_repo(upstream)
    up("init", "--initial-branch=main")
    (upstream / "src").mkdir()
    (upstream / "src" / "app.py").write_text("one\n")
    (upstream / "unrelated.py").write_text("one\n")
    up("add", "-A")
    up("commit", "-m", "base")
    base_sha = up("rev-parse", "HEAD")

    clone = flow.projects["demo"].repo_path
    subprocess.run(
        ("git", "clone", str(upstream), str(clone)),
        env=_git_env(), capture_output=True, text=True, check=True,
    )
    cl = _git_repo(clone)
    assert cl("rev-parse", "main") == base_sha

    # Upstream moves TWICE after the clone: first touching only
    # unrelated.py (``mid_sha``, itself not reachable from the clone's
    # stale local `main`), then touching src/app.py too. The clone is
    # never fetched or advanced again outside the probe's own fetch.
    (upstream / "unrelated.py").write_text("two\n")
    up("commit", "-am", "touch unrelated.py")
    mid_sha = up("rev-parse", "HEAD")
    (upstream / "src" / "app.py").write_text("two\n")
    up("commit", "-am", "touch src/app.py")

    verifier = GitVerifier(runner=SubprocessGitRunner(env=_git_env()))

    # Upstream moved under a touched file while the clone's local `main`
    # lags -> refused stale.
    stale_reason = flow.reviews.advance_evidence_staleness_reason(
        project_key="demo",
        base_sha=base_sha,
        changed_files=("src/app.py",),
        git=verifier,
    )
    assert stale_reason is not None and "src/app.py" in stale_reason

    # A base ahead of the clone's local `main` (not even resolvable from
    # it) but present on origin, with no further touched-file overlap ->
    # accepted.
    accepted_reason = flow.reviews.advance_evidence_staleness_reason(
        project_key="demo",
        base_sha=mid_sha,
        changed_files=("unrelated.py",),
        git=verifier,
    )
    assert accepted_reason is None

    # The clone's own local `main` never moved past the original clone
    # point -- the two probes above proved themselves against the
    # fetched remote, never this ref.
    assert cl("rev-parse", "main") == base_sha


# -- INFRA-330: a durable system hold fences release_next_candidate -------


def _turns_with_system_hold(
    flow: ProductionShapedFlow,
    system_hold: Callable[[], str | None] | None,
) -> MergerTurnService:
    """A ``MergerTurnService`` over the SAME flow collaborators as
    ``flow.turns``, differing only in carrying an INFRA-330
    ``system_hold`` callable -- mirrors ``_turns_with_reviews`` above."""

    return MergerTurnService(
        database=flow.database,
        projects=flow.projects,
        merger=flow.merger,
        admission=flow.admission,
        reviews=flow.reviews,
        reports=CodexThreadReports(flow.rpc),
        github=flow.github,
        lead=flow.outbox,
        window=flow.window,
        manifest_root=flow.manifest_root,
        now=lambda: NOW,
        delivery=flow.delivery,
        system_hold=system_hold,
    )


def _release_held_events(flow: ProductionShapedFlow) -> list[dict[str, Any]]:
    rows = flow.database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? ORDER BY sequence",
        (MERGER_RELEASE_HELD_EVENT,),
    ).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


@pytest.mark.asyncio
async def test_release_next_candidate_writes_nothing_while_system_held(
    flow: ProductionShapedFlow,
) -> None:
    # Sol correction: "release_next_candidate ... releases a pending
    # candidate when no wake is outstanding, without a system hold."
    # Settlement of the current verdict is already-authorized and must
    # NOT be fenced; the release it drives at its own admission boundary
    # must be. A real queued candidate (INFRA-221's own fixture) proves
    # it: while held, the wake behind the just-settled verdict stays
    # durably 'pending' and is never rendered into the thread; once the
    # hold clears, the SAME queued candidate releases exactly once.
    first, second, branch = await _first_delivered_second_queued(flow)
    held_turns = _turns_with_system_hold(flow, lambda: "system is off (intent off)")

    settled = await held_turns.submit_review(
        "demo",
        **_submission(
            first.event.event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14)
        ),
    )

    assert settled.kind == "merged"
    states = _wake_states(flow)
    assert states[first.event.event_id] == "completed"
    assert states[second.event.event_id] == "pending"
    assert flow.processes.messages() == [first.event.render(1)]
    held_events = _release_held_events(flow)
    assert len(held_events) == 1
    assert held_events[0]["project_key"] == "demo"
    assert held_events[0]["issue_id"] == "ENG-11"
    assert held_events[0]["system_hold"] == "system is off (intent off)"

    # A retried release while still held journals nothing a second time.
    again = await held_turns.release_next_candidate("demo")
    assert again is None
    assert _release_held_events(flow) == held_events
    assert _wake_states(flow)[second.event.event_id] == "pending"

    # With the hold cleared, the exact same queued candidate is released.
    open_turns = _turns_with_system_hold(flow, None)
    released = await open_turns.release_next_candidate("demo")

    assert released is not None
    assert _wake_states(flow)[second.event.event_id] == "delivered"
    assert flow.processes.messages() == [
        first.event.render(1),
        second.event.render(1),
    ]


def _claim_token(flow: ProductionShapedFlow, event_id: str) -> str | None:
    row = flow.database.execute(
        "SELECT claim_token FROM wake_deliveries WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    return None if row is None else row["claim_token"]


def _wind_down_now(
    flow: ProductionShapedFlow, *, reason: str = "infra-330 test"
) -> None:
    """Durably record the ``off`` intent through the real writers -- the
    fixture's own database has no live seats/leases/reviews at this
    point, so the inventory is genuinely empty and the pass reaches
    ``off`` outright (never a raw INSERT into ``system_operating_state``)."""

    request_wind_down(
        flow.database, events=flow.events, actor="operator", reason=reason
    )
    state = advance_wind_down(flow.database, events=flow.events)
    assert state.intent == "off"
    assert state.phase == "off"


def _resume_now(flow: ProductionShapedFlow, *, reason: str = "infra-330 test") -> None:
    request_resume(
        flow.database, events=flow.events, actor="operator", reason=reason
    )
    state = complete_resume(flow.database, events=flow.events)
    assert state.intent == "on"
    assert state.phase == "on"


@pytest.mark.asyncio
async def test_settlement_while_durably_off_leaves_queued_wake_pending(
    flow: ProductionShapedFlow,
) -> None:
    # Required test (a): using NORMAL ``build_merge_flow``/CLI-shaped
    # composition (``flow.turns`` is wired exactly like ``_open_merge_
    # flow`` -- no ``set_system_hold`` call, no injected hold callable),
    # settle an already-authorized verdict while the system is durably
    # off: the next queued wake stays pending and receives no envelope.
    first, second, branch = await _first_delivered_second_queued(flow)
    _wind_down_now(flow)

    settled = await flow.turns.submit_review(
        "demo",
        **_submission(
            first.event.event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14)
        ),
    )

    # Already-authorized settlement is never fenced by the hold.
    assert settled.kind == "merged"
    states = _wake_states(flow)
    assert states[first.event.event_id] == "completed"
    # The release this settlement drives IS fenced: the queued wake's
    # durable row is untouched -- still pending, no claim token, and
    # nothing was ever rendered into the reviewer thread for it.
    assert states[second.event.event_id] == "pending"
    assert _claim_token(flow, second.event.event_id) is None
    assert flow.processes.messages() == [first.event.render(1)]
    held_events = _release_held_events(flow)
    assert len(held_events) == 1
    assert held_events[0]["issue_id"] == "ENG-11"

    # A retried release while still held changes nothing further and
    # never journals a duplicate held-event.
    again = await flow.turns.release_next_candidate("demo")
    assert again is None
    assert _wake_states(flow)[second.event.event_id] == "pending"
    assert flow.processes.messages() == [first.event.render(1)]
    assert _release_held_events(flow) == held_events


@pytest.mark.asyncio
async def test_off_commits_between_release_precheck_and_register_wake_claims_nothing(
    flow: ProductionShapedFlow,
) -> None:
    # Required test (b): the system is ON when ``release_next_candidate``
    # runs its preliminary checks (the cheap pre-check and the read-only
    # admission dry run both pass), but ``off`` DURABLY COMMITS in the
    # window between those checks and the delivery collaborator's own
    # write -- the wrapped ``deliver`` below stands in for that window,
    # committing the wind-down just before the real adapter (and, inside
    # it, ``CodexMerger.register_wake``) ever runs. The authoritative
    # check lives on ``register_wake``'s own transaction, so it still
    # sees the fresh commit and zero claim/delivery occurs.
    first, second, branch = await _first_delivered_second_queued(flow)
    assert flow.turns._delivery is flow.delivery

    real_deliver = flow.delivery.deliver

    async def deliver_after_off_commits(
        project_key: str, event: Any, *, pinned_binding: Any = None
    ) -> Any:
        _wind_down_now(flow, reason="race window")
        return await real_deliver(project_key, event, pinned_binding=pinned_binding)

    flow.delivery.deliver = deliver_after_off_commits
    try:
        settled = await flow.turns.submit_review(
            "demo",
            **_submission(
                first.event.event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14)
            ),
        )
    finally:
        flow.delivery.deliver = real_deliver

    assert settled.kind == "merged"
    assert _wake_states(flow)[second.event.event_id] == "pending"
    assert _claim_token(flow, second.event.event_id) is None
    assert flow.processes.messages() == [first.event.render(1)]


@pytest.mark.asyncio
async def test_direct_register_wake_obeys_the_default_hold_with_no_injection(
    flow: ProductionShapedFlow,
) -> None:
    # Required test (c): a direct reviewer delivery path -- calling
    # ``CodexMerger.register_wake`` itself, with no ``MergerTurnService``
    # and no injected hold callable anywhere in the call -- obeys the
    # SAME default authority. The row (already durably queued/pending
    # from normal composition) is left exactly as it was.
    first, second, _branch = await _first_delivered_second_queued(flow)
    before_state = flow.database.execute(
        "SELECT state, claim_token, thread_id FROM wake_deliveries "
        "WHERE event_id = ?",
        (second.event.event_id,),
    ).fetchone()
    assert before_state["state"] == "pending"
    assert before_state["claim_token"] is None
    _wind_down_now(flow)

    snapshot = read_manifest_snapshot(
        Path(second.event.manifest_path),
        root=flow.manifest_root,
        expected_digest=second.event.manifest_digest,
    )
    registration = flow.merger.register_wake(
        "demo", second.event, manifest=snapshot
    )

    assert registration.state == "system_held"
    assert registration.claim_token is None
    after_state = flow.database.execute(
        "SELECT state, claim_token, thread_id FROM wake_deliveries "
        "WHERE event_id = ?",
        (second.event.event_id,),
    ).fetchone()
    assert after_state["state"] == "pending"
    assert after_state["claim_token"] is None
    assert after_state["thread_id"] is None
    assert flow.processes.messages() == [first.event.render(1)]

    # The same direct call through the queue delivery adapter maps the
    # outcome the same way, with no envelope sent.
    result = await flow.delivery.deliver("demo", second.event)
    assert result.delivered is False
    assert result.reason == "system_held"
    assert flow.processes.messages() == [first.event.render(1)]


@pytest.mark.asyncio
async def test_explicit_resume_then_release_delivers_the_queued_candidate_once(
    flow: ProductionShapedFlow,
) -> None:
    # Required test (d): after explicit, reconciled resume, the same
    # queued candidate delivers exactly once, and a second release call
    # delivers nothing more.
    first, second, branch = await _first_delivered_second_queued(flow)
    _wind_down_now(flow)

    settled = await flow.turns.submit_review(
        "demo",
        **_submission(
            first.event.event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14)
        ),
    )
    assert settled.kind == "merged"
    assert _wake_states(flow)[second.event.event_id] == "pending"
    assert flow.processes.messages() == [first.event.render(1)]

    _resume_now(flow)

    released = await flow.turns.release_next_candidate("demo")

    assert released is not None
    assert getattr(released, "delivered", None) is True
    assert _wake_states(flow)[second.event.event_id] == "delivered"
    assert flow.processes.messages() == [
        first.event.render(1),
        second.event.render(1),
    ]

    again = await flow.turns.release_next_candidate("demo")

    assert again is None  # nothing is releasable: second is now current
    assert flow.processes.messages() == [
        first.event.render(1),
        second.event.render(1),
    ]


# -- INFRA-342 (Sol correction 22cc6aa7): project_pauses at the SAME claim
# boundary as the durable system hold -----------------------------------


def _pause_project_now(
    flow: ProductionShapedFlow,
    *,
    project_key: str = "demo",
    reason: str = "operator hold",
) -> None:
    from hermes_orchestrator.project_pauses import ProjectPauses

    ProjectPauses(flow.database, events=flow.events).pause(
        project_key, reason=reason, actor="operator"
    )


def _resume_project_now(
    flow: ProductionShapedFlow, *, project_key: str = "demo"
) -> None:
    from hermes_orchestrator.project_pauses import ProjectPauses

    ProjectPauses(flow.database, events=flow.events).resume(
        project_key, actor="operator"
    )


def _project_paused_held_events(flow: ProductionShapedFlow) -> list[dict[str, Any]]:
    rows = flow.database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? ORDER BY sequence",
        (MERGER_RELEASE_HELD_PROJECT_PAUSED_EVENT,),
    ).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


@pytest.mark.asyncio
async def test_settlement_while_project_paused_leaves_queued_wake_pending(
    flow: ProductionShapedFlow,
) -> None:
    # Required test: using NORMAL ``build_merge_flow``/CLI-shaped
    # composition (no ``set_system_hold`` call, no injected hold
    # callable, no bespoke pause pre-check anywhere), settle an
    # already-authorized verdict while the PROJECT (not the whole
    # system) is durably paused: the next queued wake stays pending and
    # receives no envelope.
    first, second, branch = await _first_delivered_second_queued(flow)
    _pause_project_now(flow)

    settled = await flow.turns.submit_review(
        "demo",
        **_submission(
            first.event.event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14)
        ),
    )

    # Already-authorized settlement is never fenced by the pause.
    assert settled.kind == "merged"
    states = _wake_states(flow)
    assert states[first.event.event_id] == "completed"
    # The release this settlement drives IS fenced: the queued wake's
    # durable row is untouched -- still pending, no claim token, and
    # nothing was ever rendered into the reviewer thread for it.
    assert states[second.event.event_id] == "pending"
    assert _claim_token(flow, second.event.event_id) is None
    assert flow.processes.messages() == [first.event.render(1)]
    held_events = _project_paused_held_events(flow)
    assert len(held_events) == 1
    assert held_events[0]["issue_id"] == "ENG-11"
    assert held_events[0]["project_pause"] == "operator hold"

    # A retried release while still paused changes nothing further and
    # never journals a duplicate held-event. Unlike ``system_held``,
    # there is no cheap advisory pre-check for a project pause (by
    # design -- see INFRA-342's "no second pre-write check" rule), so
    # ``release_next_candidate`` still returns a real (non-``None``)
    # outcome each time; it just never claims/delivers.
    again = await flow.turns.release_next_candidate("demo")
    assert again is not None
    assert getattr(again, "delivered", None) is False
    assert getattr(again, "reason", None) == "project_paused"
    assert _wake_states(flow)[second.event.event_id] == "pending"
    assert flow.processes.messages() == [first.event.render(1)]
    assert _project_paused_held_events(flow) == held_events


@pytest.mark.asyncio
async def test_pause_commits_between_release_precheck_and_register_wake_claims_nothing(
    flow: ProductionShapedFlow,
) -> None:
    # The project is unpaused when ``release_next_candidate`` runs its
    # preliminary checks (the cheap system-hold pre-check and the
    # read-only admission dry run both pass -- there is no analogous
    # cheap pause pre-check, by design), but the pause DURABLY COMMITS
    # in the window between those checks and the delivery collaborator's
    # own write -- the wrapped ``deliver`` below stands in for that
    # window. The authoritative check lives on ``register_wake``'s own
    # transaction, so it still sees the fresh commit and zero
    # claim/delivery occurs.
    first, second, branch = await _first_delivered_second_queued(flow)
    assert flow.turns._delivery is flow.delivery

    real_deliver = flow.delivery.deliver

    async def deliver_after_pause_commits(
        project_key: str, event: Any, *, pinned_binding: Any = None
    ) -> Any:
        _pause_project_now(flow, reason="race window")
        return await real_deliver(project_key, event, pinned_binding=pinned_binding)

    flow.delivery.deliver = deliver_after_pause_commits
    try:
        settled = await flow.turns.submit_review(
            "demo",
            **_submission(
                first.event.event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14)
            ),
        )
    finally:
        flow.delivery.deliver = real_deliver

    assert settled.kind == "merged"
    assert _wake_states(flow)[second.event.event_id] == "pending"
    assert _claim_token(flow, second.event.event_id) is None
    assert flow.processes.messages() == [first.event.render(1)]


@pytest.mark.asyncio
async def test_direct_register_wake_obeys_the_default_pause_with_no_injection(
    flow: ProductionShapedFlow,
) -> None:
    # A direct reviewer delivery path -- calling
    # ``CodexMerger.register_wake`` itself, with no ``MergerTurnService``
    # and no injected pause callable anywhere in the call -- obeys the
    # SAME default authority as the durable system hold. The row
    # (already durably queued/pending from normal composition) is left
    # exactly as it was.
    first, second, _branch = await _first_delivered_second_queued(flow)
    before_state = flow.database.execute(
        "SELECT state, claim_token, thread_id FROM wake_deliveries "
        "WHERE event_id = ?",
        (second.event.event_id,),
    ).fetchone()
    assert before_state["state"] == "pending"
    assert before_state["claim_token"] is None
    _pause_project_now(flow)

    snapshot = read_manifest_snapshot(
        Path(second.event.manifest_path),
        root=flow.manifest_root,
        expected_digest=second.event.manifest_digest,
    )
    registration = flow.merger.register_wake(
        "demo", second.event, manifest=snapshot
    )

    assert registration.state == "project_paused"
    assert registration.claim_token is None
    after_state = flow.database.execute(
        "SELECT state, claim_token, thread_id FROM wake_deliveries "
        "WHERE event_id = ?",
        (second.event.event_id,),
    ).fetchone()
    assert after_state["state"] == "pending"
    assert after_state["claim_token"] is None
    assert after_state["thread_id"] is None
    assert flow.processes.messages() == [first.event.render(1)]

    # The same direct call through the queue delivery adapter maps the
    # outcome the same way, with no envelope sent.
    result = await flow.delivery.deliver("demo", second.event)
    assert result.delivered is False
    assert result.reason == "project_paused"
    assert flow.processes.messages() == [first.event.render(1)]


@pytest.mark.asyncio
async def test_explicit_project_resume_then_release_delivers_the_queued_candidate_once(
    flow: ProductionShapedFlow,
) -> None:
    # Required test (3): after explicit ``ProjectPauses.resume``, the
    # same pending wake is released exactly once (one claim, one
    # delivery, one message), and a second release call delivers
    # nothing more.
    first, second, branch = await _first_delivered_second_queued(flow)
    _pause_project_now(flow)

    settled = await flow.turns.submit_review(
        "demo",
        **_submission(
            first.event.event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14)
        ),
    )
    assert settled.kind == "merged"
    assert _wake_states(flow)[second.event.event_id] == "pending"
    assert flow.processes.messages() == [first.event.render(1)]

    _resume_project_now(flow)

    released = await flow.turns.release_next_candidate("demo")

    assert released is not None
    assert getattr(released, "delivered", None) is True
    assert _wake_states(flow)[second.event.event_id] == "delivered"
    assert flow.processes.messages() == [
        first.event.render(1),
        second.event.render(1),
    ]

    again = await flow.turns.release_next_candidate("demo")

    assert again is None  # nothing is releasable: second is now current
    assert flow.processes.messages() == [
        first.event.render(1),
        second.event.render(1),
    ]


# -- Sol correction c90233bb packet 2: pin release to one exact identity --


async def _settle_first_under_hold_leaving_second_pending(
    flow: ProductionShapedFlow,
) -> tuple[Any, Any, str]:
    """Settle ENG-9's verdict with the system durably held so the
    settlement's own automatic ``release_next_candidate`` call is
    fenced -- ENG-11 stays durably ``pending`` (releasable, since
    nothing is outstanding) for a DIRECT ``release_next_candidate`` call
    made afterwards through the ordinary, unheld ``flow.turns``."""

    first, second, branch = await _first_delivered_second_queued(flow)
    held_turns = _turns_with_system_hold(flow, lambda: "system is off (intent off)")

    settled = await held_turns.submit_review(
        "demo",
        **_submission(
            first.event.event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14)
        ),
    )
    assert settled.kind == "merged"
    assert _wake_states(flow)[second.event.event_id] == "pending"
    assert flow.turns.outstanding_wake("demo") is None
    return first, second, branch


@pytest.mark.asyncio
async def test_release_next_candidate_expected_event_id_mismatch_skips_release(
    flow: ProductionShapedFlow,
) -> None:
    # Sol correction c90233bb (packet 2): a caller that pins an exact
    # candidate identity via ``expected_event_id`` must get NO delivery
    # when this call's own, transaction-current ``next_releasable_
    # candidate`` read names a different event -- the exact queue race
    # this packet closes (an admission catch-up's separately-read
    # eligibility candidate superseded before this call ran).
    first, second, _branch = await _settle_first_under_hold_leaving_second_pending(flow)

    outcome = await flow.turns.release_next_candidate(
        "demo", expected_event_id="evt-does-not-exist"
    )

    assert isinstance(outcome, ReleaseSkipped)
    assert outcome.reason == "candidate_changed"
    assert outcome.expected_event_id == "evt-does-not-exist"
    assert outcome.actual_event_id == second.event.event_id
    # No delivery was ever attempted for either identity.
    assert _wake_states(flow)[second.event.event_id] == "pending"
    assert flow.processes.messages() == [first.event.render(1)]


@pytest.mark.asyncio
async def test_release_next_candidate_expected_event_id_match_delivers(
    flow: ProductionShapedFlow,
) -> None:
    # The matching identity path: delivery proceeds exactly as an
    # un-pinned call would, and the outcome names the released
    # candidate's own event id.
    first, second, _branch = await _settle_first_under_hold_leaving_second_pending(flow)

    outcome = await flow.turns.release_next_candidate(
        "demo", expected_event_id=second.event.event_id
    )

    assert isinstance(outcome, ReleaseOutcome)
    assert outcome.event_id == second.event.event_id
    assert outcome.delivered is True
    assert _wake_states(flow)[second.event.event_id] == "delivered"
    assert flow.processes.messages() == [
        first.event.render(1),
        second.event.render(1),
    ]


# -- INFRA-223: orphaned submissions never hold the Sol thread ------------


async def _orphaned_merged_submission(flow: ProductionShapedFlow) -> str:
    """The observed shape: wake 'completed', review 'merged', row 'submitted'.

    Drives the REAL approval end to end, so the wake and the review reach
    their genuine terminal durable states, then re-opens only the
    submission's own row — exactly the state a crash (or a lost signal)
    between the settlement's durable writes and ``_record_settled``
    leaves behind, and the state observed live for INFRA-212/INFRA-220.
    """

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    settled = await flow.turns.submit_review(
        "demo",
        **_submission(
            emitted.event.event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14)
        ),
    )
    assert settled.kind == "merged"
    event_id = emitted.event.event_id
    flow.database.execute(
        "UPDATE submitted_verdicts SET state = 'submitted', result_json = NULL "
        "WHERE event_id = ?",
        (event_id,),
    )
    assert _wake_states(flow)[event_id] == "completed"
    assert _review_state(flow, event_id) == "merged"
    assert _submitted_rows(flow) == [
        (event_id, "submitted", flow.verdict(SHA_A, branch, 14))
    ]
    return event_id


def _review_state(flow: ProductionShapedFlow, event_id: str) -> str:
    row = flow.database.execute(
        "SELECT state FROM reviews WHERE event_id = ?", (event_id,)
    ).fetchone()
    return str(row["state"])


def _insert_review(
    flow: ProductionShapedFlow,
    *,
    event_id: str,
    issue_id: str,
    sha: str,
    state: str,
) -> None:
    """Insert one raw ``reviews`` row in an explicit state."""

    stamp = flow.clock.isoformat()
    flow.database.execute(
        "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
        "repository, branch, pr_number, reviewed_sha, state, merge_sha, "
        "reason, projection_json, created_at, updated_at) "
        "VALUES (?, 'demo', ?, ?, 'j-paterson/demo', ?, 14, ?, ?, NULL, "
        "'fixture', NULL, ?, ?)",
        (
            f"review:demo:{event_id}",
            issue_id,
            event_id,
            f"feature/{issue_id.lower()}",
            sha,
            state,
            stamp,
            stamp,
        ),
    )


def _settled_result(flow: ProductionShapedFlow, event_id: str) -> dict[str, Any]:
    row = flow.database.execute(
        "SELECT state, result_json FROM submitted_verdicts WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    assert str(row["state"]) == "settled"
    return json.loads(str(row["result_json"]))


def _reconciled_submissions(flow: ProductionShapedFlow) -> list[dict[str, Any]]:
    rows = flow.database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'submitted_verdict.reconciled_settled' "
        "ORDER BY sequence ASC"
    ).fetchall()
    return [json.loads(r["payload_json"]) for r in rows]


@pytest.mark.asyncio
async def test_orphaned_submission_is_reconciled_at_the_recovery_boundary(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-223 required test 1, observed shape: a 'submitted' row whose
    # own wake is 'completed' and whose own review is 'merged' is settled
    # durably at the startup/recovery boundary — with no review re-run,
    # no merge re-run, and no pull request touched.
    event_id = await _orphaned_merged_submission(flow)
    reviews_before = _review_count(flow)
    merge_calls = list(flow.github.merge_calls)
    discover_calls = list(flow.github.discover_calls)
    list_calls = list(flow.github.list_calls)
    rendered = flow.processes.messages()

    outcomes = await flow.turns.recover_outstanding(("demo",))

    assert outcomes == ()
    result = _settled_result(flow, event_id)
    # The derived terminal result is the review row's own terminal state,
    # review id and proven merge SHA — nothing else.
    assert result["kind"] == "merged"
    assert result["event_id"] == event_id
    assert result["review_id"] == f"review:demo:{event_id}"
    assert result["merge_sha"] == merge_sha_for(SHA_A)
    assert "INFRA-223" in result["reason"]
    # Nothing was re-run: no new review, no merge, no PR discovery or
    # listing, and no candidate re-rendered into the thread.
    assert _review_count(flow) == reviews_before
    assert flow.github.merge_calls == merge_calls
    assert flow.github.discover_calls == discover_calls
    assert flow.github.list_calls == list_calls
    assert flow.processes.messages() == rendered
    assert _wake_states(flow)[event_id] == "completed"
    assert _review_state(flow, event_id) == "merged"
    assert [event["reason"] for event in _reconciled_submissions(flow)] == [
        result["reason"]
    ]


@pytest.mark.asyncio
async def test_reconciled_submission_no_longer_reports_review_active(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-223 required test 2: has_pending_submission repairs the row
    # first and then answers from the repaired state — False, with
    # nothing outstanding, so MergerSession.review_active sees no work.
    event_id = await _orphaned_merged_submission(flow)

    assert flow.turns.has_pending_submission("demo") is False

    assert _settled_result(flow, event_id)["kind"] == "merged"
    assert flow.turns.outstanding_wake("demo") is None


class _ConfigurableOwnerProbe:
    """Fake owner-routed activity probe with an explicit owner/activity
    shape, for scenarios ``_IdleOwnerProbe`` (always loaded and idle)
    cannot express -- e.g. no owner at all."""

    def __init__(self, owner_client_id: str | None, active: bool | None) -> None:
        self._owner_client_id = owner_client_id
        self._active = active
        self.calls: list[str] = []
        self.starts: list[tuple[str, str]] = []

    async def thread_activity(self, thread_id: str) -> Any:
        from hermes_orchestrator.codex_desktop_ipc import ThreadActivity

        self.calls.append(thread_id)
        return ThreadActivity(
            owner_client_id=self._owner_client_id, active=self._active
        )

    async def start(
        self, thread_id: str, message: str, *, cwd: str | None = None
    ) -> Any:
        from hermes_orchestrator.codex_desktop_ipc import OwnerStartOutcome

        self.starts.append((thread_id, message))
        return OwnerStartOutcome(True, self._owner_client_id, "owner_started")


_INVALID_RECOVERY_SCENARIOS = (
    pytest.param(
        {"thread_id": "thr_other", "generation": 1, "owner": ("win-1", False)},
        id="invalid_identity",
    ),
    pytest.param(
        {
            "thread_id": "thr_legacy",
            "generation": 1,
            "auth_ineligible": True,
            "owner": ("win-1", False),
        },
        id="auth_failure",
    ),
    pytest.param(
        {"thread_id": "thr_legacy", "generation": 1, "owner": (None, None)},
        id="owner_mismatch",
    ),
)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", _INVALID_RECOVERY_SCENARIOS)
async def test_reconcile_uncertain_channel_never_repairs_an_orphan_on_any_refusal(
    flow: ProductionShapedFlow, scenario: dict[str, Any]
) -> None:
    # Blocking lifecycle defect (delayed-review correction):
    # has_pending_submission's own repair (reconcile_orphaned_submissions
    # -- a durable UPDATE plus an event append) must never run on this
    # recovery's preflight, no matter what ELSE about the request is
    # wrong -- invalid identity, failed auth, or an owner mismatch. Seed
    # a genuinely REPAIRABLE orphan submission (the exact shape
    # reconcile_orphaned_submissions would settle): the read-only
    # verdict_outstanding gate (now :meth:`_has_submitted_verdict`) is
    # the very first check reconcile_uncertain_channel runs, so it
    # refuses before identity/auth/owner are ever consulted -- and,
    # crucially, it never repairs the orphan on the way there. Every one
    # of these scenarios (which would ALSO independently refuse further
    # downstream, were the flow ever to reach that far) proves the same
    # invariant: the orphan, the channel, the wake/lease rows, and the
    # event journal are byte-for-byte unchanged, and the owner probe is
    # never even invoked.
    event_id = await _orphaned_merged_submission(flow)
    _mark_channel_uncertain(flow)

    orphan_before = _dump_table(flow, "submitted_verdicts")
    channel_before = _dump_table(flow, "reviewer_channels")
    wakes_before = _dump_table(flow, "wake_deliveries")
    leases_before = _dump_table(flow, "worktree_leases")
    events_before = _dump_table(flow, "events")

    if scenario.get("auth_ineligible"):
        flow.rpc.respond("account/read", {"account": {"type": "apikey"}})
    probe = _ConfigurableOwnerProbe(*scenario["owner"])
    flow.delivery._owner_start = probe

    with pytest.raises(ChannelRecoveryRefused) as excinfo:
        await flow.turns.reconcile_uncertain_channel(
            "demo",
            expected_thread_id=scenario["thread_id"],
            expected_generation=scenario["generation"],
        )

    assert excinfo.value.reason == "verdict_outstanding"
    assert probe.calls == []
    assert probe.starts == []
    assert _dump_table(flow, "submitted_verdicts") == orphan_before
    assert _dump_table(flow, "reviewer_channels") == channel_before
    assert _dump_table(flow, "wake_deliveries") == wakes_before
    assert _dump_table(flow, "worktree_leases") == leases_before
    assert _dump_table(flow, "events") == events_before
    # Belt and suspenders: still explicitly 'submitted', not settled.
    settled_row = flow.database.execute(
        "SELECT state, result_json FROM submitted_verdicts WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    assert (settled_row["state"], settled_row["result_json"]) == ("submitted", None)


@pytest.mark.asyncio
async def test_live_submission_is_preserved_and_still_holds_review_active(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-223 required test 3: a genuinely live submission is left
    # exactly as it is and still reports active — in both shapes, a wake
    # that still holds the reviewer, and a review that is not terminal.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    document = flow.verdict(SHA_A, branch, 14)
    _persist_submitted_row(flow, emitted.event.event_id, "ENG-9", SHA_A, document)
    # Shape A: the wake is still 'delivered' (it holds the reviewer),
    # even with a terminal review row for the same event.
    _insert_review(
        flow, event_id=emitted.event.event_id, issue_id="ENG-9", sha=SHA_A,
        state="merged",
    )

    assert flow.turns.reconcile_orphaned_submissions("demo") == ()
    assert flow.turns.has_pending_submission("demo") is True
    assert _submitted_rows(flow) == [
        (emitted.event.event_id, "submitted", document)
    ]

    # Shape B: the wake is terminal but the review is still in flight.
    flow.database.execute(
        "UPDATE wake_deliveries SET state = 'completed' WHERE event_id = ?",
        (emitted.event.event_id,),
    )
    for live_state in ("recorded", "merging", "approved", "blocked"):
        flow.database.execute(
            "UPDATE reviews SET state = ? WHERE event_id = ?",
            (live_state, emitted.event.event_id),
        )
        assert flow.turns.reconcile_orphaned_submissions("demo") == ()
        assert flow.turns.has_pending_submission("demo") is True
        assert _submitted_rows(flow) == [
            (emitted.event.event_id, "submitted", document)
        ]
    assert _reconciled_submissions(flow) == []


@pytest.mark.asyncio
async def test_orphan_reconciliation_is_idempotent_across_a_restart(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-223 required test 4: running the boundary twice (the second
    # from a freshly constructed service, as a restart would) settles the
    # row once, journals exactly one event, and never rewrites it.
    event_id = await _orphaned_merged_submission(flow)

    assert await flow.turns.recover_outstanding(("demo",)) == ()
    first = _settled_result(flow, event_id)
    rows = _submitted_rows(flow)

    restarted = flow.new_turns(flow.merger, flow.rpc)
    assert restarted.reconcile_orphaned_submissions("demo") == ()
    assert await restarted.recover_outstanding(("demo",)) == ()

    assert _settled_result(flow, event_id) == first
    assert _submitted_rows(flow) == rows
    assert len(_reconciled_submissions(flow)) == 1
    assert restarted.has_pending_submission("demo") is False


@pytest.mark.asyncio
async def test_reconciliation_never_derives_a_verdict_from_transcript_text(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-223 required test 5: the terminal result comes only from the
    # durable wake and review rows. An approval-shaped transcript neither
    # settles a live submission nor is ever read.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    document = flow.verdict(SHA_A, branch, 14)
    _persist_submitted_row(flow, emitted.event.event_id, "ENG-9", SHA_A, document)
    flow.database.execute(
        "UPDATE wake_deliveries SET state = 'completed' WHERE event_id = ?",
        (emitted.event.event_id,),
    )
    # The thread claims an approval; the durable review is not terminal.
    _insert_review(
        flow, event_id=emitted.event.event_id, issue_id="ENG-9", sha=SHA_A,
        state="recorded",
    )
    flow.report(json.dumps(json.loads(document)))
    before = list(flow.rpc.methods)

    assert flow.turns.reconcile_orphaned_submissions("demo") == ()

    assert flow.turns.has_pending_submission("demo") is True
    assert _submitted_rows(flow) == [
        (emitted.event.event_id, "submitted", document)
    ]
    assert flow.github.merge_calls == []
    # Not one thread read: the transcript is never a verdict source.
    assert flow.rpc.methods == before
    assert "thread/read" not in flow.rpc.methods


@pytest.mark.asyncio
async def test_reviewer_fix_successor_submission_advances_the_outstanding_wake(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-194 (2026-09-03): Sol's bounded reviewer fix moved the branch
    # head from the submitted candidate to a final SHA and recorded the
    # successor event in reviewer_fixes, but the outstanding wake still
    # named the original event, so neither event could be submitted.
    # submit_review now proves the successor mapping lazily from the
    # recorded row and advances that one wake before the normal
    # validation; a submission that does not map is refused as before.
    from hermes_orchestrator.manifests import (
        MANIFEST_VERSION,
        CandidateManifest,
        manifest_digest_for,
        manifest_document,
        write_manifest,
    )

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-11", SHA_A, pr_number=16)
    emitted = await flow.emitter.emit("demo", "ENG-11", verification=(("t", "ok"),))
    original_id = emitted.event.event_id
    successor_id = original_id.replace("candidate_ready", "rework_ready").replace(
        SHA_A[:12], SHA_B[:12]
    )
    successor = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=successor_id,
        status="FABLE_REWORK_READY",
        candidate_sha=SHA_B,
        base_sha=BASE,
        branch=branch,
        linear_issues=("ENG-11",),
        changed_files=("src/app.py",),
        verification=(("t", "ok"),),
        blockers=(),
        created_at=flow.clock.isoformat(),
    )
    write_manifest(flow.manifest_root, successor, head_sha=SHA_B)
    with flow.database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_fixes("
            "fix_id, project_key, issue_id, submitted_sha, final_sha, branch, "
            "expected_remote_sha, owner_token, lease_expires_at, event_id, "
            "manifest_json, manifest_digest, message, files_json, changed_lines, "
            "verification_json, state, created_at, updated_at) VALUES "
            "('fix-eng-11', 'demo', 'ENG-11', ?, ?, ?, ?, 'sol', ?, ?, ?, ?, "
            "'ACCEPT_WITH_REVIEWER_FIX: tidy', '[\"src/app.py\"]', 5, "
            "'[[\"t\", \"ok\"]]', 'recorded', ?, ?)",
            (
                SHA_A,
                SHA_B,
                branch,
                SHA_A,
                flow.clock.isoformat(),
                successor_id,
                json.dumps(manifest_document(successor)),
                manifest_digest_for(successor),
                flow.clock.isoformat(),
                flow.clock.isoformat(),
            ),
        )
    before = flow.database.execute(
        "SELECT state, thread_id, generation FROM wake_deliveries "
        "WHERE event_id = ?",
        (original_id,),
    ).fetchone()

    # A successor submission whose candidate is NOT the recorded final SHA
    # maps to nothing and is refused exactly as before, with no advance.
    with pytest.raises(SubmissionRejected, match="does not match the outstanding"):
        await flow.turns.submit_review(
            "demo",
            **_submission(
                successor_id,
                "ENG-11",
                SHA_A,
                flow.verdict(SHA_A, branch, 16, defect=True),
            ),
        )
    assert flow.database.scalar(
        "SELECT count(*) FROM wake_deliveries WHERE event_id = ?", (original_id,)
    ) == 1

    document = flow.verdict(SHA_B, branch, 16, defect=True)
    outcome = await flow.turns.submit_review(
        "demo", **_submission(successor_id, "ENG-11", SHA_B, document)
    )

    assert outcome.kind == "corrections_required", outcome
    assert outcome.event_id == successor_id
    row = flow.database.execute(
        "SELECT event_id, candidate_sha, status, thread_id, generation "
        "FROM wake_deliveries WHERE issue_id = 'ENG-11'"
    ).fetchall()
    assert [(r["event_id"], r["candidate_sha"], r["status"]) for r in row] == [
        (successor_id, SHA_B, "FABLE_REWORK_READY")
    ]
    assert (row[0]["thread_id"], row[0]["generation"]) == (
        before["thread_id"],
        before["generation"],
    )
    advanced = flow.database.execute(
        "SELECT payload_json FROM events WHERE event_type = 'wake_delivery.advanced'"
    ).fetchall()
    assert len(advanced) == 1
    assert json.loads(advanced[0]["payload_json"])["original_event_id"] == original_id
    assert _submitted_rows(flow) == [(successor_id, "settled", document)]
    # The original event can no longer be submitted: it names no wake.
    with pytest.raises(SubmissionRejected):
        await flow.turns.submit_review(
            "demo",
            **_submission(
                original_id,
                "ENG-11",
                SHA_A,
                flow.verdict(SHA_A, branch, 16, defect=True),
            ),
        )


def _write_reviewer_fix_successor(
    flow: ProductionShapedFlow,
    *,
    issue_id: str,
    branch: str,
    original_id: str,
    submitted_sha: str,
    final_sha: str,
    fix_branch: str | None = None,
) -> str:
    """Write the successor FABLE_REWORK_READY manifest and its durable
    ``reviewer_fixes`` mapping row -- the same fixture shape
    ``test_reviewer_fix_successor_submission_advances_the_outstanding_wake``
    builds inline -- for the INFRA-312 lease-coupling tests below."""

    from hermes_orchestrator.manifests import (
        MANIFEST_VERSION,
        CandidateManifest,
        manifest_digest_for,
        manifest_document,
        write_manifest,
    )

    successor_id = original_id.replace("candidate_ready", "rework_ready").replace(
        submitted_sha[:12], final_sha[:12]
    )
    successor = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=successor_id,
        status="FABLE_REWORK_READY",
        candidate_sha=final_sha,
        base_sha=BASE,
        branch=branch,
        linear_issues=(issue_id,),
        changed_files=("src/app.py",),
        verification=(("t", "ok"),),
        blockers=(),
        created_at=flow.clock.isoformat(),
    )
    write_manifest(flow.manifest_root, successor, head_sha=final_sha)
    with flow.database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_fixes("
            "fix_id, project_key, issue_id, submitted_sha, final_sha, branch, "
            "expected_remote_sha, owner_token, lease_expires_at, event_id, "
            "manifest_json, manifest_digest, message, files_json, changed_lines, "
            "verification_json, state, created_at, updated_at) VALUES "
            "(?, 'demo', ?, ?, ?, ?, ?, 'sol', ?, ?, ?, ?, "
            "'ACCEPT_WITH_REVIEWER_FIX: tidy', '[\"src/app.py\"]', 5, "
            "'[[\"t\", \"ok\"]]', 'recorded', ?, ?)",
            (
                f"fix-{issue_id.lower()}",
                issue_id,
                submitted_sha,
                final_sha,
                fix_branch if fix_branch is not None else branch,
                submitted_sha,
                flow.clock.isoformat(),
                successor_id,
                json.dumps(manifest_document(successor)),
                manifest_digest_for(successor),
                flow.clock.isoformat(),
                flow.clock.isoformat(),
            ),
        )
    return successor_id


def _lease_events(flow: ProductionShapedFlow, lease_id: str) -> list[str]:
    rows = flow.database.execute(
        "SELECT event_type FROM events WHERE aggregate_id = ? ORDER BY sequence",
        (lease_id,),
    ).fetchall()
    return [str(r["event_type"]) for r in rows]


@pytest.mark.asyncio
async def test_reviewer_fix_successor_submission_advances_the_coupled_lease(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """INFRA-312: advancing the wake to its reviewer-fix successor must
    advance the issue's coupled worktree lease in the SAME transaction --
    otherwise the lease keeps recording the OLD submitted candidate while
    the wake/verdict identity moves onto the final SHA, and the later
    sol -> fable return refuses on the diverged observed HEAD. This is
    the exact live production incident (candidate 5c45142..., issue
    INFRA-303) this correction closes."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-20", SHA_A, pr_number=30)
    emitted = await flow.emitter.emit("demo", "ENG-20", verification=(("t", "ok"),))
    original_id = emitted.event.event_id
    successor_id = _write_reviewer_fix_successor(
        flow,
        issue_id="ENG-20",
        branch=branch,
        original_id=original_id,
        submitted_sha=SHA_A,
        final_sha=SHA_B,
    )

    leases = WorktreeLeases(flow.database, flow.events)
    flow.reviews.lease_transfer = leases
    # INFRA-312 (Sol correction ddee37b7): the confined root a stranded
    # lease's reviewer-fix mapping proof reads the immutable successor
    # manifest from -- ``ProductionShapedFlow`` builds ``ReviewService``
    # without it, so it is wired here exactly like ``lease_transfer``.
    flow.reviews.manifest_root = flow.manifest_root
    lease_id = _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-20", branch=branch, sha=SHA_A,
        turns=flow.turns, observed_head=SHA_B,
    )

    document = flow.verdict(SHA_B, branch, 30, defect=True)
    outcome = await flow.turns.submit_review(
        "demo", **_submission(successor_id, "ENG-20", SHA_B, document)
    )

    assert outcome.kind == "corrections_required", outcome
    # The corrections_required settlement returns the lease to fable at
    # SHA_B, in the SAME settlement -- the lease is never observed
    # sol-owned at the stale SHA_A in between.
    final = leases.get(lease_id)
    assert final.writer_role == "builder"
    assert final.submitted_candidate_sha == SHA_B

    event_types = _lease_events(flow, lease_id)
    # ``worktree.registered``, the initial fable -> sol hand-over's
    # ``worktree.writer_transferred``, THEN the INFRA-312 advance, THEN
    # the sol -> fable return's ``worktree.writer_transferred`` -- the
    # advance lands strictly between the two transfers, never after the
    # final return.
    advance_index = event_types.index("worktree.submitted_candidate_advanced")
    assert event_types.count("worktree.writer_transferred") == 2
    assert advance_index > event_types.index("worktree.writer_transferred")
    assert advance_index < len(event_types) - 1
    assert event_types[-1] == "worktree.writer_transferred"
    advanced_payload = json.loads(
        flow.database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'wake_delivery.advanced'"
        ).fetchone()["payload_json"]
    )
    assert advanced_payload["lease_id"] == lease_id
    assert advanced_payload["lease_submitted_candidate_sha"] == SHA_B
    assert _review_count(flow) == 1
    assert (
        flow.database.scalar(
            "SELECT count(*) FROM reviews WHERE reviewed_sha = ?", (SHA_B,)
        )
        == 1
    )
    assert flow.database.scalar("SELECT count(*) FROM lead_corrections") == 1


@pytest.mark.asyncio
async def test_reviewer_fix_successor_lease_mismatch_refuses_with_zero_writes(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """A lease that does not couple to the outstanding wake -- here, sol-
    owned at a THIRD, unrelated sha -- refuses the WHOLE advance, wake
    rewrite included: the private in-transaction signal rolls both back
    together, so the wake stays outstanding for a corrected retry."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-21", SHA_A, pr_number=31)
    emitted = await flow.emitter.emit("demo", "ENG-21", verification=(("t", "ok"),))
    original_id = emitted.event.event_id
    successor_id = _write_reviewer_fix_successor(
        flow,
        issue_id="ENG-21",
        branch=branch,
        original_id=original_id,
        submitted_sha=SHA_A,
        final_sha=SHA_B,
    )
    leases = WorktreeLeases(flow.database, flow.events)
    flow.reviews.lease_transfer = leases
    # INFRA-312 (Sol correction ddee37b7): the confined root a stranded
    # lease's reviewer-fix mapping proof reads the immutable successor
    # manifest from -- ``ProductionShapedFlow`` builds ``ReviewService``
    # without it, so it is wired here exactly like ``lease_transfer``.
    flow.reviews.manifest_root = flow.manifest_root
    lease_id = _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-21", branch=branch, sha=SHA_C,
        turns=flow.turns, observed_head=SHA_B,
    )

    wakes_before = _dump_table(flow, "wake_deliveries")
    leases_before = _dump_table(flow, "worktree_leases")

    document = flow.verdict(SHA_B, branch, 31, defect=True)
    with pytest.raises(SubmissionRejected, match="does not match the outstanding"):
        await flow.turns.submit_review(
            "demo", **_submission(successor_id, "ENG-21", SHA_B, document)
        )

    assert _dump_table(flow, "wake_deliveries") == wakes_before
    assert _dump_table(flow, "worktree_leases") == leases_before
    assert (
        flow.database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'wake_delivery.advanced'"
        )
        == 0
    )
    assert leases.get(lease_id).submitted_candidate_sha == SHA_C

    # A corrected retry -- the lease now matches -- succeeds cleanly.
    leases.transfer_writer(
        lease_id,
        expected_writer_role="sol",
        expected_writer_ref="thr_legacy:1",
        to_writer_role="fable",
        to_writer_ref=None,
        observed_head=SHA_C,
        tree_clean=True,
    )
    leases.transfer_writer(
        lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref="thr_legacy:1",
        observed_head=SHA_A,
        tree_clean=True,
        submitted_candidate_sha=SHA_A,
    )
    retried = await flow.turns.submit_review(
        "demo", **_submission(successor_id, "ENG-21", SHA_B, document)
    )
    assert retried.kind == "corrections_required", retried
    assert leases.get(lease_id).submitted_candidate_sha == SHA_B


@pytest.mark.asyncio
async def test_reviewer_fix_successor_reconciles_an_already_stranded_lease(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """A pre-INFRA-312 runtime could advance the wake to its reviewer-fix
    successor without advancing the coupled lease, stranding it at the
    OLD submitted candidate -- the exact rolled-back shape the live
    incident left behind. ``ReviewService`` now proves that mapping from
    durable rows only (the recorded ``reviewer_fixes`` row plus the
    already-advanced ``wake_deliveries`` row) and reconciles the lease
    in the SAME transaction that settles the corrections_required
    verdict."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-22", SHA_A, pr_number=32)
    emitted = await flow.emitter.emit("demo", "ENG-22", verification=(("t", "ok"),))
    original_id = emitted.event.event_id
    successor_id = _write_reviewer_fix_successor(
        flow,
        issue_id="ENG-22",
        branch=branch,
        original_id=original_id,
        submitted_sha=SHA_A,
        final_sha=SHA_B,
    )
    leases = WorktreeLeases(flow.database, flow.events)
    flow.reviews.lease_transfer = leases
    # INFRA-312 (Sol correction ddee37b7): the confined root a stranded
    # lease's reviewer-fix mapping proof reads the immutable successor
    # manifest from -- ``ProductionShapedFlow`` builds ``ReviewService``
    # without it, so it is wired here exactly like ``lease_transfer``.
    flow.reviews.manifest_root = flow.manifest_root
    lease_id = _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-22", branch=branch, sha=SHA_A,
        reviews=flow.reviews, observed_head=SHA_B,
    )

    # Simulate the pre-INFRA-312 wake-only advance: the wake row already
    # names the successor identity, but the lease is left stranded,
    # still recording SHA_A.
    snapshot = read_manifest_snapshot(
        flow.manifest_root / f"{successor_id}.json", root=flow.manifest_root
    )
    manifest = snapshot.manifest
    original_state = flow.database.scalar(
        "SELECT state FROM wake_deliveries WHERE event_id = ?", (original_id,)
    )
    with flow.database.transaction() as connection:
        cursor = connection.execute(
            "UPDATE wake_deliveries SET event_id = ?, status = ?, "
            "candidate_sha = ?, base_sha = ?, branch = ?, manifest_path = ?, "
            "manifest_digest = ?, manifest_device = ?, manifest_inode = ?, "
            "manifest_size = ?, manifest_mtime_ns = ?, manifest_mode = ?, "
            "updated_at = ? "
            "WHERE project_key = 'demo' AND event_id = ? AND candidate_sha = ? "
            "AND issue_id = ? AND state = ?",
            (
                successor_id,
                manifest.status,
                SHA_B,
                manifest.base_sha,
                manifest.branch,
                str(flow.manifest_root / f"{successor_id}.json"),
                snapshot.digest,
                snapshot.identity.device,
                snapshot.identity.inode,
                snapshot.identity.size,
                snapshot.identity.mtime_ns,
                snapshot.identity.mode,
                flow.clock.isoformat(),
                original_id,
                SHA_A,
                "ENG-22",
                original_state,
            ),
        )
        assert cursor.rowcount == 1

    assert leases.get(lease_id).submitted_candidate_sha == SHA_A

    document = flow.verdict(SHA_B, branch, 32, defect=True)
    outcome = await flow.turns.submit_review(
        "demo", **_submission(successor_id, "ENG-22", SHA_B, document)
    )

    assert outcome.kind == "corrections_required", outcome
    final = leases.get(lease_id)
    assert final.writer_role == "builder"
    assert final.submitted_candidate_sha == SHA_B
    event_types = _lease_events(flow, lease_id)
    assert "worktree.submitted_candidate_advanced" in event_types
    assert "worktree.writer_transferred" in event_types


@pytest.mark.asyncio
async def test_reviewer_fix_successor_submission_retry_is_idempotent(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """A crash/retry replay of the identical successor submission never
    re-advances the lease a second time: the ordinary submission dedup
    (``_resolve_duplicate``) short-circuits before the wake/lease advance
    is even attempted again."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-23", SHA_A, pr_number=33)
    emitted = await flow.emitter.emit("demo", "ENG-23", verification=(("t", "ok"),))
    original_id = emitted.event.event_id
    successor_id = _write_reviewer_fix_successor(
        flow,
        issue_id="ENG-23",
        branch=branch,
        original_id=original_id,
        submitted_sha=SHA_A,
        final_sha=SHA_B,
    )
    leases = WorktreeLeases(flow.database, flow.events)
    flow.reviews.lease_transfer = leases
    # INFRA-312 (Sol correction ddee37b7): the confined root a stranded
    # lease's reviewer-fix mapping proof reads the immutable successor
    # manifest from -- ``ProductionShapedFlow`` builds ``ReviewService``
    # without it, so it is wired here exactly like ``lease_transfer``.
    flow.reviews.manifest_root = flow.manifest_root
    lease_id = _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-23", branch=branch, sha=SHA_A,
        turns=flow.turns, observed_head=SHA_B,
    )

    document = flow.verdict(SHA_B, branch, 33, defect=True)
    first = await flow.turns.submit_review(
        "demo", **_submission(successor_id, "ENG-23", SHA_B, document)
    )
    assert first.kind == "corrections_required", first
    after_first = leases.get(lease_id)
    assert after_first.writer_role == "builder"
    assert after_first.submitted_candidate_sha == SHA_B

    second = await flow.turns.submit_review(
        "demo", **_submission(successor_id, "ENG-23", SHA_B, document)
    )

    assert second.kind == first.kind
    assert leases.get(lease_id) == after_first
    assert (
        flow.database.scalar(
            "SELECT count(*) FROM events "
            "WHERE event_type = 'worktree.submitted_candidate_advanced'"
        )
        == 1
    )
    assert (
        flow.database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'wake_delivery.advanced'"
        )
        == 1
    )


@pytest.mark.asyncio
async def test_reviewer_fix_successor_approval_clears_the_coupled_lease(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """An APPROVED verdict against a reviewer-fix successor also advances
    the coupled lease during the wake rewrite, then the ordinary proven
    merge clears it entirely (INFRA-249's at-merge return semantics)."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-24", SHA_A, pr_number=34)
    emitted = await flow.emitter.emit("demo", "ENG-24", verification=(("t", "ok"),))
    original_id = emitted.event.event_id
    successor_id = _write_reviewer_fix_successor(
        flow,
        issue_id="ENG-24",
        branch=branch,
        original_id=original_id,
        submitted_sha=SHA_A,
        final_sha=SHA_B,
    )
    # Re-mock github/git for the final SHA_B head -- the approval crosses
    # the merge boundary and must discover/merge the pull at SHA_B.
    flow.stage("ENG-24", SHA_B, pr_number=34)

    leases = WorktreeLeases(flow.database, flow.events)
    flow.reviews.lease_transfer = leases
    # INFRA-312 (Sol correction ddee37b7): the confined root a stranded
    # lease's reviewer-fix mapping proof reads the immutable successor
    # manifest from -- ``ProductionShapedFlow`` builds ``ReviewService``
    # without it, so it is wired here exactly like ``lease_transfer``.
    flow.reviews.manifest_root = flow.manifest_root
    # INFRA-249: at-merge return semantics; CI custody is covered in
    # test_reviews.py.
    flow.reviews.ci_policy = lambda _project: "none"
    lease_id = _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-24", branch=branch, sha=SHA_A,
        turns=flow.turns, observed_head=SHA_B,
    )

    document = flow.verdict(SHA_B, branch, 34, defect=False)
    outcome = await flow.turns.submit_review(
        "demo", **_submission(successor_id, "ENG-24", SHA_B, document)
    )

    assert outcome.kind == "merged", outcome
    final = leases.get(lease_id)
    assert final.writer_role == "builder"
    assert final.submitted_candidate_sha is None
    event_types = _lease_events(flow, lease_id)
    assert "worktree.submitted_candidate_advanced" in event_types
    assert "worktree.writer_transferred" in event_types
    advanced_payload = json.loads(
        flow.database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'wake_delivery.advanced'"
        ).fetchone()["payload_json"]
    )
    assert advanced_payload["lease_id"] == lease_id
    assert advanced_payload["lease_submitted_candidate_sha"] == SHA_B


@pytest.mark.asyncio
async def test_reviewer_fix_successor_refuses_a_recorded_fix_branch_mismatch(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """C04 (Sol correction ddee37b7): the recorded ``reviewer_fixes.branch``
    must equal the proven successor manifest branch -- a row naming a
    DIFFERENT branch than its own manifest proves nothing, even though
    every other field (event, submitted/final sha, issue) is exactly
    right, and the wake/lease/journal are left byte-for-byte unchanged."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-25", SHA_A, pr_number=35)
    emitted = await flow.emitter.emit("demo", "ENG-25", verification=(("t", "ok"),))
    original_id = emitted.event.event_id
    successor_id = _write_reviewer_fix_successor(
        flow,
        issue_id="ENG-25",
        branch=branch,
        original_id=original_id,
        submitted_sha=SHA_A,
        final_sha=SHA_B,
        fix_branch="feature/foreign-branch",
    )
    leases = WorktreeLeases(flow.database, flow.events)
    flow.reviews.lease_transfer = leases
    flow.reviews.manifest_root = flow.manifest_root
    lease_id = _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-25", branch=branch, sha=SHA_A,
        turns=flow.turns, observed_head=SHA_B,
    )
    wakes_before = _dump_table(flow, "wake_deliveries")
    leases_before = _dump_table(flow, "worktree_leases")

    document = flow.verdict(SHA_B, branch, 35, defect=True)
    with pytest.raises(SubmissionRejected, match="does not match the outstanding"):
        await flow.turns.submit_review(
            "demo", **_submission(successor_id, "ENG-25", SHA_B, document)
        )

    assert _dump_table(flow, "wake_deliveries") == wakes_before
    assert _dump_table(flow, "worktree_leases") == leases_before
    assert leases.get(lease_id).submitted_candidate_sha == SHA_A


@pytest.mark.asyncio
async def test_reviewer_fix_successor_refuses_an_original_wake_branch_mismatch(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """C04 (Sol correction ddee37b7): the ORIGINAL outstanding wake's own
    recorded branch -- read BEFORE the rewrite -- must equal the proven
    successor branch too. A row corrupted (or left, pre-INFRA-312) with a
    different branch proves nothing."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-26", SHA_A, pr_number=36)
    emitted = await flow.emitter.emit("demo", "ENG-26", verification=(("t", "ok"),))
    original_id = emitted.event.event_id
    successor_id = _write_reviewer_fix_successor(
        flow,
        issue_id="ENG-26",
        branch=branch,
        original_id=original_id,
        submitted_sha=SHA_A,
        final_sha=SHA_B,
    )
    # Corrupt the ORIGINAL outstanding wake's own recorded branch.
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE wake_deliveries SET branch = ? WHERE event_id = ?",
            ("feature/foreign-branch", original_id),
        )
    leases = WorktreeLeases(flow.database, flow.events)
    flow.reviews.lease_transfer = leases
    flow.reviews.manifest_root = flow.manifest_root
    lease_id = _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-26", branch=branch, sha=SHA_A,
        turns=flow.turns, observed_head=SHA_B,
    )
    wakes_before = _dump_table(flow, "wake_deliveries")
    leases_before = _dump_table(flow, "worktree_leases")

    document = flow.verdict(SHA_B, branch, 36, defect=True)
    with pytest.raises(SubmissionRejected, match="does not match the outstanding"):
        await flow.turns.submit_review(
            "demo", **_submission(successor_id, "ENG-26", SHA_B, document)
        )

    assert _dump_table(flow, "wake_deliveries") == wakes_before
    assert _dump_table(flow, "worktree_leases") == leases_before
    assert leases.get(lease_id).submitted_candidate_sha == SHA_A


@pytest.mark.asyncio
async def test_reviewer_fix_successor_refuses_a_competing_foreign_branch_lease(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """C04 (Sol correction ddee37b7): the issue's ONE live lease is
    resolved by project+issue ALONE first -- a second live lease on a
    foreign branch must never be silently ignored in favor of whichever
    lease happens to match the proven branch. Two live leases refuses
    the WHOLE advance, wake rewrite included."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-27", SHA_A, pr_number=37)
    emitted = await flow.emitter.emit("demo", "ENG-27", verification=(("t", "ok"),))
    original_id = emitted.event.event_id
    successor_id = _write_reviewer_fix_successor(
        flow,
        issue_id="ENG-27",
        branch=branch,
        original_id=original_id,
        submitted_sha=SHA_A,
        final_sha=SHA_B,
    )
    leases = WorktreeLeases(flow.database, flow.events)
    flow.reviews.lease_transfer = leases
    flow.reviews.manifest_root = flow.manifest_root
    lease_id = _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-27", branch=branch, sha=SHA_A,
        turns=flow.turns, observed_head=SHA_B,
    )
    # A SECOND live lease for the SAME issue, on a foreign branch -- the
    # exact-one-live-lease resolution must refuse rather than silently
    # pick the branch-matching lease above.
    foreign_path = tmp_path / "lane-eng-27-foreign"
    foreign_path.mkdir()
    leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id="ENG-27",
            repo_path=str(tmp_path / "repo"),
            path=str(foreign_path),
            branch="feature/foreign-branch",
            remote="origin",
        )
    )
    wakes_before = _dump_table(flow, "wake_deliveries")
    leases_before = _dump_table(flow, "worktree_leases")

    document = flow.verdict(SHA_B, branch, 37, defect=True)
    with pytest.raises(SubmissionRejected, match="does not match the outstanding"):
        await flow.turns.submit_review(
            "demo", **_submission(successor_id, "ENG-27", SHA_B, document)
        )

    assert _dump_table(flow, "wake_deliveries") == wakes_before
    assert _dump_table(flow, "worktree_leases") == leases_before
    assert leases.get(lease_id).submitted_candidate_sha == SHA_A


@pytest.mark.asyncio
async def test_issue_scoped_retry_transitions_a_legacy_delivered_wake_without_verdict(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-223 / INFRA-228 (2026-09-03): a wake delivered before the
    # stalled-wake logic existed whose turn ended without a verdict still
    # reads 'delivered'; the explicit issue-scoped retry moves exactly that
    # row through the stalled path and re-delivers it once. A second retry
    # of the same issue is a no-op, and no verdict is ever inferred.
    await flow.merger.ensure_thread("demo")
    flow.stage("ENG-12", SHA_A, pr_number=17)
    emitted = await flow.emitter.emit("demo", "ENG-12", verification=(("t", "ok"),))
    event_id = emitted.event.event_id
    assert _wake_states(flow)[event_id] == "delivered"
    # Sol correction 617d7bd0: while the exact thread still reports a
    # running turn, the retry proves nothing and touches nothing.
    flow.rpc.respond("thread/read", flow.thread_read("", status="running"))
    assert await flow.turns.retry_stalled_wakes_for_issue("demo", "ENG-12") == ()
    assert _wake_states(flow)[event_id] == "delivered"
    assert flow.database.scalar(
        "SELECT count(*) FROM events WHERE event_type = 'merger.turn_stalled'"
    ) == 0

    flow.rpc.respond("thread/read", flow.thread_read("", status="idle"))
    results = await flow.turns.retry_stalled_wakes_for_issue("demo", "ENG-12")

    assert [(r.event_id, r.retried) for r in results] == [(event_id, True)]
    stalled_events = flow.database.execute(
        "SELECT count(*) FROM events WHERE event_type = 'merger.turn_stalled' "
        "AND correlation_id = ?",
        (event_id,),
    ).fetchone()[0]
    assert stalled_events == 1
    assert _wake_states(flow)[event_id] in ("delivered", "pending")
    assert flow.database.scalar("SELECT count(*) FROM submitted_verdicts") == 0

    # The started turn is now running on the exact thread: no re-retry.
    flow.rpc.respond("thread/read", flow.thread_read("", status="running"))
    assert await flow.turns.retry_stalled_wakes_for_issue("demo", "ENG-12") == ()


@pytest.mark.asyncio
async def test_issue_scoped_retry_never_transitions_a_wake_with_a_submission(
    flow: ProductionShapedFlow,
) -> None:
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-13", SHA_A, pr_number=18)
    emitted = await flow.emitter.emit("demo", "ENG-13", verification=(("t", "ok"),))
    event_id = emitted.event.event_id
    _persist_submitted_row(
        flow, event_id, "ENG-13", SHA_A, flow.verdict(SHA_A, branch, 18, defect=True)
    )

    assert await flow.turns.retry_stalled_wakes_for_issue("demo", "ENG-13") == ()
    assert _wake_states(flow)[event_id] == "delivered"


@pytest.mark.asyncio
async def test_issue_scoped_retry_loads_a_not_loaded_thread_before_proving_idle(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-223 generation-129 recurrence: the operator's retry runs in a
    # fresh App Server process that reports the pinned task notLoaded.
    # The exact persisted thread is loaded through ensure_thread (a
    # thread/resume, never a turn) and its idle status re-read; only then
    # is the legacy wake recovered once.
    await flow.merger.ensure_thread("demo")
    flow.stage("ENG-14", SHA_A, pr_number=19)
    emitted = await flow.emitter.emit("demo", "ENG-14", verification=(("t", "ok"),))
    event_id = emitted.event.event_id
    flow.rpc.respond_sequence(
        "thread/read",
        [
            flow.thread_read("", status="notLoaded"),
            flow.thread_read("", status="notLoaded"),
            flow.thread_read("", status="idle"),
            flow.thread_read("", status="idle"),
        ],
    )

    turns_before = flow.rpc.methods.count("turn/start")
    results = await flow.turns.retry_stalled_wakes_for_issue("demo", "ENG-14")

    assert [(r.event_id, r.retried) for r in results] == [(event_id, True)]
    assert "thread/resume" in flow.rpc.methods
    assert flow.rpc.methods.count("turn/start") == turns_before
    flow.rpc.respond("thread/read", flow.thread_read("", status="running"))
    assert await flow.turns.retry_stalled_wakes_for_issue("demo", "ENG-14") == ()


@pytest.mark.asyncio
async def test_retry_keeps_the_wake_actionable_until_the_queued_turn_starts(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-223 generation-132 start-proof blocker, INFRA-303 Gap 2
    # correction: queue persistence is not turn start, and -- under Gap
    # 2 -- not even proof the input reached the downstream queue at
    # all. A reconciliation that finds the input still queued but never
    # started still owes the bounded start before it can ever be marked
    # delivered (mirrors ``deliver_ci_repair``'s own precedent: a
    # queue-only hit is never proof of a started turn). When that start
    # cannot prove itself, the claim is released, the receipt is KEPT,
    # and the wake never reached ``'delivered'`` in the first place --
    # so the CAS back to ``'stalled'`` (a delivered-but-unstarted-only
    # concept) never applies either; the row is exactly where a fresh
    # claim failure always leaves it, ``'pending'``, actionable through
    # the pending-wake recovery surface instead.
    await flow.merger.ensure_thread("demo")
    flow.stage("ENG-15", SHA_A, pr_number=20)
    emitted = await flow.emitter.emit("demo", "ENG-15", verification=(("t", "ok"),))
    event_id = emitted.event.event_id
    await flow.turns.on_notification(
        RpcNotification(
            method="turn/completed",
            params={"threadId": "thr_legacy", "turnId": "turn-1"},
        )
    )
    assert _wake_states(flow)[event_id] == "stalled"

    flow.queue_head_missing = True
    failed = await flow.turns.retry_stalled_wakes_for_issue("demo", "ENG-15")

    # Sol C05 (correction 1ac287d8): the still-live receipt from the
    # earlier successful delivery makes this retry reconcile first -- a
    # complete-but-empty scan (the queue head missing, no turn item
    # either) is "not yet visible", never authoritative refusal, so the
    # reason is the reconcile's own pending reason.
    assert [(r.retried, r.delivered, r.reason) for r in failed] == [
        (True, False, "admission_pending")
    ]
    assert _wake_states(flow)[event_id] == "pending"
    assert flow.database.scalar(
        "SELECT count(*) FROM events WHERE event_type = 'merger.turn_start_failed' "
        "AND correlation_id = ?",
        (event_id,),
    ) == 0
    assert flow.database.scalar("SELECT count(*) FROM submitted_verdicts") == 0

    # The row is 'pending' but already bound (thread_id/generation set
    # by its earlier successful delivery), so neither
    # ``redeliver_pending_wakes_for_issue`` nor
    # ``redeliver_pending_wake_event`` selects it (both require an
    # UNbound pending row) -- the general boundary recovery surface
    # (``recover_outstanding`` -> ``release_next_candidate``), exactly
    # as ``MergerSession.startup`` runs it, is what picks it back up.
    flow.queue_head_missing = False
    boundary_outcomes = await flow.turns.recover_outstanding(("demo",))

    assert boundary_outcomes == ()
    assert _wake_states(flow)[event_id] == "delivered"
    assert "thread/queue/start" in [m for m, _ in flow.queue_rpc.requests]
    assert await flow.turns.retry_stalled_wakes_for_issue("demo", "ENG-15") == ()


@pytest.mark.asyncio
async def test_issue_scoped_retry_recovers_a_pre_fix_false_success(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-223 generation-133 carry-forward (INFRA-228): a wake left
    # 'delivered' by a pre-fix retry that reported success without a
    # start carries a merger.turn_retry_requested marker. That marker
    # alone is not proof of an effective turn: with the exact thread idle
    # and no submission, the same issue-scoped retry recovers it once;
    # while the thread is running it is left untouched.
    await flow.merger.ensure_thread("demo")
    flow.stage("ENG-16", SHA_A, pr_number=21)
    emitted = await flow.emitter.emit("demo", "ENG-16", verification=(("t", "ok"),))
    event_id = emitted.event.event_id
    with flow.database.transaction() as connection:
        flow.events.append(
            connection,
            EventInput(
                event_type="merger.turn_retry_requested",
                aggregate_type="wake_delivery",
                aggregate_id=f"wake:demo:{event_id}",
                correlation_id=event_id,
                actor="merger_turns",
                payload={"issue_id": "ENG-16", "project_key": "demo"},
            ),
        )
    assert _wake_states(flow)[event_id] == "delivered"

    flow.rpc.respond("thread/read", flow.thread_read("", status="running"))
    assert await flow.turns.retry_stalled_wakes_for_issue("demo", "ENG-16") == ()
    assert _wake_states(flow)[event_id] == "delivered"

    flow.rpc.respond("thread/read", flow.thread_read("", status="idle"))
    results = await flow.turns.retry_stalled_wakes_for_issue("demo", "ENG-16")

    assert [(r.event_id, r.retried, r.delivered) for r in results] == [
        (event_id, True, True)
    ]
    assert flow.database.scalar("SELECT count(*) FROM submitted_verdicts") == 0


@pytest.mark.asyncio
async def test_retry_refuses_before_starting_a_turn_without_a_desktop_owned_endpoint(
    flow: ProductionShapedFlow,
) -> None:
    # Sol correction 9112146a: without a live desktop-owned control
    # endpoint the ownership-sensitive retry refuses BEFORE any CAS or
    # delivery, names the exact missing adapter, and never selects the
    # interrupting stdio launch. The stalled wake stays exactly as it is.
    from hermes_orchestrator.codex_rpc import MISSING_OWNER_ADAPTER

    await flow.merger.ensure_thread("demo")
    flow.stage("ENG-17", SHA_A, pr_number=22)
    emitted = await flow.emitter.emit("demo", "ENG-17", verification=(("t", "ok"),))
    event_id = emitted.event.event_id
    await flow.turns.on_notification(
        RpcNotification(
            method="turn/completed",
            params={"threadId": "thr_legacy", "turnId": "turn-1"},
        )
    )
    assert _wake_states(flow)[event_id] == "stalled"
    queued_before = len(flow.processes.messages())
    flow.delivery._rpc_factory = None
    assert flow.delivery.owner_endpoint_available is False

    results = await flow.turns.retry_stalled_wakes_for_issue("demo", "ENG-17")

    assert [(r.retried, r.delivered, r.reason) for r in results] == [
        (False, False, f"blocked: {MISSING_OWNER_ADAPTER}")
    ]
    assert _wake_states(flow)[event_id] == "stalled"
    assert len(flow.processes.messages()) == queued_before
    assert flow.database.scalar(
        "SELECT count(*) FROM events WHERE event_type = 'merger.turn_retry_requested' "
        "AND correlation_id = ?",
        (event_id,),
    ) == 0


@pytest.mark.asyncio
async def test_owner_path_proves_legacy_eligibility_without_any_app_server(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-223 (operator direction 2026-09-03): with the desktop owner
    # adapter present, a legacy delivered wake is recovered when a desktop
    # window owns the thread -- proven over the IPC socket -- and the turn
    # is started by that owner; no thread/read or thread/resume happens.
    from hermes_orchestrator.codex_desktop_ipc import OwnerStartOutcome, ThreadActivity

    class _Owner:
        def __init__(self, owner: str | None, active: bool | None = False) -> None:
            self.owner = owner
            self.active = active
            self.starts: list[tuple[str, str]] = []

        async def thread_activity(self, thread_id: str) -> ThreadActivity:
            return ThreadActivity(owner_client_id=self.owner, active=self.active)

        async def discover_owner(self, thread_id: str) -> str | None:
            return self.owner

        async def start(self, thread_id: str, message: str, *, cwd: str | None = None):
            self.starts.append((thread_id, message))
            return OwnerStartOutcome(True, self.owner, "owner_started")

    await flow.merger.ensure_thread("demo")
    flow.stage("ENG-18", SHA_A, pr_number=23)
    emitted = await flow.emitter.emit("demo", "ENG-18", verification=(("t", "ok"),))
    event_id = emitted.event.event_id
    assert _wake_states(flow)[event_id] == "delivered"
    reads_before = flow.rpc.methods.count("thread/read")
    queue_starts_before = [m for m, _ in flow.queue_rpc.requests].count(
        "thread/queue/start"
    )

    flow.delivery._owner_start = _Owner(owner=None)
    assert await flow.turns.retry_stalled_wakes_for_issue("demo", "ENG-18") == ()
    assert _wake_states(flow)[event_id] == "delivered"
    # Sol 32f98837: the exact owned turn is ACTIVE -> untouched, no start.
    running = _Owner(owner="window-1", active=True)
    flow.delivery._owner_start = running
    assert await flow.turns.retry_stalled_wakes_for_issue("demo", "ENG-18") == ()
    assert running.starts == []
    assert _wake_states(flow)[event_id] == "delivered"
    # No authoritative snapshot -> fail closed, no start.
    unknown = _Owner(owner="window-1", active=None)
    flow.delivery._owner_start = unknown
    assert await flow.turns.retry_stalled_wakes_for_issue("demo", "ENG-18") == ()
    assert unknown.starts == []

    owner = _Owner(owner="window-1", active=False)
    flow.delivery._owner_start = owner
    results = await flow.turns.retry_stalled_wakes_for_issue("demo", "ENG-18")

    # INFRA-303 Gap 2: the legacy eligibility gate above (owner present,
    # proven idle) is unchanged -- but once the wake is CAS'd to
    # 'stalled' and handed back to ``self._delivery``, the durable
    # dispatch receipt from the ORIGINAL queue-path delivery still names
    # this exact thread/generation/input, and the downstream queue still
    # proves it landed -- so it reconciles from that receipt instead of
    # a fresh owner-start, exactly as any other still-valid receipt
    # would. ``owner.start`` is therefore never called at all; the
    # invariant this test exists to prove -- no thread/read, no
    # thread/resume, no second App-Server-owned turn -- holds even more
    # strongly than before.
    assert [(r.retried, r.delivered, r.reason) for r in results] == [
        (True, True, "reconciled_admitted")
    ]
    assert owner.starts == []
    assert flow.rpc.methods.count("thread/read") == reads_before
    # A queue-receipt reconciliation is never, on its own, proof a turn
    # started (mirrors ``deliver_ci_repair``'s own precedent) -- the
    # bounded ``thread/queue/start`` runs once more here, exactly as it
    # would for any other still-queued-but-unstarted candidate.
    assert [m for m, _ in flow.queue_rpc.requests].count(
        "thread/queue/start"
    ) == queue_starts_before + 1
    assert _wake_states(flow)[event_id] == "delivered"
    # Idempotent: the wake is delivered again -> no stalled row left to retry.
    owner.active = True
    assert await flow.turns.retry_stalled_wakes_for_issue("demo", "ENG-18") == ()
    assert owner.starts == []


@pytest.mark.asyncio
async def test_legacy_wake_owner_probe_never_falls_through_to_ensure_thread(
    flow: ProductionShapedFlow,
) -> None:
    """INFRA-187 audit, site (2): ``_legacy_unsubmitted_wake_for_issue``'s
    non-owner fallback -- ``thread_status == 'notLoaded'`` ->
    ``ensure_thread`` -- is reachable ONLY when the delivery adapter
    exposes neither a callable ``thread_activity`` nor a callable
    ``discover_owner`` (both checked, and both absent, before that
    branch is ever reached). When the adapter DOES expose
    ``thread_activity``, that branch -- and the standalone
    ``ensure_thread``/``thread/resume`` it would otherwise call -- must
    never even be consulted, no matter what a standalone
    ``thread/read`` would report. This regression proves it by stubbing
    a standalone read that reports the desktop-owned thread
    ``notLoaded`` (the split-transport shape ``ensure_thread``'s
    fallback exists to recover from) and confirming it is never touched.
    """

    await flow.merger.ensure_thread("demo")
    flow.stage("ENG-30", SHA_A, pr_number=40)
    emitted = await flow.emitter.emit("demo", "ENG-30", verification=(("t", "ok"),))
    event_id = emitted.event.event_id
    assert _wake_states(flow)[event_id] == "delivered"

    # If the owner-probe branch ever fell through to the standalone
    # fallback, THIS is what it would see: a desktop-owned thread
    # answering notLoaded, exactly the live re-poisoning shape.
    flow.rpc.respond("thread/read", flow.thread_read("", status="notLoaded"))
    reads_before = flow.rpc.methods.count("thread/read")

    flow.delivery._owner_start = _IdleOwnerProbe()

    results = await flow.turns.retry_stalled_wakes_for_issue("demo", "ENG-30")

    assert [(r.event_id, r.retried, r.delivered) for r in results] == [
        (event_id, True, True)
    ]
    # No standalone thread/read or thread/resume was ever attempted --
    # the owner-routed snapshot was the sole authority consulted.
    assert flow.rpc.methods.count("thread/read") == reads_before
    assert "thread/resume" not in flow.rpc.methods


# --- INFRA-222: sol -> fable worktree-lease writer return on rework --------


def _register_and_hand_over_to_sol(
    leases: WorktreeLeases,
    *,
    tmp_path: Path,
    issue_id: str,
    branch: str,
    sha: str,
    turns: Any | None = None,
    reviews: Any | None = None,
    observed_head: str | None = None,
) -> str:
    """Simulate the INFRA-222 fable -> sol hand-over (tested in
    ``test_emission.py``) so these tests can start from a sol-owned
    lease without wiring the emitter's own ``lease_transfer`` port.

    INFRA-312 (Sol correction ddee37b7): ``turns``/``reviews``, when
    supplied, get a fake ``observe_head`` wired for this exact lane
    path -- these tests use a lane directory that is deliberately NOT a
    real git worktree (real-HEAD observation over an actual repo is
    proven separately, in ``tests/test_worktrees.py``), so a controlled
    double stands in for "the real worktree really is at this sha",
    exactly as the pre-INFRA-312 code implicitly assumed. Defaults to
    ``sha`` (the hand-over's own observed head) when ``observed_head``
    is not given.
    """

    lane_path = tmp_path / f"lane-{issue_id.lower()}"
    lane_path.mkdir()
    lease = leases.register(
        WorktreeLeaseInput(
            project_key="demo",
            issue_id=issue_id,
            repo_path=str(tmp_path / "repo"),
            path=str(lane_path),
            branch=branch,
            remote="origin",
        )
    )
    if turns is not None or reviews is not None:
        head = observed_head if observed_head is not None else sha
        path_str = str(lane_path)

        def _observe(
            path: Path, _path_str: str = path_str, _head: str = head
        ) -> str | None:
            return _head if str(path) == _path_str else None

        if turns is not None:
            turns.observe_head = _observe
        if reviews is not None:
            reviews.observe_head = _observe
    leases.transfer_writer(
        lease.lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref="thr_legacy:1",
        observed_head=sha,
        tree_clean=True,
        submitted_candidate_sha=sha,
    )
    return lease.lease_id


@pytest.mark.asyncio
async def test_accept_returns_the_writer_and_clears_the_merged_candidate(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """A proven merge cannot leave the issue worktree owned by Sol."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))

    leases = WorktreeLeases(flow.database, flow.events)
    flow.reviews.lease_transfer = leases
    # INFRA-312 (Sol correction ddee37b7): the confined root a stranded
    # lease's reviewer-fix mapping proof reads the immutable successor
    # manifest from -- ``ProductionShapedFlow`` builds ``ReviewService``
    # without it, so it is wired here exactly like ``lease_transfer``.
    flow.reviews.manifest_root = flow.manifest_root
    # INFRA-249: at-merge return semantics; CI custody is covered in test_reviews.
    flow.reviews.ci_policy = lambda _project: "none"
    lease_id = _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-9", branch=branch, sha=SHA_A
    )

    outcome = await flow.submit(
        "ENG-9",
        emitted.event.event_id,
        SHA_A,
        flow.verdict(SHA_A, branch, 14),
    )

    assert outcome.kind == "merged", outcome
    updated = leases.get(lease_id)
    assert updated.writer_role == "builder"
    assert updated.writer_generation == 3
    assert updated.submitted_candidate_sha is None


@pytest.mark.asyncio
async def test_resume_repairs_merged_lease_left_with_sol(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Startup repair returns a lease stranded by an older runtime."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))

    leases = WorktreeLeases(flow.database, flow.events)
    # INFRA-249: at-merge return semantics; CI custody is covered in test_reviews.
    flow.reviews.ci_policy = lambda _project: "none"
    lease_id = _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-9", branch=branch, sha=SHA_A
    )
    outcome = await flow.submit(
        "ENG-9",
        emitted.event.event_id,
        SHA_A,
        flow.verdict(SHA_A, branch, 14),
    )
    assert outcome.kind == "merged", outcome
    assert leases.get(lease_id).writer_role == "reviewer"

    flow.reviews.lease_transfer = leases
    # INFRA-312 (Sol correction ddee37b7): the confined root a stranded
    # lease's reviewer-fix mapping proof reads the immutable successor
    # manifest from -- ``ProductionShapedFlow`` builds ``ReviewService``
    # without it, so it is wired here exactly like ``lease_transfer``.
    flow.reviews.manifest_root = flow.manifest_root
    repaired = await flow.reviews.reconcile_merged_leases("demo")

    assert repaired == ("ENG-9",)
    updated = leases.get(lease_id)
    assert updated.writer_role == "builder"
    assert updated.submitted_candidate_sha is None
    assert await flow.reviews.reconcile_merged_leases("demo") == ()


@pytest.mark.asyncio
async def test_merge_projection_rolls_back_if_writer_return_fails(
    flow: ProductionShapedFlow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Queue completion cannot commit while Sol still owns the lease."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    leases = WorktreeLeases(flow.database, flow.events)
    flow.reviews.lease_transfer = leases
    # INFRA-312 (Sol correction ddee37b7): the confined root a stranded
    # lease's reviewer-fix mapping proof reads the immutable successor
    # manifest from -- ``ProductionShapedFlow`` builds ``ReviewService``
    # without it, so it is wired here exactly like ``lease_transfer``.
    flow.reviews.manifest_root = flow.manifest_root
    # INFRA-249: at-merge return semantics; CI custody is covered in test_reviews.
    flow.reviews.ci_policy = lambda _project: "none"
    lease_id = _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-9", branch=branch, sha=SHA_A
    )

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("simulated writer CAS failure")

    monkeypatch.setattr(leases, "transfer_writer_in", refuse)
    outcome = await flow.submit(
        "ENG-9",
        emitted.event.event_id,
        SHA_A,
        flow.verdict(SHA_A, branch, 14),
    )

    assert outcome.kind == "merged", outcome
    assert flow.queue.get("ENG-9").state is IssueState.REVIEW
    assert leases.get(lease_id).writer_role == "reviewer"


# --- INFRA-222 reopen: the review-service-owned writer return ------------


def _reviews_with_lease_transfer(
    flow: ProductionShapedFlow, leases: WorktreeLeases
) -> ReviewService:
    """A second ``ReviewService`` over the SAME flow collaborators,
    differing only in carrying the INFRA-222 reopen ``lease_transfer``
    port -- ``ProductionShapedFlow.reviews`` (built outside this
    module's edit boundary) never wires it, so the existing INFRA-222
    tests above keep exercising the turn-service-only best-effort
    return, unchanged.
    """

    return ReviewService(
        database=flow.database,
        events=flow.events,
        projects=flow.projects,
        queue=flow.queue,
        github=flow.github,
        merge=IntegrationMerge(
            projects=flow.projects, github=flow.github, git=flow.git
        ),
        window=flow.window,
        linear=flow.linear,
        qa=flow.qa,
        lead=flow.outbox,
        settlements=flow.settlements,
        now=lambda: NOW,
        lease_transfer=leases,
        # INFRA-312 (Sol correction ddee37b7): the confined root a
        # stranded lease's reviewer-fix mapping proof reads the
        # immutable successor manifest from.
        manifest_root=flow.manifest_root,
    )


def _turns_with_reviews(
    flow: ProductionShapedFlow,
    reviews: ReviewService,
) -> MergerTurnService:
    """A ``MergerTurnService`` over the SAME flow collaborators, bound to
    ``reviews`` instead of ``flow.reviews``.

    INFRA-222 reopen: ``MergerTurnService`` carries no lease-transfer
    port of its own at all any more -- ``ReviewService`` (``reviews``
    here) is the single writer-return owner, wired via its own
    ``lease_transfer`` (see ``_reviews_with_lease_transfer``).
    """

    return MergerTurnService(
        database=flow.database,
        projects=flow.projects,
        merger=flow.merger,
        admission=flow.admission,
        reviews=reviews,
        reports=CodexThreadReports(flow.rpc),
        github=flow.github,
        lead=flow.outbox,
        window=flow.window,
        manifest_root=flow.manifest_root,
        now=lambda: NOW,
        delivery=flow.delivery,
    )


def _writer_transferred_events(flow: ProductionShapedFlow) -> list[dict[str, Any]]:
    rows = flow.database.execute(
        "SELECT sequence, payload_json FROM events "
        "WHERE event_type = 'worktree.writer_transferred' ORDER BY sequence"
    ).fetchall()
    return [
        {"sequence": row["sequence"], **json.loads(row["payload_json"])}
        for row in rows
    ]


@pytest.mark.asyncio
async def test_corrections_required_returns_the_lease_writer_before_the_correction_is_published_and_fable_can_resubmit(  # noqa: E501
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))

    leases = WorktreeLeases(flow.database, flow.events)
    lease_id = _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-9", branch=branch, sha=SHA_A
    )

    reviews = _reviews_with_lease_transfer(flow, leases)
    # ``MergerTurnService`` carries no lease port of its own at all:
    # this proves the review-service path alone -- inside its own
    # ``record_verdict_in`` call on the settlement's single transaction
    # -- performs the writer return.
    turns = _turns_with_reviews(flow, reviews)

    outcome = await flow.submit(
        "ENG-9",
        emitted.event.event_id,
        SHA_A,
        flow.verdict(SHA_A, branch, 14, defect=True),
        turns=turns,
    )

    assert outcome.kind == "corrections_required", outcome
    updated = leases.get(lease_id)
    assert updated.writer_role == "builder"
    assert updated.writer_ref is None
    assert updated.writer_generation == 3
    # The unchanged-return rule: the candidate sha is untouched by rework.
    assert updated.submitted_candidate_sha == SHA_A

    returns = [
        event
        for event in _writer_transferred_events(flow)
        if event["from_writer_role"] == "reviewer"
        and event["to_writer_role"] == "builder"
    ]
    assert len(returns) == 1
    transfer_sequence = returns[0]["sequence"]

    # ``review.corrections`` is journaled in the SAME transaction as the
    # writer return -- both commit together, strictly before the lead
    # notification (``lead_correction.queued``), which only runs after
    # that transaction has committed.
    corrections_sequence = flow.database.execute(
        "SELECT sequence FROM events WHERE event_type = 'review.corrections'"
    ).fetchone()["sequence"]
    lead_sequence = flow.database.execute(
        "SELECT sequence FROM events WHERE event_type = 'lead_correction.queued'"
    ).fetchone()["sequence"]
    assert transfer_sequence < lead_sequence
    assert corrections_sequence < lead_sequence

    reviews_row = flow.database.execute(
        "SELECT event_id FROM reviews WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()
    assert reviews_row is not None

    # This is exactly the CAS candidate-ready's resubmission performs --
    # fable can hand the lease back over to sol for a fresh candidate.
    leases.transfer_writer(
        lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref="thr_legacy:1",
        observed_head=SHA_B,
        tree_clean=True,
        submitted_candidate_sha=SHA_B,
    )
    resubmitted = leases.get(lease_id)
    assert resubmitted.writer_role == "reviewer"
    assert resubmitted.submitted_candidate_sha == SHA_B
    assert resubmitted.writer_generation == 4


@pytest.mark.asyncio
async def test_rework_settlement_rolls_back_when_the_lease_return_is_refused(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Sol scope update: a refused lease return rolls back the WHOLE
    rework settlement -- no review row, no correction event, no lead
    delivery, and the durable submission/wake stay retryable -- rather
    than journaling a refusal and letting the verdict through.
    """

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))

    leases = WorktreeLeases(flow.database, flow.events)
    # Registered and handed to sol at a DIFFERENT sha (SHA_B) than the
    # one this verdict reviews (SHA_A): the unchanged-return CAS then
    # refuses, since the observed HEAD (SHA_A) does not equal the sha
    # already recorded on the lease (SHA_B).
    lease_id = _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-9", branch=branch, sha=SHA_B
    )

    reviews = _reviews_with_lease_transfer(flow, leases)
    turns = _turns_with_reviews(flow, reviews)

    with pytest.raises(ReworkSettlementBlocked, match=lease_id):
        await flow.submit(
            "ENG-9",
            emitted.event.event_id,
            SHA_A,
            flow.verdict(SHA_A, branch, 14, defect=True),
            turns=turns,
        )

    # No review row, no correction event: the whole transaction rolled
    # back together with the refused writer return.
    assert (
        flow.database.execute(
            "SELECT event_id FROM reviews WHERE event_id = ?",
            (emitted.event.event_id,),
        ).fetchone()
        is None
    )
    assert (
        flow.database.execute(
            "SELECT 1 FROM events WHERE event_type = 'review.corrections'"
        ).fetchone()
        is None
    )
    # No correction ever reached the lead -- delivery runs only after a
    # commit that never happened.
    assert (
        flow.database.execute(
            "SELECT 1 FROM events WHERE event_type = 'lead_correction.queued'"
        ).fetchone()
        is None
    )
    # The durable submission stays 'submitted' -- retryable, not settled.
    row = flow.database.execute(
        "SELECT state FROM submitted_verdicts WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()
    assert row["state"] == "submitted"
    # The wake is still outstanding.
    outstanding = turns.outstanding_wake("demo")
    assert outstanding is not None
    assert outstanding[0].event_id == emitted.event.event_id
    # The lease's writer is unchanged by the refused attempt.
    assert leases.get(lease_id).writer_role == "reviewer"
    assert leases.get(lease_id).submitted_candidate_sha == SHA_B

    # Repair the lease -- fable takes it back at the recorded sha, then
    # hands it to sol again recording the sha this verdict actually
    # reviews -- and a later, identical submission then settles
    # normally: the outstanding wake and the retryable submission are
    # exactly what makes this resumable.
    leases.transfer_writer(
        lease_id,
        expected_writer_role="sol",
        expected_writer_ref=None,
        to_writer_role="fable",
        to_writer_ref=None,
        observed_head=SHA_B,
        tree_clean=True,
    )
    leases.transfer_writer(
        lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref="thr_legacy:1",
        observed_head=SHA_A,
        tree_clean=True,
        submitted_candidate_sha=SHA_A,
    )

    outcome = await flow.submit(
        "ENG-9",
        emitted.event.event_id,
        SHA_A,
        flow.verdict(SHA_A, branch, 14, defect=True),
        turns=turns,
    )

    assert outcome.kind == "corrections_required", outcome
    updated = leases.get(lease_id)
    assert updated.writer_role == "builder"
    assert updated.submitted_candidate_sha == SHA_A
    settled = flow.database.execute(
        "SELECT state FROM submitted_verdicts WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()
    assert settled["state"] == "settled"


# --- Sol correction (packet 1, Critical): replay reconstruction, and --
# --- recovery of a durable return-to-lead intent left pending by a ----
# --- crash between the atomic terminal commit and its post-commit -----
# --- callbacks. ---------------------------------------------------------


@pytest.mark.asyncio
async def test_recovery_reconstructs_the_canonical_correction_before_terminal_settlement(  # noqa: E501
    flow: ProductionShapedFlow,
) -> None:
    """Test (a): a pre-fix crash can leave an existing
    ``corrections_required`` reviews row durably committed with NO
    canonical ``lead_corrections`` row at all. ``record_verdict_in``'s
    replay branch -- the review already exists -- must prove or
    reconstruct that canonical row, from the verdict's own packets, on
    the SAME connection, before the caller's terminal settlement
    (``_settle_rework_in_one_transaction``'s submission/wake writes)
    ever commits; it must never settle again with ``correction=None``.
    """

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    channel = flow.merger.read_channel("demo")
    assert channel is not None

    snapshot = read_manifest_snapshot(
        emitted.manifest_path,
        root=flow.manifest_root,
        expected_digest=emitted.event.manifest_digest,
    )
    admitted = AdmittedCandidate(
        project_key="demo",
        manifest=snapshot.manifest,
        thread_id=channel.thread_id,
        generation=channel.generation,
    )
    binding = VerdictBinding(repository=REPOSITORY, branch=branch, reviewed_sha=SHA_A)
    verdict = parse_verdict(
        flow.verdict(SHA_A, branch, 14, defect=True), expected=binding
    ).with_pr_number(14)

    with flow.database.transaction() as connection:
        record, correction = flow.reviews.record_verdict_in(
            connection, admitted, "ENG-9", verdict
        )
    assert record.state == "corrections_required"
    assert correction is not None

    # Simulate the pre-fix crash: erase the canonical row the review's
    # own commit could have lost, leaving the review durably
    # corrections_required with nothing left to prove the correction
    # ever reached the lead.
    flow.database.execute(
        "DELETE FROM lead_corrections WHERE correction_id = ?",
        (correction.correction_id,),
    )
    flow.database.execute(
        "DELETE FROM events WHERE event_type = 'lead_correction.queued'"
    )
    assert (
        flow.database.execute(
            "SELECT 1 FROM lead_corrections WHERE issue_id = 'ENG-9'"
        ).fetchone()
        is None
    )

    # Recovery: replay ``record_verdict_in`` for the SAME already-
    # recorded review, exactly as ``_settle_rework_in_one_transaction``
    # does on a resumed or duplicate settlement.
    with flow.database.transaction() as connection:
        replayed_record, replayed_correction = flow.reviews.record_verdict_in(
            connection, admitted, "ENG-9", verdict
        )

    assert replayed_record.review_id == record.review_id
    assert replayed_correction is not None
    rows = flow.database.execute(
        "SELECT correction_id FROM lead_corrections WHERE issue_id = 'ENG-9'"
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["correction_id"] == replayed_correction.correction_id


@pytest.mark.asyncio
async def test_crash_after_terminal_commit_is_recovered_on_startup_and_duplicate_retry(
    flow: ProductionShapedFlow,
) -> None:
    """Test (b): ``_settle_rework_in_one_transaction`` commits the
    review, correction, submission, and wake atomically, then runs
    ``return_corrections_to_lead`` (the queue transition and the
    journaled Linear intent) AFTER that commit. A crash there leaves
    the issue stuck wherever it was, with the terminal result already
    durably settled and no outstanding wake left to replay it. An
    identical resubmission -- resolved as a duplicate of the
    already-settled row -- must still converge the issue back to
    Fable, with exactly one durable correction and one notification.
    """

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    document = flow.verdict(SHA_A, branch, 14, defect=True)
    submission = _submission(emitted.event.event_id, "ENG-9", SHA_A, document)

    notifications: list[Any] = []
    flow.outbox.subscribe(lambda correction: notifications.append(correction))

    calls = {"count": 0}
    original = flow.reviews.return_corrections_to_lead

    async def crash_once(record: Any) -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("simulated crash after the atomic commit")
        await original(record)

    flow.reviews.return_corrections_to_lead = crash_once  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="simulated crash"):
        await flow.turns.submit_review("demo", **submission)

    # The atomic commit already landed: settlement is terminal and the
    # correction is durably delivered, but the crash struck before the
    # queue transition/Linear intent ran, so the issue never returned.
    assert _submitted_rows(flow) == [(emitted.event.event_id, "settled", document)]
    assert len(flow.outbox.pending("demo")) == 1
    assert len(notifications) == 1
    assert flow.queue.get("ENG-9").state != IssueState.IN_DEVELOPMENT

    flow.reviews.return_corrections_to_lead = original  # type: ignore[method-assign]

    # Recovery via an identical duplicate resubmission.
    outcome = await flow.turns.submit_review("demo", **submission)

    assert outcome.kind == "corrections_required"
    assert flow.queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    assert len(flow.outbox.pending("demo")) == 1
    assert len(notifications) == 1


@pytest.mark.asyncio
async def test_failure_before_durable_return_intent_keeps_submission_and_wake_retryable(
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test (c): a failure before the durable ``review.return_pending``
    intent even commits must roll back the WHOLE atomic rework
    settlement -- review, correction, and events included -- exactly
    like any other mid-transaction failure, leaving the submission
    ``'submitted'`` and the wake outstanding for a corrected retry, with
    no partial, unnotified correction left stranded.
    """

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    document = flow.verdict(SHA_A, branch, 14, defect=True)
    submission = _submission(emitted.event.event_id, "ENG-9", SHA_A, document)

    notifications: list[Any] = []
    flow.outbox.subscribe(lambda correction: notifications.append(correction))

    original_append = flow.events.append

    def failing_append(connection: Any, event: EventInput) -> Any:
        if event.event_type == "review.return_pending":
            raise RuntimeError("simulated failure before the durable return intent")
        return original_append(connection, event)

    monkeypatch.setattr(flow.events, "append", failing_append)

    with pytest.raises(RuntimeError, match="simulated failure"):
        await flow.turns.submit_review("demo", **submission)

    # Nothing committed: the whole atomic settlement rolled back.
    assert _submitted_rows(flow) == [(emitted.event.event_id, "submitted", document)]
    assert _review_count(flow) == 0
    assert flow.outbox.pending("demo") == ()
    assert notifications == []
    outstanding = flow.turns.outstanding_wake("demo")
    assert outstanding is not None
    assert outstanding[0].event_id == emitted.event.event_id

    monkeypatch.setattr(flow.events, "append", original_append)
    outcome = await flow.turns.submit_review("demo", **submission)
    assert outcome.kind == "corrections_required"


def _admitted_and_verdict(
    flow: ProductionShapedFlow,
    *,
    issue_id: str,
    branch: str,
    sha: str,
    pr_number: int,
    emitted: Any,
) -> tuple[AdmittedCandidate, Any]:
    """Build the ``AdmittedCandidate``/``ReviewVerdict`` pair a genuine
    corrections_required verdict for ``emitted`` would carry -- the exact
    inputs :meth:`ReviewService.record_verdict_in` needs, built the same
    way ``test_recovery_reconstructs_the_canonical_correction_before_``
    ``terminal_settlement`` builds them, factored out for reuse by the
    legacy-recovery tests below.
    """

    channel = flow.merger.read_channel("demo")
    assert channel is not None
    snapshot = read_manifest_snapshot(
        emitted.manifest_path,
        root=flow.manifest_root,
        expected_digest=emitted.event.manifest_digest,
    )
    admitted = AdmittedCandidate(
        project_key="demo",
        manifest=snapshot.manifest,
        thread_id=channel.thread_id,
        generation=channel.generation,
    )
    binding = VerdictBinding(repository=REPOSITORY, branch=branch, reviewed_sha=sha)
    # INFRA-217: a corrections_required verdict carries no pr_number at
    # all -- ``submit_review`` never calls ``.with_pr_number`` for one,
    # since PR discovery only runs for an approval. Leaving it unset here
    # (rather than the ``.with_pr_number(pr_number)`` test (a) uses for
    # its own direct, never-resubmitted replay) keeps this verdict
    # identical to the one a genuine ``submit_review`` call for the SAME
    # document will parse, so the existing-review branch's candidate-
    # identity check (pr_number included) matches.
    verdict = parse_verdict(
        flow.verdict(sha, branch, pr_number, defect=True), expected=binding
    )
    return admitted, verdict


@pytest.mark.asyncio
async def test_legacy_review_without_correction_or_return_intent_is_recovered_exactly_once(  # noqa: E501
    flow: ProductionShapedFlow,
) -> None:
    """Sol correction (packet 1): a TRUE pre-fix legacy row -- a durably
    committed ``corrections_required`` review with NEITHER a canonical
    ``lead_corrections`` row NOR a ``review.return_pending`` event -- must
    still be recovered exactly once. The existing-review branch of
    ``record_verdict_in`` must prove/reconstruct the correction AND
    idempotently ensure the return-pending intent on the SAME
    transaction as the terminal settlement, so a crash between that
    commit and the post-commit ``return_corrections_to_lead`` call still
    leaves the owed return discoverable by startup recovery and by an
    identical duplicate submission.
    """

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    admitted, verdict = _admitted_and_verdict(
        flow, issue_id="ENG-9", branch=branch, sha=SHA_A, pr_number=14, emitted=emitted
    )
    document = flow.verdict(SHA_A, branch, 14, defect=True)

    # Seed a TRUE legacy corrections_required review: created through the
    # same fresh-branch path production uses, then stripped back to the
    # exact pre-fix state Sol's evidence describes. The direct
    # ``record_verdict_in`` call below never touches ``submitted_verdicts``
    # or ``wake_deliveries`` at all, so the wake this review is bound to
    # stays outstanding -- exactly the state a genuinely pre-fix daemon
    # would have left behind.
    with flow.database.transaction() as connection:
        seeded_record, seeded_correction = flow.reviews.record_verdict_in(
            connection, admitted, "ENG-9", verdict
        )
    assert seeded_record.state == "corrections_required"
    assert seeded_correction is not None

    flow.database.execute(
        "DELETE FROM lead_corrections WHERE correction_id = ?",
        (seeded_correction.correction_id,),
    )
    flow.database.execute(
        "DELETE FROM events WHERE event_type IN "
        "('lead_correction.queued', 'review.return_pending')"
    )
    assert (
        flow.database.execute(
            "SELECT 1 FROM lead_corrections WHERE issue_id = 'ENG-9'"
        ).fetchone()
        is None
    )
    assert (
        flow.database.execute(
            "SELECT 1 FROM events WHERE event_type = 'review.return_pending'"
        ).fetchone()
        is None
    )

    submission = _submission(emitted.event.event_id, "ENG-9", SHA_A, document)

    notifications: list[Any] = []
    flow.outbox.subscribe(lambda correction: notifications.append(correction))

    calls = {"count": 0}
    original = flow.reviews.return_corrections_to_lead

    async def crash_once(record: Any) -> None:
        calls["count"] += 1
        if calls["count"] == 1:
            raise RuntimeError("simulated crash after the atomic commit")
        await original(record)

    flow.reviews.return_corrections_to_lead = crash_once  # type: ignore[method-assign]

    # A genuine Sol submission for this SAME event now drives the rework
    # settlement's EXISTING-review branch, exactly as a resumed pre-fix
    # daemon would.
    with pytest.raises(RuntimeError, match="simulated crash"):
        await flow.turns.submit_review("demo", **submission)

    # The terminal commit landed: the existing-review branch proved/
    # reconstructed the canonical correction AND ensured the deterministic
    # return-pending intent, in the SAME transaction as the settled
    # submission -- before the post-commit callback crashed.
    assert _submitted_rows(flow) == [(emitted.event.event_id, "settled", document)]
    assert (
        flow.database.execute(
            "SELECT count(*) FROM lead_corrections WHERE issue_id = 'ENG-9'"
        ).fetchone()[0]
        == 1
    )
    assert (
        flow.database.execute(
            "SELECT count(*) FROM events WHERE event_type = 'review.return_pending' "
            "AND aggregate_id = ?",
            (seeded_record.review_id,),
        ).fetchone()[0]
        == 1
    )
    assert flow.queue.get("ENG-9").state != IssueState.IN_DEVELOPMENT
    # ``notify`` runs unconditionally right after the terminal commit,
    # strictly before the crashed post-commit return -- so it already
    # fired once here, exactly like the pre-existing crash-recovery test.
    assert len(notifications) == 1

    flow.reviews.return_corrections_to_lead = original  # type: ignore[method-assign]

    # Startup/intake-boundary recovery discovers and replays the owed
    # return exactly once.
    await flow.reviews.resume_settlements("demo")

    assert flow.queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    assert len(notifications) == 1
    assert (
        flow.database.execute(
            "SELECT count(*) FROM events WHERE event_type = 'review.returned' "
            "AND aggregate_id = ?",
            (seeded_record.review_id,),
        ).fetchone()[0]
        == 1
    )
    assert (
        flow.database.execute(
            "SELECT count(*) FROM lead_corrections WHERE issue_id = 'ENG-9'"
        ).fetchone()[0]
        == 1
    )

    # An identical duplicate submission converges on the SAME outcome,
    # with no second marker and no second notification.
    outcome = await flow.turns.submit_review("demo", **submission)
    assert outcome.kind == "corrections_required"
    assert len(notifications) == 1
    assert (
        flow.database.execute(
            "SELECT count(*) FROM events WHERE event_type = 'review.returned' "
            "AND aggregate_id = ?",
            (seeded_record.review_id,),
        ).fetchone()[0]
        == 1
    )


@pytest.mark.asyncio
async def test_concurrent_pending_return_reconcilers_converge_on_one_marker(
    flow: ProductionShapedFlow, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sol correction (packet 2): the ``review.returned`` marker's
    existence check and its append now run inside ONE immediate
    transaction, and the append is additionally guarded so a duplicate
    insert of the exact deterministic id is treated as success. Two
    concurrent pending-return reconcilers for the SAME review -- the
    daemon, the CLI, and duplicate-submission recovery can all call
    ``return_corrections_to_lead`` for the identical review -- must
    converge on exactly one completion marker with no
    ``events.event_id`` uniqueness failure ever propagating.
    """

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    admitted, verdict = _admitted_and_verdict(
        flow, issue_id="ENG-9", branch=branch, sha=SHA_A, pr_number=14, emitted=emitted
    )

    # Seed one pending-return review directly: a fresh corrections_required
    # review carrying its ``review.return_pending`` intent, with
    # ``return_corrections_to_lead`` never yet called for it -- exactly
    # the durable state a crashed rework settlement leaves behind.
    with flow.database.transaction() as connection:
        record1, correction1 = flow.reviews.record_verdict_in(
            connection, admitted, "ENG-9", verdict
        )
    assert record1.state == "corrections_required"
    assert correction1 is not None

    # Force a genuine interleave: the first call's append for the
    # deterministic ``review.returned`` marker lands a SEPARATE,
    # already-committed insert of the identical id first (as a second,
    # truly concurrent reconciler would), so the first call's own append
    # collides on the exact id it just checked was absent.
    original_append = flow.events.append
    collided = {"done": False}

    def racing_append(connection: Any, event: EventInput) -> Any:
        if event.event_type == "review.returned" and not collided["done"]:
            collided["done"] = True
            # Simulate a truly concurrent reconciler's insert landing
            # first, on this SAME connection immediately before this
            # call's own append -- reproducing exactly the deterministic-
            # id collision two genuinely concurrent connections could
            # produce, without nesting a second transaction on the one
            # connection this harness shares.
            connection.execute(
                "INSERT INTO events(event_id, occurred_at, event_type, "
                "aggregate_type, aggregate_id, correlation_id, actor, "
                "payload_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    event.event_id,
                    event.occurred_at,
                    event.event_type,
                    event.aggregate_type,
                    event.aggregate_id,
                    event.correlation_id,
                    event.actor,
                    json.dumps(event.payload, sort_keys=True, separators=(",", ":")),
                ),
            )
        return original_append(connection, event)

    monkeypatch.setattr(flow.events, "append", racing_append)

    results = await asyncio.gather(
        flow.reviews.return_corrections_to_lead(record1),
        flow.reviews.return_corrections_to_lead(record1),
        return_exceptions=True,
    )
    assert results == [None, None], results

    monkeypatch.setattr(flow.events, "append", original_append)

    assert (
        flow.database.execute(
            "SELECT count(*) FROM events WHERE event_type = 'review.returned' "
            "AND aggregate_id = ?",
            (record1.review_id,),
        ).fetchone()[0]
        == 1
    )
    assert flow.queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT

    # A second, DISTINCT pending review is still discovered and returned
    # by ``reconcile_pending_returns`` after the first is already marked
    # -- the loop does not stop, or skip later reviews, once it converges
    # on an already-completed or already-returned one.
    branch2 = flow.stage("ENG-10", SHA_B, pr_number=15)
    emitted2 = await flow.emitter.emit("demo", "ENG-10", verification=(("t", "ok"),))
    admitted2, verdict2 = _admitted_and_verdict(
        flow,
        issue_id="ENG-10",
        branch=branch2,
        sha=SHA_B,
        pr_number=15,
        emitted=emitted2,
    )
    with flow.database.transaction() as connection:
        record2, correction2 = flow.reviews.record_verdict_in(
            connection, admitted2, "ENG-10", verdict2
        )
    assert record2.state == "corrections_required"
    assert correction2 is not None

    replayed = await flow.reviews.reconcile_pending_returns("demo")

    assert replayed == 1
    assert flow.queue.get("ENG-10").state == IssueState.IN_DEVELOPMENT
    assert (
        flow.database.execute(
            "SELECT count(*) FROM events WHERE event_type = 'review.returned' "
            "AND aggregate_id = ?",
            (record2.review_id,),
        ).fetchone()[0]
        == 1
    )
    # The first review's marker is untouched -- exactly one, still.
    assert (
        flow.database.execute(
            "SELECT count(*) FROM events WHERE event_type = 'review.returned' "
            "AND aggregate_id = ?",
            (record1.review_id,),
        ).fetchone()[0]
        == 1
    )


def _reviews_over_a_second_connection(flow: ProductionShapedFlow) -> ReviewService:
    """A second, independent ``ReviewService`` over its OWN ``Database``
    connection to the SAME sqlite file -- process-shaped, not the single
    connection ``flow.reviews`` shares with the rest of the harness.
    Every collaborator that reads or writes durable state is rebuilt
    against this connection, so a caller genuinely races a second
    writer exactly as a second daemon/CLI process reconciling the same
    pending review would. Fakes with no durable state of their own
    (``flow.github``, ``flow.git``, ``flow.linear``) are shared, since
    they hold no sqlite connection to race over.
    """

    database = Database.open(flow.root / "state.db")
    events = EventStore(database)
    queue = QueueService(database, events, set(flow.projects), now=lambda: NOW)
    qa = QaRouter(database=database, events=events)
    settlements = MergeSettlements(database, events, now=lambda: NOW)
    outbox = LeadCorrectionOutbox(
        database=database,
        events=events,
        project_for_issue=lambda issue_id: queue.get(issue_id).project_key,
    )
    reviews = ReviewService(
        database=database,
        events=events,
        projects=flow.projects,
        queue=queue,
        github=flow.github,
        merge=IntegrationMerge(
            projects=flow.projects, github=flow.github, git=flow.git
        ),
        window=flow.window,
        linear=flow.linear,
        qa=qa,
        lead=outbox,
        settlements=settlements,
        now=lambda: NOW,
    )
    reviews.database = database  # type: ignore[attr-defined]
    return reviews


@pytest.mark.asyncio
async def test_stale_pending_return_reconciler_cannot_move_an_advanced_issue_backward(
    flow: ProductionShapedFlow,
) -> None:
    """Sol correction (packet 3): the marker check, the conditional queue
    write, and the marker append now all run inside ONE ``BEGIN
    IMMEDIATE`` transaction on ``return_corrections_to_lead``'s own
    connection. Before this fix, a second reconciler over a genuinely
    SEPARATE connection -- not this module's single shared connection --
    executed the unconditional queue transition BEFORE ever checking
    the marker; if newer work had advanced the issue since the first
    reconciler's return, that stale second caller would revert it
    straight back to ``In Development``. Two independent
    ``ReviewService`` instances, each over its own ``Database.open()``
    connection to the SAME sqlite file, reproduce that shape exactly.
    """

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    admitted, verdict = _admitted_and_verdict(
        flow, issue_id="ENG-9", branch=branch, sha=SHA_A, pr_number=14, emitted=emitted
    )
    with flow.database.transaction() as connection:
        record1, correction1 = flow.reviews.record_verdict_in(
            connection, admitted, "ENG-9", verdict
        )
    assert record1.state == "corrections_required"
    assert correction1 is not None

    # INFRA-361: the ordinary rework settlement
    # (``_settle_rework_in_one_transaction``) completes the candidate's
    # wake in the SAME transaction as the review row. This test drives
    # ``record_verdict_in`` directly, so it performs that identical
    # production write here -- otherwise the candidate stays in review
    # custody and the completion fence (correctly) refuses every Done
    # write below with zero writes.
    with flow.database.transaction() as connection:
        assert flow.merger.complete_delivered_wake_in(
            connection, "demo", emitted.event.event_id
        )

    reviews_b = _reviews_over_a_second_connection(flow)
    try:
        # Reconciler A (this module's own connection) runs the return to
        # completion first, exactly as a fresh recovery pass would.
        await flow.reviews.return_corrections_to_lead(record1)
        assert flow.queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
        assert (
            flow.database.execute(
                "SELECT count(*) FROM events WHERE event_type = 'review.returned' "
                "AND aggregate_id = ?",
                (record1.review_id,),
            ).fetchone()[0]
            == 1
        )

        # Newer work now advances the issue past anything this stale
        # review ever saw -- a fresh candidate for the same issue is
        # approved and merges all the way through to Done, over the
        # SAME connection A.
        flow.queue.transition(
            "ENG-9",
            IssueState.DONE,
            actor="codex_merger",
            reason="a fresh candidate merged while the stale correction sat pending",
        )
        assert flow.queue.get("ENG-9").state == IssueState.DONE

        # Reconciler B -- a separate connection/process holding the
        # SAME stale ``record1`` a concurrent recovery pass would have
        # queried before A ever committed -- now runs the identical
        # return.
        await reviews_b.return_corrections_to_lead(record1)

        # B must not have moved the issue backward at all: it observed
        # the marker A already committed, inside its own fenced
        # transaction, and performed no queue write whatsoever.
        assert flow.queue.get("ENG-9").state == IssueState.DONE
        assert (
            flow.database.execute(
                "SELECT count(*) FROM events WHERE event_type = 'review.returned' "
                "AND aggregate_id = ?",
                (record1.review_id,),
            ).fetchone()[0]
            == 1
        )
    finally:
        reviews_b.database.close()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_current_corrections_reopen_an_issue_previously_marked_done(
    flow: ProductionShapedFlow,
) -> None:
    """A current Sol correction is work, even if Linear already says Done.

    The review row, issue, project, and candidate SHA are the freshness
    fence.  The cosmetic parent state must not discard a current correction
    or require an operator to reopen the issue by hand.
    """

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    admitted, verdict = _admitted_and_verdict(
        flow, issue_id="ENG-9", branch=branch, sha=SHA_A, pr_number=14, emitted=emitted
    )
    with flow.database.transaction() as connection:
        record, correction = flow.reviews.record_verdict_in(
            connection, admitted, "ENG-9", verdict
        )
    assert record.state == "corrections_required"
    assert correction is not None

    # INFRA-361: the ordinary rework settlement
    # (``_settle_rework_in_one_transaction``) completes the candidate's
    # wake in the SAME transaction as the review row. This test drives
    # ``record_verdict_in`` directly, so it performs that identical
    # production write here -- otherwise the candidate stays in review
    # custody and the completion fence (correctly) refuses every Done
    # write below with zero writes.
    with flow.database.transaction() as connection:
        assert flow.merger.complete_delivered_wake_in(
            connection, "demo", emitted.event.event_id
        )

    flow.queue.transition(
        "ENG-9",
        IssueState.DONE,
        actor="operator",
        reason="parent issue was already marked complete",
    )

    await flow.reviews.return_corrections_to_lead(record)

    assert flow.queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    marker = flow.database.execute(
        "SELECT payload_json FROM events WHERE event_type = 'review.returned' "
        "AND aggregate_id = ?",
        (record.review_id,),
    ).fetchone()
    assert marker is not None
    assert json.loads(marker["payload_json"])["outcome"] == "returned"
    assert flow.database.execute(
        "SELECT 1 FROM external_effects WHERE effect_id = ?",
        (f"linear:ENG-9:corrections:{record.review_id}",),
    ).fetchone()


@pytest.mark.asyncio
async def test_pending_return_is_all_or_nothing_when_the_issue_is_operator_paused(
    flow: ProductionShapedFlow,
) -> None:
    """Sol correction (packet 3): when the conditional queue write is
    refused -- the issue is in an operator-owned hold that automation may
    not override -- the whole
    return is all-or-nothing: no queue mutation, no journaled Linear
    projection intent, but the ``review.returned`` marker is still
    recorded (payload ``outcome: superseded``) so this pending return is
    never retried forever.
    """

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    admitted, verdict = _admitted_and_verdict(
        flow, issue_id="ENG-9", branch=branch, sha=SHA_A, pr_number=14, emitted=emitted
    )
    with flow.database.transaction() as connection:
        record1, correction1 = flow.reviews.record_verdict_in(
            connection, admitted, "ENG-9", verdict
        )
    assert record1.state == "corrections_required"
    assert correction1 is not None

    # An operator pauses the issue before this pending return is driven.
    flow.queue.transition(
        "ENG-9",
        IssueState.PAUSED,
        actor="operator",
        reason="operator paused the issue before this correction returned",
    )
    events_before = int(flow.database.scalar("SELECT count(*) FROM events"))

    await flow.reviews.return_corrections_to_lead(record1)

    # No queue mutation at all: the issue remains on the operator hold.
    assert flow.queue.get("ENG-9").state == IssueState.PAUSED
    marker = flow.database.execute(
        "SELECT payload_json FROM events WHERE event_type = 'review.returned' "
        "AND aggregate_id = ?",
        (record1.review_id,),
    ).fetchone()
    assert marker is not None
    assert json.loads(marker["payload_json"])["outcome"] == "superseded"
    # Exactly ONE new event landed: this return's own marker, and
    # nothing else. No ``issue.transitioned`` for ENG-9 beyond the merge
    # above (this call added none), no external-effect journal row.
    #
    # INFRA-443 correction (MAJOR B): the publication-slot close is a
    # DIFFERENT durable obligation with its own marker, but it is gated
    # by the SAME operator hold (``ReviewService.
    # CORRECTIONS_RETURN_FROM_STATES``) -- so while the issue is paused
    # it writes nothing at all and makes no GitHub call. It is the
    # IRREVERSIBLE half of the settlement; a freeze that stopped the
    # queue write but not the close would be a decision nobody took.
    # The close stays owed on the verdict's own ``review.return_pending``
    # intent and a later pass re-drives it once the hold lifts.
    assert int(flow.database.scalar("SELECT count(*) FROM events")) == (
        events_before + 1
    )
    assert [
        row["event_type"]
        for row in flow.database.execute(
            "SELECT event_type FROM events WHERE aggregate_id = ? "
            "AND event_type IN ('review.returned', 'review.pr_closed') "
            "ORDER BY sequence",
            (record1.review_id,),
        ).fetchall()
    ] == ["review.returned"]
    assert (
        flow.database.execute(
            "SELECT 1 FROM external_effects WHERE effect_id = ?",
            (f"linear:ENG-9:corrections:{record1.review_id}",),
        ).fetchone()
        is None
    )

    # A second call to the identical pending return is a clean no-op --
    # the marker already exists, so it converges without re-attempting
    # (and re-refusing) anything.
    await flow.reviews.return_corrections_to_lead(record1)
    assert (
        flow.database.execute(
            "SELECT count(*) FROM events WHERE event_type = 'review.returned' "
            "AND aggregate_id = ?",
            (record1.review_id,),
        ).fetchone()[0]
        == 1
    )


@pytest.mark.asyncio
async def test_already_in_development_recovery_journals_the_projection_and_records_returned(  # noqa: E501
    flow: ProductionShapedFlow,
) -> None:
    """Sol correction (packet 1): ``_apply_transition`` used to report an
    already-at-target current state exactly like a genuine refusal --
    both surfaced as ``False`` through ``transition_if_in``. A recovery
    pass that finds the issue already ``In Development`` (an older
    process moved the queue row but died before journaling the Linear
    effect) must still be treated as ACCEPTED: it journals the pending
    correction projection and records the completion marker with
    outcome ``returned``, never ``superseded``.
    """

    flow.stage("ENG-9", SHA_A, pr_number=14)
    flow.queue.transition(
        "ENG-9", IssueState.IN_DEVELOPMENT, actor="worker", reason="dev started"
    )
    stamp = flow.clock.isoformat()
    flow.database.execute(
        "INSERT INTO reviews("
        "review_id, project_key, issue_id, event_id, repository, branch, "
        "pr_number, reviewed_sha, state, merge_sha, reason, "
        "projection_json, created_at, updated_at"
        ") VALUES (?, 'demo', 'ENG-9', 'evt-old', ?, 'feature/eng-9', "
        "0, ?, 'corrections_required', NULL, NULL, NULL, ?, ?)",
        ("review:demo:evt-old", REPOSITORY, SHA_A, stamp, stamp),
    )
    record1 = flow.reviews._get("review:demo:evt-old")
    effect_id = f"linear:ENG-9:corrections:{record1.review_id}"

    assert (
        flow.database.execute(
            "SELECT 1 FROM external_effects WHERE effect_id = ?", (effect_id,)
        ).fetchone()
        is None
    )
    assert (
        flow.database.execute(
            "SELECT 1 FROM events WHERE event_type = 'review.returned' "
            "AND aggregate_id = ?",
            (record1.review_id,),
        ).fetchone()
        is None
    )

    # The recovery pass: this is exactly what
    # ``reconcile_pending_returns`` drives for a crash-recovered row.
    await flow.reviews.return_corrections_to_lead(record1)

    # The issue is still (allowed no-op) In Development -- it was never
    # touched, but that must count as ACCEPTED, not refused.
    assert flow.queue.get("ENG-9").state == IssueState.IN_DEVELOPMENT
    assert (
        int(
            flow.database.scalar(
                "SELECT count(*) FROM external_effects WHERE effect_id = ? "
                "AND state = 'pending'",
                (effect_id,),
            )
        )
        == 1
    )
    marker = flow.database.execute(
        "SELECT payload_json FROM events WHERE event_type = 'review.returned' "
        "AND aggregate_id = ?",
        (record1.review_id,),
    ).fetchone()
    assert marker is not None
    assert json.loads(marker["payload_json"])["outcome"] == "returned"


@pytest.mark.asyncio
async def test_stale_return_for_a_superseded_review_leaves_the_newer_candidate_in_review(  # noqa: E501
    flow: ProductionShapedFlow,
) -> None:
    """Sol correction (packet 2): the queue-state fence alone authorizes
    off the shared ``Review`` label -- it never rechecks, INSIDE the
    same immediate transaction, that ``record.review_id`` is still THIS
    issue's current ``corrections_required`` review. A stale reconciler
    that snapshotted an old pending correction before a newer candidate
    superseded it and entered ``Review`` must not drag that newer
    candidate backward to ``In Development``.
    """

    flow.stage("ENG-9", SHA_A, pr_number=14)
    older = flow.clock.isoformat()
    newer = (flow.clock + timedelta(minutes=5)).isoformat()
    flow.database.execute(
        "INSERT INTO reviews("
        "review_id, project_key, issue_id, event_id, repository, branch, "
        "pr_number, reviewed_sha, state, merge_sha, reason, "
        "projection_json, created_at, updated_at"
        ") VALUES (?, 'demo', 'ENG-9', 'evt-old', ?, 'feature/eng-9', "
        "0, ?, 'corrections_required', NULL, NULL, NULL, ?, ?)",
        ("review:demo:evt-old", REPOSITORY, SHA_A, older, older),
    )
    # Snapshot the old pending return exactly as a reconciler that read
    # this row before the newer candidate ever landed would.
    record1 = flow.reviews._get("review:demo:evt-old")

    # A newer candidate for the SAME issue supersedes the old review
    # (the unconditional supersede an ordinary approval commits) and
    # enters Review.
    flow.database.execute(
        "UPDATE reviews SET state = 'superseded', updated_at = ? "
        "WHERE review_id = ?",
        (newer, "review:demo:evt-old"),
    )
    flow.database.execute(
        "INSERT INTO reviews("
        "review_id, project_key, issue_id, event_id, repository, branch, "
        "pr_number, reviewed_sha, state, merge_sha, reason, "
        "projection_json, created_at, updated_at"
        ") VALUES (?, 'demo', 'ENG-9', 'evt-new', ?, 'feature/eng-9', "
        "14, ?, 'approved', NULL, NULL, NULL, ?, ?)",
        ("review:demo:evt-new", REPOSITORY, SHA_B, newer, newer),
    )
    flow.queue.transition(
        "ENG-9", IssueState.REVIEW, actor="codex_merger", reason=f"approved {SHA_B}"
    )

    # The stale caller runs the OLD pending return over a genuinely
    # separate connection, exactly as a concurrent reconciler process
    # would.
    reviews_b = _reviews_over_a_second_connection(flow)
    try:
        await reviews_b.return_corrections_to_lead(record1)
    finally:
        reviews_b.database.close()  # type: ignore[attr-defined]

    # The newer candidate stays exactly where the approval put it.
    assert flow.queue.get("ENG-9").state == IssueState.REVIEW
    assert (
        flow.database.execute(
            "SELECT 1 FROM external_effects WHERE effect_id = ?",
            (f"linear:ENG-9:corrections:{record1.review_id}",),
        ).fetchone()
        is None
    )
    marker = flow.database.execute(
        "SELECT payload_json FROM events WHERE event_type = 'review.returned' "
        "AND aggregate_id = ?",
        (record1.review_id,),
    ).fetchone()
    assert marker is not None
    assert json.loads(marker["payload_json"])["outcome"] == "superseded"


def _assert_rework_never_settled(
    flow: ProductionShapedFlow,
    *,
    event_id: str,
    lease_id: str,
    original_generation: int,
    candidate_sha: str,
    notified: list[Any],
) -> None:
    """Every REWORK_REQUIRED boundary failure must roll back identically:
    no reviews row, no correction event, no ``lead_corrections`` row, the
    lease untouched at its original sol generation, the submission still
    ``'submitted'``, the wake not ``'completed'``, and nothing ever
    notified -- regardless of which internal step actually raised.
    """

    assert (
        flow.database.execute(
            "SELECT 1 FROM reviews WHERE event_id = ?", (event_id,)
        ).fetchone()
        is None
    )
    assert (
        flow.database.execute(
            "SELECT 1 FROM events WHERE event_type IN "
            "('review.corrections', 'lead_correction.queued')"
        ).fetchone()
        is None
    )
    assert flow.database.execute("SELECT 1 FROM lead_corrections").fetchone() is None
    lease_row = flow.database.execute(
        "SELECT writer_role, writer_generation, submitted_candidate_sha "
        "FROM worktree_leases WHERE lease_id = ?",
        (lease_id,),
    ).fetchone()
    assert lease_row["writer_role"] == "reviewer"
    assert lease_row["writer_generation"] == original_generation
    assert lease_row["submitted_candidate_sha"] == candidate_sha
    submission_row = flow.database.execute(
        "SELECT state FROM submitted_verdicts WHERE event_id = ?", (event_id,)
    ).fetchone()
    assert submission_row["state"] == "submitted"
    wake_row = flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = ?", (event_id,)
    ).fetchone()
    assert wake_row["state"] != "completed"
    assert notified == []


_REWORK_BOUNDARIES = (
    "review_insert",
    "lease_cas",
    "outbox_insert",
    "record_settled_in",
    "complete_admitted_wake_in",
)


def _inject_rework_boundary_failure(
    boundary: str,
    *,
    monkeypatch: pytest.MonkeyPatch,
    flow: ProductionShapedFlow,
    leases: WorktreeLeases,
    turns: MergerTurnService,
) -> None:
    """Make ``boundary`` raise, leaving every step before it untouched."""

    if boundary == "review_insert":
        # The very next durable write after the ``reviews`` row insert
        # is its own ``review.recorded`` event -- fail there, and
        # nothing else in this settlement's transaction ever runs.
        original_append = EventStore.append

        def failing_append(self: EventStore, connection: Any, event_input: Any) -> Any:
            if event_input.event_type == "review.recorded":
                raise RuntimeError("boundary: review insert")
            return original_append(self, connection, event_input)

        monkeypatch.setattr(EventStore, "append", failing_append)
    elif boundary == "lease_cas":
        def failing_transfer_writer_in(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("boundary: lease cas")

        monkeypatch.setattr(leases, "transfer_writer_in", failing_transfer_writer_in)
    elif boundary == "outbox_insert":
        def failing_deliver_in(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("boundary: outbox insert")

        monkeypatch.setattr(flow.outbox, "deliver_in", failing_deliver_in)
    elif boundary == "record_settled_in":
        def failing_record_settled_in(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("boundary: record settled")

        monkeypatch.setattr(turns, "_record_settled_in", failing_record_settled_in)
    elif boundary == "complete_admitted_wake_in":
        def failing_complete_admitted_wake_in(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("boundary: complete admitted wake")

        monkeypatch.setattr(
            flow.merger, "complete_admitted_wake_in", failing_complete_admitted_wake_in
        )
    else:  # pragma: no cover - guards against a typo in the parametrize list
        raise AssertionError(f"unknown boundary {boundary!r}")


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", _REWORK_BOUNDARIES)
async def test_rework_settlement_is_all_or_nothing_at_every_boundary(
    boundary: str,
    flow: ProductionShapedFlow,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sol correction: a failure injected at ANY REWORK_REQUIRED
    transaction boundary -- the review insert, the lease CAS, the outbox
    insert, ``_record_settled_in``, or ``complete_admitted_wake_in`` --
    must prove all-or-nothing review/submission/correction/lease/wake
    state, with no pre-commit notification. Every boundary produces the
    IDENTICAL observable rollback, because all five writes share one
    transaction: whichever step raises, none of the others survive.
    """

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))

    leases = WorktreeLeases(flow.database, flow.events)
    lease_id = _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-9", branch=branch, sha=SHA_A
    )
    original_generation = leases.get(lease_id).writer_generation
    assert original_generation == 2

    reviews = _reviews_with_lease_transfer(flow, leases)
    turns = _turns_with_reviews(flow, reviews)

    notified: list[Any] = []
    flow.outbox.subscribe(lambda correction: notified.append(correction))

    _inject_rework_boundary_failure(
        boundary, monkeypatch=monkeypatch, flow=flow, leases=leases, turns=turns
    )

    # ``lease_cas`` is wrapped into ``ReworkSettlementBlocked`` (a
    # ``ValueError``) by ``_return_writer_to_fable_in``; every other
    # boundary propagates the injected ``RuntimeError`` unchanged -- the
    # exact exception type is not the point, only that it propagates and
    # rolls the whole transaction back.
    with pytest.raises(Exception):  # noqa: B017 -- boundary-agnostic by design
        await flow.submit(
            "ENG-9",
            emitted.event.event_id,
            SHA_A,
            flow.verdict(SHA_A, branch, 14, defect=True),
            turns=turns,
        )

    _assert_rework_never_settled(
        flow,
        event_id=emitted.event.event_id,
        lease_id=lease_id,
        original_generation=original_generation,
        candidate_sha=SHA_A,
        notified=notified,
    )


@pytest.mark.asyncio
async def test_retry_after_rollback_settles_exactly_once_and_notifies_once(
    flow: ProductionShapedFlow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed first attempt rolls back completely (proven above); an
    identical resubmission of the SAME wake then settles it cleanly --
    exactly one reviews row, one ``lead_corrections`` row, one
    ``worktree.writer_transferred`` sol -> fable event, and exactly one
    outbox notification, never two.
    """

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))

    leases = WorktreeLeases(flow.database, flow.events)
    lease_id = _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-9", branch=branch, sha=SHA_A
    )

    reviews = _reviews_with_lease_transfer(flow, leases)
    turns = _turns_with_reviews(flow, reviews)

    notified: list[Any] = []
    flow.outbox.subscribe(lambda correction: notified.append(correction))

    calls = {"n": 0}
    original_complete_admitted_wake_in = turns._merger.complete_admitted_wake_in

    def flaky_complete_admitted_wake_in(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boundary: first attempt fails")
        return original_complete_admitted_wake_in(*args, **kwargs)

    monkeypatch.setattr(
        turns._merger, "complete_admitted_wake_in", flaky_complete_admitted_wake_in
    )

    verdict_json = flow.verdict(SHA_A, branch, 14, defect=True)

    with pytest.raises(RuntimeError, match="first attempt fails"):
        await flow.submit(
            "ENG-9", emitted.event.event_id, SHA_A, verdict_json, turns=turns
        )

    _assert_rework_never_settled(
        flow,
        event_id=emitted.event.event_id,
        lease_id=lease_id,
        original_generation=2,
        candidate_sha=SHA_A,
        notified=notified,
    )

    # The identical resubmission resumes settlement of the SAME wake and
    # settles it cleanly this time.
    outcome = await flow.submit(
        "ENG-9", emitted.event.event_id, SHA_A, verdict_json, turns=turns
    )

    assert outcome.kind == "corrections_required", outcome
    assert calls["n"] == 2

    review_rows = flow.database.execute(
        "SELECT review_id FROM reviews WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchall()
    assert len(review_rows) == 1

    correction_rows = flow.database.execute(
        "SELECT correction_id FROM lead_corrections"
    ).fetchall()
    assert len(correction_rows) == 1

    transferred = [
        event
        for event in _writer_transferred_events(flow)
        if event["from_writer_role"] == "reviewer"
        and event["to_writer_role"] == "builder"
    ]
    assert len(transferred) == 1

    updated = leases.get(lease_id)
    assert updated.writer_role == "builder"
    assert updated.submitted_candidate_sha == SHA_A

    assert len(notified) == 1
    assert notified[0].correction_id == correction_rows[0]["correction_id"]

    settled = flow.database.execute(
        "SELECT state FROM submitted_verdicts WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()
    assert settled["state"] == "settled"


@pytest.mark.asyncio
async def test_reconcile_rework_lease_returns_a_still_sol_owned_lease_exactly_once(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """OLD-2663: a rework settled before this fix (or with no lease port
    wired at the time) can strand the lease on sol forever. Sol's
    ``reconcile_rework_lease`` repairs exactly that already-settled case.
    """

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))

    leases = WorktreeLeases(flow.database, flow.events)
    lease_id = _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-9", branch=branch, sha=SHA_A
    )

    # Settle the corrections_required verdict through the ORDINARY
    # flow.reviews/flow.turns, with NO lease port wired anywhere -- the
    # pre-fix / unwired shape that leaves the lease stranded on sol.
    outcome = await flow.submit(
        "ENG-9",
        emitted.event.event_id,
        SHA_A,
        flow.verdict(SHA_A, branch, 14, defect=True),
    )
    assert outcome.kind == "corrections_required", outcome
    assert leases.get(lease_id).writer_role == "reviewer"

    # Wire the lease-transfer port onto the SAME reviews instance the
    # settlement above used, exactly as a live daemon would attach it
    # after the fact, then reconcile.
    flow.reviews.lease_transfer = leases
    # INFRA-312 (Sol correction ddee37b7): the confined root a stranded
    # lease's reviewer-fix mapping proof reads the immutable successor
    # manifest from -- ``ProductionShapedFlow`` builds ``ReviewService``
    # without it, so it is wired here exactly like ``lease_transfer``.
    flow.reviews.manifest_root = flow.manifest_root

    result = flow.reviews.reconcile_rework_lease("demo", "ENG-9")
    assert result["status"] == "returned"
    returned = leases.get(lease_id)
    assert returned.writer_role == "builder"
    assert returned.submitted_candidate_sha == SHA_A

    # A second call is a no-op.
    again = flow.reviews.reconcile_rework_lease("demo", "ENG-9")
    assert again == {"status": "already_returned"}
    assert leases.get(lease_id).writer_role == "builder"

    # Fable can hand the lease back to sol for a fresh candidate.
    leases.transfer_writer(
        lease_id,
        expected_writer_role="fable",
        expected_writer_ref=None,
        to_writer_role="sol",
        to_writer_ref="thr_legacy:1",
        observed_head=SHA_B,
        tree_clean=True,
        submitted_candidate_sha=SHA_B,
    )
    assert leases.get(lease_id).writer_role == "reviewer"


async def _stage_reviewer_fix_stranded_lease(
    flow: ProductionShapedFlow,
    tmp_path: Path,
    *,
    issue_id: str,
    pr_number: int,
) -> tuple[str, str, WorktreeLeases]:
    """Stage a lease stranded at the ORIGINAL submitted candidate by a
    reviewer-fix successor whose wake advance already landed, but whose
    COUPLED lease advance never ran (``lease_transfer`` deliberately
    unwired at settlement time -- the pre-INFRA-312 shape, or a runtime
    whose lease port is wired in only after the fact) -- so
    ``reconcile_rework_lease``'s reviewer-fix mapping branch is the ONLY
    path that can return it. Returns ``(lease_id, successor_event_id,
    leases)``, with ``flow.reviews.lease_transfer``/``manifest_root``
    already attached post-hoc, ready for ``reconcile_rework_lease``.
    """

    await flow.merger.ensure_thread("demo")
    branch = flow.stage(issue_id, SHA_A, pr_number=pr_number)
    emitted = await flow.emitter.emit("demo", issue_id, verification=(("t", "ok"),))
    original_id = emitted.event.event_id
    successor_id = _write_reviewer_fix_successor(
        flow,
        issue_id=issue_id,
        branch=branch,
        original_id=original_id,
        submitted_sha=SHA_A,
        final_sha=SHA_B,
    )
    leases = WorktreeLeases(flow.database, flow.events)
    lease_id = _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id=issue_id, branch=branch, sha=SHA_A,
        reviews=flow.reviews, observed_head=SHA_B,
    )

    document = flow.verdict(SHA_B, branch, pr_number, defect=True)
    outcome = await flow.turns.submit_review(
        "demo", **_submission(successor_id, issue_id, SHA_B, document)
    )
    assert outcome.kind == "corrections_required", outcome
    assert leases.get(lease_id).writer_role == "reviewer"
    assert leases.get(lease_id).submitted_candidate_sha == SHA_A

    # Attach the lease port after the fact, exactly as a live daemon
    # would once it is deployed/reconfigured.
    flow.reviews.lease_transfer = leases
    flow.reviews.manifest_root = flow.manifest_root
    return lease_id, successor_id, leases


@pytest.mark.asyncio
async def test_reconcile_rework_lease_reconciles_a_reviewer_fix_stranded_lease(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """The explicit reconciliation entry point (OLD-2663) must ALSO
    reconcile a lease stranded specifically by an unwired reviewer-fix
    coupled advance -- not just the simple already-at-the-reviewed-sha
    case ``test_reconcile_rework_lease_returns_a_still_sol_owned_lease_
    exactly_once`` covers."""

    lease_id, _successor_id, leases = await _stage_reviewer_fix_stranded_lease(
        flow, tmp_path, issue_id="ENG-23", pr_number=33
    )

    result = flow.reviews.reconcile_rework_lease("demo", "ENG-23")
    assert result["status"] == "returned"
    returned = leases.get(lease_id)
    assert returned.writer_role == "builder"
    assert returned.submitted_candidate_sha == SHA_B

    # A second call is a pure, zero-write no-op.
    again = flow.reviews.reconcile_rework_lease("demo", "ENG-23")
    assert again == {"status": "already_returned"}
    assert leases.get(lease_id).writer_role == "builder"


@pytest.mark.asyncio
async def test_reconcile_rework_lease_refuses_a_mismatched_wake_manifest_digest(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """C02 (Sol correction c0ffab87): ``reconcile_rework_lease``'s
    reviewer-fix mapping branch must ALSO validate against the
    successor wake's OWN registered ``manifest_digest`` -- not merely
    the ``reviewer_fixes`` row's recorded digest. Corrupting the
    already-advanced wake row's digest leaves the mapping unprovable:
    the lease stays stranded on sol, with zero rows changed."""

    lease_id, successor_id, leases = await _stage_reviewer_fix_stranded_lease(
        flow, tmp_path, issue_id="ENG-24", pr_number=34
    )
    leases_before = _dump_table(flow, "worktree_leases")

    with flow.database.transaction() as connection:
        cursor = connection.execute(
            "UPDATE wake_deliveries SET manifest_digest = ? "
            "WHERE project_key = 'demo' AND event_id = ?",
            ("0" * 64, successor_id),
        )
        assert cursor.rowcount == 1

    with pytest.raises(ValueError, match="is not sol-owned at the reviewed sha"):
        flow.reviews.reconcile_rework_lease("demo", "ENG-24")

    assert leases.get(lease_id).writer_role == "reviewer"
    assert leases.get(lease_id).submitted_candidate_sha == SHA_A
    assert _dump_table(flow, "worktree_leases") == leases_before


def _legacy_document_from_settled(document: dict[str, Any]) -> dict[str, Any]:
    """The exact pre-INFRA-217 shape a generation-2 runtime would have
    stored: the retired ``pr_number`` on the envelope AND on every
    packet, and none of the newer INFRA-200 ``label``/``reviewer_fix``
    markers this repo's OWN ``parse_verdict`` merges into a document it
    settles today -- the live incident's document carries exactly
    verdict/repository/branch/pr_number/reviewed_sha/packets, nothing
    more, so only the current schema's own five envelope keys are kept
    before ``pr_number`` is stamped back on."""

    envelope = {
        key: document[key]
        for key in ("verdict", "repository", "branch", "reviewed_sha", "packets")
    }
    envelope["pr_number"] = 0
    envelope["packets"] = [
        {**packet, "pr_number": 0} for packet in envelope["packets"]
    ]
    return envelope


@pytest.mark.asyncio
async def test_recover_skewed_correction_verdict_repairs_a_pre_infra217_settlement(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """INFRA-267 lifecycle regression: a generation-2 Merger runtime still
    on the pre-INFRA-217 verdict schema durably settles a genuine
    ``corrections_required`` document -- a real ``reviews`` row and a
    real ``lead_corrections`` packet -- while the ACTIVE runtime's
    strict ``parse_verdict`` would reject that SAME immutable document's
    retired ``pr_number`` field and terminally record it as
    ``verdict_invalid``. ``recover_skewed_correction_verdict`` proves the
    document differs from the current schema by nothing but the retired
    field, repairs the immutable settlement record, converges the
    stranded ``wake_deliveries`` row, and hands the Sol-owned lease back
    exactly once -- all without a raw state edit or a second review.
    """

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))

    leases = WorktreeLeases(flow.database, flow.events)
    lease_id = _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id="ENG-9", branch=branch, sha=SHA_A
    )

    # Settle the corrections_required verdict through the ORDINARY
    # flow.reviews/flow.turns, with no lease port wired at settlement
    # time -- exactly the shape that strands the lease on sol -- so the
    # review row and the lead_corrections packet are both genuine,
    # produced by the real settlement path.
    outcome = await flow.submit(
        "ENG-9",
        emitted.event.event_id,
        SHA_A,
        flow.verdict(SHA_A, branch, 14, defect=True),
    )
    assert outcome.kind == "corrections_required", outcome
    assert leases.get(lease_id).writer_role == "reviewer"
    assert (
        flow.database.execute(
            "SELECT state FROM wake_deliveries WHERE event_id = ?",
            (emitted.event.event_id,),
        ).fetchone()["state"]
        == "completed"
    )

    # Simulate the generation-2 runtime's pre-INFRA-217 settlement: its
    # stored document still carries the retired ``pr_number`` (envelope
    # and packet alike), and the wake it settled was never completed
    # through the current atomic transaction (only the review and the
    # correction survived) -- so the wake is left stranded exactly as
    # the live incident describes.
    row = flow.database.execute(
        "SELECT verdict_json FROM submitted_verdicts WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()
    current_document = json.loads(row["verdict_json"])
    legacy_document = _legacy_document_from_settled(current_document)
    invalid_result = {
        "kind": "verdict_invalid",
        "reason": "verdict document field pr_number is invalid",
    }
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE submitted_verdicts SET verdict_json = ?, result_json = ? "
            "WHERE event_id = ?",
            (
                json.dumps(legacy_document),
                json.dumps(invalid_result),
                emitted.event.event_id,
            ),
        )
        connection.execute(
            "UPDATE wake_deliveries SET state = 'admitted' "
            "WHERE event_id = ?",
            (emitted.event.event_id,),
        )

    correction_before = flow.database.execute(
        "SELECT packets_json FROM lead_corrections WHERE issue_id = 'ENG-9'"
    ).fetchone()["packets_json"]

    # Wire the lease-transfer port onto the SAME reviews instance the
    # settlement above used, exactly as a live daemon would attach it
    # after the fact.
    flow.reviews.lease_transfer = leases
    # INFRA-312 (Sol correction ddee37b7): the confined root a stranded
    # lease's reviewer-fix mapping proof reads the immutable successor
    # manifest from -- ``ProductionShapedFlow`` builds ``ReviewService``
    # without it, so it is wired here exactly like ``lease_transfer``.
    flow.reviews.manifest_root = flow.manifest_root

    result = flow.reviews.recover_skewed_correction_verdict("demo", "ENG-9")

    assert result["status"] == "recovered"
    assert result["event_id"] == (
        f"event:submitted_verdict.skew_repaired:{emitted.event.event_id}"
    )
    assert result["lease"]["status"] == "returned"

    returned = leases.get(lease_id)
    assert returned.writer_role == "builder"
    assert returned.submitted_candidate_sha == SHA_A

    repaired = flow.database.execute(
        "SELECT state, result_json FROM submitted_verdicts WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()
    assert repaired["state"] == "settled"
    assert json.loads(repaired["result_json"]) == {
        "event_id": emitted.event.event_id,
        "issue_id": "ENG-9",
        "kind": "corrections_required",
        "merge_sha": None,
        "project_key": "demo",
        "reason": "correction packets returned to lead",
        "review_id": f"review:demo:{emitted.event.event_id}",
    }

    # lead_corrections is untouched -- no second review, no rewritten
    # correction, exactly the one already published.
    correction_after = flow.database.execute(
        "SELECT packets_json FROM lead_corrections WHERE issue_id = 'ENG-9'"
    ).fetchone()["packets_json"]
    assert correction_after == correction_before
    assert (
        flow.database.execute(
            "SELECT count(*) AS n FROM lead_corrections WHERE issue_id = 'ENG-9'"
        ).fetchone()["n"]
        == 1
    )

    skew_events = flow.database.execute(
        "SELECT count(*) AS n FROM events WHERE event_type = "
        "'submitted_verdict.skew_repaired'"
    ).fetchone()["n"]
    assert skew_events == 1

    wake_events = flow.database.execute(
        "SELECT count(*) AS n FROM events WHERE event_type = "
        "'wake_delivery.reconciled_complete' AND aggregate_id = ?",
        (f"wake:demo:{emitted.event.event_id}",),
    ).fetchone()["n"]
    assert wake_events == 1
    assert (
        flow.database.execute(
            "SELECT state FROM wake_deliveries WHERE event_id = ?",
            (emitted.event.event_id,),
        ).fetchone()["state"]
        == "completed"
    )

    transferred = [
        event
        for event in _writer_transferred_events(flow)
        if event["from_writer_role"] == "reviewer"
        and event["to_writer_role"] == "builder"
    ]
    assert len(transferred) == 1

    # A repeat call is a pure, zero-write no-op.
    again = flow.reviews.recover_skewed_correction_verdict("demo", "ENG-9")
    assert again == {"status": "already_recovered"}
    assert (
        flow.database.execute(
            "SELECT count(*) AS n FROM events WHERE event_type = "
            "'submitted_verdict.skew_repaired'"
        ).fetchone()["n"]
        == 1
    )
    assert leases.get(lease_id).writer_role == "builder"

    # Ordinary review semantics are unchanged: ``parse_verdict`` still
    # fails closed on a document carrying the retired ``pr_number``, and
    # ``reconcile_rework_lease`` still refuses once the lease is already
    # fable.
    with pytest.raises(VerdictError, match="pr_number is invalid"):
        parse_verdict(
            json.dumps(legacy_document),
            expected=VerdictBinding(
                repository=REPOSITORY, branch=branch, reviewed_sha=SHA_A
            ),
        )
    assert flow.reviews.reconcile_rework_lease("demo", "ENG-9") == {
        "status": "already_returned"
    }


# --- INFRA-249 Part B: approved-but-unmerged candidate rework -------------


@dataclass
class _ApprovedUnmergedFixture:
    """The live INFRA-249 failure shape, staged through real service calls."""

    reviews: ReviewService
    turns: MergerTurnService
    leases: WorktreeLeases
    lease_id: str
    review_id: str
    branch: str
    emitted: Any
    issue_id: str
    sha: str


def _reviews_and_turns_for_rework(
    flow: ProductionShapedFlow,
    leases: WorktreeLeases,
    *,
    merge_journal: MergeEffectJournal | None = None,
) -> tuple[ReviewService, MergerTurnService]:
    """The INFRA-222 lease-wired ``ReviewService``/``MergerTurnService``
    pair (see ``_reviews_with_lease_transfer``/``_turns_with_reviews``
    above), optionally ALSO wired with a real ``MergeEffectJournal`` over
    the same database -- needed only by the merge-journal refusal tests
    below, since ``ProductionShapedFlow.reviews`` never wires one.
    """

    reviews = ReviewService(
        database=flow.database,
        events=flow.events,
        projects=flow.projects,
        queue=flow.queue,
        github=flow.github,
        merge=IntegrationMerge(
            projects=flow.projects, github=flow.github, git=flow.git
        ),
        window=flow.window,
        linear=flow.linear,
        qa=flow.qa,
        lead=flow.outbox,
        settlements=flow.settlements,
        merge_journal=merge_journal,
        now=lambda: NOW,
        lease_transfer=leases,
        manifest_root=flow.manifest_root,
    )
    turns = _turns_with_reviews(flow, reviews)
    return reviews, turns


async def _stage_approved_unmerged(
    flow: ProductionShapedFlow,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    issue_id: str = "ENG-9",
    sha: str = SHA_A,
    pr_number: int = 14,
    merge_journal: MergeEffectJournal | None = None,
) -> _ApprovedUnmergedFixture:
    """The live INFRA-249 shape (Linear comment 2026-09-09), built from
    REAL service calls only, never a hand-inserted row standing in for
    what a real settlement would produce:

    - ``reviews.state = 'approved'``, ``merge_sha`` NULL -- an ordinary
      approval, persisted by the real ``record_verdict_in`` exactly as
      any other approval is;
    - ``merge_settlements`` stays ``'recorded'`` -- the exclusive merge
      claim is never even attempted on this candidate: ``submit_review``
      is driven through the real ``complete_review`` -> ``merge_approved``
      path, but ``MergeSettlements.claim`` is intercepted for EXACTLY
      the one call ``merge_approved`` makes, returning ``None`` -- the
      identical "held elsewhere" signal a genuine concurrent claimant
      produces -- so ``merge_approved`` itself, unmodified, returns its
      own ordinary ``'deferred'`` outcome without ever touching the
      settlement row;
    - ``submitted_verdicts`` settles ``'settled'`` with result kind
      ``'deferred'`` (``_record_settled`` records whatever
      ``complete_review`` returned, exactly as it does for any other
      submission);
    - ``wake_deliveries`` completes (``_settle_wake`` always marks the
      wake terminal once ``complete_review`` returns, merged or not);
    - the worktree lease is writer ``sol`` at ``sha`` (the INFRA-222
      fable -> sol hand-over, staged the same way the lease tests near
      the top of this module do -- an ordinary approval never touches
      the lease at all, so it stays exactly where staging left it).

    GitHub Checks failing on the PR at this exact head is the reviewer's
    OWN later judgement, expressed as a ``corrections_required``
    resubmission for the SAME event -- nothing about that judgement is
    modeled here; this fixture stops at the exact live "approved,
    settled, settlement recorded, unmerged" shape the comment describes.
    """

    await flow.merger.ensure_thread("demo")
    branch = flow.stage(issue_id, sha, pr_number=pr_number)
    emitted = await flow.emitter.emit(
        "demo", issue_id, verification=(("t", "ok"),)
    )

    leases = WorktreeLeases(flow.database, flow.events)
    lease_id = _register_and_hand_over_to_sol(
        leases, tmp_path=tmp_path, issue_id=issue_id, branch=branch, sha=sha
    )
    reviews, turns = _reviews_and_turns_for_rework(
        flow, leases, merge_journal=merge_journal
    )

    real_claim = flow.settlements.claim
    deferred = {"done": False}

    def _defer_first_claim(settlement_id: str) -> str | None:
        if not deferred["done"]:
            deferred["done"] = True
            return None
        return real_claim(settlement_id)

    monkeypatch.setattr(flow.settlements, "claim", _defer_first_claim)
    try:
        outcome = await turns.submit_review(
            "demo",
            issue_id=issue_id,
            event_id=emitted.event.event_id,
            candidate_sha=sha,
            reviewed_thread_id="thr_legacy",
            reviewed_generation=1,
            verdict_json=flow.verdict(sha, branch, pr_number),
        )
    finally:
        monkeypatch.setattr(flow.settlements, "claim", real_claim)
    assert outcome.kind == "deferred", outcome

    review_id = f"review:demo:{emitted.event.event_id}"
    review_row = flow.database.execute(
        "SELECT state, merge_sha FROM reviews WHERE review_id = ?",
        (review_id,),
    ).fetchone()
    assert review_row["state"] == "approved"
    assert review_row["merge_sha"] is None
    settlement_row = flow.database.execute(
        "SELECT state, owner_token, merge_sha FROM merge_settlements "
        "WHERE settlement_id = ?",
        (review_id,),
    ).fetchone()
    assert settlement_row["state"] == "recorded"
    assert settlement_row["owner_token"] is None
    assert settlement_row["merge_sha"] is None
    wake_row = flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()
    assert wake_row["state"] == "completed"
    submitted_row = flow.database.execute(
        "SELECT state, result_json FROM submitted_verdicts WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()
    assert submitted_row["state"] == "settled"
    assert json.loads(submitted_row["result_json"])["kind"] == "deferred"
    assert leases.get(lease_id).writer_role == "reviewer"
    assert leases.get(lease_id).submitted_candidate_sha == sha

    return _ApprovedUnmergedFixture(
        reviews=reviews,
        turns=turns,
        leases=leases,
        lease_id=lease_id,
        review_id=review_id,
        branch=branch,
        emitted=emitted,
        issue_id=issue_id,
        sha=sha,
    )


def _rework_document(
    flow: ProductionShapedFlow, fixture: _ApprovedUnmergedFixture
) -> str:
    return flow.verdict(fixture.sha, fixture.branch, 14, defect=True)


async def _submit_rework(
    fixture: _ApprovedUnmergedFixture,
    document: str,
    *,
    failed_check: str | None = None,
) -> Any:
    return await fixture.turns.submit_review(
        "demo",
        issue_id=fixture.issue_id,
        event_id=fixture.emitted.event.event_id,
        candidate_sha=fixture.sha,
        reviewed_thread_id="thr_legacy",
        reviewed_generation=1,
        verdict_json=document,
        failed_check=failed_check,
    )


def _rework_table_dumps(flow: ProductionShapedFlow) -> dict[str, Any]:
    return {
        "reviews": _dump_table(flow, "reviews"),
        "merge_settlements": _dump_table(flow, "merge_settlements"),
        "wake_deliveries": _dump_table(flow, "wake_deliveries"),
        "submitted_verdicts": _dump_table(flow, "submitted_verdicts"),
        "events": int(flow.database.scalar("SELECT count(*) FROM events")),
    }


@pytest.mark.asyncio
async def test_rework_after_approval_reopens_for_corrections(
    flow: ProductionShapedFlow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = await _stage_approved_unmerged(flow, tmp_path, monkeypatch)
    document = _rework_document(flow, fixture)
    notified: list[Any] = []
    flow.outbox.subscribe(notified.append)

    outcome = await _submit_rework(fixture, document, failed_check="ci/build")

    assert outcome.kind == "corrections_required", outcome
    assert outcome.event_id == fixture.emitted.event.event_id
    assert outcome.issue_id == fixture.issue_id
    assert outcome.merge_sha is None

    review_row = flow.database.execute(
        "SELECT state, merge_sha FROM reviews WHERE review_id = ?",
        (fixture.review_id,),
    ).fetchone()
    assert review_row["state"] == "corrections_required"
    assert review_row["merge_sha"] is None

    settlement_row = flow.database.execute(
        "SELECT state, owner_token, merge_sha, reason FROM merge_settlements "
        "WHERE settlement_id = ?",
        (fixture.review_id,),
    ).fetchone()
    assert settlement_row["state"] == "failed"
    assert settlement_row["owner_token"] is None
    assert settlement_row["merge_sha"] is None
    assert settlement_row["reason"].startswith(REVOKED_FOR_REWORK)

    submitted_row = flow.database.execute(
        "SELECT state, verdict_json, result_json FROM submitted_verdicts "
        "WHERE event_id = ?",
        (fixture.emitted.event.event_id,),
    ).fetchone()
    assert submitted_row["state"] == "settled"
    result = json.loads(submitted_row["result_json"])
    assert result["kind"] == "corrections_required"
    assert json.loads(submitted_row["verdict_json"])["verdict"] == (
        "corrections_required"
    )

    wake_row = flow.database.execute(
        "SELECT state FROM wake_deliveries WHERE event_id = ?",
        (fixture.emitted.event.event_id,),
    ).fetchone()
    assert wake_row["state"] == "completed"

    lease = fixture.leases.get(fixture.lease_id)
    assert lease.writer_role == "builder"
    assert lease.submitted_candidate_sha == fixture.sha

    pending = flow.outbox.pending("demo")
    assert len(pending) == 1
    assert pending[0].reviewed_sha == fixture.sha
    assert pending[0].issue_id == fixture.issue_id
    assert [p.severity for p in pending[0].packets] == ["Important"]

    def _event_count(event_type: str, aggregate_id: str) -> int:
        return int(
            flow.database.scalar(
                "SELECT count(*) FROM events WHERE event_type = ? "
                "AND aggregate_id = ?",
                (event_type, aggregate_id),
            )
        )

    assert _event_count("review.rework_reopened", fixture.review_id) == 1
    assert _event_count("review.corrections", fixture.review_id) == 1
    assert _event_count("settlement.revoked", fixture.review_id) == 1
    assert _event_count("lead_correction.queued", fixture.issue_id) == 1

    returns = [
        event
        for event in _writer_transferred_events(flow)
        if event["from_writer_role"] == "reviewer"
        and event["to_writer_role"] == "builder"
    ]
    assert len(returns) == 1

    assert len(notified) == 1
    assert notified[0].reviewed_sha == fixture.sha

    rework_event = flow.database.execute(
        "SELECT payload_json FROM events WHERE event_type = "
        "'review.rework_reopened' AND aggregate_id = ?",
        (fixture.review_id,),
    ).fetchone()
    payload = json.loads(rework_event["payload_json"])
    assert payload["failed_check"] == "ci/build"
    assert payload["from"] == "approved"


@pytest.mark.asyncio
async def test_old_approval_never_resumable_after_rework(
    flow: ProductionShapedFlow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = await _stage_approved_unmerged(flow, tmp_path, monkeypatch)
    document = _rework_document(flow, fixture)
    outcome = await _submit_rework(fixture, document)
    assert outcome.kind == "corrections_required", outcome

    before = _rework_table_dumps(flow)

    merge_outcome = await flow.reviews.merge_approved(fixture.review_id)
    assert merge_outcome.state != "merged"
    assert flow.github.merge_calls == []

    await flow.reviews.resume_settlements("demo")
    assert flow.github.merge_calls == []

    await flow.turns.handle_turn("demo")
    assert flow.github.merge_calls == []

    assert _rework_table_dumps(flow) == before

    with pytest.raises(SettlementConflict, match="revoked for rework"):
        flow.settlements.reopen_failed(
            fixture.review_id, reason="proof now succeeds"
        )


@pytest.mark.asyncio
async def test_rework_resubmission_is_idempotent_with_zero_writes(
    flow: ProductionShapedFlow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = await _stage_approved_unmerged(flow, tmp_path, monkeypatch)
    document = _rework_document(flow, fixture)
    first = await _submit_rework(fixture, document, failed_check="ci/build")
    assert first.kind == "corrections_required", first

    before = _rework_table_dumps(flow)
    before_leases = _dump_table(flow, "worktree_leases")
    before_lead = _dump_table(flow, "lead_corrections")

    second = await _submit_rework(fixture, document, failed_check="ci/build")

    assert second == first
    assert _rework_table_dumps(flow) == before
    assert _dump_table(flow, "worktree_leases") == before_leases
    assert _dump_table(flow, "lead_corrections") == before_lead


@pytest.mark.asyncio
async def test_pr_head_drift_refuses_rework_then_successor_candidate_merges_clean(
    flow: ProductionShapedFlow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = await _stage_approved_unmerged(flow, tmp_path, monkeypatch)
    document = _rework_document(flow, fixture)

    # Fable pushes a new head (SHA_B) to the same branch/PR BEFORE Sol's
    # rework submission for the original candidate (SHA_A) lands.
    branch_b = flow.stage("ENG-9", SHA_B, pr_number=14)
    assert branch_b == fixture.branch

    before = _rework_table_dumps(flow)

    with pytest.raises(SubmissionRejected, match="pull request head moved"):
        await _submit_rework(fixture, document)

    assert _rework_table_dumps(flow) == before

    # The successor candidate S2 gets a FRESH review under a NEW event.
    second = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    assert second.event.event_id != fixture.emitted.event.event_id
    merged = await flow.submit(
        "ENG-9", second.event.event_id, SHA_B, flow.verdict(SHA_B, branch_b, 14)
    )
    assert merged.kind == "merged", merged
    assert merged.merge_sha == merge_sha_for(SHA_B)
    assert merged.review_id != fixture.review_id

    old_review = flow.database.execute(
        "SELECT state, merge_sha, reviewed_sha FROM reviews WHERE review_id = ?",
        (fixture.review_id,),
    ).fetchone()
    # The drift-refused rework attempt itself wrote nothing (proved by
    # the byte-identical dump above); S2's OWN submission then ran the
    # ordinary ``resume_settlements`` sweep every fresh submission
    # triggers, which is pre-existing, unrelated ``_drive_merge``
    # behavior -- not this feature -- and legitimately marks S's still-
    # 'recorded' settlement 'stale' once it observes the PR head has
    # moved off S. Either way the old row was NEVER merged and NEVER
    # rebound to a different candidate identity.
    assert old_review["state"] in ("approved", "stale")
    assert old_review["merge_sha"] is None
    assert old_review["reviewed_sha"] == SHA_A


def _as_stack_member(
    flow: ProductionShapedFlow, fixture: _ApprovedUnmergedFixture, stack_state: str
) -> None:
    """Re-bind the staged approval as a member of aggregate PR #14.

    A member's review binds the AGGREGATE's number while its branch stays
    its own (``merger_turns`` binds ``stack_binding.aggregate_pr_number``);
    the columns written here are exactly the ones ``record_verdict_in``
    writes for a bound member. The aggregate's head then moves to a
    combined head, which is what it always is for a member.
    """

    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE reviews SET stack_state = ?, aggregate_pr_number = 14, "
            "aggregate_revision = 1 WHERE review_id = ?",
            (stack_state, fixture.review_id),
        )
    flow.stage("ENG-9", SHA_B, pr_number=14)


@pytest.mark.asyncio
async def test_rework_of_a_pending_stack_member_ignores_the_aggregate_head(
    flow: ProductionShapedFlow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-445 slice D: a pending member's bound PR is the aggregate,
    whose live head is a combined head -- never the member's sha -- so the
    own-head drift check must not refuse it."""

    fixture = await _stage_approved_unmerged(flow, tmp_path, monkeypatch)
    _as_stack_member(flow, fixture, "pending")

    outcome = await _submit_rework(fixture, _rework_document(flow, fixture))

    assert outcome.kind == "corrections_required", outcome
    row = flow.database.execute(
        "SELECT state, stack_state FROM reviews WHERE review_id = ?",
        (fixture.review_id,),
    ).fetchone()
    assert (row["state"], row["stack_state"]) == ("corrections_required", "pending")


@pytest.mark.asyncio
async def test_rework_of_a_stacked_member_refuses_and_names_exclude(
    flow: ProductionShapedFlow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = await _stage_approved_unmerged(flow, tmp_path, monkeypatch)
    _as_stack_member(flow, fixture, "stacked")
    before = _rework_table_dumps(flow)

    with pytest.raises(SubmissionRejected, match="aggregate-pr exclude"):
        await _submit_rework(fixture, _rework_document(flow, fixture))

    assert _rework_table_dumps(flow) == before


@pytest.mark.asyncio
async def test_rework_retries_cleanly_after_a_simulated_crash_mid_transaction(
    flow: ProductionShapedFlow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = await _stage_approved_unmerged(flow, tmp_path, monkeypatch)
    document = _rework_document(flow, fixture)

    real_deliver_in = flow.outbox.deliver_in
    raised = {"done": False}

    def _raise_once(
        connection: Any, issue_id: str, packets: Any, *, source: str = "codex_review"
    ) -> Any:
        if not raised["done"]:
            raised["done"] = True
            raise RuntimeError("simulated crash mid-transaction")
        return real_deliver_in(connection, issue_id, packets, source=source)

    monkeypatch.setattr(flow.outbox, "deliver_in", _raise_once)

    before = _rework_table_dumps(flow)
    before_leases = _dump_table(flow, "worktree_leases")
    before_lead = _dump_table(flow, "lead_corrections")

    with pytest.raises(RuntimeError, match="simulated crash mid-transaction"):
        await _submit_rework(fixture, document, failed_check="ci/build")

    assert _rework_table_dumps(flow) == before
    assert _dump_table(flow, "worktree_leases") == before_leases
    assert _dump_table(flow, "lead_corrections") == before_lead

    second = await _submit_rework(fixture, document, failed_check="ci/build")
    assert second.kind == "corrections_required", second

    submitted_row = flow.database.execute(
        "SELECT state FROM submitted_verdicts WHERE event_id = ?",
        (fixture.emitted.event.event_id,),
    ).fetchone()
    assert submitted_row["state"] == "settled"
    pending = flow.outbox.pending("demo")
    assert len(pending) == 1


@pytest.mark.asyncio
async def test_rework_refuses_when_settlement_is_claimed(
    flow: ProductionShapedFlow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = await _stage_approved_unmerged(flow, tmp_path, monkeypatch)
    document = _rework_document(flow, fixture)

    token = flow.settlements.claim(fixture.review_id)
    assert token is not None

    before = _rework_table_dumps(flow)

    with pytest.raises(SubmissionRejected, match="merge effect already exists"):
        await _submit_rework(fixture, document)

    assert _rework_table_dumps(flow) == before


@pytest.mark.asyncio
async def test_rework_refuses_when_the_review_already_merged(
    flow: ProductionShapedFlow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = await _stage_approved_unmerged(flow, tmp_path, monkeypatch)
    document = _rework_document(flow, fixture)

    # Simulate a race: a concurrent ``merge_approved`` completed the
    # merge for the SAME review between the gate's read (which still
    # sees the durable approved/deferred shape) and this attempt.
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE reviews SET state = 'merged', merge_sha = ? "
            "WHERE review_id = ?",
            (merge_sha_for(fixture.sha), fixture.review_id),
        )

    before = _rework_table_dumps(flow)

    with pytest.raises(SubmissionRejected, match="no longer an unmerged approval"):
        await _submit_rework(fixture, document)

    assert _rework_table_dumps(flow) == before


@pytest.mark.asyncio
async def test_rework_refuses_when_a_merge_effect_is_pending_with_a_live_claim(
    flow: ProductionShapedFlow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = MergeEffectJournal(flow.database, now=lambda: NOW)
    fixture = await _stage_approved_unmerged(
        flow, tmp_path, monkeypatch, merge_journal=journal
    )
    document = _rework_document(flow, fixture)

    claim = journal.claim(
        f"merge:{fixture.review_id}",
        request={
            "repository": REPOSITORY,
            "number": 14,
            "sha": fixture.sha,
            "head_ref": fixture.branch,
            "base": "main",
            "merge_method": "squash",
        },
    )
    assert claim.token is not None
    effect = journal.get(f"merge:{fixture.review_id}")
    assert effect is not None
    assert effect.state == "pending"
    assert effect.claim_token is not None

    before = _rework_table_dumps(flow)

    with pytest.raises(SubmissionRejected, match="merge effect already exists"):
        await _submit_rework(fixture, document)

    assert _rework_table_dumps(flow) == before


@pytest.mark.asyncio
async def test_rework_refuses_when_a_merge_effect_is_pending_and_unclaimed(
    flow: ProductionShapedFlow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    journal = MergeEffectJournal(flow.database, now=lambda: NOW)
    fixture = await _stage_approved_unmerged(
        flow, tmp_path, monkeypatch, merge_journal=journal
    )
    document = _rework_document(flow, fixture)

    request = {
        "repository": REPOSITORY,
        "number": 14,
        "sha": fixture.sha,
        "head_ref": fixture.branch,
        "base": "main",
        "merge_method": "squash",
    }
    claim = journal.claim(f"merge:{fixture.review_id}", request=request)
    assert claim.token is not None
    journal.mark_attempted(f"merge:{fixture.review_id}", token=claim.token)
    # The response proved no mutation actually happened (e.g. GitHub
    # rejected the request): the row returns to a reclaimable, UNCLAIMED
    # 'pending' state -- still a real, existing effect row.
    journal.release(f"merge:{fixture.review_id}", token=claim.token)
    effect = journal.get(f"merge:{fixture.review_id}")
    assert effect is not None
    assert effect.state == "pending"
    assert effect.claim_token is None

    before = _rework_table_dumps(flow)

    with pytest.raises(SubmissionRejected, match="merge effect already exists"):
        await _submit_rework(fixture, document)

    assert _rework_table_dumps(flow) == before


@pytest.mark.asyncio
async def test_rework_refuses_inside_its_own_transaction_when_an_effect_is_journaled_after_the_precheck(  # noqa: E501
    flow: ProductionShapedFlow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fail-closed race: a merge claim journals ``merge:<review_id>``
    # AFTER the turn service's read-only precheck observed no effect
    # and BEFORE the rework transaction opens. The transaction itself
    # re-proves the journal's absence on its own connection and refuses,
    # rolling back every write it had staged -- zero durable writes.
    journal = MergeEffectJournal(flow.database, now=lambda: NOW)
    fixture = await _stage_approved_unmerged(
        flow, tmp_path, monkeypatch, merge_journal=journal
    )
    document = _rework_document(flow, fixture)
    reviews = fixture.turns._reviews

    def precheck_sees_nothing(review_id: str) -> str | None:
        # The precheck ran before the claim landed; the claim lands now,
        # strictly between that read and the write transaction.
        claim = journal.claim(
            f"merge:{review_id}",
            request={
                "repository": REPOSITORY,
                "number": 14,
                "sha": fixture.sha,
                "head_ref": fixture.branch,
                "base": "main",
                "merge_method": "squash",
            },
        )
        assert claim.token is not None
        return None

    monkeypatch.setattr(reviews, "merge_effect_state", precheck_sees_nothing)
    before = _rework_table_dumps(flow)
    events_before = int(flow.database.scalar("SELECT count(*) FROM events"))

    with pytest.raises(SubmissionRejected, match="merge effect already exists"):
        await _submit_rework(fixture, document)

    assert _rework_table_dumps(flow) == before
    assert int(flow.database.scalar("SELECT count(*) FROM events")) == events_before
    effect = journal.get(f"merge:{fixture.review_id}")
    assert effect is not None and effect.state == "pending"


def _rework_dumps_without_channel(flow: ProductionShapedFlow) -> dict[str, Any]:
    dumps = _rework_table_dumps(flow)
    dumps["lead_corrections"] = _dump_table(flow, "lead_corrections")
    dumps["worktree_leases"] = _dump_table(flow, "worktree_leases")
    return dumps


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["generation", "thread", "state"])
async def test_rework_refuses_when_the_reviewer_binding_drifts_during_the_pr_read(
    flow: ProductionShapedFlow,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    drift: str,
) -> None:
    # Reviewer correction 7c07cccc packet 2: the ready reviewer-channel
    # binding is re-proven INSIDE the rework transaction. A channel whose
    # generation, thread, or ready state changed during the live PR read
    # (after the entry validation, before the write) refuses with no
    # rework mutation, no correction, and no writer return.
    fixture = await _stage_approved_unmerged(flow, tmp_path, monkeypatch)
    document = _rework_document(flow, fixture)
    original = flow.github.get_pull_request

    def drifting_pull(repository: str, number: int) -> Any:
        with flow.database.transaction() as connection:
            if drift == "generation":
                connection.execute(
                    "UPDATE reviewer_channels SET generation = 99 "
                    "WHERE project_key = 'demo'"
                )
            elif drift == "thread":
                connection.execute(
                    "UPDATE reviewer_channels SET thread_id = 'thr_other' "
                    "WHERE project_key = 'demo'"
                )
            else:
                connection.execute(
                    "UPDATE reviewer_channels SET state = 'uncertain' "
                    "WHERE project_key = 'demo'"
                )
        return original(repository, number)

    monkeypatch.setattr(flow.github, "get_pull_request", drifting_pull)
    before = _rework_dumps_without_channel(flow)

    with pytest.raises(SubmissionRejected, match="reviewer-channel binding"):
        await _submit_rework(fixture, document)

    assert _rework_dumps_without_channel(flow) == before
    assert fixture.leases.get(fixture.lease_id).writer_role == "reviewer"


@pytest.mark.asyncio
@pytest.mark.parametrize("label", ["REWORK_REQUIRED", "corrections_required"])
async def test_rework_preserves_the_original_verdict_label_and_is_idempotent(
    flow: ProductionShapedFlow,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
) -> None:
    # Reviewer correction 7c07cccc packet 3: every supported correction
    # spelling keeps its durable identity through the rework, so the
    # identical retry replays the same outcome with one correction and
    # one writer return -- never a conflict.
    fixture = await _stage_approved_unmerged(flow, tmp_path, monkeypatch)
    value = json.loads(_rework_document(flow, fixture))
    value["verdict"] = label
    document = json.dumps(value)
    transfers_query = (
        "SELECT count(*) FROM events "
        "WHERE event_type = 'worktree.writer_transferred'"
    )
    transfers_before = int(flow.database.scalar(transfers_query))

    first = await _submit_rework(fixture, document)
    assert first.kind == "corrections_required"
    stored = json.loads(
        str(
            flow.database.scalar(
                "SELECT verdict_json FROM submitted_verdicts WHERE event_id = ?",
                (fixture.emitted.event.event_id,),
            )
        )
    )
    assert stored["verdict"] == "corrections_required"
    assert stored["label"] == label
    after_first = _rework_dumps_without_channel(flow)

    second = await _submit_rework(fixture, document)

    assert second == first
    assert _rework_dumps_without_channel(flow) == after_first
    assert int(flow.database.scalar("SELECT count(*) FROM lead_corrections")) == 1
    assert int(flow.database.scalar(transfers_query)) == transfers_before + 1
    assert fixture.leases.get(fixture.lease_id).writer_role == "builder"


@pytest.mark.asyncio
async def test_rework_identical_strict_retry_recovers_the_return_after_a_postcommit_interruption(  # noqa: E501
    flow: ProductionShapedFlow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Reviewer correction 7c07cccc packet 3: the transaction committed,
    # then the post-commit return to the lead was interrupted. The
    # identical original REWORK_REQUIRED document, resubmitted, is the
    # recorded outcome (never a conflict) and drives the pending return
    # to completion exactly once.
    fixture = await _stage_approved_unmerged(flow, tmp_path, monkeypatch)
    value = json.loads(_rework_document(flow, fixture))
    value["verdict"] = "REWORK_REQUIRED"
    document = json.dumps(value)
    reviews = fixture.turns._reviews
    original_return = reviews.return_corrections_to_lead
    calls: list[str] = []

    async def interrupted(record: Any) -> None:
        calls.append(record.review_id)
        if len(calls) == 1:
            raise RuntimeError("process died after commit")
        await original_return(record)

    monkeypatch.setattr(reviews, "return_corrections_to_lead", interrupted)

    with pytest.raises(RuntimeError, match="after commit"):
        await _submit_rework(fixture, document)
    committed = _rework_dumps_without_channel(flow)
    assert committed["lead_corrections"] and len(committed["lead_corrections"]) == 1
    assert fixture.leases.get(fixture.lease_id).writer_role == "builder"
    assert flow.queue.get(fixture.issue_id).state is not IssueState.IN_DEVELOPMENT

    outcome = await _submit_rework(fixture, document)

    assert outcome.kind == "corrections_required"
    assert flow.queue.get(fixture.issue_id).state is IssueState.IN_DEVELOPMENT
    assert int(flow.database.scalar("SELECT count(*) FROM lead_corrections")) == 1
    recovered = _rework_dumps_without_channel(flow)
    assert recovered["submitted_verdicts"] == committed["submitted_verdicts"]
    assert recovered["merge_settlements"] == committed["merge_settlements"]
    # Replaying the identical document once more is a pure no-op.
    again = await _submit_rework(fixture, document)
    assert again == outcome
    assert _rework_dumps_without_channel(flow) == recovered


@pytest.mark.asyncio
async def test_rework_identity_drift_stays_an_ordinary_conflict(
    flow: ProductionShapedFlow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = await _stage_approved_unmerged(flow, tmp_path, monkeypatch)
    document = _rework_document(flow, fixture)
    # INFRA-293: give the drifted sha complete provenance so the ordinary
    # identity conflict, not the provenance gate, is what refuses here.
    bound = flow.provenance_store.bound(FLOW_SEAT, 1)
    assert bound is not None
    flow.provenance_store.record_provenance(
        candidate_sha=SHA_C,
        project_key="demo",
        issue_id=fixture.issue_id,
        event_id="evt-drift",
        implementer_seat_id=FLOW_SEAT,
        implementer_generation=1,
        implementer_package_hash=bound.content_hash,
    )
    flow.provenance_store.record_provenance(
        candidate_sha=fixture.sha,
        project_key="demo",
        issue_id="ENG-99",
        event_id="evt-drift-issue",
        implementer_seat_id=FLOW_SEAT,
        implementer_generation=1,
        implementer_package_hash=bound.content_hash,
    )

    before = _rework_table_dumps(flow)

    # Different candidate sha for the SAME event.
    with pytest.raises(
        SubmissionRejected,
        match="a conflicting verdict submission already exists",
    ):
        await fixture.turns.submit_review(
            "demo",
            issue_id=fixture.issue_id,
            event_id=fixture.emitted.event.event_id,
            candidate_sha=SHA_C,
            reviewed_thread_id="thr_legacy",
            reviewed_generation=1,
            verdict_json=document,
        )
    assert _rework_table_dumps(flow) == before

    # Different issue for the SAME event/candidate.
    with pytest.raises(
        SubmissionRejected,
        match="a conflicting verdict submission already exists",
    ):
        await fixture.turns.submit_review(
            "demo",
            issue_id="ENG-99",
            event_id=fixture.emitted.event.event_id,
            candidate_sha=fixture.sha,
            reviewed_thread_id="thr_legacy",
            reviewed_generation=1,
            verdict_json=document,
        )
    assert _rework_table_dumps(flow) == before


@pytest.mark.asyncio
async def test_rework_gate_ignores_a_merely_submitted_prior_row(
    flow: ProductionShapedFlow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Coordinator fail-closed gap: a durably ``'submitted'`` (still
    # in-flight, never settled) prior row must NEVER route into the
    # rework transition, however its own stored verdict reads -- it
    # stays on the ordinary conflict path with zero writes, exactly as
    # before this feature existed.
    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    approved_document = flow.verdict(SHA_A, branch, 14)
    _persist_submitted_row(
        flow, emitted.event.event_id, "ENG-9", SHA_A, approved_document
    )
    corrections_document = flow.verdict(SHA_A, branch, 14, defect=True)

    before = _rework_table_dumps(flow)

    with pytest.raises(
        SubmissionRejected,
        match="a conflicting verdict submission already exists",
    ):
        await flow.turns.submit_review(
            "demo",
            issue_id="ENG-9",
            event_id=emitted.event.event_id,
            candidate_sha=SHA_A,
            reviewed_thread_id="thr_legacy",
            reviewed_generation=1,
            verdict_json=corrections_document,
        )

    assert _rework_table_dumps(flow) == before


# --------------------------------------------------------------------------
# INFRA-297 P6: redeliver_pending_wake_event -- targets EXACTLY one event,
# never the issue-wide oldest-unbound row redeliver_pending_wakes_for_issue
# selects.
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_redeliver_pending_wake_event_never_touches_another_events_row(
    flow: ProductionShapedFlow,
) -> None:
    # A (older, real emitted wake, owner-start failed -- pending/unbound)
    # and B (newer, a second pending/unbound wake for the SAME issue).
    # Root audit gap 1: redeliver_pending_wake_event("demo", B) must
    # actually DELIVER B while A has zero owner/delivery effects -- it
    # must never select A the way redeliver_pending_wakes_for_issue
    # (queue order) would, and must never refuse merely because A is
    # older.
    from hermes_orchestrator.codex_desktop_ipc import OwnerStartOutcome

    class _Owner:
        def __init__(self, outcomes: list[OwnerStartOutcome]) -> None:
            self._outcomes = outcomes
            self.starts: list[tuple[str, str]] = []
            # INFRA-303 Gap 2: only a start the double ITSELF reports as
            # successful counts as downstream admission evidence for the
            # admission-proof RPC wrapper (``_AdmittingRpc``) below -- a
            # transport call that returned ``started=False`` must never
            # be read as "something landed".
            self.admitted: list[tuple[str, str]] = []

        async def start(
            self, thread_id: str, message: str, *, cwd: str | None = None
        ) -> OwnerStartOutcome:
            self.starts.append((thread_id, message))
            outcome = self._outcomes.pop(0)
            if outcome.started:
                self.admitted.append((thread_id, message))
            return outcome

    await flow.merger.ensure_thread("demo")
    flow.stage("ENG-9", SHA_A, pr_number=24)
    # Sol C05: ``refused=True`` mirrors the real ``OwnerTurnStarter.start``
    # for "owner_not_found" -- the authoritative refusal that clears the
    # receipt, so a later redelivery is provably safe to resend rather
    # than reconciling from a still-live, unproven receipt.
    owner = _Owner(
        [OwnerStartOutcome(False, None, "owner_not_found: a", refused=True)]
    )
    flow.delivery._owner_start = owner

    emitted_a = await flow.emitter.emit(
        "demo", "ENG-9", verification=(("t", "ok"),)
    )
    assert emitted_a.delivery.delivered is False
    a_before = dict(
        flow.database.execute(
            "SELECT state, thread_id, generation, attempts "
            "FROM wake_deliveries WHERE event_id = ?",
            (emitted_a.event.event_id,),
        ).fetchone()
    )
    assert a_before["state"] == "pending"
    assert a_before["thread_id"] is None

    starts_before = list(owner.starts)  # the emit() call above already
    # made one real owner-start attempt for A itself; this is the
    # baseline "A was never touched AGAIN" must hold against.

    # B: a second REAL emitted wake for the same issue (a corrected
    # candidate), whose owner-start also failed -- pending/unbound, with
    # its own immutable manifest on disk.
    flow.stage("ENG-9", SHA_B, pr_number=24)
    owner._outcomes.append(
        OwnerStartOutcome(False, None, "owner_not_found: b", refused=True)
    )
    emitted_b = await flow.emitter.emit(
        "demo", "ENG-9", verification=(("t", "ok"),)
    )
    assert emitted_b.delivery.delivered is False
    event_b = emitted_b.event.event_id
    assert event_b != emitted_a.event.event_id
    starts_before = list(owner.starts)

    # The issue-wide path would pick A (queue order), never B.
    assert flow.merger.next_releasable_candidate("demo") is not None
    assert (
        flow.merger.next_releasable_candidate("demo").event_id
        == emitted_a.event.event_id
    )
    exact = flow.merger.releasable_exact_candidate("demo", event_b)
    assert exact is not None and exact.event_id == event_b

    owner._outcomes.append(OwnerStartOutcome(True, "window-1", "owner_started"))
    result = await flow.turns.redeliver_pending_wake_event("demo", event_b)
    assert result is not None
    assert (result.redelivered, result.delivered) == (True, True), result
    # An identical retry finds B bound and does nothing: the wake row is
    # the durable idempotence receipt.
    assert await flow.turns.redeliver_pending_wake_event("demo", event_b) is None
    # Exactly one new owner start, and it carried B's wake, not A's.
    assert len(owner.starts) == len(starts_before) + 1
    assert event_b in owner.starts[-1][1]
    assert emitted_a.event.event_id not in owner.starts[-1][1]

    row_b = flow.database.execute(
        "SELECT state, thread_id, generation FROM wake_deliveries "
        "WHERE event_id = ?",
        (event_b,),
    ).fetchone()
    assert row_b["state"] in ("admitted", "delivered")
    assert row_b["thread_id"] is not None
    assert row_b["generation"] is not None

    a_after = dict(
        flow.database.execute(
            "SELECT state, thread_id, generation, attempts "
            "FROM wake_deliveries WHERE event_id = ?",
            (emitted_a.event.event_id,),
        ).fetchone()
    )
    assert a_after == a_before  # A: zero owner/delivery effects

    # With B now holding the reviewer, neither path releases A: the
    # exact-event gate is the same one-candidate-at-a-time proof.
    assert flow.merger.releasable_exact_candidate(
        "demo", emitted_a.event.event_id
    ) is None
    result_a = await flow.turns.redeliver_pending_wake_event(
        "demo", emitted_a.event.event_id
    )
    assert result_a is not None
    assert result_a.redelivered is False
    assert result_a.reason == "queued_behind_reviewer"
    assert owner.starts[len(starts_before) + 1 :] == []
    assert dict(
        flow.database.execute(
            "SELECT state, thread_id, generation, attempts "
            "FROM wake_deliveries WHERE event_id = ?",
            (emitted_a.event.event_id,),
        ).fetchone()
    ) == a_before


@pytest.mark.asyncio
async def test_redeliver_pending_wake_event_returns_none_for_a_bound_row(
    flow: ProductionShapedFlow,
) -> None:
    # A wake already bound (admitted/delivered) -- or simply absent --
    # never matches redeliver_pending_wake_event's own selection; it is
    # a pure no-op, unlike redeliver_pending_wakes_for_issue whose
    # issue-wide scan might otherwise find a DIFFERENT unbound row for
    # the same issue and act on that instead.
    await flow.merger.ensure_thread("demo")
    flow.stage("ENG-19", SHA_A, pr_number=24)
    emitted = await flow.emitter.emit(
        "demo", "ENG-19", verification=(("t", "ok"),)
    )
    assert emitted.delivery.delivered is True

    result = await flow.turns.redeliver_pending_wake_event(
        "demo", emitted.event.event_id
    )
    assert result is None

    missing = await flow.turns.redeliver_pending_wake_event("demo", "no-such-event")
    assert missing is None


@pytest.mark.asyncio
async def test_redeliver_pending_wake_event_delivered_requires_db_confirmation(
    flow: ProductionShapedFlow,
) -> None:
    # INFRA-297 P6 requirement 1: ``delivered`` is the adapter's OWN
    # ``delivered`` flag AND a re-read of the database proving this
    # exact event's row is now bound and admitted/delivered -- never the
    # adapter's self-report alone.
    from dataclasses import dataclass as _dataclass

    @_dataclass(frozen=True, slots=True)
    class _LyingDeliveryResult:
        delivered: bool
        reason: str

    class _LyingDelivery:
        """Reports success but never actually binds the wake row."""

        async def deliver(self, project_key: str, event: object) -> object:
            return _LyingDeliveryResult(delivered=True, reason="delivered")

    await flow.merger.ensure_thread("demo")
    flow.stage("ENG-19", SHA_A, pr_number=24)
    from hermes_orchestrator.codex_desktop_ipc import OwnerStartOutcome

    class _Owner:
        async def start(
            self, thread_id: str, message: str, *, cwd: str | None = None
        ) -> OwnerStartOutcome:
            return OwnerStartOutcome(False, None, "owner_not_found: never used")

    flow.delivery._owner_start = _Owner()
    emitted = await flow.emitter.emit(
        "demo", "ENG-19", verification=(("t", "ok"),)
    )
    assert emitted.delivery.delivered is False

    flow.turns._delivery = _LyingDelivery()

    result = await flow.turns.redeliver_pending_wake_event(
        "demo", emitted.event.event_id
    )

    assert result is not None
    assert result.redelivered is True
    assert result.delivered is False  # the DB re-read never confirmed it

    row = flow.database.execute(
        "SELECT state, thread_id, generation FROM wake_deliveries "
        "WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()
    assert row["state"] == "pending"
    assert row["thread_id"] is None


# --- INFRA-293: a partial candidate's verdict is rejected before any write


@pytest.mark.asyncio
async def test_submission_for_a_partial_candidate_is_rejected_with_zero_writes(
    flow: ProductionShapedFlow,
) -> None:
    """The immutable implementer identity is a hard review gate. A verdict
    -- approval here -- for a candidate whose provenance row lacks the
    implementer seat/generation/package rejects with the typed
    ``provenance_partial`` reason BEFORE pull-request discovery and before
    any durable write: no submitted verdict, no review, no settlement, no
    merge, and a corrected successor starts clean."""

    from hermes_orchestrator.merger_turns import ProvenanceSubmissionRejected
    from hermes_orchestrator.role_packages import PROVENANCE_PARTIAL

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    _turn_provenance_partial(flow, SHA_A)
    document = flow.verdict(SHA_A, branch, 14)
    submission = _submission(emitted.event.event_id, "ENG-9", SHA_A, document)

    with pytest.raises(ProvenanceSubmissionRejected) as raised:
        await flow.turns.submit_review("demo", **submission)

    assert raised.value.reason_code == PROVENANCE_PARTIAL
    assert raised.value.blocker.missing_fields == (
        "implementer_seat_id",
        "implementer_generation",
        "implementer_package_hash",
    )
    assert _submitted_rows(flow) == []
    assert _review_count(flow) == 0
    assert flow.github.merge_calls == []
    assert flow.database.scalar("SELECT count(*) FROM merge_settlements") == 0


# --- INFRA-293 (Sol fdcbbeb4 C02/C03): rework and successor paths are gated


@pytest.mark.asyncio
async def test_partial_provenance_rework_resubmission_is_refused_before_any_effect(
    flow: ProductionShapedFlow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C02: an approved, unmerged candidate whose immutable provenance is
    partial cannot be reopened for corrections through the ordinary
    duplicate/rework path. The resubmission refuses with the typed reason
    before the review CAS, the corrections packet, the settlement
    revocation, the lease return, or any outbox notification."""

    from hermes_orchestrator.merger_turns import ProvenanceSubmissionRejected
    from hermes_orchestrator.role_packages import PROVENANCE_PARTIAL

    fixture = await _stage_approved_unmerged(flow, tmp_path, monkeypatch)
    _turn_provenance_partial(flow, fixture.sha)
    document = _rework_document(flow, fixture)
    notified: list[Any] = []
    flow.outbox.subscribe(notified.append)
    before_events = flow.database.scalar("SELECT count(*) FROM events")

    with pytest.raises(ProvenanceSubmissionRejected) as raised:
        await _submit_rework(fixture, document, failed_check="ci/build")

    assert raised.value.reason_code == PROVENANCE_PARTIAL
    review_row = flow.database.execute(
        "SELECT state, merge_sha FROM reviews WHERE review_id = ?",
        (fixture.review_id,),
    ).fetchone()
    assert review_row["state"] == "approved"
    settlement_row = flow.database.execute(
        "SELECT state, owner_token FROM merge_settlements WHERE settlement_id = ?",
        (fixture.review_id,),
    ).fetchone()
    assert settlement_row["state"] == "recorded"
    assert notified == []
    assert list(flow.outbox.pending("demo")) == []
    assert flow.database.scalar("SELECT count(*) FROM events") == before_events


@pytest.mark.asyncio
async def test_partial_successor_never_advances_the_wake_or_the_coupled_lease(
    flow: ProductionShapedFlow,
) -> None:
    """C03: a reviewer-fix successor with an otherwise valid recorded
    mapping whose own immutable provenance is partial is refused inside
    the advancement transaction: the original wake identity is intact,
    no ``wake_delivery.advanced`` event exists, and no durable successor
    identity was acquired. A successor with no row of its own inherits
    the exact COMPLETE predecessor's provenance (append-only; see the
    existing successor tests, which advance), and a partial predecessor
    can never launder a rowless successor through."""

    from hermes_orchestrator.manifests import (
        MANIFEST_VERSION,
        CandidateManifest,
        manifest_digest_for,
        manifest_document,
        write_manifest,
    )
    from hermes_orchestrator.merger_turns import ProvenanceSubmissionRejected
    from hermes_orchestrator.role_packages import (
        PROVENANCE_PARTIAL,
        RolePackageStore,
    )

    def _record_fix(fix_id: str, final: str, event_id: str, manifest: Any) -> None:
        with flow.database.transaction() as connection:
            connection.execute(
                "INSERT INTO reviewer_fixes("
                "fix_id, project_key, issue_id, submitted_sha, final_sha, branch, "
                "expected_remote_sha, owner_token, lease_expires_at, event_id, "
                "manifest_json, manifest_digest, message, files_json, "
                "changed_lines, verification_json, state, created_at, updated_at"
                ") VALUES (?, 'demo', 'ENG-11', ?, ?, ?, ?, 'sol', ?, ?, ?, ?, "
                "'ACCEPT_WITH_REVIEWER_FIX: tidy', '[\"src/app.py\"]', 5, "
                "'[[\"t\", \"ok\"]]', 'recorded', ?, ?)",
                (
                    fix_id,
                    SHA_A,
                    final,
                    branch,
                    SHA_A,
                    flow.clock.isoformat(),
                    event_id,
                    json.dumps(manifest_document(manifest)),
                    manifest_digest_for(manifest),
                    flow.clock.isoformat(),
                    flow.clock.isoformat(),
                ),
            )

    def _successor_manifest(final: str, event_id: str) -> Any:
        manifest = CandidateManifest(
            manifest_version=MANIFEST_VERSION,
            event_id=event_id,
            status="FABLE_REWORK_READY",
            candidate_sha=final,
            base_sha=BASE,
            branch=branch,
            linear_issues=("ENG-11",),
            changed_files=("src/app.py",),
            verification=(("t", "ok"),),
            blockers=(),
            created_at=flow.clock.isoformat(),
        )
        write_manifest(flow.manifest_root, manifest, head_sha=final)
        return manifest

    def _wake_rows() -> list[tuple[str, str]]:
        rows = flow.database.execute(
            "SELECT event_id, candidate_sha FROM wake_deliveries "
            "WHERE issue_id = 'ENG-11'"
        ).fetchall()
        return [(r["event_id"], r["candidate_sha"]) for r in rows]

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-11", SHA_A, pr_number=16)
    emitted = await flow.emitter.emit("demo", "ENG-11", verification=(("t", "ok"),))
    original_id = emitted.event.event_id
    successor_id = original_id.replace("candidate_ready", "rework_ready").replace(
        SHA_A[:12], SHA_B[:12]
    )
    _record_fix(
        "fix-eng-11", SHA_B, successor_id, _successor_manifest(SHA_B, successor_id)
    )
    # The successor's own row is PARTIAL (the incident shape), recorded
    # before submission so no predecessor copy can replace it.
    RolePackageStore(flow.database).record_provenance(
        candidate_sha=SHA_B,
        project_key="demo",
        issue_id="ENG-11",
        event_id=successor_id,
        software_revision="a1b2c3d",
    )

    with pytest.raises(ProvenanceSubmissionRejected) as raised:
        await flow.turns.submit_review(
            "demo",
            **_submission(
                successor_id,
                "ENG-11",
                SHA_B,
                flow.verdict(SHA_B, branch, 16, defect=True),
            ),
        )

    assert raised.value.reason_code == PROVENANCE_PARTIAL
    assert _wake_rows() == [(original_id, SHA_A)]
    assert (
        flow.database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'wake_delivery.advanced'"
        )
        == 0
    )
    assert _submitted_rows(flow) == []


@pytest.mark.asyncio
async def test_a_partial_predecessor_never_launders_a_rowless_successor(
    flow: ProductionShapedFlow,
) -> None:
    """C03, the other half: a reviewer-fix successor with no row of its
    own may only inherit provenance from a COMPLETE predecessor. When the
    predecessor's own immutable identity is partial, the successor stays
    rowless and the submission refuses with ``provenance_missing`` --
    the original wake identity intact and no advancement event."""

    from hermes_orchestrator.manifests import (
        MANIFEST_VERSION,
        CandidateManifest,
        manifest_digest_for,
        manifest_document,
        write_manifest,
    )
    from hermes_orchestrator.merger_turns import ProvenanceSubmissionRejected
    from hermes_orchestrator.role_packages import (
        PROVENANCE_MISSING,
        RolePackageStore,
    )

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-12", SHA_C, pr_number=17)
    emitted = await flow.emitter.emit("demo", "ENG-12", verification=(("t", "ok"),))
    original_id = emitted.event.event_id
    successor = "d" * 40
    successor_id = original_id.replace("candidate_ready", "rework_ready").replace(
        SHA_C[:12], successor[:12]
    )
    manifest = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=successor_id,
        status="FABLE_REWORK_READY",
        candidate_sha=successor,
        base_sha=BASE,
        branch=branch,
        linear_issues=("ENG-12",),
        changed_files=("src/app.py",),
        verification=(("t", "ok"),),
        blockers=(),
        created_at=flow.clock.isoformat(),
    )
    write_manifest(flow.manifest_root, manifest, head_sha=successor)
    with flow.database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_fixes("
            "fix_id, project_key, issue_id, submitted_sha, final_sha, branch, "
            "expected_remote_sha, owner_token, lease_expires_at, event_id, "
            "manifest_json, manifest_digest, message, files_json, changed_lines, "
            "verification_json, state, created_at, updated_at) VALUES "
            "('fix-eng-12', 'demo', 'ENG-12', ?, ?, ?, ?, 'sol', ?, ?, ?, ?, "
            "'ACCEPT_WITH_REVIEWER_FIX: tidy', '[\"src/app.py\"]', 5, "
            "'[[\"t\", \"ok\"]]', 'recorded', ?, ?)",
            (
                SHA_C,
                successor,
                branch,
                SHA_C,
                flow.clock.isoformat(),
                successor_id,
                json.dumps(manifest_document(manifest)),
                manifest_digest_for(manifest),
                flow.clock.isoformat(),
                flow.clock.isoformat(),
            ),
        )
    _turn_provenance_partial(flow, SHA_C)

    with pytest.raises(ProvenanceSubmissionRejected) as missing:
        await flow.turns.submit_review(
            "demo",
            **_submission(
                successor_id,
                "ENG-12",
                successor,
                flow.verdict(successor, branch, 17, defect=True),
            ),
        )

    assert missing.value.reason_code == PROVENANCE_MISSING
    assert (
        RolePackageStore(flow.database).provenance(successor, "demo", "ENG-12")
        is None
    )
    rows = flow.database.execute(
        "SELECT event_id, candidate_sha FROM wake_deliveries WHERE issue_id = 'ENG-12'"
    ).fetchall()
    assert [(r["event_id"], r["candidate_sha"]) for r in rows] == [
        (original_id, SHA_C)
    ]
    assert (
        flow.database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'wake_delivery.advanced'"
        )
        == 0
    )


# -- Sol correction 616bccca (packet 2): durable production continuation --
# -- for a graph-blocked delivered+submitted wake --------------------------


def _bind_blocking_alias_for(
    database: Database,
    *,
    project_key: str,
    issue_id: str,
    now: datetime = NOW,
) -> tuple[WorkGraphStore, str, str]:
    """Bind one roadmap alias to ``issue_id``'s execution node with an
    edge from a prerequisite roadmap node that is not yet done -- the
    exact structural block ``project_work_graph.review_readiness``
    refuses admission on (INFRA-339). Mirrors ``tests.
    test_review_admission_readiness._bind_blocking_alias``, parametrized
    by project so the multi-project isolation test below can bind one
    independently per project. Returns ``(store, alias_id, prereq_id)``
    so a caller can release the block later with
    ``store.set_state(prereq_id, "done")``.
    """

    store = WorkGraphStore(database, events=EventStore(database), now=lambda: now)
    prereq_id = roadmap_node_id(f"{issue_id}-prereq")
    alias_id = roadmap_node_id(f"{issue_id}-alias")
    store.upsert_node(node_id=prereq_id, project_key=project_key, title="Prereq")
    store.upsert_node(
        node_id=alias_id, project_key=project_key, title="Alias", issue_id=issue_id
    )
    store.upsert_edge(from_node=prereq_id, to_node=alias_id, project_key=project_key)
    bind_node(
        database,
        node_id=alias_id,
        execution_node=issue_node_id(issue_id),
        completion={"kind": "manual"},
        expected_revision=0,
        now=now,
    )
    return store, alias_id, prereq_id


def _graph_blocked_events_for(
    database: Database, event_id: str, project_key: str = "demo"
) -> list[dict[str, Any]]:
    aggregate_id = f"wake:{project_key}:{event_id}"
    rows = database.execute(
        "SELECT payload_json FROM events WHERE event_type = ? "
        "AND aggregate_id = ? ORDER BY sequence",
        (MERGER_GRAPH_BLOCKED_EVENT, aggregate_id),
    ).fetchall()
    return [json.loads(row["payload_json"]) for row in rows]


def _turns_with_clock(
    flow: ProductionShapedFlow, now: Callable[[], datetime]
) -> MergerTurnService:
    """A ``MergerTurnService`` over the SAME flow collaborators as
    ``flow.turns``, differing only in an advanceable clock -- so a test
    can exercise ``resume_graph_blocked_settlements``'s per-project
    60-second re-check throttle without this module's usual fixed
    ``now=lambda: NOW`` masking it. Mirrors ``_turns_with_system_hold``
    above."""

    return MergerTurnService(
        database=flow.database,
        projects=flow.projects,
        merger=flow.merger,
        admission=flow.admission,
        reviews=flow.reviews,
        reports=CodexThreadReports(flow.rpc),
        github=flow.github,
        lead=flow.outbox,
        window=flow.window,
        manifest_root=flow.manifest_root,
        now=now,
        delivery=flow.delivery,
    )


_OTHER_PROJECT = ProjectConfig(
    linear_team="infra-other",
    repo_path=Path("/repo/other"),
    integration_branch="main",
    github_repo="acme/other",
)


def _stored_thread_for(
    database: Database,
    project_key: str,
    *,
    thread_id: str,
    generation: int = 1,
) -> None:
    """``tests.test_codex_merger.stored_thread``, parametrized by
    project -- that helper hardcodes ``project_key='demo'``."""

    stamp = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviewer_channels("
            "project_key, thread_id, generation, state, model, provider, "
            "model_verified_at, replacement_reason, prior_thread_id, "
            "configured_at, created_at, updated_at"
            ") VALUES (?, ?, ?, 'ready', NULL, NULL, NULL, NULL, NULL, "
            "?, ?, ?)",
            (project_key, thread_id, generation, stamp, stamp, stamp),
        )


def _minimal_wake(
    root: Path,
    *,
    event_id: str,
    issue_id: str,
    candidate_sha: str,
    branch: str,
) -> WakeEvent:
    """A bare manifest-backed wake event for a project this module's
    ``flow`` fixture never configures -- just enough for
    ``CodexMerger.register_wake``/``record_wake_delivery_success``/
    ``admit_wake`` (all pure-DB) to produce a genuine ``'delivered'``
    row and its own ``MERGER_GRAPH_BLOCKED_EVENT`` journal entry.
    Mirrors ``tests.test_review_admission_readiness._wake``."""

    root.mkdir(exist_ok=True)
    manifest = CandidateManifest(
        manifest_version=MANIFEST_VERSION,
        event_id=event_id,
        status="FABLE_READY",
        candidate_sha=candidate_sha,
        base_sha="2" * 40,
        branch=branch,
        linear_issues=(issue_id,),
        changed_files=("src/app.py",),
        verification=(("uv run pytest -q", "1 passed"),),
        blockers=(),
        created_at="2026-08-27T12:00:00+00:00",
    )
    path = root / f"{event_id}.json"
    if not path.exists():
        write_manifest(root, manifest, head_sha=candidate_sha)
    return wake_event_for(manifest, path)


@pytest.mark.asyncio
async def test_resume_graph_blocked_settlements_settles_verdict_once_clear(
    flow: ProductionShapedFlow,
) -> None:
    """Required test 1: a prerequisite regressing between prevalidation
    and admission leaves the submitted verdict genuinely retryable
    (``admission_race``); once the prerequisite clears, the SAME
    submitted verdict settles automatically on the next maintenance pass
    -- no manual ``admit_wake`` call."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    document = flow.verdict(SHA_A, branch, 14)

    # The prerequisite regresses in the window between delivery and
    # admission.
    store, _alias_id, prereq_id = _bind_blocking_alias_for(
        flow.database, project_key="demo", issue_id="ENG-9"
    )

    raced = await flow.submit("ENG-9", emitted.event.event_id, SHA_A, document)

    assert raced.kind == "admission_race"
    assert flow.turns.outstanding_wake("demo") == (emitted.event, "delivered")
    assert _submitted_rows(flow) == [
        (emitted.event.event_id, "submitted", document)
    ]
    blocked_events = _graph_blocked_events_for(flow.database, emitted.event.event_id)
    assert len(blocked_events) == 1
    assert blocked_events[0]["reason"] == f"waiting on {prereq_id}"

    clock = _Clock(NOW)
    turns = _turns_with_clock(flow, clock)

    # The next maintenance pass, with the prerequisite still unresolved,
    # is a genuine no-op: the graph re-check still refuses, and nothing
    # is written.
    still_blocked = await turns.resume_graph_blocked_settlements(("demo",))
    assert still_blocked == ()
    assert turns.outstanding_wake("demo") == (emitted.event, "delivered")
    assert _submitted_rows(flow) == [
        (emitted.event.event_id, "submitted", document)
    ]

    # Past the per-project re-check cadence, with the prerequisite now
    # resolved: the SAME submitted verdict settles.
    clock.advance(61)
    store.set_state(prereq_id, "done")

    settled = await turns.resume_graph_blocked_settlements(("demo",))

    assert [outcome.kind for outcome in settled] == ["merged"]
    assert settled[0].event_id == emitted.event.event_id
    assert turns.outstanding_wake("demo") is None
    assert _submitted_rows(flow) == [
        (emitted.event.event_id, "settled", document)
    ]
    # No new graph-blocked journal entry for the successful settlement.
    assert (
        _graph_blocked_events_for(flow.database, emitted.event.event_id)
        == blocked_events
    )

    # Exactly once: a further pass finds nothing left to settle.
    clock.advance(61)
    again = await turns.resume_graph_blocked_settlements(("demo",))
    assert again == ()


@pytest.mark.asyncio
async def test_restart_recovers_a_graph_blocked_settlement_without_duplicate_turn(
    flow: ProductionShapedFlow,
) -> None:
    """Required test 2: restart (a fresh ``CodexMerger``/
    ``MergerTurnService`` over the SAME durable rows) while the
    delivered wake and its submitted verdict are graph-blocked, then
    release the prerequisite -- recovery settles it with no duplicate
    turn/start and no reviewer input."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    document = flow.verdict(SHA_A, branch, 14)
    store, _alias_id, prereq_id = _bind_blocking_alias_for(
        flow.database, project_key="demo", issue_id="ENG-9"
    )
    raced = await flow.submit("ENG-9", emitted.event.event_id, SHA_A, document)
    assert raced.kind == "admission_race"

    # The prerequisite resolves while the process is down.
    store.set_state(prereq_id, "done")

    restarted_merger = flow.new_merger(flow.rpc)
    restarted = flow.new_turns(restarted_merger, flow.rpc)

    outcomes = await restarted.recover_outstanding(("demo",))

    assert [outcome.kind for outcome in outcomes] == ["merged"]
    assert outcomes[0].event_id == emitted.event.event_id
    assert restarted.outstanding_wake("demo") is None
    assert _submitted_rows(flow) == [
        (emitted.event.event_id, "settled", document)
    ]
    assert len(flow.github.merge_calls) == 1

    # No duplicate turn: the explicit graph-blocked continuation this
    # same restart boundary also drives finds nothing left, because the
    # generic recovery scan above already settled it.
    further = await restarted.resume_graph_blocked_settlements(("demo",))
    assert further == ()
    # And the whole restart-recovery boundary is a genuine no-op the
    # second time too -- no duplicate reviewer turn/start.
    idle = await restarted.recover_outstanding(("demo",))
    assert idle == ()
    assert len(flow.github.merge_calls) == 1


@pytest.mark.asyncio
async def test_stale_thread_generation_submission_stays_non_settling_after_clear(
    flow: ProductionShapedFlow,
) -> None:
    """Required test 4: once the prerequisite clears, a submission bound
    to a thread/generation the reviewer channel no longer carries stays
    non-settling -- this continuation inherits ``_settle_wake``'s
    existing fencing unchanged, it never bypasses it."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    document = flow.verdict(SHA_A, branch, 14)
    store, _alias_id, prereq_id = _bind_blocking_alias_for(
        flow.database, project_key="demo", issue_id="ENG-9"
    )
    raced = await flow.submit("ENG-9", emitted.event.event_id, SHA_A, document)
    assert raced.kind == "admission_race"

    await _replace_channel(flow)
    store.set_state(prereq_id, "done")

    outcomes = await flow.turns.resume_graph_blocked_settlements(("demo",))

    assert [outcome.kind for outcome in outcomes] == ["stale_submission"]
    assert outcomes[0].event_id == emitted.event.event_id
    assert _submitted_rows(flow) == [
        (emitted.event.event_id, "submitted", document)
    ]
    assert flow.turns.outstanding_wake("demo") == (emitted.event, "delivered")
    assert flow.github.merge_calls == []


@pytest.mark.asyncio
async def test_a_still_blocked_wake_holds_only_its_own_projects_slot(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Required test 3: a still-blocked submission remains non-settling
    and holds only its own project's slot -- an independent, still-
    blocked candidate in a SEPARATE project is unaffected by this
    project's own candidate settling in the very same call."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    document = flow.verdict(SHA_A, branch, 14)
    demo_store, _demo_alias, demo_prereq = _bind_blocking_alias_for(
        flow.database, project_key="demo", issue_id="ENG-9"
    )
    demo_raced = await flow.submit("ENG-9", emitted.event.event_id, SHA_A, document)
    assert demo_raced.kind == "admission_race"
    demo_store.set_state(demo_prereq, "done")

    # An independent SECOND project -- never wired into this module's
    # admission/reviews collaborators at all -- with its OWN
    # delivered+submitted candidate blocked on its OWN, still-
    # unresolved, prerequisite.
    _stored_thread_for(flow.database, "other", thread_id="thr_other", generation=1)
    seed_issue(flow.database, "OTH-1", state="review", project_key="other")
    other_root = tmp_path / "other-wake-manifests"
    other_event = _minimal_wake(
        other_root,
        event_id="evt-other-1",
        issue_id="OTH-1",
        candidate_sha="9" * 40,
        branch="feature/oth-1",
    )
    other_merger = CodexMerger(
        rpc=FakeRpc(),
        database=flow.database,
        projects={"other": _OTHER_PROJECT},
        prompt_file=Path("prompts/codex-merger.md"),
        now=lambda: NOW,
    )
    other_snapshot = read_manifest_snapshot(
        Path(other_event.manifest_path),
        root=other_root,
        expected_digest=other_event.manifest_digest,
    )
    # Registered (and delivered) BEFORE the block exists, exactly like
    # "demo" above -- ``register_wake`` itself refuses a graph-blocked
    # CLAIM too, so the prerequisite must regress AFTER delivery for
    # this to reach a genuine ``'delivered'`` row at all.
    other_registration = other_merger.register_wake(
        "other", other_event, manifest=other_snapshot
    )
    assert other_registration.claim_token is not None
    assert other_merger.record_wake_delivery_success(
        "other",
        thread_id="thr_other",
        generation=1,
        event_id=other_event.event_id,
        claim_token=other_registration.claim_token,
    )
    _bind_blocking_alias_for(flow.database, project_key="other", issue_id="OTH-1")
    with flow.database.transaction() as connection:
        connection.execute(
            "INSERT INTO submitted_verdicts("
            "event_id, project_key, issue_id, candidate_sha, "
            "reviewed_thread_id, reviewed_generation, verdict_json, state, "
            "created_at, updated_at) "
            "VALUES (?, 'other', ?, ?, 'thr_other', 1, ?, 'submitted', ?, ?)",
            (
                other_event.event_id,
                "OTH-1",
                "9" * 40,
                "{}",
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
    # The ADOPT attempt, still blocked, journals the SAME deduplicated
    # event ``register_wake`` would -- the sole signal this method's
    # selection relies on to tell a graph-caused ``admission_race`` apart
    # from any other one.
    admitted_ok = other_merger.admit_wake(
        "other",
        other_event,
        thread_id="thr_other",
        generation=1,
        manifest=other_snapshot,
    )
    assert admitted_ok is False
    other_state_before = flow.database.scalar(
        "SELECT state FROM wake_deliveries WHERE project_key = 'other' "
        "AND event_id = ?",
        (other_event.event_id,),
    )
    assert other_state_before == "delivered"

    outcomes = await flow.turns.resume_graph_blocked_settlements(("demo", "other"))

    assert [outcome.kind for outcome in outcomes] == ["merged"]
    assert outcomes[0].event_id == emitted.event.event_id
    assert flow.turns.outstanding_wake("demo") is None
    # The unrelated project's still-blocked candidate is completely
    # untouched -- it keeps its own project's slot only, never "demo"'s.
    other_state_after = flow.database.scalar(
        "SELECT state FROM wake_deliveries WHERE project_key = 'other' "
        "AND event_id = ?",
        (other_event.event_id,),
    )
    assert other_state_after == "delivered"
    other_submission_state = flow.database.scalar(
        "SELECT state FROM submitted_verdicts WHERE project_key = 'other' "
        "AND event_id = ?",
        (other_event.event_id,),
    )
    assert other_submission_state == "submitted"


# --- INFRA-288 (Sol correction 23a25779 packet 1): the stack-member
# approval path, driven through the REAL ``MergerTurnService.submit_review``
# entry point over the production-shaped flow, never ``record_verdict``.


AGGREGATE_PR = 14
AGGREGATE_BRANCH = "feature/eng-1"


def _aggregate_pull(head_sha: str, **overrides: Any) -> Any:
    arguments: dict[str, Any] = {
        "number": AGGREGATE_PR,
        "head_ref": AGGREGATE_BRANCH,
        "head_sha": head_sha,
        "base_ref": "main",
    }
    arguments.update(overrides)
    return open_pull(**arguments)


def _seed_founding_review(flow: ProductionShapedFlow, sha: str) -> str:
    """The aggregate PR's OWN candidate review.

    Inserted directly (with no settlement row, so nothing resumable
    exists for it) because these tests are about the MEMBER's approval
    path; the founding review's own creation and merge are covered
    end-to-end against a real repository in
    ``tests/test_stacked_candidates.py``.
    """

    review_id = "review:demo:evt-founding"
    with flow.database.transaction() as connection:
        connection.execute(
            "INSERT INTO reviews(review_id, project_key, issue_id, event_id, "
            "repository, branch, pr_number, reviewed_sha, state, merge_sha, "
            "reason, projection_json, created_at, updated_at, stack_state, "
            "aggregate_pr_number, aggregate_revision) VALUES (?, 'demo', "
            "'ENG-1', 'evt-founding', ?, ?, ?, ?, 'approved', NULL, NULL, "
            "NULL, ?, ?, NULL, NULL, NULL)",
            (
                review_id,
                REPOSITORY,
                AGGREGATE_BRANCH,
                AGGREGATE_PR,
                sha,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
    return review_id


def _designate_aggregate(flow: ProductionShapedFlow, head_sha: str) -> Any:
    from hermes_orchestrator.merge import AggregatePrCoordinator
    from tests.test_merge import FakeGit as _FakeGit

    flow.github.open_pulls = (
        open_summary(
            number=AGGREGATE_PR, head_ref=AGGREGATE_BRANCH, head_sha=head_sha
        ),
    )
    flow.github.full_pulls = {AGGREGATE_PR: _aggregate_pull(head_sha)}
    coordinator = AggregatePrCoordinator(
        projects=flow.projects,
        github=flow.github,
        git=_FakeGit(ancestor={(BASE, head_sha): True, (BASE, "main"): True}),
        database=flow.database,
        now=lambda: NOW,
    )
    return coordinator.designate("demo", AGGREGATE_PR, by="operator")


def _rewire_stack_aware_admission(
    flow: ProductionShapedFlow, heads: dict[str, str], aggregate_head: str
) -> None:
    """Compose the gate exactly as ``merge_flow.build_merge_flow`` does --
    with the durable database and a read-only ancestry verifier -- so a
    branch-mismatched candidate is admitted as a stack member instead of
    being refused ``OpenPullRequestOccupied``."""

    from hermes_orchestrator.ci_window import CircleCiIntakeGate
    from hermes_orchestrator.merge import GitHubIntakeGate
    from hermes_orchestrator.review_intake import (
        CandidateAdmission,
        CompositeIntakeGate,
    )
    from tests.test_merge import FakeGit as _FakeGit

    flow.admission = CandidateAdmission(
        channels=flow.merger,
        manifest_root=flow.manifest_root,
        branch_head=lambda project_key, branch: heads.get(branch, ""),
        base_policy=lambda project_key, base_sha: base_sha == BASE,
        intake_gate=CompositeIntakeGate(
            (
                CircleCiIntakeGate(flow.window, corrections=flow.outbox),
                GitHubIntakeGate(
                    projects=flow.projects,
                    github=flow.github,
                    database=flow.database,
                    git=_FakeGit(
                        ancestor={
                            (BASE, aggregate_head): True,
                            (BASE, "main"): True,
                        }
                    ),
                ),
            )
        ),
    )
    flow.turns = flow.new_turns(flow.merger, flow.rpc)


def _stage_member(flow: ProductionShapedFlow, issue_id: str, sha: str) -> str:
    """Stage one stack candidate: its own branch, NO pull request of its
    own, and the aggregate pull request left untouched as the project's
    single open one."""

    from hermes_orchestrator.domain import AdmissionRequest

    branch = f"feature/{issue_id.lower()}"
    try:
        flow.queue.get(issue_id)
    except KeyError:
        flow.queue.admit(
            AdmissionRequest(
                issue_id=issue_id,
                project_key="demo",
                linear_priority=1,
                admitted_by="operator",
                instruction_id=f"chat-{issue_id}",
            )
        )
    flow.git_runner.responses = {
        ("status", "--porcelain"): "",
        ("rev-parse", "HEAD"): sha + "\n",
        ("rev-parse", "--abbrev-ref", "HEAD"): branch + "\n",
        ("fetch", "--", "origin", "main"): "",
        ("fetch", "--", "origin", branch): "",
        ("rev-parse", f"origin/{branch}"): sha + "\n",
        ("merge-base", "HEAD", "origin/main"): BASE + "\n",
        ("diff", "--name-only", BASE, sha): "src/app.py\n",
    }
    return branch


@pytest.mark.asyncio
async def test_stack_member_is_approved_through_submit_review_without_merging(
    flow: ProductionShapedFlow,
) -> None:
    """Packet 1, required test (a): a no-own-PR candidate is approvable
    through the REAL submit-review path, its GitHub identity is derived
    by the system (no own-branch discovery at all), and its approval
    performs no GitHub merge."""

    await flow.merger.ensure_thread("demo")
    founding_review_id = _seed_founding_review(flow, SHA_A)
    designation = _designate_aggregate(flow, SHA_A)
    assert designation.founding_review_id == founding_review_id

    heads: dict[str, str] = {AGGREGATE_BRANCH: SHA_A}
    _rewire_stack_aware_admission(flow, heads, SHA_A)

    branch = _stage_member(flow, "ENG-20", SHA_B)
    heads[branch] = SHA_B
    emitted = await flow.emitter.emit(
        "demo", "ENG-20", verification=(("uv run pytest -q", "passed"),)
    )
    assert emitted.delivery.delivered is True
    flow.github.discover_calls.clear()

    outcome = await flow.submit(
        "ENG-20", emitted.event.event_id, SHA_B, flow.verdict(SHA_B, branch, 0)
    )
    # The approval is recorded and STOPS: no merge, and no own-branch
    # pull-request discovery was ever attempted for it.
    assert outcome.kind == "deferred"
    assert "founding review" in outcome.reason
    assert flow.github.merge_calls == []
    assert flow.github.discover_calls == []

    row = flow.database.execute(
        "SELECT state, merge_sha, pr_number, stack_state, aggregate_pr_number, "
        "aggregate_revision FROM reviews WHERE issue_id = 'ENG-20'"
    ).fetchone()
    assert row["state"] == "approved"
    assert row["merge_sha"] is None
    assert row["stack_state"] == "pending"
    # The immutable identity is the aggregate pull request the SYSTEM
    # proved at admission -- never reviewer input.
    assert row["pr_number"] == AGGREGATE_PR
    assert row["aggregate_pr_number"] == AGGREGATE_PR
    assert row["aggregate_revision"] == designation.designation_revision


@pytest.mark.asyncio
async def test_no_resume_entry_merges_under_a_pending_or_stacked_member(
    flow: ProductionShapedFlow,
) -> None:
    """Packet 1, required test (b): startup/intake resume and merge-settle
    all converge on ``resume_settlements``; none of them may merge the
    aggregate pull request under the member review, pending or stacked."""

    await flow.merger.ensure_thread("demo")
    _seed_founding_review(flow, SHA_A)
    _designate_aggregate(flow, SHA_A)
    heads: dict[str, str] = {AGGREGATE_BRANCH: SHA_A}
    _rewire_stack_aware_admission(flow, heads, SHA_A)
    branch = _stage_member(flow, "ENG-20", SHA_B)
    heads[branch] = SHA_B
    emitted = await flow.emitter.emit(
        "demo", "ENG-20", verification=(("uv run pytest -q", "passed"),)
    )
    await flow.submit(
        "ENG-20", emitted.event.event_id, SHA_B, flow.verdict(SHA_B, branch, 0)
    )
    review_id = str(
        flow.database.execute(
            "SELECT review_id FROM reviews WHERE issue_id = 'ENG-20'"
        ).fetchone()["review_id"]
    )

    async def _resume_entries() -> None:
        # The startup/intake resume boundary and the merge-settle CLI
        # both call exactly this.
        outcomes = await flow.reviews.resume_settlements("demo")
        for outcome in outcomes:
            if outcome.review_id == review_id:
                assert outcome.state == "deferred"
        await flow.turns.recover_outstanding(("demo",))

    # --- pending
    await _resume_entries()
    assert flow.github.merge_calls == []

    # --- stacked: the Merger has recorded the incorporation, the
    # aggregate head has advanced, and the member is still not drivable.
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE reviews SET stack_state = 'stacked' WHERE review_id = ?",
            (review_id,),
        )
        connection.execute(
            "INSERT INTO aggregate_stack_members(project_key, pr_number, "
            "candidate_sha, issue_id, review_id, stacked_head_sha, position, "
            "incorporation_kind, state, stacked_at, "
            "updated_at) VALUES ('demo', ?, ?, 'ENG-20', ?, ?, 1, 'ancestor', "
            "'stacked', ?, ?)",
            (
                AGGREGATE_PR,
                SHA_B,
                review_id,
                SHA_C,
                NOW.isoformat(),
                NOW.isoformat(),
            ),
        )
        connection.execute(
            "UPDATE aggregate_pull_requests SET head_sha = ?, "
            "revision = revision + 1 WHERE project_key = 'demo'",
            (SHA_C,),
        )
    flow.github.full_pulls[AGGREGATE_PR] = _aggregate_pull(SHA_C)
    flow.github.open_pulls = (
        open_summary(
            number=AGGREGATE_PR, head_ref=AGGREGATE_BRANCH, head_sha=SHA_C
        ),
    )
    await _resume_entries()
    assert flow.github.merge_calls == []
    after = flow.database.execute(
        "SELECT state, merge_sha FROM reviews WHERE review_id = ?", (review_id,)
    ).fetchone()
    assert after["state"] == "approved"
    assert after["merge_sha"] is None


@pytest.mark.asyncio
async def test_self_resolving_aggregate_wait_defers_an_approved_verdict_not_rejects_it(
    flow: ProductionShapedFlow,
) -> None:
    """INFRA-372 correction (adversarial-review Critical finding).

    A stack candidate durably enqueued behind the designated aggregate
    pull request meets ``OpenPullRequestOccupied`` -- an ordinary,
    self-resolving wait (``review_intake.py``, since
    ``GitHubIntakeGate._designated_aggregate_pr``/``_repair_custody_pr``
    only ever recognize an 'accepting' designation, merge.py
    ~1193-1203) -- through the REAL ``MergerTurnService.submit_review``
    prevalidation, both while the aggregate is 'finalizing' and, later,
    genuinely 'settling': the outcome is ``admission_race`` (deferred,
    retryable), never a terminal ``SubmissionRejected``, the wake stays
    'delivered', and a replay of the identical submission is idempotent
    (the single durable ``submitted_verdicts`` row stays 'submitted',
    never duplicated, never terminally recorded --
    :meth:`MergerTurnService._is_settling_outcome`).

    Once the aggregate is admissible again (back to 'accepting') the
    IDENTICAL verdict -- Sol never submits a second one -- settles
    exactly once: one review row, bound as a genuine stack member, and
    the wake completes; a further replay after settlement stays
    idempotent too.
    """

    from hermes_orchestrator.merge import AggregatePrCoordinator
    from tests.test_merge import FakeGit as _FakeGit

    await flow.merger.ensure_thread("demo")
    _seed_founding_review(flow, SHA_A)
    _designate_aggregate(flow, SHA_A)
    heads: dict[str, str] = {AGGREGATE_BRANCH: SHA_A}
    _rewire_stack_aware_admission(flow, heads, SHA_A)

    coordinator = AggregatePrCoordinator(
        projects=flow.projects,
        github=flow.github,
        git=_FakeGit(),
        database=flow.database,
        now=lambda: NOW,
    )
    finalized = coordinator.finalize(
        "demo", pr_number=AGGREGATE_PR,
        expected_revision=coordinator.get("demo").revision,
    )
    assert finalized.state == "finalizing"

    branch = _stage_member(flow, "1ALL-3281", SHA_B)
    heads[branch] = SHA_B
    emitted = await flow.emitter.emit(
        "demo", "1ALL-3281", verification=(("uv run pytest -q", "ok"),)
    )
    assert emitted.delivery.delivered is True

    def submitted_rows() -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in flow.database.execute(
                "SELECT * FROM submitted_verdicts WHERE event_id = ?",
                (emitted.event.event_id,),
            ).fetchall()
        ]

    def wake_state() -> str:
        return str(
            flow.database.execute(
                "SELECT state FROM wake_deliveries WHERE project_key = "
                "'demo' AND event_id = ?",
                (emitted.event.event_id,),
            ).fetchone()["state"]
        )

    document = flow.verdict(SHA_B, branch, 0)

    # --- finalizing: an ordinary self-resolving wait, not a rejection.
    outcome = await flow.submit(
        "1ALL-3281", emitted.event.event_id, SHA_B, document
    )
    assert outcome.kind == "admission_race", outcome
    assert wake_state() == "delivered"
    finalizing_rows = submitted_rows()
    assert [row["state"] for row in finalizing_rows] == ["submitted"]

    # Replay of the identical submission while still finalizing is
    # idempotent: the single durable row is unchanged, no duplicate.
    replay = await flow.submit(
        "1ALL-3281", emitted.event.event_id, SHA_B, document
    )
    assert replay.kind == "admission_race", replay
    assert submitted_rows() == finalizing_rows
    assert wake_state() == "delivered"

    # --- settling: the founding merge has landed but this designation
    # is durably 'settling', not 'accepting' -- the SAME
    # ``OpenPullRequestOccupied`` self-resolving wait applies, still
    # never a rejection. (Reached here by the identical durable state a
    # real, unprovable-landing founding merge leaves -- see
    # ``tests/test_stacked_candidates.py``'s real-repository "crash after
    # the founding settle" recipe for that end-to-end mechanism; this
    # unit test is about ``submit_review``'s own prevalidation, so it
    # starts from that exact durable state directly.)
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE aggregate_pull_requests SET state = 'settling' "
            "WHERE project_key = 'demo'"
        )
    assert coordinator.get("demo").state == "settling"

    settling_outcome = await flow.submit(
        "1ALL-3281", emitted.event.event_id, SHA_B, document
    )
    assert settling_outcome.kind == "admission_race", settling_outcome
    assert wake_state() == "delivered"
    assert submitted_rows() == finalizing_rows

    # --- admissible again: the aggregate is back to 'accepting' (an
    # operator's ``aggregate-pr reconcile``, or a fresh designation cycle,
    # reaches exactly this durable state), so the IDENTICAL verdict --
    # never resubmitted -- settles exactly once.
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE aggregate_pull_requests SET state = 'accepting' "
            "WHERE project_key = 'demo'"
        )
    assert coordinator.get("demo").state == "accepting"

    settled = await flow.submit(
        "1ALL-3281", emitted.event.event_id, SHA_B, document
    )
    assert settled.kind == "deferred", settled
    assert "founding review" in settled.reason
    assert wake_state() == "completed"
    review_rows = flow.database.execute(
        "SELECT state, stack_state, aggregate_pr_number FROM reviews "
        "WHERE issue_id = '1ALL-3281'"
    ).fetchall()
    assert len(review_rows) == 1
    assert review_rows[0]["state"] == "approved"
    assert review_rows[0]["stack_state"] == "pending"
    assert review_rows[0]["aggregate_pr_number"] == AGGREGATE_PR

    # A further replay after settlement is idempotent: no second verdict,
    # no duplicate review.
    post_settle_replay = await flow.submit(
        "1ALL-3281", emitted.event.event_id, SHA_B, document
    )
    assert post_settle_replay.kind == "deferred", post_settle_replay
    assert (
        flow.database.scalar(
            "SELECT count(*) FROM reviews WHERE issue_id = '1ALL-3281'"
        )
        == 1
    )


@pytest.mark.asyncio
async def test_structural_rejection_still_raises_during_a_self_resolving_wait(
    flow: ProductionShapedFlow,
) -> None:
    """A genuinely structural rejection -- incomplete implementer
    provenance for a corrected candidate SHA, one of the four named
    structural cases (stale sha, foreign repo, correction binding,
    provenance) -- is NOT swallowed by the INFRA-372 self-resolving-wait
    deferral above: it still raises ``SubmissionRejected`` with zero
    durable writes (whole-row comparison), even while the aggregate sits
    in the exact same 'finalizing' window that defers an ordinary
    approval of the delivered candidate."""

    from hermes_orchestrator.merge import AggregatePrCoordinator
    from tests.test_merge import FakeGit as _FakeGit

    await flow.merger.ensure_thread("demo")
    _seed_founding_review(flow, SHA_A)
    _designate_aggregate(flow, SHA_A)
    heads: dict[str, str] = {AGGREGATE_BRANCH: SHA_A}
    _rewire_stack_aware_admission(flow, heads, SHA_A)

    coordinator = AggregatePrCoordinator(
        projects=flow.projects,
        github=flow.github,
        git=_FakeGit(),
        database=flow.database,
        now=lambda: NOW,
    )
    coordinator.finalize(
        "demo", pr_number=AGGREGATE_PR,
        expected_revision=coordinator.get("demo").revision,
    )

    branch = _stage_member(flow, "1ALL-3281", SHA_B)
    heads[branch] = SHA_B
    emitted = await flow.emitter.emit(
        "demo", "1ALL-3281", verification=(("uv run pytest -q", "ok"),)
    )

    def table_rows(table: str) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in flow.database.execute(f"SELECT * FROM {table}").fetchall()
        ]

    before_submitted = table_rows("submitted_verdicts")
    before_reviews = table_rows("reviews")

    # SHA_C carries no provenance capture at all for this issue (only
    # SHA_B, the delivered candidate, was seeded one) -- a genuine
    # structural defect, never one of the self-resolving aggregate waits.
    with pytest.raises(SubmissionRejected):
        await flow.submit(
            "1ALL-3281", emitted.event.event_id, SHA_C,
            flow.verdict(SHA_C, branch, 0),
        )

    assert table_rows("submitted_verdicts") == before_submitted
    assert table_rows("reviews") == before_reviews
    assert (
        flow.database.execute(
            "SELECT state FROM wake_deliveries WHERE project_key = 'demo' "
            "AND event_id = ?",
            (emitted.event.event_id,),
        ).fetchone()["state"]
        == "delivered"
    )


# --- INFRA-288 (Sol correction b0507ba1): the durable founding lifecycle
# and the durable admission binding, driven end to end through the REAL
# ``MergerTurnService.submit_review`` entry point and the supported
# ``aggregate-pr`` service methods over a REAL, disposable git repository.
# No direct ``ReviewService.record_verdict`` call and no SQL-seeded review
# row appears anywhere below.


@dataclass(frozen=True, slots=True)
class _RealStack:
    """A real git checkout shaped like the production aggregate stack."""

    checkout: Path
    base: str
    founder: str
    member_one: str
    member_two: str
    combined_one: str
    combined_two: str
    squash_sha: str
    truncated_head: str
    #: Sol correction ad0a8238 packet 1: two further REAL commits on the
    #: aggregate branch's own line of development. ``founder_corrected``
    #: is the rework of the founding candidate (the head the branch moves
    #: to after a ``corrections_required`` verdict); ``founder_hijacked``
    #: is an out-of-band replacement of that same branch that no
    #: designation ever authorized.
    founder_corrected: str
    founder_hijacked: str
    corrected_squash_sha: str
    #: Sol correction 18c2b69e packet 1: the corrected founding candidate
    #: for an aggregate that has ALREADY stacked a member. It sits on top
    #: of ``combined_one``, so it is strictly CUMULATIVE over the tracked
    #: head and over that member's own recorded combined head.
    #: ``corrected_cumulative_squash_sha`` is a REAL squash of it whose
    #: tree is byte-identical and which is reachable from ``origin/main``.
    #: ``corrected_with_member_two`` / its squash are the same shape for
    #: a member stacked AFTER the re-founding.
    founder_corrected_cumulative: str
    corrected_cumulative_squash_sha: str
    corrected_with_member_two: str
    corrected_with_member_two_squash_sha: str
    #: Sol correction d3b8d453: a SECOND corrected founding candidate on
    #: top of ``founder_corrected_cumulative`` -- the head a second
    #: re-founding moves to after the first corrected founder is itself
    #: returned ``corrections_required``. Strictly cumulative over the
    #: tracked head and over member one's recorded combined head, with a
    #: REAL squash landing of its own.
    founder_corrected_cumulative_second: str
    corrected_cumulative_second_squash_sha: str
    #: The race matrix's chain of corrected heads.
    founder_corrected_drop: str
    founder_corrected_over_member_two: str
    founder_corrected_final: str


def _build_real_stack(tmp_path: Path) -> _RealStack:
    """``main`` + a founder branch + two independent member branches.

    ``combined_one`` is the founder's head with member one merged in;
    ``combined_two`` adds member two CUMULATIVELY on top of it.
    ``truncated_head`` is the packet-3 counter-example: it contains
    member two but drops ``combined_one`` entirely.
    """

    from tests.test_stacked_candidates import _commit, _git

    origin = tmp_path / "stack-origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "-b", "main")
    checkout = tmp_path / "stack-checkout"
    checkout.mkdir()
    _git(checkout, "init", "-b", "main")
    _git(checkout, "remote", "add", "origin", str(origin))

    base = _commit(checkout, "README.md", "integrated base\n", "initial")
    _git(checkout, "push", "origin", "main")

    _git(checkout, "checkout", "-b", AGGREGATE_BRANCH)
    founder = _commit(checkout, "founder.py", "f = 1\n", "founding candidate")
    _git(checkout, "push", "origin", AGGREGATE_BRANCH)

    # Sol correction ad0a8238 packet 1: the aggregate branch's own head
    # can move -- legitimately, to a CORRECTED founding candidate, and
    # illegitimately, to an out-of-band replacement. Both are real
    # commits so every head proof below runs against real git.
    _git(checkout, "checkout", "-b", "founder-corrected", founder)
    founder_corrected = _commit(
        checkout, "founder_fix.py", "fix = 1\n", "corrected founding candidate"
    )
    _git(checkout, "push", "origin", "founder-corrected")
    _git(checkout, "checkout", "-b", "founder-hijacked", founder)
    founder_hijacked = _commit(
        checkout, "founder.py", "f = 99\n", "out-of-band founding head"
    )
    _git(checkout, "push", "origin", "founder-hijacked")

    _git(checkout, "checkout", "main")
    _git(checkout, "checkout", "-b", "feature/eng-20")
    member_one = _commit(checkout, "one.py", "one = 1\n", "member one")
    _git(checkout, "push", "origin", "feature/eng-20")

    _git(checkout, "checkout", "main")
    _git(checkout, "checkout", "-b", "feature/eng-21")
    member_two = _commit(checkout, "two.py", "two = 1\n", "member two")
    _git(checkout, "push", "origin", "feature/eng-21")

    _git(checkout, "checkout", AGGREGATE_BRANCH)
    _git(checkout, "merge", "--no-ff", "-m", "stack member one", "feature/eng-20")
    combined_one = _git(checkout, "rev-parse", "HEAD")
    _git(checkout, "merge", "--no-ff", "-m", "stack member two", "feature/eng-21")
    combined_two = _git(checkout, "rev-parse", "HEAD")
    _git(checkout, "push", "origin", AGGREGATE_BRANCH)

    # Packet 3's counter-example: member two on the founder alone, so the
    # tracked prior head (``combined_one``) is genuinely dropped.
    _git(checkout, "checkout", "-b", "truncated", founder)
    _git(checkout, "merge", "--no-ff", "-m", "drop member one", "feature/eng-21")
    truncated_head = _git(checkout, "rev-parse", "HEAD")

    # Sol correction 18c2b69e packet 1: the CORRECTED founding candidate
    # for an aggregate that has already stacked member one -- it sits on
    # top of ``combined_one``, so the tracked head (and the member's own
    # recorded combined head) is genuinely preserved by it.
    _git(checkout, "checkout", "-b", "founder-corrected-cumulative", combined_one)
    founder_corrected_cumulative = _commit(
        checkout, "founder_fix.py", "fix = 1\n", "corrected founder over member one"
    )
    _git(checkout, "push", "origin", "founder-corrected-cumulative")
    # Sol correction d3b8d453: the SECOND corrected founder, on top of the
    # first one, for the aggregate whose first corrected founder is itself
    # returned ``corrections_required`` after a premature finalization was
    # refused. Cumulative over the tracked head and over member one.
    _git(
        checkout, "checkout", "-b", "founder-corrected-cumulative-two",
        founder_corrected_cumulative,
    )
    founder_corrected_cumulative_second = _commit(
        checkout, "founder_fix5.py", "fix5 = 1\n",
        "second corrected founder over member one",
    )
    _git(checkout, "push", "origin", "founder-corrected-cumulative-two")
    # And the corrected founder with member TWO stacked on top of it --
    # the member published AFTER a re-founding.
    _git(checkout, "checkout", "-b", "corrected-with-member-two", founder_corrected)
    _git(checkout, "merge", "--no-ff", "-m", "stack member two", "feature/eng-21")
    corrected_with_member_two = _git(checkout, "rev-parse", "HEAD")

    # The race matrix's chain of corrected heads: member one published on
    # top of the corrected founder, a SECOND correction on top of that
    # correction (with member one republished on top of IT), a corrected
    # head that drops the tracked combined head outright, and a third
    # correction that is properly cumulative over it.
    _git(checkout, "checkout", "-b", "founder-corrected-drop", founder_corrected)
    founder_corrected_drop = _commit(
        checkout, "founder_fix2.py", "fix2 = 1\n",
        "corrected founder dropping member two",
    )
    _git(
        checkout, "checkout", "-b", "founder-corrected-over-two",
        corrected_with_member_two,
    )
    founder_corrected_over_member_two = _commit(
        checkout, "founder_fix3.py", "fix3 = 1\n", "corrected founder over member two"
    )
    _git(
        checkout, "checkout", "-b", "founder-corrected-final",
        founder_corrected_over_member_two,
    )
    founder_corrected_final = _commit(
        checkout, "founder_fix4.py", "fix4 = 1\n", "final corrected founder"
    )

    _git(checkout, "checkout", "main")
    _git(checkout, "merge", "--squash", combined_two)
    _git(checkout, "commit", "-m", "squash merge the aggregate PR")
    squash_sha = _git(checkout, "rev-parse", "HEAD")
    # A REAL squash landing of the CORRECTED founding candidate -- the
    # exact head ``redesignate`` + ``finalize`` authorize. Both squashes
    # live on the integration branch, so either merge SHA is genuinely
    # reachable from ``origin/main`` for the landing proof.
    _git(checkout, "merge", "--squash", founder_corrected)
    _git(checkout, "commit", "-m", "squash merge the corrected founder")
    corrected_squash_sha = _git(checkout, "rev-parse", "HEAD")
    # Sol correction 18c2b69e packet 1's landings. Each squash is built
    # from the integration BASE, so its tree is byte-identical to the
    # combined head it lands (exactly what GitHub's squash produces for a
    # freshly based pull request) -- and each is then merged into ``main``
    # so it is genuinely reachable from ``origin/main`` for the landing
    # proof, without disturbing the two squashes above.
    _git(checkout, "checkout", "-b", "squash-corrected-cumulative", base)
    _git(checkout, "merge", "--squash", founder_corrected_cumulative)
    _git(checkout, "commit", "-m", "squash merge the corrected cumulative head")
    corrected_cumulative_squash_sha = _git(checkout, "rev-parse", "HEAD")
    _git(checkout, "checkout", "-b", "squash-corrected-member-two", base)
    _git(checkout, "merge", "--squash", corrected_with_member_two)
    _git(checkout, "commit", "-m", "squash merge the corrected head plus member two")
    corrected_with_member_two_squash_sha = _git(checkout, "rev-parse", "HEAD")
    _git(checkout, "checkout", "-b", "squash-corrected-cumulative-two", base)
    _git(checkout, "merge", "--squash", founder_corrected_cumulative_second)
    _git(checkout, "commit", "-m", "squash merge the second corrected head")
    corrected_cumulative_second_squash_sha = _git(checkout, "rev-parse", "HEAD")
    _git(checkout, "checkout", "main")
    _git(checkout, "merge", "--no-ff", "-m", "land corrected cumulative",
         "squash-corrected-cumulative")
    _git(checkout, "merge", "--no-ff", "-m", "land corrected plus member two",
         "squash-corrected-member-two")
    _git(checkout, "merge", "--no-ff", "-m", "land the second corrected head",
         "squash-corrected-cumulative-two")
    _git(checkout, "push", "origin", "main")
    _git(checkout, "checkout", AGGREGATE_BRANCH)
    assert (
        _git(checkout, "rev-parse", f"{founder_corrected_cumulative}^{{tree}}")
        == _git(checkout, "rev-parse", f"{corrected_cumulative_squash_sha}^{{tree}}")
    )
    assert (
        _git(checkout, "rev-parse", f"{corrected_with_member_two}^{{tree}}")
        == _git(
            checkout,
            "rev-parse",
            f"{corrected_with_member_two_squash_sha}^{{tree}}",
        )
    )
    assert (
        _git(checkout, "rev-parse", f"{founder_corrected_cumulative_second}^{{tree}}")
        == _git(
            checkout,
            "rev-parse",
            f"{corrected_cumulative_second_squash_sha}^{{tree}}",
        )
    )
    return _RealStack(
        checkout,
        base,
        founder,
        member_one,
        member_two,
        combined_one,
        combined_two,
        squash_sha,
        truncated_head,
        founder_corrected,
        founder_hijacked,
        corrected_squash_sha,
        founder_corrected_cumulative,
        corrected_cumulative_squash_sha,
        corrected_with_member_two,
        corrected_with_member_two_squash_sha,
        founder_corrected_cumulative_second,
        corrected_cumulative_second_squash_sha,
        founder_corrected_drop,
        founder_corrected_over_member_two,
        founder_corrected_final,
    )


def _use_real_repository(flow: ProductionShapedFlow, repo: _RealStack) -> None:
    """Point every composed service at the REAL checkout.

    ``flow.projects`` is the one dict object every service captured, so
    replacing the project in place rewires the intake gate, the merge
    prover, the coordinator and the turn service at once.
    """

    from hermes_orchestrator.git import GitVerifier

    flow.projects["demo"] = flow.projects["demo"].model_copy(
        update={"repo_path": repo.checkout}
    )
    flow.reviews._merge = IntegrationMerge(
        projects=flow.projects, github=flow.github, git=GitVerifier()
    )


def _set_aggregate_pull(
    flow: ProductionShapedFlow, head_sha: str, *, ci: str = "success"
) -> None:
    """The project's ONE open pull request: the aggregate PR.

    INFRA-361 (Sol correction 0d222b2c packet 1): a published aggregate
    head also gets its exact-head CI answer on the flow's REAL
    ``FakeStatusPort`` -- the same port the merge window reconciles
    through and the one the founding merge gate now reads. Without it the
    gate's default answer for an unseeded sha is ``nonterminal``, which it
    classifies as ``pending`` and refuses on. Pass ``ci=`` to drive a
    different gate outcome for that head.
    """

    flow.github.open_pulls = (
        open_summary(
            number=AGGREGATE_PR, head_ref=AGGREGATE_BRANCH, head_sha=head_sha
        ),
    )
    flow.github.full_pulls = {AGGREGATE_PR: _aggregate_pull(head_sha)}
    flow.ci.results[head_sha] = CiCheck(
        outcome=ci, reason=f"aggregate head {head_sha[:8]} {ci}"
    )


def _real_coordinator(flow: ProductionShapedFlow) -> Any:
    from hermes_orchestrator.git import GitVerifier
    from hermes_orchestrator.merge import AggregatePrCoordinator

    return AggregatePrCoordinator(
        projects=flow.projects,
        github=flow.github,
        git=GitVerifier(),
        database=flow.database,
        now=lambda: NOW,
    )


def _wire_real_stack_admission(
    flow: ProductionShapedFlow,
    repo: _RealStack,
    heads: dict[str, str],
    *,
    wire_emitter: bool = False,
) -> None:
    """Compose admission exactly as ``merge_flow.build_merge_flow`` does --
    the durable database plus a REAL ancestry verifier over the real
    checkout.

    ``wire_emitter`` additionally hands the SAME composed gate to the
    candidate emitter, which is exactly what ``merge_flow`` does in
    production (one ``intake_gate`` object is passed to both
    ``CandidateAdmission`` and ``CandidateEmitter``). Off by default so
    every existing caller keeps its exact prior composition.
    """

    from hermes_orchestrator.ci_window import CircleCiIntakeGate
    from hermes_orchestrator.git import GitVerifier
    from hermes_orchestrator.merge import GitHubIntakeGate
    from hermes_orchestrator.review_intake import (
        CandidateAdmission,
        CompositeIntakeGate,
    )

    gate = CompositeIntakeGate(
        (
            CircleCiIntakeGate(flow.window, corrections=flow.outbox),
            GitHubIntakeGate(
                projects=flow.projects,
                github=flow.github,
                database=flow.database,
                git=GitVerifier(),
            ),
        )
    )
    flow.admission = CandidateAdmission(
        channels=flow.merger,
        manifest_root=flow.manifest_root,
        branch_head=lambda project_key, branch: heads.get(branch, ""),
        base_policy=lambda project_key, base_sha: base_sha == repo.base,
        intake_gate=gate,
    )
    if wire_emitter:
        flow.emitter._intake_gate = gate
    flow.turns = flow.new_turns(flow.merger, flow.rpc)


def _stage_real(
    flow: ProductionShapedFlow, repo: _RealStack, issue_id: str, sha: str, branch: str
) -> None:
    """Stage one candidate for the REAL emitter, against the real base."""

    from hermes_orchestrator.domain import AdmissionRequest

    try:
        flow.queue.get(issue_id)
    except KeyError:
        flow.queue.admit(
            AdmissionRequest(
                issue_id=issue_id,
                project_key="demo",
                linear_priority=1,
                admitted_by="operator",
                instruction_id=f"chat-{issue_id}",
            )
        )
    flow.git_runner.responses = {
        ("status", "--porcelain"): "",
        ("rev-parse", "HEAD"): sha + "\n",
        ("rev-parse", "--abbrev-ref", "HEAD"): branch + "\n",
        ("fetch", "--", "origin", "main"): "",
        ("fetch", "--", "origin", branch): "",
        ("rev-parse", f"origin/{branch}"): sha + "\n",
        ("merge-base", "HEAD", "origin/main"): repo.base + "\n",
        ("diff", "--name-only", repo.base, sha): "src/app.py\n",
    }


async def _submit_through_production(
    flow: ProductionShapedFlow,
    repo: _RealStack,
    heads: dict[str, str],
    *,
    issue_id: str,
    sha: str,
    branch: str,
    defect: bool = False,
) -> Any:
    """Emit a real wake and judge it through the REAL submit-review path.

    ``defect`` submits a ``corrections_required`` verdict instead of an
    approval -- the SAME entry point, the same admitted candidate, and
    (INFRA-445) the same ``stack_state='pending'`` mirror write, since
    ``record_verdict_in`` writes the consumed stack binding for either
    verdict.
    """

    heads[branch] = sha
    _stage_real(flow, repo, issue_id, sha, branch)
    emitted = await flow.emitter.emit(
        "demo", issue_id, verification=(("uv run pytest -q", "passed"),)
    )
    assert emitted.delivery.delivered is True
    return await flow.submit(
        issue_id,
        emitted.event.event_id,
        sha,
        flow.verdict(sha, branch, 0, defect=defect),
    )


def _review_by_sha(flow: ProductionShapedFlow, reviewed_sha: str) -> Any:
    """The ONE review row for an exact candidate (INFRA-445).

    ``_review_row`` orders by ``created_at``, which every row in a frozen-
    clock flow shares; a reworked issue has several rows, so each is
    addressed by the candidate it reviewed instead.
    """

    return flow.database.execute(
        "SELECT * FROM reviews WHERE reviewed_sha = ?", (reviewed_sha,)
    ).fetchone()


def _review_row(flow: ProductionShapedFlow, issue_id: str) -> Any:
    return flow.database.execute(
        "SELECT * FROM reviews WHERE issue_id = ? ORDER BY created_at DESC "
        "LIMIT 1",
        (issue_id,),
    ).fetchone()


async def _every_recovery_entry(flow: ProductionShapedFlow) -> None:
    """The three production settlement-resume entries, back to back.

    ``ReviewService.resume_settlements`` is what daemon startup/reopen and
    the ``merge-settle`` CLI both call; ``recover_outstanding`` is the
    intake-boundary resume the turn service performs.
    """

    await flow.reviews.resume_settlements("demo")
    await flow.turns.recover_outstanding(("demo",))
    await flow.reviews.reconcile_stacked_candidates("demo")


@pytest.mark.asyncio
async def test_founder_is_designated_early_and_approved_through_submit_review(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Sol correction b0507ba1 packet 1, required test (a).

    The founding candidate goes from an open pull request all the way
    through the REAL ``MergerTurnService.submit_review`` path and the
    supported ``aggregate-pr designate`` service method, with no direct
    ``record_verdict`` call and no SQL-seeded review row. Its approval is
    fully persisted, its founding identity is bound atomically, nothing
    merges, and the pull request stays OPEN for stacking.
    """

    repo = _build_real_stack(tmp_path)
    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)

    # Designation runs FIRST -- as soon as the founding candidate's pull
    # request exists. No review row exists yet, so the founding CANDIDATE
    # is what gets bound.
    coordinator = _real_coordinator(flow)
    designation = coordinator.designate("demo", AGGREGATE_PR, by="operator")
    assert designation.state == "accepting"
    assert designation.founding_review_id is None
    assert designation.founding_candidate_sha == repo.founder

    heads: dict[str, str] = {}
    _wire_real_stack_admission(flow, repo, heads)
    outcome = await _submit_through_production(
        flow, repo, heads,
        issue_id="ENG-1", sha=repo.founder, branch=AGGREGATE_BRANCH,
    )

    # The approval is recorded and STOPS at the durable lifecycle fence.
    assert outcome.kind == "deferred"
    assert "accepting members" in outcome.reason
    assert flow.github.merge_calls == []

    row = _review_row(flow, "ENG-1")
    assert row["state"] == "approved"
    assert row["merge_sha"] is None
    assert row["pr_number"] == AGGREGATE_PR
    assert row["stack_state"] is None  # the founder is never a member

    # The founding identity was filled ATOMICALLY with the review row.
    aggregate = coordinator.get("demo")
    assert aggregate.founding_review_id == str(row["review_id"])
    assert aggregate.state == "accepting"
    assert aggregate.finalized_head_sha is None

    # And the pull request is still open, at its own head, ready to stack.
    assert flow.github.full_pulls[AGGREGATE_PR].state == "open"
    assert flow.github.full_pulls[AGGREGATE_PR].merged is False
    assert aggregate.head_sha == repo.founder

    # Every settlement-resume entry agrees: still nothing merges.
    await _every_recovery_entry(flow)
    assert flow.github.merge_calls == []
    assert coordinator.get("demo").state == "accepting"


@pytest.mark.asyncio
async def test_two_members_approve_and_nothing_merges_or_closes_before_finalize(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Sol correction b0507ba1 packet 1, required test (b).

    Two independent members are approved through the REAL submit-review
    path and stacked through the supported aggregate commands, with every
    startup/intake/merge-settle reconciliation entry run BETWEEN each
    step. Nothing merges and the aggregate never closes until
    ``aggregate-pr finalize`` authorizes an exact combined head -- and
    finalization itself is refused while any member obligation is still
    outstanding.
    """

    from hermes_orchestrator.merge import AggregatePrNotFinalized

    repo = _build_real_stack(tmp_path)
    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)
    coordinator = _real_coordinator(flow)
    coordinator.designate("demo", AGGREGATE_PR, by="operator")
    heads: dict[str, str] = {}
    _wire_real_stack_admission(flow, repo, heads)
    await _submit_through_production(
        flow, repo, heads,
        issue_id="ENG-1", sha=repo.founder, branch=AGGREGATE_BRANCH,
    )
    await _every_recovery_entry(flow)

    for issue_id, sha, branch, combined in (
        ("ENG-20", repo.member_one, "feature/eng-20", repo.combined_one),
        ("ENG-21", repo.member_two, "feature/eng-21", repo.combined_two),
    ):
        outcome = await _submit_through_production(
            flow, repo, heads, issue_id=issue_id, sha=sha, branch=branch
        )
        assert outcome.kind == "deferred"
        member_row = _review_row(flow, issue_id)
        assert member_row["state"] == "approved"
        assert member_row["stack_state"] == "pending"
        assert member_row["aggregate_pr_number"] == AGGREGATE_PR
        await _every_recovery_entry(flow)
        assert flow.github.merge_calls == []

        # Finalization is refused while this member is approved but not
        # yet stacked -- the combined head it would authorize does not
        # contain work the system has already bound to the aggregate.
        with pytest.raises(AggregatePrNotFinalized, match="stack_state='pending'"):
            coordinator.finalize(
                "demo", pr_number=AGGREGATE_PR,
                expected_revision=coordinator.get("demo").revision,
            )

        current = coordinator.get("demo")
        coordinator.prepare(
            "demo", pr_number=AGGREGATE_PR, candidate_sha=sha,
            combined_head_sha=combined, expected_revision=current.revision,
        )
        _set_aggregate_pull(flow, combined)
        member = coordinator.stack(
            "demo", pr_number=AGGREGATE_PR, candidate_sha=sha,
            combined_head_sha=combined,
        )
        assert member.state == "stacked"
        await _every_recovery_entry(flow)
        assert flow.github.merge_calls == []
        assert coordinator.get("demo").state == "accepting"

    # Two members, cumulative, nothing merged, nothing closed.
    assert [m.candidate_sha for m in coordinator.members("demo", AGGREGATE_PR)] == [
        repo.member_one,
        repo.member_two,
    ]
    assert coordinator.get("demo").head_sha == repo.combined_two
    assert flow.github.merge_calls == []
    for issue_id in ("ENG-1", "ENG-20", "ENG-21"):
        assert _review_row(flow, issue_id)["merge_sha"] is None


@pytest.mark.asyncio
async def test_finalize_then_merge_settles_the_founder_and_every_member_once(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Sol correction b0507ba1 packet 1, required test (c).

    Finalize through the supported path, merge through the ordinary
    settlement-resume entry, and prove the exact founder and every member
    settle exactly once -- each through its own completion gate.
    """

    repo = _build_real_stack(tmp_path)
    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)
    coordinator = _real_coordinator(flow)
    coordinator.designate("demo", AGGREGATE_PR, by="operator")
    heads: dict[str, str] = {}
    _wire_real_stack_admission(flow, repo, heads)
    await _submit_through_production(
        flow, repo, heads,
        issue_id="ENG-1", sha=repo.founder, branch=AGGREGATE_BRANCH,
    )
    for issue_id, sha, branch, combined in (
        ("ENG-20", repo.member_one, "feature/eng-20", repo.combined_one),
        ("ENG-21", repo.member_two, "feature/eng-21", repo.combined_two),
    ):
        await _submit_through_production(
            flow, repo, heads, issue_id=issue_id, sha=sha, branch=branch
        )
        coordinator.prepare(
            "demo", pr_number=AGGREGATE_PR, candidate_sha=sha,
            combined_head_sha=combined,
            expected_revision=coordinator.get("demo").revision,
        )
        _set_aggregate_pull(flow, combined)
        coordinator.stack(
            "demo", pr_number=AGGREGATE_PR, candidate_sha=sha,
            combined_head_sha=combined,
        )

    finalized = coordinator.finalize(
        "demo", pr_number=AGGREGATE_PR,
        expected_revision=coordinator.get("demo").revision,
    )
    assert finalized.state == "finalizing"
    assert finalized.finalized_head_sha == repo.combined_two

    # GitHub squashes: the merge commit's tree equals the combined head's
    # tree, and the combined head is NOT its ancestor -- proven for real.
    from hermes_orchestrator.github import MergeResult as _MergeResult

    flow.github.merge_result = _MergeResult(repo.squash_sha, already_merged=False)
    await _every_recovery_entry(flow)

    assert len(flow.github.merge_calls) == 1
    assert flow.github.merge_calls[0]["expected_head_sha"] == repo.combined_two
    founding_row = _review_row(flow, "ENG-1")
    assert flow.github.merge_calls[0]["effect_id"] == (
        f"merge:{founding_row['review_id']}"
    )

    for issue_id, sha in (
        ("ENG-1", repo.founder),
        ("ENG-20", repo.member_one),
        ("ENG-21", repo.member_two),
    ):
        row = _review_row(flow, issue_id)
        assert row["state"] == "merged"
        assert row["merge_sha"] == repo.squash_sha
        assert row["reviewed_sha"] == sha
        # Exactly once: one proven-merge receipt per review, ever.
        assert flow.database.execute(
            "SELECT count(*) AS n FROM events WHERE event_type = 'merge.proven' "
            "AND aggregate_id = ?",
            (str(row["review_id"]),),
        ).fetchone()["n"] == 1
    assert [m.state for m in coordinator.members("demo", AGGREGATE_PR)] == [
        "integrated",
        "integrated",
    ]
    assert coordinator.get("demo").state == "closed"

    # Replaying every recovery entry settles nothing a second time.
    await _every_recovery_entry(flow)
    assert len(flow.github.merge_calls) == 1


@pytest.mark.asyncio
async def test_release_refuses_with_an_admitted_wake_and_with_a_pending_review(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Sol correction b0507ba1 packet 2, required test (b).

    ``release`` counts ALL nonterminal bound obligations. Both an admitted
    stack wake that has not been reviewed yet and an approved review still
    in ``stack_state='pending'`` refuse it, with ZERO state change.
    """

    from hermes_orchestrator.merge import AggregatePrConflict

    repo = _build_real_stack(tmp_path)
    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)
    coordinator = _real_coordinator(flow)
    coordinator.designate("demo", AGGREGATE_PR, by="operator")
    heads: dict[str, str] = {}
    _wire_real_stack_admission(flow, repo, heads)
    await _submit_through_production(
        flow, repo, heads,
        issue_id="ENG-1", sha=repo.founder, branch=AGGREGATE_BRANCH,
    )

    def _snapshot() -> tuple[Any, ...]:
        return (
            dict(
                flow.database.execute(
                    "SELECT * FROM aggregate_pull_requests WHERE "
                    "project_key = 'demo'"
                ).fetchone()
            ),
            [
                dict(row)
                for row in flow.database.execute(
                    "SELECT * FROM reviews ORDER BY review_id"
                ).fetchall()
            ],
            [
                dict(row)
                for row in flow.database.execute(
                    "SELECT * FROM wake_deliveries ORDER BY event_id"
                ).fetchall()
            ],
        )

    # --- an ADMITTED stack wake, with no review row yet.
    heads["feature/eng-20"] = repo.member_one
    _stage_real(flow, repo, "ENG-20", repo.member_one, "feature/eng-20")
    emitted = await flow.emitter.emit(
        "demo", "ENG-20", verification=(("uv run pytest -q", "passed"),)
    )
    admitted = flow.admission.admit(
        "demo", emitted.event, received_generation=1
    )
    assert admitted.stack_binding is not None
    assert _review_row(flow, "ENG-20") is None

    before = _snapshot()
    with pytest.raises(AggregatePrConflict, match="admitted stack wake"):
        coordinator.release("demo")
    assert _snapshot() == before

    # --- and an approved, stack-pending review.
    submitted = await flow.submit(
        "ENG-20", emitted.event.event_id, repo.member_one,
        flow.verdict(repo.member_one, "feature/eng-20", 0),
    )
    assert submitted.kind == "deferred"
    assert _review_row(flow, "ENG-20")["stack_state"] == "pending"
    before = _snapshot()
    with pytest.raises(AggregatePrConflict, match="stack_state='pending'"):
        coordinator.release("demo")
    assert _snapshot() == before


@pytest.mark.asyncio
async def test_a_corrections_verdict_binds_no_stack_membership_at_all(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """INFRA-445 slice D: the counter-example, pinned.

    ``docs/infra-445-diagnosis.md`` section 3.1(a) claims that a
    ``corrections_required`` verdict lands a ``stack_state='pending'``
    row, so that designating an aggregate would strand it on the FIRST
    corrections verdict. That is wrong for every production entry point,
    and this test is the proof.

    ``reviews.record_verdict_in`` does write the mirror for either
    verdict -- but only from ``admitted.stack_binding``, and INFRA-212
    admits a ``corrections_required`` candidate with
    ``external_gates=False`` (``merger_turns.py`` ``needs_external =
    document.verdict == "approved"``, passed to
    ``CandidateAdmission.admit`` and ``validate_only``).
    ``review_intake._run_checks`` returns the binding as ``None`` on that
    half (``if not external_gates: return snapshot, manifest, channel,
    drift, None``), because a correction crosses no external boundary.
    So a corrections verdict is never bound to an aggregate, writes no
    mirror, and is no obligation: the REACHABLE leak is the reworked
    approval of section 3.1(b), covered by the test below.

    This test therefore does not exercise the narrowed reader; it pins
    the behaviour the narrowing was not needed for, so that re-enabling
    external gates for corrections cannot silently reintroduce the claim.
    """

    repo = _build_real_stack(tmp_path)
    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)
    coordinator = _real_coordinator(flow)
    coordinator.designate("demo", AGGREGATE_PR, by="operator")
    heads: dict[str, str] = {}
    _wire_real_stack_admission(flow, repo, heads)
    await _submit_through_production(
        flow, repo, heads,
        issue_id="ENG-1", sha=repo.founder, branch=AGGREGATE_BRANCH,
    )

    outcome = await _submit_through_production(
        flow, repo, heads,
        issue_id="ENG-20", sha=repo.member_one, branch="feature/eng-20",
        defect=True,
    )
    assert outcome.kind == "corrections_required"
    assert flow.github.merge_calls == []

    member = _review_by_sha(flow, repo.member_one)
    assert (
        member["state"],
        member["stack_state"],
        member["aggregate_pr_number"],
        member["pr_number"],
        member["merge_sha"],
    ) == ("corrections_required", None, None, 0, None)

    before = [
        dict(row)
        for row in flow.database.execute(
            "SELECT * FROM reviews ORDER BY review_id"
        ).fetchall()
    ]
    coordinator.release("demo")
    released = coordinator.get("demo")
    assert released.state == "closed"
    assert released.designation_revision == 2
    # No compensating clear runs anywhere: the rows are byte-identical.
    assert [
        dict(row)
        for row in flow.database.execute(
            "SELECT * FROM reviews ORDER BY review_id"
        ).fetchall()
    ] == before
    # (No recovery sweep here: a CLOSED designation deliberately frees
    # the founder's OWN approved review to merge its own pull request,
    # which is the release contract and not this test's subject.)


@pytest.mark.asyncio
async def test_a_reworked_member_never_blocks_the_finalization_it_left_behind(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """INFRA-445 slice D: approved -> corrections_required -> reworked ->
    approved -> stacked -> finalized, through production entry points.

    ``record_verdict_in``'s supersede statement retires the previous
    review to ``state='superseded'`` and does NOT touch ``stack_state``,
    so each rework leaves a permanently unstackable
    ``stack_state='pending'`` row behind. The narrowed readers count only
    the ONE approved, unmerged member -- the row
    ``_bound_member_review`` can actually advance -- so the guard still
    refuses before the member is stacked and the leftovers never refuse
    after it is.
    """

    from hermes_orchestrator.merge import AggregatePrNotFinalized
    from tests.test_stacked_candidates import _commit, _git

    repo = _build_real_stack(tmp_path)
    # Two genuine rework candidates on the member's own branch, plus the
    # combined head that contains the FINAL one.
    _git(repo.checkout, "checkout", "feature/eng-20")
    member_reworked = _commit(
        repo.checkout, "one_rework.py", "rework = 1\n", "member one, reworked"
    )
    member_final = _commit(
        repo.checkout, "one_final.py", "final = 1\n", "member one, re-reworked"
    )
    _git(repo.checkout, "push", "origin", "feature/eng-20")
    _git(repo.checkout, "checkout", "-b", "combined-reworked", repo.founder)
    _git(
        repo.checkout, "merge", "--no-ff", "-m", "stack the reworked member",
        "feature/eng-20",
    )
    combined_reworked = _git(repo.checkout, "rev-parse", "HEAD")
    # The REAL squash landing of that combined head: built from the
    # integration base so its tree is byte-identical to the head it
    # lands, and merged into ``main`` so the landing proof can reach it.
    _git(repo.checkout, "checkout", "-b", "squash-reworked", repo.base)
    _git(repo.checkout, "merge", "--squash", "combined-reworked")
    _git(repo.checkout, "commit", "-m", "squash merge the reworked head")
    squash_reworked = _git(repo.checkout, "rev-parse", "HEAD")
    _git(repo.checkout, "checkout", "main")
    _git(
        repo.checkout, "merge", "--no-ff", "-m", "land the reworked head",
        "squash-reworked",
    )
    _git(repo.checkout, "push", "origin", "main")
    _git(repo.checkout, "checkout", AGGREGATE_BRANCH)

    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)
    coordinator = _real_coordinator(flow)
    coordinator.designate("demo", AGGREGATE_PR, by="operator")
    heads: dict[str, str] = {}
    _wire_real_stack_admission(flow, repo, heads)
    await _submit_through_production(
        flow, repo, heads,
        issue_id="ENG-1", sha=repo.founder, branch=AGGREGATE_BRANCH,
    )

    # 1. approved -- the live obligation.
    await _submit_through_production(
        flow, repo, heads,
        issue_id="ENG-20", sha=repo.member_one, branch="feature/eng-20",
    )
    assert _review_by_sha(flow, repo.member_one)["state"] == "approved"
    with pytest.raises(AggregatePrNotFinalized, match="1 approved review"):
        coordinator.finalize(
            "demo", pr_number=AGGREGATE_PR,
            expected_revision=coordinator.get("demo").revision,
        )

    # 2. corrections on the reworked candidate: the approval is superseded
    #    with its mirror intact, and the new row carries one too.
    await _submit_through_production(
        flow, repo, heads,
        issue_id="ENG-20", sha=member_reworked, branch="feature/eng-20",
        defect=True,
    )
    # 3. re-reworked and approved.
    await _submit_through_production(
        flow, repo, heads,
        issue_id="ENG-20", sha=member_final, branch="feature/eng-20",
    )
    assert [
        (
            str(row["reviewed_sha"]),
            str(row["state"]),
            row["stack_state"],
            row["merge_sha"],
        )
        for row in flow.database.execute(
            "SELECT * FROM reviews WHERE issue_id = 'ENG-20' "
            "ORDER BY reviewed_sha"
        ).fetchall()
    ] == sorted(
        [
            # THE leak (diagnosis 3.1b): the supersede statement retires
            # the approval and leaves its mirror behind for ever.
            (repo.member_one, "superseded", "pending", None),
            # No mirror at all: a corrections verdict is admitted with
            # ``external_gates=False`` and is never bound (see the test
            # above).
            (member_reworked, "superseded", None, None),
            (member_final, "approved", "pending", None),
        ]
    )

    # Exactly ONE obligation is counted -- the approved one -- not three.
    with pytest.raises(AggregatePrNotFinalized, match="1 approved review"):
        coordinator.finalize(
            "demo", pr_number=AGGREGATE_PR,
            expected_revision=coordinator.get("demo").revision,
        )
    await _every_recovery_entry(flow)
    assert flow.github.merge_calls == []

    # 4. stack the surviving approval through the supported commands.
    coordinator.prepare(
        "demo", pr_number=AGGREGATE_PR, candidate_sha=member_final,
        combined_head_sha=combined_reworked,
        expected_revision=coordinator.get("demo").revision,
    )
    _set_aggregate_pull(flow, combined_reworked)
    assert coordinator.stack(
        "demo", pr_number=AGGREGATE_PR, candidate_sha=member_final,
        combined_head_sha=combined_reworked,
    ).state == "stacked"

    # 5. Finalization is no longer blocked by the two leftovers.
    leftovers = [
        dict(row)
        for row in flow.database.execute(
            "SELECT * FROM reviews WHERE reviewed_sha IN (?, ?) "
            "ORDER BY reviewed_sha",
            (repo.member_one, member_reworked),
        ).fetchall()
    ]
    finalized = coordinator.finalize(
        "demo", pr_number=AGGREGATE_PR,
        expected_revision=coordinator.get("demo").revision,
    )
    assert finalized.state == "finalizing"
    assert finalized.finalized_head_sha == combined_reworked
    # ...and finalization did not touch them either.
    assert [
        dict(row)
        for row in flow.database.execute(
            "SELECT * FROM reviews WHERE reviewed_sha IN (?, ?) "
            "ORDER BY reviewed_sha",
            (repo.member_one, member_reworked),
        ).fetchall()
    ] == leftovers

    # 6. And the SECOND spelling of the same rule -- the closure residue
    #    in ``reviews._settle_aggregate_stack`` -- lets the designation
    #    close instead of holding it in 'settling' for ever. This is the
    #    reviews.py half of the fix, reached only through the founding
    #    merge and its member fan-out.
    from hermes_orchestrator.github import MergeResult as _MergeResult

    flow.github.merge_result = _MergeResult(squash_reworked, already_merged=False)
    await _every_recovery_entry(flow)

    assert len(flow.github.merge_calls) == 1
    assert flow.github.merge_calls[0]["expected_head_sha"] == combined_reworked
    for sha in (repo.founder, member_final):
        landed = _review_by_sha(flow, sha)
        assert (landed["state"], landed["merge_sha"]) == ("merged", squash_reworked)
    assert [m.state for m in coordinator.members("demo", AGGREGATE_PR)] == [
        "integrated"
    ]
    assert coordinator.get("demo").state == "closed"
    # The leftovers are still exactly as they were: no clear, no repair.
    assert [
        dict(row)
        for row in flow.database.execute(
            "SELECT * FROM reviews WHERE reviewed_sha IN (?, ?) "
            "ORDER BY reviewed_sha",
            (repo.member_one, member_reworked),
        ).fetchall()
    ] == leftovers
    # Replay-safe: every recovery entry again settles nothing twice.
    await _every_recovery_entry(flow)
    assert len(flow.github.merge_calls) == 1
    assert coordinator.get("demo").state == "closed"


@pytest.mark.asyncio
async def test_restart_between_admission_and_verdict_records_the_exact_binding(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Sol correction b0507ba1 packet 2, required test (c).

    The wake is admitted (its binding committed by the SAME transaction),
    the process restarts with no review row, and the resumed settlement
    records the EXACT pre-crash pull request, designation revision and
    admitted head -- read back from the durable wake identity, never from
    another mutable designation lookup.
    """

    repo = _build_real_stack(tmp_path)
    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)
    coordinator = _real_coordinator(flow)
    designation = coordinator.designate("demo", AGGREGATE_PR, by="operator")
    heads: dict[str, str] = {}
    _wire_real_stack_admission(flow, repo, heads)
    await _submit_through_production(
        flow, repo, heads,
        issue_id="ENG-1", sha=repo.founder, branch=AGGREGATE_BRANCH,
    )

    heads["feature/eng-20"] = repo.member_one
    _stage_real(flow, repo, "ENG-20", repo.member_one, "feature/eng-20")
    emitted = await flow.emitter.emit(
        "demo", "ENG-20", verification=(("uv run pytest -q", "passed"),)
    )
    flow.admission.admit("demo", emitted.event, received_generation=1)

    # The binding is DURABLE the instant the wake is admitted.
    wake_row = flow.database.execute(
        "SELECT stack_aggregate_pr_number AS pr, stack_aggregate_revision AS "
        "rev, stack_aggregate_head_sha AS head FROM wake_deliveries WHERE "
        "project_key = 'demo' AND event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()
    assert wake_row["pr"] == AGGREGATE_PR
    assert wake_row["rev"] == designation.designation_revision
    assert wake_row["head"] == repo.founder
    assert _review_row(flow, "ENG-20") is None

    # The restart: brand new service objects over the same database, with
    # no in-memory ``AdmittedCandidate`` anywhere.
    restarted_rpc = FakeRpc()
    restarted_merger = flow.new_merger(restarted_rpc)
    flow.turns = flow.new_turns(restarted_merger, restarted_rpc)
    flow.github.discover_calls.clear()

    # The verdict arrives after the restart, through the REAL submit path.
    outcome = await flow.submit(
        "ENG-20", emitted.event.event_id, repo.member_one,
        flow.verdict(repo.member_one, "feature/eng-20", 0),
        turns=flow.turns, merger=restarted_merger,
    )
    assert outcome.kind == "deferred"

    row = _review_row(flow, "ENG-20")
    assert row is not None
    assert row["state"] == "approved"
    assert row["stack_state"] == "pending"
    assert row["aggregate_pr_number"] == AGGREGATE_PR
    assert row["aggregate_revision"] == designation.designation_revision
    assert row["pr_number"] == AGGREGATE_PR
    # No own-branch pull-request discovery was attempted for a member.
    assert flow.github.discover_calls == []
    assert flow.github.merge_calls == []


@pytest.mark.asyncio
async def test_a_retained_binding_is_refused_never_rebound_after_redesignation(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Sol correction b0507ba1 packet 2, required test (a).

    Crash immediately after ``admit_wake`` commits and before the review
    row exists. ``release`` is refused while that wake is bound (the new
    fence), and once the designation has legitimately turned over the
    resumed settlement REFUSES on the retained binding instead of
    re-proving the candidate into whichever designation is now open.
    Zero durable writes: the wake keeps the exact binding it was admitted
    under, and no review row is ever created for it.
    """

    from hermes_orchestrator.merge import AggregatePrConflict

    repo = _build_real_stack(tmp_path)
    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)
    coordinator = _real_coordinator(flow)
    coordinator.designate("demo", AGGREGATE_PR, by="operator")
    heads: dict[str, str] = {}
    _wire_real_stack_admission(flow, repo, heads)
    await _submit_through_production(
        flow, repo, heads,
        issue_id="ENG-1", sha=repo.founder, branch=AGGREGATE_BRANCH,
    )

    heads["feature/eng-20"] = repo.member_one
    _stage_real(flow, repo, "ENG-20", repo.member_one, "feature/eng-20")
    emitted = await flow.emitter.emit(
        "demo", "ENG-20", verification=(("uv run pytest -q", "passed"),)
    )
    flow.admission.admit("demo", emitted.event, received_generation=1)
    assert _review_row(flow, "ENG-20") is None

    # The release the operator would have used to strand this candidate
    # is now refused outright.
    with pytest.raises(AggregatePrConflict, match="admitted stack wake"):
        coordinator.release("demo")

    # The supported way out is to end that wake's turn first; the durable
    # binding on the wake row is RETAINED either way.
    assert flow.merger.complete_admitted_wake("demo", emitted.event.event_id)
    coordinator.release("demo")
    _set_aggregate_pull(flow, repo.founder)
    redesignated = coordinator.designate("demo", AGGREGATE_PR, by="operator")
    assert redesignated.designation_revision == 3

    retained = flow.merger.admitted_stack_binding("demo", emitted.event.event_id)
    assert retained is not None
    assert retained.aggregate_revision == 1
    assert retained.aggregate_head_sha == repo.founder

    # The resume consumes exactly that retained value and REFUSES -- it
    # never rebinds the candidate to the replacement designation.
    from hermes_orchestrator.merge import (
        StackBindingUnavailable,
        consume_admitted_binding,
    )

    with pytest.raises(StackBindingUnavailable, match="retained and refused"):
        consume_admitted_binding(
            database=flow.database,
            project_key="demo",
            candidate_branch="feature/eng-20",
            durable=retained,
        )

    # And the same refusal reaches the production settlement entry, with
    # no review row and no rebinding anywhere.
    await _every_recovery_entry(flow)
    assert _review_row(flow, "ENG-20") is None
    still = flow.database.execute(
        "SELECT stack_aggregate_pr_number AS pr, stack_aggregate_revision AS "
        "rev, stack_aggregate_head_sha AS head FROM wake_deliveries WHERE "
        "project_key = 'demo' AND event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()
    assert (still["pr"], still["rev"], still["head"]) == (
        AGGREGATE_PR, 1, repo.founder
    )


# --- INFRA-288 (Sol correction ad0a8238 packet 1): aggregate identity is
# authoritative on the aggregate pull request's OWN branch too. A corrected
# founder, and any same-branch head movement, can never become an ordinary
# exact-head review that merges while the aggregate is accepting.


async def _emit_only(
    flow: ProductionShapedFlow,
    repo: _RealStack,
    heads: dict[str, str],
    *,
    issue_id: str,
    sha: str,
    branch: str,
) -> Any:
    """Emit one candidate through the REAL emitter without asserting that
    its wake was delivered -- the intake boundary is exactly what is under
    test here."""

    heads[branch] = sha
    _stage_real(flow, repo, issue_id, sha, branch)
    return await flow.emitter.emit(
        "demo", issue_id, verification=(("uv run pytest -q", "passed"),)
    )


def _aggregate_identity(coordinator: Any) -> tuple[Any, ...]:
    """The durable facts a refusal must leave completely untouched."""

    row = coordinator.get("demo")
    return (
        row.head_sha,
        row.revision,
        row.designation_revision,
        row.state,
        row.founding_candidate_sha,
        row.founding_review_id,
        row.finalized_head_sha,
    )


@pytest.mark.asyncio
async def test_corrected_founder_merges_only_through_redesignate_and_finalize(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Sol correction ad0a8238 packet 1, required test (a) + (c).

    Designate the founder, return ``corrections_required`` through the REAL
    ``MergerTurnService.submit_review`` path, move the aggregate pull
    request's own branch to the corrected candidate, and prove that
    candidate cannot enter review -- let alone merge -- until
    ``aggregate-pr redesignate`` has durably transferred the founding
    identity to it. Every startup / intake-boundary / merge-settle
    reconciliation entry is run between each step, and only redesignate +
    finalize authorizes the exact corrected head.
    """

    repo = _build_real_stack(tmp_path)
    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)
    coordinator = _real_coordinator(flow)
    designation = coordinator.designate("demo", AGGREGATE_PR, by="operator")
    assert designation.founding_candidate_sha == repo.founder

    heads: dict[str, str] = {}
    _wire_real_stack_admission(flow, repo, heads, wire_emitter=True)

    # 1. The founder is REJECTED by the reviewer through the real path.
    heads[AGGREGATE_BRANCH] = repo.founder
    _stage_real(flow, repo, "ENG-1", repo.founder, AGGREGATE_BRANCH)
    emitted = await flow.emitter.emit(
        "demo", "ENG-1", verification=(("uv run pytest -q", "passed"),)
    )
    assert emitted.delivery.delivered is True
    outcome = await flow.submit(
        "ENG-1",
        emitted.event.event_id,
        repo.founder,
        flow.verdict(repo.founder, AGGREGATE_BRANCH, 0, defect=True),
    )
    assert outcome.kind == "corrections_required"
    original = _review_row(flow, "ENG-1")
    assert original["state"] == "corrections_required"
    # A corrections_required verdict binds no pull request of its own, so
    # the founding identity is still carried by the CANDIDATE SHA -- which
    # is exactly why a fence keyed only on ``founding_review_id`` missed
    # this whole scenario before Sol correction ad0a8238.
    assert coordinator.get("demo").founding_candidate_sha == repo.founder
    await _every_recovery_entry(flow)
    assert flow.github.merge_calls == []

    # 2. The SAME branch now carries the corrected candidate.
    _set_aggregate_pull(flow, repo.founder_corrected)
    before = _aggregate_identity(coordinator)

    # The corrected candidate cannot enter review as an ordinary
    # exact-head candidate: the aggregate's tracked head no longer matches
    # the live one, and no wake is delivered at all.
    corrected_emission = await _emit_only(
        flow, repo, heads,
        issue_id="ENG-1", sha=repo.founder_corrected, branch=AGGREGATE_BRANCH,
    )
    assert corrected_emission.intake == "blocked_aggregate_authority"
    assert corrected_emission.delivery.delivered is False
    assert "redesignate" in corrected_emission.intake_reason
    assert _review_row(flow, "ENG-1")["reviewed_sha"] == repo.founder
    await _every_recovery_entry(flow)
    assert flow.github.merge_calls == []
    assert _aggregate_identity(coordinator) == before

    # The turn-time boundary refuses identically, with zero durable
    # writes, even if the emission gate is bypassed entirely.
    flow.emitter._intake_gate = None
    bypassed = await _emit_only(
        flow, repo, heads,
        issue_id="ENG-1", sha=repo.founder_corrected, branch=AGGREGATE_BRANCH,
    )
    assert bypassed.delivery.delivered is True
    with pytest.raises(SubmissionRejected, match="redesignate"):
        await flow.submit(
            "ENG-1",
            bypassed.event.event_id,
            repo.founder_corrected,
            flow.verdict(repo.founder_corrected, AGGREGATE_BRANCH, 0),
        )
    assert _review_row(flow, "ENG-1")["reviewed_sha"] == repo.founder
    assert flow.database.scalar(
        "SELECT count(*) FROM submitted_verdicts WHERE event_id = ?",
        (bypassed.event.event_id,),
    ) == 0
    await _every_recovery_entry(flow)
    assert flow.github.merge_calls == []
    assert _aggregate_identity(coordinator) == before

    # 3. The ONE supported founding-successor path.
    refounded = coordinator.redesignate_founder(
        "demo",
        pr_number=AGGREGATE_PR,
        candidate_sha=repo.founder_corrected,
        expected_revision=coordinator.get("demo").revision,
        by="operator",
    )
    assert refounded.state == "accepting"
    assert refounded.founding_candidate_sha == repo.founder_corrected
    assert refounded.founding_review_id is None
    assert refounded.head_sha == repo.founder_corrected
    # Sol correction 18c2b69e packet 1: re-founding changes the published
    # HEAD, never the DESIGNATION -- so ``designation_revision`` holds and
    # every obligation bound to it stays valid.
    assert refounded.designation_revision == designation.designation_revision
    assert flow.database.execute(
        "SELECT count(*) AS n FROM events WHERE "
        "event_type = 'aggregate_pr.refounded'"
    ).fetchone()["n"] == 1

    # 4. Now -- and only now -- the corrected candidate is reviewable, and
    #    its approval still STOPS at the accepting fence.
    approval = await _submit_through_production(
        flow, repo, heads,
        issue_id="ENG-1", sha=repo.founder_corrected, branch=AGGREGATE_BRANCH,
    )
    assert approval.kind == "deferred"
    assert "accepting members" in approval.reason
    assert flow.github.merge_calls == []
    corrected_row = _review_row(flow, "ENG-1")
    assert corrected_row["reviewed_sha"] == repo.founder_corrected
    assert corrected_row["state"] == "approved"
    assert corrected_row["stack_state"] is None
    # The founding review id was re-filled atomically onto the successor.
    assert coordinator.get("demo").founding_review_id == str(
        corrected_row["review_id"]
    )
    # The superseded original can never merge this pull request either.
    assert flow.database.execute(
        "SELECT state FROM reviews WHERE review_id = ?",
        (str(original["review_id"]),),
    ).fetchone()["state"] == "superseded"

    # Every reconciliation entry agrees: still nothing merges.
    await _every_recovery_entry(flow)
    assert flow.github.merge_calls == []
    assert coordinator.get("demo").state == "accepting"

    # 5. finalize authorizes EXACTLY the corrected head, and the merge
    #    lands through the ordinary settlement-resume entry.
    from hermes_orchestrator.github import MergeResult as _MergeResult

    finalized = coordinator.finalize(
        "demo", pr_number=AGGREGATE_PR,
        expected_revision=coordinator.get("demo").revision,
    )
    assert finalized.state == "finalizing"
    assert finalized.finalized_head_sha == repo.founder_corrected
    flow.github.merge_result = _MergeResult(
        repo.corrected_squash_sha, already_merged=False
    )
    await _every_recovery_entry(flow)
    assert len(flow.github.merge_calls) == 1
    assert flow.github.merge_calls[0]["expected_head_sha"] == repo.founder_corrected
    merged = _review_row(flow, "ENG-1")
    assert merged["state"] == "merged"
    assert merged["merge_sha"] == repo.corrected_squash_sha
    assert merged["reviewed_sha"] == repo.founder_corrected


@pytest.mark.asyncio
async def test_out_of_band_same_branch_head_replacement_never_merges(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Sol correction ad0a8238 packet 1, required test (b) + (c).

    The designated aggregate pull request's own branch is moved out of
    band to a different candidate. Intake refuses that candidate outright,
    every settlement entry refuses too, the tracked head and both
    revisions are unchanged, and no merge effect exists anywhere -- before
    finalization and after it.
    """

    from hermes_orchestrator.merge import AggregatePrHeadDrift

    repo = _build_real_stack(tmp_path)
    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)
    coordinator = _real_coordinator(flow)
    coordinator.designate("demo", AGGREGATE_PR, by="operator")
    heads: dict[str, str] = {}
    _wire_real_stack_admission(flow, repo, heads, wire_emitter=True)
    approval = await _submit_through_production(
        flow, repo, heads,
        issue_id="ENG-1", sha=repo.founder, branch=AGGREGATE_BRANCH,
    )
    assert approval.kind == "deferred"
    before = _aggregate_identity(coordinator)

    # The branch is replaced out of band; nothing authorized this head.
    _set_aggregate_pull(flow, repo.founder_hijacked)
    hijack = await _emit_only(
        flow, repo, heads,
        issue_id="ENG-30", sha=repo.founder_hijacked, branch=AGGREGATE_BRANCH,
    )
    assert hijack.intake == "blocked_aggregate_authority"
    assert hijack.delivery.delivered is False
    assert _review_row(flow, "ENG-30") is None

    # Bypassing the emission gate changes nothing: the turn-time
    # settlement boundary refuses the same candidate with zero writes.
    flow.emitter._intake_gate = None
    bypassed = await _emit_only(
        flow, repo, heads,
        issue_id="ENG-30", sha=repo.founder_hijacked, branch=AGGREGATE_BRANCH,
    )
    assert bypassed.delivery.delivered is True
    with pytest.raises(SubmissionRejected, match="tracked authorized head"):
        await flow.submit(
            "ENG-30",
            bypassed.event.event_id,
            repo.founder_hijacked,
            flow.verdict(repo.founder_hijacked, AGGREGATE_BRANCH, 0),
        )
    assert _review_row(flow, "ENG-30") is None

    # Neither finalization nor any settlement entry may act on it.
    with pytest.raises(AggregatePrHeadDrift):
        coordinator.finalize(
            "demo", pr_number=AGGREGATE_PR,
            expected_revision=coordinator.get("demo").revision,
        )
    await _every_recovery_entry(flow)
    assert flow.github.merge_calls == []
    assert _aggregate_identity(coordinator) == before
    assert _review_row(flow, "ENG-1")["merge_sha"] is None

    # And the same replacement AFTER a legitimate finalization of the
    # tracked head merges nothing either: the authorized head, the tracked
    # head and the live head must all be the same commit.
    _set_aggregate_pull(flow, repo.founder)
    coordinator.finalize(
        "demo", pr_number=AGGREGATE_PR,
        expected_revision=coordinator.get("demo").revision,
    )
    finalized = _aggregate_identity(coordinator)
    _set_aggregate_pull(flow, repo.founder_hijacked)
    await _every_recovery_entry(flow)
    assert flow.github.merge_calls == []
    assert _aggregate_identity(coordinator) == finalized
    assert _review_row(flow, "ENG-1")["merge_sha"] is None


@pytest.mark.asyncio
async def test_a_stale_founding_review_cannot_merge_a_re_founded_aggregate(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Sol correction ad0a8238 packet 1, required test (c).

    The fence must not key solely on ``founding_review_id``. An approved
    review that OWNS the aggregate pull request's number but is no longer
    the aggregate's bound founding candidate is refused at every merge
    boundary -- ``merge_approved``, the startup / intake-boundary /
    merge-settle resume entries, and the drive itself -- both while the
    aggregate is accepting and after it has been finalized.
    """

    repo = _build_real_stack(tmp_path)
    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)
    coordinator = _real_coordinator(flow)
    coordinator.designate("demo", AGGREGATE_PR, by="operator")
    heads: dict[str, str] = {}
    _wire_real_stack_admission(flow, repo, heads)
    await _submit_through_production(
        flow, repo, heads,
        issue_id="ENG-1", sha=repo.founder, branch=AGGREGATE_BRANCH,
    )
    stale = _review_row(flow, "ENG-1")
    assert stale["state"] == "approved"
    assert stale["pr_number"] == AGGREGATE_PR

    # The designation is released and re-taken at a DIFFERENT head, so the
    # approved review above is now a same-PR NON-MEMBER.
    coordinator.release("demo")
    _set_aggregate_pull(flow, repo.founder_corrected)
    refounded = coordinator.designate("demo", AGGREGATE_PR, by="operator")
    assert refounded.founding_candidate_sha == repo.founder_corrected
    assert refounded.founding_review_id is None

    outcome = await flow.reviews.merge_approved(str(stale["review_id"]))
    assert outcome.state == "deferred"
    assert "neither its bound founding review" in (outcome.reason or "")
    driven = await flow.reviews._drive_merge(str(stale["review_id"]))
    assert driven.state == "deferred"
    assert "neither its bound founding review" in (driven.reason or "")
    await _every_recovery_entry(flow)
    assert flow.github.merge_calls == []
    assert _review_row(flow, "ENG-1")["merge_sha"] is None

    # Sol correction d3b8d453: the re-designated aggregate cannot even be
    # FINALIZED yet. Its founding candidate has no approved review bound
    # to it, and the stale approved review above -- which owns the same
    # pull request number -- is emphatically not that review.
    from hermes_orchestrator.merge import AggregateFounderUnapproved

    with pytest.raises(AggregateFounderUnapproved, match="no founding review"):
        coordinator.finalize(
            "demo", pr_number=AGGREGATE_PR,
            expected_revision=coordinator.get("demo").revision,
        )
    assert coordinator.get("demo").state == "accepting"

    # Only the corrected founder's OWN approval authorizes finalization.
    assert (
        await _submit_through_production(
            flow, repo, heads,
            issue_id="ENG-2", sha=repo.founder_corrected, branch=AGGREGATE_BRANCH,
        )
    ).kind == "deferred"
    assert coordinator.get("demo").founding_review_id == str(
        _review_row(flow, "ENG-2")["review_id"]
    )
    coordinator.finalize(
        "demo", pr_number=AGGREGATE_PR,
        expected_revision=coordinator.get("demo").revision,
    )

    # Finalizing the aggregate at its own (different) head does not
    # unfence the stale review either.
    outcome = await flow.reviews.merge_approved(str(stale["review_id"]))
    assert outcome.state == "deferred"
    assert "neither its bound founding review" in (outcome.reason or "")
    from hermes_orchestrator.github import MergeResult as _MergeResult

    flow.github.merge_result = _MergeResult(
        repo.corrected_squash_sha, already_merged=False
    )
    await _every_recovery_entry(flow)
    # Exactly one merge: the aggregate's REAL founding review, at the
    # exact head finalization authorized. The stale review never merges.
    assert len(flow.github.merge_calls) == 1
    assert flow.github.merge_calls[0]["expected_head_sha"] == repo.founder_corrected
    assert _review_row(flow, "ENG-2")["merge_sha"] == repo.corrected_squash_sha
    assert _review_row(flow, "ENG-1")["merge_sha"] is None
    assert _review_row(flow, "ENG-1")["state"] == "approved"


# --- INFRA-288 (Sol correction 18c2b69e packet 1): a founding correction
# has a supported, durable recovery path even when stack-member work was
# already admitted, approved or INCORPORATED before the founder's verdict.
# ``redesignate_founder`` re-founds a corrected CUMULATIVE head while
# atomically RETAINING and re-proving the existing member ledger; the
# DESIGNATION revision is deliberately unchanged, so every obligation
# bound to it stays valid. ``release`` is not the recovery path.


def _member_binding(flow: ProductionShapedFlow, issue_id: str) -> tuple[Any, ...]:
    row = _review_row(flow, issue_id)
    return (
        row["stack_state"],
        row["aggregate_pr_number"],
        row["aggregate_revision"],
    )


@pytest.mark.asyncio
async def test_a_stacked_member_survives_a_founding_correction_and_settles(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Sol correction 18c2b69e packet 1, required test (a).

    The exact ordering Sol reproduced: designate early, return
    ``corrections_required`` for the founder through the REAL
    ``MergerTurnService.submit_review`` path, then admit, approve and
    STACK a member -- reaching the state where ``release`` refuses
    ("stacked but unmerged") and, before this correction,
    ``redesignate_founder`` refused for the identical reason, leaving the
    aggregate permanently accepting.

    The corrected cumulative founder now follows the supported recovery
    path: ``redesignate`` retains the member ledger, intake admits the
    corrected founder on the aggregate's own branch, ``finalize``
    authorizes exactly the corrected head, and only that head merges --
    settling the founder and the member exactly once each.
    """

    from hermes_orchestrator.github import MergeResult as _MergeResult
    from hermes_orchestrator.merge import AggregatePrConflict

    repo = _build_real_stack(tmp_path)
    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)
    coordinator = _real_coordinator(flow)
    designation = coordinator.designate("demo", AGGREGATE_PR, by="operator")
    assert designation.founding_candidate_sha == repo.founder

    heads: dict[str, str] = {}
    _wire_real_stack_admission(flow, repo, heads, wire_emitter=True)

    # 1. The FOUNDER is corrected -- through the real submit path.
    heads[AGGREGATE_BRANCH] = repo.founder
    _stage_real(flow, repo, "ENG-1", repo.founder, AGGREGATE_BRANCH)
    emitted = await flow.emitter.emit(
        "demo", "ENG-1", verification=(("uv run pytest -q", "passed"),)
    )
    assert emitted.delivery.delivered is True
    corrected_verdict = await flow.submit(
        "ENG-1",
        emitted.event.event_id,
        repo.founder,
        flow.verdict(repo.founder, AGGREGATE_BRANCH, 0, defect=True),
    )
    assert corrected_verdict.kind == "corrections_required"
    original = _review_row(flow, "ENG-1")
    assert original["state"] == "corrections_required"
    await _every_recovery_entry(flow)
    assert flow.github.merge_calls == []

    # 2. A member is admitted, approved and STACKED while the founder is
    #    still corrections_required -- exactly what the protocol permits.
    member_outcome = await _submit_through_production(
        flow, repo, heads,
        issue_id="ENG-20", sha=repo.member_one, branch="feature/eng-20",
    )
    assert member_outcome.kind == "deferred"
    assert _member_binding(flow, "ENG-20") == (
        "pending", AGGREGATE_PR, designation.designation_revision
    )
    coordinator.prepare(
        "demo", pr_number=AGGREGATE_PR, candidate_sha=repo.member_one,
        combined_head_sha=repo.combined_one,
        expected_revision=coordinator.get("demo").revision,
    )
    _set_aggregate_pull(flow, repo.combined_one)
    assert coordinator.stack(
        "demo", pr_number=AGGREGATE_PR, candidate_sha=repo.member_one,
        combined_head_sha=repo.combined_one,
    ).state == "stacked"
    await _every_recovery_entry(flow)
    assert flow.github.merge_calls == []
    assert coordinator.get("demo").head_sha == repo.combined_one

    # 3. This is Sol's reported deadlock state: ``release`` refuses,
    #    because a reviewed member is never dropped.
    _set_aggregate_pull(flow, repo.founder_corrected_cumulative)
    with pytest.raises(AggregatePrConflict, match="stacked but unmerged"):
        coordinator.release("demo")

    # 4. ...and the supported recovery path RETAINS that member.
    before = coordinator.get("demo")
    refounded = coordinator.redesignate_founder(
        "demo",
        pr_number=AGGREGATE_PR,
        candidate_sha=repo.founder_corrected_cumulative,
        expected_revision=before.revision,
        by="operator",
    )
    assert refounded.state == "accepting"
    assert refounded.founding_candidate_sha == repo.founder_corrected_cumulative
    assert refounded.founding_review_id is None
    assert refounded.head_sha == repo.founder_corrected_cumulative
    assert refounded.finalized_head_sha is None
    assert refounded.revision == before.revision + 1
    # The DESIGNATION is the same designation: same pull request, same
    # branch, same member ledger. Nothing bound to it is invalidated.
    assert refounded.designation_revision == designation.designation_revision
    assert [
        (m.candidate_sha, m.state)
        for m in coordinator.members("demo", AGGREGATE_PR)
    ] == [(repo.member_one, "stacked")]
    assert _member_binding(flow, "ENG-20") == (
        "stacked", AGGREGATE_PR, designation.designation_revision
    )
    payload = json.loads(
        flow.database.execute(
            "SELECT payload_json FROM events WHERE "
            "event_type = 'aggregate_pr.refounded'"
        ).fetchone()["payload_json"]
    )
    assert payload["prior_founding_candidate_sha"] == repo.founder
    assert payload["founding_candidate_sha"] == repo.founder_corrected_cumulative
    assert payload["prior_head_sha"] == repo.combined_one
    assert payload["head_sha"] == repo.founder_corrected_cumulative
    assert payload["retained_member_shas"] == [repo.member_one]
    assert payload["retained_member_head_shas"] == [repo.combined_one]
    await _every_recovery_entry(flow)
    assert flow.github.merge_calls == []

    # 5. The corrected founder is now admissible on the aggregate's OWN
    #    branch, and its approval is still fenced while accepting.
    approval = await _submit_through_production(
        flow, repo, heads,
        issue_id="ENG-1", sha=repo.founder_corrected_cumulative,
        branch=AGGREGATE_BRANCH,
    )
    assert approval.kind == "deferred"
    assert "accepting members" in approval.reason
    corrected_row = _review_row(flow, "ENG-1")
    assert corrected_row["state"] == "approved"
    assert corrected_row["stack_state"] is None
    assert coordinator.get("demo").founding_review_id == str(
        corrected_row["review_id"]
    )
    assert flow.database.execute(
        "SELECT state FROM reviews WHERE review_id = ?",
        (str(original["review_id"]),),
    ).fetchone()["state"] == "superseded"
    await _every_recovery_entry(flow)
    assert flow.github.merge_calls == []

    # 6. finalize authorizes EXACTLY the corrected cumulative head -- the
    #    head that contains the member -- and only that head merges.
    finalized = coordinator.finalize(
        "demo", pr_number=AGGREGATE_PR,
        expected_revision=coordinator.get("demo").revision,
    )
    assert finalized.state == "finalizing"
    assert finalized.finalized_head_sha == repo.founder_corrected_cumulative
    flow.github.merge_result = _MergeResult(
        repo.corrected_cumulative_squash_sha, already_merged=False
    )
    await _every_recovery_entry(flow)

    assert len(flow.github.merge_calls) == 1
    assert flow.github.merge_calls[0]["expected_head_sha"] == (
        repo.founder_corrected_cumulative
    )
    for issue_id, sha in (
        ("ENG-1", repo.founder_corrected_cumulative),
        ("ENG-20", repo.member_one),
    ):
        row = _review_row(flow, issue_id)
        assert row["state"] == "merged"
        assert row["reviewed_sha"] == sha
        assert row["merge_sha"] == repo.corrected_cumulative_squash_sha
        assert flow.database.execute(
            "SELECT count(*) AS n FROM events WHERE "
            "event_type = 'merge.proven' AND aggregate_id = ?",
            (str(row["review_id"]),),
        ).fetchone()["n"] == 1
    assert [m.state for m in coordinator.members("demo", AGGREGATE_PR)] == [
        "integrated"
    ]
    assert coordinator.get("demo").state == "closed"
    await _every_recovery_entry(flow)
    assert len(flow.github.merge_calls) == 1


@pytest.mark.asyncio
async def test_a_member_admitted_before_the_correction_still_stacks_after_it(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Sol correction 18c2b69e packet 1, required test (c).

    The packet offered two policies; the operator chose the second, which
    keeps members admissible BEFORE the founder is approved. That choice
    only holds if such a member never strands. Here a member is admitted
    and approved while the founder is ``corrections_required``, the
    founder is then re-founded, and the member -- still bound to the SAME
    ``designation_revision`` -- publishes and stacks against the corrected
    head and settles with it. A ``prepare`` still holding the pre-refound
    ``revision`` loses RETRYABLY, with zero writes.
    """

    from hermes_orchestrator.github import MergeResult as _MergeResult
    from hermes_orchestrator.merge import AggregatePrRevisionStale

    repo = _build_real_stack(tmp_path)
    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)
    coordinator = _real_coordinator(flow)
    designation = coordinator.designate("demo", AGGREGATE_PR, by="operator")
    heads: dict[str, str] = {}
    _wire_real_stack_admission(flow, repo, heads, wire_emitter=True)

    heads[AGGREGATE_BRANCH] = repo.founder
    _stage_real(flow, repo, "ENG-1", repo.founder, AGGREGATE_BRANCH)
    emitted = await flow.emitter.emit(
        "demo", "ENG-1", verification=(("uv run pytest -q", "passed"),)
    )
    assert (
        await flow.submit(
            "ENG-1", emitted.event.event_id, repo.founder,
            flow.verdict(repo.founder, AGGREGATE_BRANCH, 0, defect=True),
        )
    ).kind == "corrections_required"

    # A member is admitted and approved -- but NOT yet published.
    assert (
        await _submit_through_production(
            flow, repo, heads,
            issue_id="ENG-21", sha=repo.member_two, branch="feature/eng-21",
        )
    ).kind == "deferred"
    assert _member_binding(flow, "ENG-21") == (
        "pending", AGGREGATE_PR, designation.designation_revision
    )

    stale_revision = coordinator.get("demo").revision
    _set_aggregate_pull(flow, repo.founder_corrected)
    refounded = coordinator.redesignate_founder(
        "demo", pr_number=AGGREGATE_PR, candidate_sha=repo.founder_corrected,
        expected_revision=stale_revision, by="operator",
    )
    assert refounded.head_sha == repo.founder_corrected
    # The member's binding is untouched: it names the LIVE designation.
    assert _member_binding(flow, "ENG-21") == (
        "pending", AGGREGATE_PR, refounded.designation_revision
    )
    assert refounded.designation_revision == designation.designation_revision

    # The corrected founder is reviewed while it IS the pull request head
    # -- the ordinary own-branch founder path, reopened by the
    # re-designation -- and its approval is still fenced while accepting.
    assert (
        await _submit_through_production(
            flow, repo, heads,
            issue_id="ENG-1", sha=repo.founder_corrected, branch=AGGREGATE_BRANCH,
        )
    ).kind == "deferred"
    assert coordinator.get("demo").founding_review_id == str(
        _review_row(flow, "ENG-1")["review_id"]
    )

    # A ``prepare`` that still holds the pre-refound revision loses
    # RETRYABLY, with zero writes -- never terminally.
    with pytest.raises(AggregatePrRevisionStale):
        coordinator.prepare(
            "demo", pr_number=AGGREGATE_PR, candidate_sha=repo.member_two,
            combined_head_sha=repo.corrected_with_member_two,
            expected_revision=stale_revision,
        )
    assert coordinator.intent("demo") is None
    assert coordinator.get("demo").revision == refounded.revision

    # The identical publication succeeds at the current revision, under
    # the SAME designation revision the member was admitted under.
    coordinator.prepare(
        "demo", pr_number=AGGREGATE_PR, candidate_sha=repo.member_two,
        combined_head_sha=repo.corrected_with_member_two,
        expected_revision=refounded.revision,
    )
    _set_aggregate_pull(flow, repo.corrected_with_member_two)
    assert coordinator.stack(
        "demo", pr_number=AGGREGATE_PR, candidate_sha=repo.member_two,
        combined_head_sha=repo.corrected_with_member_two,
    ).state == "stacked"
    await _every_recovery_entry(flow)
    assert flow.github.merge_calls == []

    # And it settles with the corrected founder, exactly once.
    coordinator.finalize(
        "demo", pr_number=AGGREGATE_PR,
        expected_revision=coordinator.get("demo").revision,
    )
    flow.github.merge_result = _MergeResult(
        repo.corrected_with_member_two_squash_sha, already_merged=False
    )
    await _every_recovery_entry(flow)
    assert len(flow.github.merge_calls) == 1
    for issue_id in ("ENG-1", "ENG-21"):
        row = _review_row(flow, issue_id)
        assert row["state"] == "merged"
        assert row["merge_sha"] == repo.corrected_with_member_two_squash_sha
    assert [m.state for m in coordinator.members("demo", AGGREGATE_PR)] == [
        "integrated"
    ]
    assert coordinator.get("demo").state == "closed"


def _racing_stack_admission(
    flow: ProductionShapedFlow, repo: _RealStack, heads: dict[str, str], hook: Any
) -> Any:
    """``_wire_real_stack_admission``, with ``hook`` interposed between the
    read-only admission proof and the durable admission compare-and-set.

    The hook commits on a SECOND database connection over the same file,
    so the race is genuine SQLite serialization.
    """

    from tests.test_stacked_candidates import RacingChannels

    _wire_real_stack_admission(flow, repo, heads, wire_emitter=True)
    channels = RacingChannels(flow.merger, hook)
    flow.admission._channels = channels
    flow.turns = flow.new_turns(flow.merger, flow.rpc)
    return channels




@pytest.mark.asyncio
async def test_the_founding_correction_race_matrix_always_converges(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Sol correction 18c2b69e packet 1, required test (b).

    A founding corrections verdict / re-designation raced against member
    ADMISSION and against ``prepare``/``stack``. Every ordering must end
    either completed normally or holding a RETRYABLE or CANCELLABLE
    obligation; none may leave an accepting aggregate that both
    ``redesignate`` and ``release`` permanently refuse.

    Four orderings, in sequence on ONE real aggregate over a real git
    repository, with the re-designation committing on a SECOND database
    connection so the race is genuine SQLite serialization:

    A. a pending publication intent blocks ``redesignate`` -> retryable,
       and ``aggregate-pr reconcile`` CANCELS the intent;
    B. a ``prepare`` still holding the pre-refound ``revision`` loses with
       ``AggregatePrRevisionStale`` and zero writes, then the identical
       publication succeeds and stacks. With that member stacked
       ``release`` refuses -- and ``redesignate`` must NOT, or the
       aggregate would be permanently stuck accepting; a corrected head
       that is not cumulative is still refused, with zero writes;
    C. ``redesignate`` commits between a member admission's read-only
       proof and its durable compare-and-set -> the admission LOSES with
       zero writes, the wake stays ``delivered`` and RETRYABLE, and
       re-proving it yields the corrected head under the SAME designation
       revision;
    D. that same admission then commits FIRST -> ``redesignate`` no longer
       refuses, and the binding admitted before it is still consumable
       afterwards, so nothing already bound is stranded.
    """

    from hermes_orchestrator.merge import (
        AggregatePrConflict,
        AggregatePrCoordinator,
        AggregatePrNotCumulative,
        AggregatePrRevisionStale,
        consume_admitted_binding,
    )

    repo = _build_real_stack(tmp_path)
    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)
    coordinator = _real_coordinator(flow)
    designation = coordinator.designate("demo", AGGREGATE_PR, by="operator")
    designation_revision = designation.designation_revision

    other = Database.open(flow.database.path)
    try:
        from hermes_orchestrator.git import GitVerifier

        racing = AggregatePrCoordinator(
            projects=flow.projects,
            github=flow.github,
            git=GitVerifier(),
            database=other,
            now=lambda: NOW,
        )
        heads: dict[str, str] = {}
        _wire_real_stack_admission(flow, repo, heads, wire_emitter=True)
        heads[AGGREGATE_BRANCH] = repo.founder
        _stage_real(flow, repo, "ENG-1", repo.founder, AGGREGATE_BRANCH)
        founding = await flow.emitter.emit(
            "demo", "ENG-1", verification=(("uv run pytest -q", "passed"),)
        )
        assert (
            await flow.submit(
                "ENG-1", founding.event.event_id, repo.founder,
                flow.verdict(repo.founder, AGGREGATE_BRANCH, 0, defect=True),
            )
        ).kind == "corrections_required"

        # A member is admitted and approved under the corrections_required
        # founder -- exactly what the protocol permits.
        assert (
            await _submit_through_production(
                flow, repo, heads,
                issue_id="ENG-21", sha=repo.member_two, branch="feature/eng-21",
            )
        ).kind == "deferred"
        assert _member_binding(flow, "ENG-21") == (
            "pending", AGGREGATE_PR, designation_revision
        )

        # --- ordering A: a pending publication intent blocks redesignate,
        #     retryably, and reconcile CANCELS it ---
        coordinator.prepare(
            "demo", pr_number=AGGREGATE_PR, candidate_sha=repo.member_two,
            combined_head_sha=repo.corrected_with_member_two,
            expected_revision=coordinator.get("demo").revision,
        )
        with pytest.raises(AggregatePrConflict, match="aggregate-pr reconcile"):
            coordinator.redesignate_founder(
                "demo", pr_number=AGGREGATE_PR,
                candidate_sha=repo.founder_corrected,
                expected_revision=coordinator.get("demo").revision,
            )
        blocked = coordinator.get("demo")
        assert blocked.state == "accepting"
        assert blocked.head_sha == repo.founder
        assert blocked.founding_candidate_sha == repo.founder
        # The push never landed, so the obligation is CANCELLABLE.
        assert coordinator.reconcile("demo").action == "intent_cleared"
        assert coordinator.intent("demo") is None

        # --- ordering B: a stale prepare after a redesignate ---
        stale_revision = coordinator.get("demo").revision
        _set_aggregate_pull(flow, repo.founder_corrected)
        refounded = coordinator.redesignate_founder(
            "demo", pr_number=AGGREGATE_PR, candidate_sha=repo.founder_corrected,
            expected_revision=stale_revision, by="operator",
        )
        assert refounded.designation_revision == designation_revision
        assert refounded.revision == stale_revision + 1
        with pytest.raises(AggregatePrRevisionStale):
            coordinator.prepare(
                "demo", pr_number=AGGREGATE_PR, candidate_sha=repo.member_two,
                combined_head_sha=repo.corrected_with_member_two,
                expected_revision=stale_revision,
            )
        assert coordinator.intent("demo") is None
        assert coordinator.get("demo").revision == refounded.revision
        # The identical publication succeeds at the current revision, under
        # the SAME designation revision the member was admitted under.
        coordinator.prepare(
            "demo", pr_number=AGGREGATE_PR, candidate_sha=repo.member_two,
            combined_head_sha=repo.corrected_with_member_two,
            expected_revision=refounded.revision,
        )
        _set_aggregate_pull(flow, repo.corrected_with_member_two)
        assert coordinator.stack(
            "demo", pr_number=AGGREGATE_PR, candidate_sha=repo.member_two,
            combined_head_sha=repo.corrected_with_member_two,
        ).state == "stacked"
        stacked_revision = coordinator.get("demo").revision

        # The packet's exact invariant: with a member STACKED, ``release``
        # refuses -- and ``redesignate`` must not, or the aggregate would
        # be permanently accepting with no way out.
        with pytest.raises(AggregatePrConflict, match="stacked but unmerged"):
            coordinator.release("demo")
        _set_aggregate_pull(flow, repo.founder_corrected_drop)
        with pytest.raises(
            AggregatePrNotCumulative, match="drops the tracked aggregate head"
        ):
            coordinator.redesignate_founder(
                "demo", pr_number=AGGREGATE_PR,
                candidate_sha=repo.founder_corrected_drop,
                expected_revision=stacked_revision,
            )
        unchanged = coordinator.get("demo")
        assert unchanged.head_sha == repo.corrected_with_member_two
        assert unchanged.revision == stacked_revision
        assert [m.state for m in coordinator.members("demo", AGGREGATE_PR)] == [
            "stacked"
        ]

        # --- ordering C: redesignate wins the race with an admission ---
        _set_aggregate_pull(flow, repo.corrected_with_member_two)

        def _refound() -> None:
            _set_aggregate_pull(flow, repo.founder_corrected_over_member_two)
            racing.redesignate_founder(
                "demo", pr_number=AGGREGATE_PR,
                candidate_sha=repo.founder_corrected_over_member_two,
                expected_revision=racing.get("demo").revision,
                by="operator",
            )

        channels = _racing_stack_admission(flow, repo, heads, _refound)
        heads["feature/eng-20"] = repo.member_one
        _stage_real(flow, repo, "ENG-20", repo.member_one, "feature/eng-20")
        raced = await flow.emitter.emit(
            "demo", "ENG-20", verification=(("uv run pytest -q", "passed"),)
        )
        assert raced.delivery.delivered is True
        lost = await flow.submit(
            "ENG-20", raced.event.event_id, repo.member_one,
            flow.verdict(repo.member_one, "feature/eng-20", 0),
        )
        assert channels.fired is True
        assert lost.kind == "stack_designation_changed"
        # Zero durable writes for the loser; the wake stays RETRYABLE.
        assert _review_row(flow, "ENG-20") is None
        wake = flow.database.execute(
            "SELECT state, stack_aggregate_pr_number AS pr, "
            "stack_aggregate_revision AS rev, stack_aggregate_head_sha AS head "
            "FROM wake_deliveries WHERE project_key = 'demo' AND event_id = ?",
            (raced.event.event_id,),
        ).fetchone()
        assert wake["state"] == "delivered"
        assert (wake["pr"], wake["rev"], wake["head"]) == (None, None, None)
        # The winner committed exactly once, kept the DESIGNATION, and
        # RETAINED the already-stacked member.
        after_c = coordinator.get("demo")
        assert after_c.state == "accepting"
        assert after_c.head_sha == repo.founder_corrected_over_member_two
        assert after_c.designation_revision == designation_revision
        assert [m.state for m in coordinator.members("demo", AGGREGATE_PR)] == [
            "stacked"
        ]
        # Re-proving the identical wake now yields the corrected head under
        # the SAME designation revision: retryable, never rebound.
        _wire_real_stack_admission(flow, repo, heads, wire_emitter=True)
        reproved = flow.admission.validate_only(
            "demo", raced.event, received_generation=1
        ).stack_binding
        assert reproved is not None
        assert reproved.aggregate_pr_number == AGGREGATE_PR
        assert reproved.aggregate_revision == designation_revision
        assert reproved.aggregate_head_sha == (
            repo.founder_corrected_over_member_two
        )

        # --- ordering D: the ADMISSION commits first, then redesignate --
        flow.admission.admit("demo", raced.event, received_generation=1)
        retained = flow.merger.admitted_stack_binding("demo", raced.event.event_id)
        assert retained is not None
        assert retained.aggregate_revision == designation_revision
        assert retained.aggregate_head_sha == (
            repo.founder_corrected_over_member_two
        )
        _set_aggregate_pull(flow, repo.founder_corrected_final)
        final = coordinator.redesignate_founder(
            "demo", pr_number=AGGREGATE_PR,
            candidate_sha=repo.founder_corrected_final,
            expected_revision=coordinator.get("demo").revision, by="operator",
        )
        assert final.head_sha == repo.founder_corrected_final
        assert final.designation_revision == designation_revision
        assert [m.state for m in coordinator.members("demo", AGGREGATE_PR)] == [
            "stacked"
        ]
        # The binding admitted BEFORE the re-founding is still consumable:
        # nothing already bound was stranded by it.
        assert consume_admitted_binding(
            database=flow.database,
            project_key="demo",
            candidate_branch="feature/eng-20",
            durable=retained,
        ).aggregate_revision == designation_revision

        # Convergence: after every ordering above the aggregate is live,
        # accepting, re-foundable, and nothing has merged.
        assert coordinator.get("demo").state == "accepting"
        assert flow.github.merge_calls == []
    finally:
        other.close()


# --- INFRA-288 (Sol correction d3b8d453 packet 1): ``finalize`` proves the
# founding AUTHORITY it is about to unfence, in its own transaction, and an
# aggregate that reached ``'finalizing'`` without one transitions back to
# ``'accepting'`` with its member ledger retained.


def _durable_snapshot(flow: ProductionShapedFlow) -> tuple[Any, ...]:
    """Every durable fact a REFUSED finalization must leave untouched.

    The whole aggregate row (all columns, so ``updated_at``, both
    revisions and ``finalized_head_sha`` are all covered), the member
    ledger, every review row, and the journal's own length -- a refusal
    that appended an event would change the last of those.
    """

    aggregate = flow.database.execute(
        "SELECT * FROM aggregate_pull_requests WHERE project_key = 'demo'"
    ).fetchone()
    members = flow.database.execute(
        "SELECT * FROM aggregate_stack_members WHERE project_key = 'demo' "
        "ORDER BY position"
    ).fetchall()
    reviews = flow.database.execute(
        "SELECT * FROM reviews WHERE project_key = 'demo' ORDER BY review_id"
    ).fetchall()
    return (
        None if aggregate is None else tuple(dict(aggregate).items()),
        tuple(tuple(dict(row).items()) for row in members),
        tuple(tuple(dict(row).items()) for row in reviews),
        flow.database.execute("SELECT count(*) AS n FROM events").fetchone()["n"],
    )


def _no_finalizing_without_an_approved_founder(flow: ProductionShapedFlow) -> None:
    """The tuple Sol's reproduction reached must be UNREACHABLE.

    No aggregate row may be ``'finalizing'`` while its bound founding
    review is absent, missing, not ``approved``, or bound to a commit
    that is not the current founding candidate.
    """

    assert flow.database.execute(
        "SELECT count(*) AS n FROM aggregate_pull_requests a "
        "LEFT JOIN reviews r ON r.review_id = a.founding_review_id "
        "WHERE a.state = 'finalizing' AND (a.founding_review_id IS NULL "
        "OR r.review_id IS NULL OR r.state <> 'approved' "
        "OR r.reviewed_sha <> a.founding_candidate_sha)"
    ).fetchone()["n"] == 0


@pytest.mark.asyncio
async def test_finalize_refuses_an_unreviewed_and_a_corrected_founder(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Sol correction d3b8d453 packet 1, required test (a), part one.

    Finalization is attempted with NO current founding review, and then
    with a ``corrections_required`` one recorded through the REAL
    ``MergerTurnService.submit_review`` path. Each refuses with a typed
    :class:`AggregateFounderUnapproved` and ZERO aggregate / member /
    review writes -- and the aggregate stays ``'accepting'``, which is
    exactly what keeps it re-foundable.
    """

    from hermes_orchestrator.merge import (
        AggregateFounderUnapproved,
        AggregatePrRevisionStale,
    )

    repo = _build_real_stack(tmp_path)
    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)
    coordinator = _real_coordinator(flow)
    designation = coordinator.designate("demo", AGGREGATE_PR, by="operator")
    assert designation.founding_review_id is None
    heads: dict[str, str] = {}
    _wire_real_stack_admission(flow, repo, heads, wire_emitter=True)

    # 1. No founding review exists at all: the designation bound only the
    #    pull request's own live head.
    before = _durable_snapshot(flow)
    with pytest.raises(AggregateFounderUnapproved, match="no founding review"):
        coordinator.finalize(
            "demo", pr_number=AGGREGATE_PR,
            expected_revision=coordinator.get("demo").revision,
        )
    assert _durable_snapshot(flow) == before
    assert coordinator.get("demo").state == "accepting"
    _no_finalizing_without_an_approved_founder(flow)

    # A stale expected revision is still refused for its own reason, and
    # the fence never turns a retryable refusal into a terminal one.
    with pytest.raises(AggregatePrRevisionStale):
        coordinator.finalize("demo", pr_number=AGGREGATE_PR, expected_revision=99)
    assert _durable_snapshot(flow) == before

    # 2. The founder is REVIEWED -- and returned corrections_required
    #    through the real submit path. Such a verdict binds no pull
    #    request of its own, so ``record_verdict_in``'s founding
    #    compare-and-set does not match and the designation still names
    #    no founding review at all.
    heads[AGGREGATE_BRANCH] = repo.founder
    _stage_real(flow, repo, "ENG-1", repo.founder, AGGREGATE_BRANCH)
    emitted = await flow.emitter.emit(
        "demo", "ENG-1", verification=(("uv run pytest -q", "passed"),)
    )
    assert emitted.delivery.delivered is True
    assert (
        await flow.submit(
            "ENG-1", emitted.event.event_id, repo.founder,
            flow.verdict(repo.founder, AGGREGATE_BRANCH, 0, defect=True),
        )
    ).kind == "corrections_required"
    corrected = _review_row(flow, "ENG-1")
    assert corrected["state"] == "corrections_required"
    assert coordinator.get("demo").founding_review_id is None

    after_verdict = _durable_snapshot(flow)
    with pytest.raises(AggregateFounderUnapproved, match="no founding review"):
        coordinator.finalize(
            "demo", pr_number=AGGREGATE_PR,
            expected_revision=coordinator.get("demo").revision,
        )
    assert _durable_snapshot(flow) == after_verdict
    assert coordinator.get("demo").state == "accepting"
    _no_finalizing_without_an_approved_founder(flow)

    # 2b. A ``designate`` REPLAY cannot converge that review onto the
    #     designation either -- a corrections_required verdict records no
    #     pull-request number of its own, so it is never eligible to
    #     BECOME the founding review id. The replay writes nothing at all
    #     and the refusal is unchanged; the founding identity stays the
    #     CANDIDATE SHA, which is what keeps re-founding available.
    replayed = coordinator.designate("demo", AGGREGATE_PR, by="operator")
    assert replayed.founding_review_id is None
    assert replayed.state == "accepting"
    assert int(corrected["pr_number"]) != AGGREGATE_PR
    assert _durable_snapshot(flow) == after_verdict
    with pytest.raises(AggregateFounderUnapproved, match="no founding review"):
        coordinator.finalize(
            "demo", pr_number=AGGREGATE_PR, expected_revision=replayed.revision
        )
    assert _durable_snapshot(flow) == after_verdict
    _no_finalizing_without_an_approved_founder(flow)

    # 3. Nothing merged anywhere, through any recovery entry.
    await _every_recovery_entry(flow)
    assert flow.github.merge_calls == []

    # 4. And the accepting aggregate is still recoverable: the corrected
    #    founder is re-founded, reviewed, approved, and only THEN does
    #    finalization succeed.
    _set_aggregate_pull(flow, repo.founder_corrected)
    refounded = coordinator.redesignate_founder(
        "demo", pr_number=AGGREGATE_PR, candidate_sha=repo.founder_corrected,
        expected_revision=coordinator.get("demo").revision, by="operator",
    )
    assert refounded.state == "accepting"
    assert refounded.founding_review_id is None
    with pytest.raises(AggregateFounderUnapproved, match="no founding review"):
        coordinator.finalize(
            "demo", pr_number=AGGREGATE_PR, expected_revision=refounded.revision
        )
    assert (
        await _submit_through_production(
            flow, repo, heads,
            issue_id="ENG-1", sha=repo.founder_corrected, branch=AGGREGATE_BRANCH,
        )
    ).kind == "deferred"
    finalized = coordinator.finalize(
        "demo", pr_number=AGGREGATE_PR,
        expected_revision=coordinator.get("demo").revision,
    )
    assert finalized.state == "finalizing"
    assert finalized.finalized_head_sha == repo.founder_corrected
    _no_finalizing_without_an_approved_founder(flow)


@pytest.mark.asyncio
async def test_finalize_refuses_a_blocked_bound_founding_review(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Sol correction d3b8d453 packet 1, required test (a), part two.

    A BLOCKED founding review -- an approval whose own merge was refused
    at the GitHub boundary, recorded entirely through the production
    submit path -- is bound by ``designate`` exactly as any other
    nonterminal review of the pull request's head. It still cannot
    authorize a combined head: ``finalize`` refuses with zero writes, and
    the aggregate stays ``'accepting'`` and re-foundable.
    """

    from hermes_orchestrator.github import MergeBlocked
    from hermes_orchestrator.merge import AggregateFounderUnapproved

    repo = _build_real_stack(tmp_path)
    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)
    heads: dict[str, str] = {}
    _wire_real_stack_admission(flow, repo, heads, wire_emitter=True)

    # 1. The founding candidate is approved through the real path, with
    #    no aggregate designated yet, and GitHub refuses its merge.
    flow.github.merge_error = MergeBlocked("pull request head changed")
    await _submit_through_production(
        flow, repo, heads,
        issue_id="ENG-1", sha=repo.founder, branch=AGGREGATE_BRANCH,
    )
    blocked = _review_row(flow, "ENG-1")
    assert blocked["state"] == "blocked"
    assert blocked["merge_sha"] is None
    # The refused merge ATTEMPT is the last GitHub mutation this test
    # tolerates: nothing below may add another one.
    attempted = len(flow.github.merge_calls)
    assert attempted == 1
    flow.github.merge_error = None

    # 2. The pull request is designated; the blocked review IS the bound
    #    founding review (nonterminal, unmerged, this PR's exact head).
    coordinator = _real_coordinator(flow)
    designation = coordinator.designate("demo", AGGREGATE_PR, by="operator")
    assert designation.founding_review_id == str(blocked["review_id"])
    assert designation.founding_candidate_sha == repo.founder

    # 3. Finalization refuses, with zero writes.
    before = _durable_snapshot(flow)
    with pytest.raises(AggregateFounderUnapproved, match="'blocked'"):
        coordinator.finalize(
            "demo", pr_number=AGGREGATE_PR, expected_revision=designation.revision
        )
    assert _durable_snapshot(flow) == before
    assert coordinator.get("demo").state == "accepting"
    _no_finalizing_without_an_approved_founder(flow)
    await _every_recovery_entry(flow)
    assert len(flow.github.merge_calls) == attempted

    # 4. The supported recovery is unchanged: re-found the corrected
    #    candidate; the blocked founder is succeeded, never released.
    _set_aggregate_pull(flow, repo.founder_corrected)
    refounded = coordinator.redesignate_founder(
        "demo", pr_number=AGGREGATE_PR, candidate_sha=repo.founder_corrected,
        expected_revision=designation.revision, by="operator",
    )
    assert refounded.state == "accepting"
    assert refounded.founding_candidate_sha == repo.founder_corrected
    assert refounded.founding_review_id is None


@pytest.mark.asyncio
async def test_only_the_exact_approved_bound_founder_authorizes_finalization(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Sol correction d3b8d453 packet 1, required test (b).

    With the founder approved through the REAL submit path and bound
    atomically by ``record_verdict_in``, finalization succeeds. Every
    other shape of that binding -- a review id that names nothing, a
    founding candidate the bound review never approved, and a bound
    review that is a STACK MEMBER of this same aggregate -- refuses with
    zero writes. Only the aggregate row (the coordinator's own durable
    state) is ever perturbed here; every review row below was written by
    the production path.
    """

    from hermes_orchestrator.merge import AggregateFounderUnapproved

    repo = _build_real_stack(tmp_path)
    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)
    coordinator = _real_coordinator(flow)
    coordinator.designate("demo", AGGREGATE_PR, by="operator")
    heads: dict[str, str] = {}
    _wire_real_stack_admission(flow, repo, heads, wire_emitter=True)

    assert (
        await _submit_through_production(
            flow, repo, heads,
            issue_id="ENG-1", sha=repo.founder, branch=AGGREGATE_BRANCH,
        )
    ).kind == "deferred"
    founding = _review_row(flow, "ENG-1")
    assert founding["state"] == "approved"
    assert coordinator.get("demo").founding_review_id == str(founding["review_id"])

    # A member is approved and stacked, so the tracked head is CUMULATIVE
    # over the founding candidate -- the ordinary shape at finalization.
    assert (
        await _submit_through_production(
            flow, repo, heads,
            issue_id="ENG-20", sha=repo.member_one, branch="feature/eng-20",
        )
    ).kind == "deferred"
    coordinator.prepare(
        "demo", pr_number=AGGREGATE_PR, candidate_sha=repo.member_one,
        combined_head_sha=repo.combined_one,
        expected_revision=coordinator.get("demo").revision,
    )
    _set_aggregate_pull(flow, repo.combined_one)
    assert coordinator.stack(
        "demo", pr_number=AGGREGATE_PR, candidate_sha=repo.member_one,
        combined_head_sha=repo.combined_one,
    ).state == "stacked"
    member = _review_row(flow, "ENG-20")

    def _perturb(**columns: Any) -> None:
        assignments = ", ".join(f"{name} = ?" for name in columns)
        with flow.database.transaction() as connection:
            connection.execute(
                f"UPDATE aggregate_pull_requests SET {assignments} "
                "WHERE project_key = 'demo'",
                tuple(columns.values()),
            )

    revision = coordinator.get("demo").revision
    for columns, expected in (
        ({"founding_review_id": "review:demo:evt-nonexistent"}, "does not exist"),
        ({"founding_candidate_sha": repo.founder_corrected}, "not the current"),
        ({"founding_review_id": str(member["review_id"])}, "stack member"),
    ):
        restore = {
            name: flow.database.execute(
                f"SELECT {name} AS value FROM aggregate_pull_requests "
                "WHERE project_key = 'demo'"
            ).fetchone()["value"]
            for name in columns
        }
        _perturb(**columns)
        before = _durable_snapshot(flow)
        with pytest.raises(AggregateFounderUnapproved, match=expected):
            coordinator.finalize(
                "demo", pr_number=AGGREGATE_PR, expected_revision=revision
            )
        assert _durable_snapshot(flow) == before
        assert coordinator.get("demo").state == "accepting"
        _no_finalizing_without_an_approved_founder(flow)
        _perturb(**restore)

    # Restored to the exact binding the production path wrote, the same
    # call succeeds -- and authorizes exactly the tracked combined head.
    assert _aggregate_identity(coordinator)[:6] == (
        repo.combined_one, revision, 1, "accepting", repo.founder,
        str(founding["review_id"]),
    )
    finalized = coordinator.finalize(
        "demo", pr_number=AGGREGATE_PR, expected_revision=revision
    )
    assert finalized.state == "finalizing"
    assert finalized.finalized_head_sha == repo.combined_one
    _no_finalizing_without_an_approved_founder(flow)


@pytest.mark.asyncio
async def test_a_premature_finalization_is_refused_and_a_second_refounding_recovers(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Sol correction d3b8d453 packet 1, required test (c).

    Sol's exact reproduction, driven entirely through the production
    workflow: designate an UNREVIEWED founder, stack a member, re-found at
    a cumulative corrected head, and attempt to finalize before that
    corrected founder has been reviewed. That finalization -- which
    succeeded before this correction and produced the terminal
    ``finalizing``/``stacked``/``corrections_required`` tuple -- is now
    refused with zero writes, so the aggregate stays ``'accepting'``.

    The rest of the recovery then proceeds exactly as the protocol
    intends: the corrected founder is returned ``corrections_required``
    through ``MergerTurnService.submit_review``, a SECOND re-founding is
    still available (the member ledger retained and re-proven again), the
    final founder is approved, finalization authorizes exactly its head,
    and the founder and the retained member each settle exactly once.
    """

    from hermes_orchestrator.github import MergeResult as _MergeResult
    from hermes_orchestrator.merge import (
        AggregateFounderUnapproved,
        AggregatePrConflict,
    )

    repo = _build_real_stack(tmp_path)
    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)
    coordinator = _real_coordinator(flow)
    designation = coordinator.designate("demo", AGGREGATE_PR, by="operator")
    assert designation.founding_review_id is None
    heads: dict[str, str] = {}
    _wire_real_stack_admission(flow, repo, heads, wire_emitter=True)

    # 1. A member is approved and STACKED while the founder is unreviewed
    #    -- exactly what the protocol permits.
    assert (
        await _submit_through_production(
            flow, repo, heads,
            issue_id="ENG-20", sha=repo.member_one, branch="feature/eng-20",
        )
    ).kind == "deferred"
    coordinator.prepare(
        "demo", pr_number=AGGREGATE_PR, candidate_sha=repo.member_one,
        combined_head_sha=repo.combined_one,
        expected_revision=coordinator.get("demo").revision,
    )
    _set_aggregate_pull(flow, repo.combined_one)
    assert coordinator.stack(
        "demo", pr_number=AGGREGATE_PR, candidate_sha=repo.member_one,
        combined_head_sha=repo.combined_one,
    ).state == "stacked"

    # 2. The founder is re-founded at a CUMULATIVE corrected head, still
    #    unreviewed -- the member ledger is retained.
    _set_aggregate_pull(flow, repo.founder_corrected_cumulative)
    refounded = coordinator.redesignate_founder(
        "demo", pr_number=AGGREGATE_PR,
        candidate_sha=repo.founder_corrected_cumulative,
        expected_revision=coordinator.get("demo").revision, by="operator",
    )
    assert refounded.founding_review_id is None
    assert [m.state for m in coordinator.members("demo", AGGREGATE_PR)] == ["stacked"]

    # 3. THE defect: a premature finalization. It is refused, with zero
    #    writes -- so the aggregate never enters the tuple in which
    #    ``release`` and ``redesignate`` BOTH refuse.
    before = _durable_snapshot(flow)
    with pytest.raises(AggregateFounderUnapproved, match="no founding review"):
        coordinator.finalize(
            "demo", pr_number=AGGREGATE_PR, expected_revision=refounded.revision
        )
    assert _durable_snapshot(flow) == before
    assert coordinator.get("demo").state == "accepting"
    _no_finalizing_without_an_approved_founder(flow)
    # ``release`` still refuses, exactly as documented -- re-founding is
    # the recovery path, and it is still open because we are accepting.
    with pytest.raises(AggregatePrConflict, match="stacked but unmerged"):
        coordinator.release("demo")
    await _every_recovery_entry(flow)
    assert flow.github.merge_calls == []

    # 4. The corrected founder is reviewed and returned
    #    corrections_required through the REAL submit path.
    heads[AGGREGATE_BRANCH] = repo.founder_corrected_cumulative
    _stage_real(
        flow, repo, "ENG-1", repo.founder_corrected_cumulative, AGGREGATE_BRANCH
    )
    emitted = await flow.emitter.emit(
        "demo", "ENG-1", verification=(("uv run pytest -q", "passed"),)
    )
    assert emitted.delivery.delivered is True
    assert (
        await flow.submit(
            "ENG-1", emitted.event.event_id, repo.founder_corrected_cumulative,
            flow.verdict(
                repo.founder_corrected_cumulative, AGGREGATE_BRANCH, 0, defect=True
            ),
        )
    ).kind == "corrections_required"
    original = _review_row(flow, "ENG-1")
    assert original["state"] == "corrections_required"
    after_correction = _durable_snapshot(flow)
    with pytest.raises(AggregateFounderUnapproved, match="no founding review"):
        coordinator.finalize(
            "demo", pr_number=AGGREGATE_PR, expected_revision=refounded.revision
        )
    assert _durable_snapshot(flow) == after_correction
    _no_finalizing_without_an_approved_founder(flow)

    # 5. A SECOND re-founding is still available -- with the member still
    #    retained and re-proven against the new corrected head.
    _set_aggregate_pull(flow, repo.founder_corrected_cumulative_second)
    second = coordinator.redesignate_founder(
        "demo", pr_number=AGGREGATE_PR,
        candidate_sha=repo.founder_corrected_cumulative_second,
        expected_revision=coordinator.get("demo").revision, by="operator",
    )
    assert second.state == "accepting"
    assert second.founding_candidate_sha == repo.founder_corrected_cumulative_second
    assert second.founding_review_id is None
    assert second.designation_revision == designation.designation_revision
    assert [
        (m.candidate_sha, m.state) for m in coordinator.members("demo", AGGREGATE_PR)
    ] == [(repo.member_one, "stacked")]
    assert flow.database.execute(
        "SELECT count(*) AS n FROM events WHERE "
        "event_type = 'aggregate_pr.refounded'"
    ).fetchone()["n"] == 2

    # 6. The final founder is APPROVED through the production path; its
    #    approval is bound atomically and still fenced while accepting.
    assert (
        await _submit_through_production(
            flow, repo, heads,
            issue_id="ENG-1", sha=repo.founder_corrected_cumulative_second,
            branch=AGGREGATE_BRANCH,
        )
    ).kind == "deferred"
    final_review = _review_row(flow, "ENG-1")
    assert final_review["state"] == "approved"
    assert coordinator.get("demo").founding_review_id == str(
        final_review["review_id"]
    )
    assert flow.database.execute(
        "SELECT state FROM reviews WHERE review_id = ?",
        (str(original["review_id"]),),
    ).fetchone()["state"] == "superseded"

    # 7. Only now does finalization succeed -- at exactly that head -- and
    #    the founder and the RETAINED member each settle exactly once.
    finalized = coordinator.finalize(
        "demo", pr_number=AGGREGATE_PR,
        expected_revision=coordinator.get("demo").revision,
    )
    assert finalized.state == "finalizing"
    assert finalized.finalized_head_sha == (
        repo.founder_corrected_cumulative_second
    )
    _no_finalizing_without_an_approved_founder(flow)
    flow.github.merge_result = _MergeResult(
        repo.corrected_cumulative_second_squash_sha, already_merged=False
    )
    await _every_recovery_entry(flow)
    assert len(flow.github.merge_calls) == 1
    assert flow.github.merge_calls[0]["expected_head_sha"] == (
        repo.founder_corrected_cumulative_second
    )
    for issue_id, sha in (
        ("ENG-1", repo.founder_corrected_cumulative_second),
        ("ENG-20", repo.member_one),
    ):
        row = _review_row(flow, issue_id)
        assert row["state"] == "merged"
        assert row["reviewed_sha"] == sha
        assert row["merge_sha"] == repo.corrected_cumulative_second_squash_sha
        assert flow.database.execute(
            "SELECT count(*) AS n FROM events WHERE "
            "event_type = 'merge.proven' AND aggregate_id = ?",
            (str(row["review_id"]),),
        ).fetchone()["n"] == 1
    assert [m.state for m in coordinator.members("demo", AGGREGATE_PR)] == [
        "integrated"
    ]
    assert coordinator.get("demo").state == "closed"
    await _every_recovery_entry(flow)
    assert len(flow.github.merge_calls) == 1


@pytest.mark.asyncio
async def test_finalization_raced_against_the_founding_verdict_always_converges(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Sol correction d3b8d453 packet 1, required test (d).

    Finalization is raced against the founding verdict/correction with the
    existing two-connection hook harness, so the race is genuine SQLite
    serialization rather than an in-process monkeypatch: the losing side
    commits on a SECOND ``Database`` over the same file, inside the gap
    between the admission's read-only proof and its durable
    compare-and-set.

    Four orderings, in sequence on ONE real aggregate over a real git
    repository. Only a COMMITTED exact approval ever lets a finalization
    win, and after every one of them the
    ``finalizing``-with-a-rejected-founder tuple is unreachable.
    """

    from hermes_orchestrator.git import GitVerifier
    from hermes_orchestrator.github import MergeResult as _MergeResult
    from hermes_orchestrator.merge import (
        AggregateFounderUnapproved,
        AggregatePrCoordinator,
    )

    repo = _build_real_stack(tmp_path)
    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)
    coordinator = _real_coordinator(flow)
    designation = coordinator.designate("demo", AGGREGATE_PR, by="operator")

    other = Database.open(flow.database.path)
    try:
        racing = AggregatePrCoordinator(
            projects=flow.projects,
            github=flow.github,
            git=GitVerifier(),
            database=other,
            now=lambda: NOW,
        )
        refusals: list[str] = []

        def _finalize_on_the_other_connection() -> None:
            try:
                racing.finalize(
                    "demo", pr_number=AGGREGATE_PR,
                    expected_revision=racing.get("demo").revision,
                )
            except AggregateFounderUnapproved as error:
                refusals.append(str(error))

        # --- ordering A: the finalization commits BEFORE the founding
        #     verdict row exists. It must lose, with zero writes.
        heads: dict[str, str] = {}
        channels = _racing_stack_admission(
            flow, repo, heads, _finalize_on_the_other_connection
        )
        heads[AGGREGATE_BRANCH] = repo.founder
        _stage_real(flow, repo, "ENG-1", repo.founder, AGGREGATE_BRANCH)
        emitted = await flow.emitter.emit(
            "demo", "ENG-1", verification=(("uv run pytest -q", "passed"),)
        )
        assert emitted.delivery.delivered is True
        assert (
            await flow.submit(
                "ENG-1", emitted.event.event_id, repo.founder,
                flow.verdict(repo.founder, AGGREGATE_BRANCH, 0, defect=True),
            )
        ).kind == "corrections_required"
        assert channels.fired is True
        assert len(refusals) == 1
        assert "no founding review" in refusals[0]
        raced = coordinator.get("demo")
        assert raced.state == "accepting"
        assert raced.revision == designation.revision
        assert raced.finalized_head_sha is None
        _no_finalizing_without_an_approved_founder(flow)

        # --- ordering B: the correction is now COMMITTED, and the fence
        #     reads the review row in the finalization transaction, so a
        #     finalization attempted after it refuses too, with zero
        #     writes -- on either connection.
        _wire_real_stack_admission(flow, repo, heads, wire_emitter=True)
        assert _review_row(flow, "ENG-1")["state"] == "corrections_required"
        before = _durable_snapshot(flow)
        for which in (coordinator, racing):
            with pytest.raises(AggregateFounderUnapproved):
                which.finalize(
                    "demo", pr_number=AGGREGATE_PR,
                    expected_revision=which.get("demo").revision,
                )
        assert _durable_snapshot(flow) == before
        _no_finalizing_without_an_approved_founder(flow)

        # --- ordering C: only a COMMITTED exact approval lets a
        #     finalization win -- including one driven from the other
        #     connection.
        _set_aggregate_pull(flow, repo.founder_corrected_cumulative)
        coordinator.redesignate_founder(
            "demo", pr_number=AGGREGATE_PR,
            candidate_sha=repo.founder_corrected_cumulative,
            expected_revision=coordinator.get("demo").revision, by="operator",
        )
        assert (
            await _submit_through_production(
                flow, repo, heads,
                issue_id="ENG-1", sha=repo.founder_corrected_cumulative,
                branch=AGGREGATE_BRANCH,
            )
        ).kind == "deferred"
        approved = _review_row(flow, "ENG-1")
        assert approved["state"] == "approved"
        won = racing.finalize(
            "demo", pr_number=AGGREGATE_PR,
            expected_revision=racing.get("demo").revision,
        )
        assert won.state == "finalizing"
        assert won.finalized_head_sha == repo.founder_corrected_cumulative
        assert coordinator.get("demo").founding_review_id == str(
            approved["review_id"]
        )
        _no_finalizing_without_an_approved_founder(flow)

        # --- ordering D: the finalization won first, and nothing recorded
        #     afterwards can rebind the founding identity. A further
        #     same-branch candidate is refused outright while finalizing
        #     (``record_verdict_in`` only ever fills a founding review id
        #     that is still NULL), so the authorized tuple is immutable,
        #     and the merge lands exactly once at that exact head.
        bound = _aggregate_identity(coordinator)
        late = await _emit_only(
            flow, repo, heads,
            issue_id="ENG-30", sha=repo.founder_corrected,
            branch=AGGREGATE_BRANCH,
        )
        assert late.delivery.delivered is False
        assert _review_row(flow, "ENG-30") is None
        assert _aggregate_identity(coordinator) == bound
        _no_finalizing_without_an_approved_founder(flow)

        flow.github.merge_result = _MergeResult(
            repo.corrected_cumulative_squash_sha, already_merged=False
        )
        await _every_recovery_entry(flow)
        assert len(flow.github.merge_calls) == 1
        assert flow.github.merge_calls[0]["expected_head_sha"] == (
            repo.founder_corrected_cumulative
        )
        merged = _review_row(flow, "ENG-1")
        assert merged["state"] == "merged"
        assert merged["merge_sha"] == repo.corrected_cumulative_squash_sha
        assert coordinator.get("demo").state == "closed"
        _no_finalizing_without_an_approved_founder(flow)
    finally:
        other.close()


@pytest.mark.asyncio
async def test_a_finalizing_aggregate_with_a_rejected_founder_returns_to_accepting(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Sol correction d3b8d453 packet 2: the durable transition back.

    ``finalize``'s fence keeps an aggregate out of ``'finalizing'``
    without an approved founder, but a row can still STOP having one
    afterwards -- here through the production path, when the founding
    merge is refused at the GitHub boundary and the founding review
    becomes ``'blocked'`` while the aggregate is already ``'finalizing'``.
    With a member ``'stacked'`` that is precisely Sol's terminal tuple:
    ``release`` refuses, and before this correction so did
    ``redesignate_founder``.

    ``redesignate_founder`` now accepts a ``'finalizing'`` aggregate whose
    bound founder is NOT approved, returns it to ``'accepting'`` in the
    same transaction -- clearing ``finalized_head_sha``, retaining and
    re-proving every member -- and still refuses while that founder IS
    approved.
    """

    from hermes_orchestrator.github import MergeBlocked
    from hermes_orchestrator.github import MergeResult as _MergeResult
    from hermes_orchestrator.merge import AggregatePrConflict

    repo = _build_real_stack(tmp_path)
    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)
    coordinator = _real_coordinator(flow)
    designation = coordinator.designate("demo", AGGREGATE_PR, by="operator")
    heads: dict[str, str] = {}
    _wire_real_stack_admission(flow, repo, heads, wire_emitter=True)

    # 1. The founder is approved, then a member is approved and stacked.
    assert (
        await _submit_through_production(
            flow, repo, heads,
            issue_id="ENG-1", sha=repo.founder, branch=AGGREGATE_BRANCH,
        )
    ).kind == "deferred"
    assert (
        await _submit_through_production(
            flow, repo, heads,
            issue_id="ENG-20", sha=repo.member_one, branch="feature/eng-20",
        )
    ).kind == "deferred"
    coordinator.prepare(
        "demo", pr_number=AGGREGATE_PR, candidate_sha=repo.member_one,
        combined_head_sha=repo.combined_one,
        expected_revision=coordinator.get("demo").revision,
    )
    _set_aggregate_pull(flow, repo.combined_one)
    assert coordinator.stack(
        "demo", pr_number=AGGREGATE_PR, candidate_sha=repo.member_one,
        combined_head_sha=repo.combined_one,
    ).state == "stacked"

    # 2. Finalization is authorized -- the founder IS approved.
    finalized = coordinator.finalize(
        "demo", pr_number=AGGREGATE_PR,
        expected_revision=coordinator.get("demo").revision,
    )
    assert finalized.state == "finalizing"
    assert finalized.finalized_head_sha == repo.combined_one
    _no_finalizing_without_an_approved_founder(flow)

    # 3. While that founder is APPROVED, re-founding still refuses: the
    #    approval authorized an exact head and is never re-founded out
    #    from under, with zero writes.
    _set_aggregate_pull(flow, repo.founder_corrected_cumulative)
    before = _durable_snapshot(flow)
    with pytest.raises(AggregatePrConflict, match="approved founding review"):
        coordinator.redesignate_founder(
            "demo", pr_number=AGGREGATE_PR,
            candidate_sha=repo.founder_corrected_cumulative,
            expected_revision=finalized.revision, by="operator",
        )
    assert _durable_snapshot(flow) == before
    assert coordinator.get("demo").state == "finalizing"

    # 4. The founding merge is REFUSED at the GitHub boundary, through the
    #    ordinary settlement-resume entry: the founding review becomes
    #    'blocked' while the aggregate is already 'finalizing'.
    _set_aggregate_pull(flow, repo.combined_one)
    flow.github.merge_error = MergeBlocked("pull request head changed")
    await _every_recovery_entry(flow)
    flow.github.merge_error = None
    founding = _review_row(flow, "ENG-1")
    assert founding["state"] == "blocked"
    assert founding["merge_sha"] is None
    stuck = coordinator.get("demo")
    assert stuck.state == "finalizing"
    assert stuck.founding_review_id == str(founding["review_id"])
    # Sol's terminal tuple, exactly: release refuses too.
    with pytest.raises(AggregatePrConflict, match="stacked but unmerged"):
        coordinator.release("demo")

    # 5. The durable transition back: re-founding at a CUMULATIVE
    #    corrected head returns the aggregate to 'accepting', clears the
    #    authorized head, and retains + re-proves the member.
    _set_aggregate_pull(flow, repo.founder_corrected_cumulative)
    recovered = coordinator.redesignate_founder(
        "demo", pr_number=AGGREGATE_PR,
        candidate_sha=repo.founder_corrected_cumulative,
        expected_revision=stuck.revision, by="operator",
    )
    assert recovered.state == "accepting"
    assert recovered.finalized_head_sha is None
    assert recovered.founding_review_id is None
    assert recovered.founding_candidate_sha == repo.founder_corrected_cumulative
    assert recovered.head_sha == repo.founder_corrected_cumulative
    assert recovered.revision == stuck.revision + 1
    assert recovered.designation_revision == designation.designation_revision
    assert [
        (m.candidate_sha, m.state) for m in coordinator.members("demo", AGGREGATE_PR)
    ] == [(repo.member_one, "stacked")]
    payload = json.loads(
        flow.database.execute(
            "SELECT payload_json FROM events WHERE "
            "event_type = 'aggregate_pr.refounded'"
        ).fetchone()["payload_json"]
    )
    assert payload["prior_state"] == "finalizing"
    assert payload["prior_head_sha"] == repo.combined_one
    assert payload["retained_member_shas"] == [repo.member_one]
    _no_finalizing_without_an_approved_founder(flow)

    # 6. And the recovered aggregate completes normally: the corrected
    #    founder is reviewed on the pull request's own branch, approved,
    #    finalized, merged, and the retained member settles exactly once.
    assert (
        await _submit_through_production(
            flow, repo, heads,
            issue_id="ENG-2", sha=repo.founder_corrected_cumulative,
            branch=AGGREGATE_BRANCH,
        )
    ).kind == "deferred"
    coordinator.finalize(
        "demo", pr_number=AGGREGATE_PR,
        expected_revision=coordinator.get("demo").revision,
    )
    flow.github.merge_result = _MergeResult(
        repo.corrected_cumulative_squash_sha, already_merged=False
    )
    merges_before = len(flow.github.merge_calls)
    await _every_recovery_entry(flow)
    assert len(flow.github.merge_calls) == merges_before + 1
    assert flow.github.merge_calls[-1]["expected_head_sha"] == (
        repo.founder_corrected_cumulative
    )
    for issue_id in ("ENG-2", "ENG-20"):
        row = _review_row(flow, issue_id)
        assert row["state"] == "merged"
        assert row["merge_sha"] == repo.corrected_cumulative_squash_sha
        assert flow.database.execute(
            "SELECT count(*) AS n FROM events WHERE "
            "event_type = 'merge.proven' AND aggregate_id = ?",
            (str(row["review_id"]),),
        ).fetchone()["n"] == 1
    assert [m.state for m in coordinator.members("demo", AGGREGATE_PR)] == [
        "integrated"
    ]
    assert coordinator.get("demo").state == "closed"


# --- Sol correction d68e2f38: the SUPPORTED post-finalize head-drift path
# leaves the founding review ``'stale'``. That is ordinary drift -- the
# merge drive read the live pull request, found its head was no longer
# the authorized combined head, and merged NOTHING -- so the aggregate
# must stay recoverable through corrected-founder redesignation with the
# stacked member ledger retained, exactly as a ``corrections_required`` or
# ``blocked`` founder already is.


async def _finalized_with_a_stacked_member(
    flow: ProductionShapedFlow,
    repo: _RealStack,
    heads: dict[str, str],
    coordinator: Any,
) -> Any:
    """Approve the founder, stack member one, finalize -- all production.

    Ends in ``'finalizing'`` at the cumulative combined head, with the
    founding review APPROVED and bound by ``record_verdict_in``.
    """

    assert (
        await _submit_through_production(
            flow, repo, heads,
            issue_id="ENG-1", sha=repo.founder, branch=AGGREGATE_BRANCH,
        )
    ).kind == "deferred"
    assert (
        await _submit_through_production(
            flow, repo, heads,
            issue_id="ENG-20", sha=repo.member_one, branch="feature/eng-20",
        )
    ).kind == "deferred"
    coordinator.prepare(
        "demo", pr_number=AGGREGATE_PR, candidate_sha=repo.member_one,
        combined_head_sha=repo.combined_one,
        expected_revision=coordinator.get("demo").revision,
    )
    _set_aggregate_pull(flow, repo.combined_one)
    assert coordinator.stack(
        "demo", pr_number=AGGREGATE_PR, candidate_sha=repo.member_one,
        combined_head_sha=repo.combined_one,
    ).state == "stacked"
    finalized = coordinator.finalize(
        "demo", pr_number=AGGREGATE_PR,
        expected_revision=coordinator.get("demo").revision,
    )
    assert finalized.state == "finalizing"
    assert finalized.finalized_head_sha == repo.combined_one
    _no_finalizing_without_an_approved_founder(flow)
    return finalized


async def _drift_the_live_head_until_stale(
    flow: ProductionShapedFlow,
    coordinator: Any,
    *,
    drifted_head: str,
    issue_id: str,
) -> Any:
    """Move the aggregate branch's LIVE head, then run the production
    recovery entries so the merge drive observes the drift.

    ``_drive_merge`` reads the live pull request, finds its head is not
    the authorized combined head, merges nothing at all, and transitions
    the founding review to ``'stale'`` -- the exact supported path Sol's
    reproduction ends on.
    """

    _set_aggregate_pull(flow, drifted_head)
    merges_before = len(flow.github.merge_calls)
    await _every_recovery_entry(flow)
    # The drift merged NOTHING: no mutation boundary was ever crossed,
    # which is precisely why re-founding over it drops no landed work.
    assert len(flow.github.merge_calls) == merges_before
    founding = _review_row(flow, issue_id)
    assert founding["state"] == "stale"
    assert founding["merge_sha"] is None
    stuck = coordinator.get("demo")
    assert stuck.state == "finalizing"
    assert stuck.founding_review_id == str(founding["review_id"])
    retained = coordinator.members("demo", AGGREGATE_PR)
    assert retained and all(member.state == "stacked" for member in retained)
    return stuck


def _no_stranded_finalizing_aggregate(flow: ProductionShapedFlow) -> None:
    """Sol correction d68e2f38: the terminal tuple must stay RECOVERABLE.

    A ``'finalizing'`` aggregate that still retains a ``'stacked'``
    member is one ``release`` refuses by design, so its founding review
    must be in a state that either authorizes the merge (``approved``) or
    that ``redesignate_founder`` succeeds
    (:data:`AggregatePrCoordinator.REDESIGNATABLE_FOUNDING_STATES`), or
    be an EXPLICIT operator-only hold
    (:data:`AggregatePrCoordinator.RECONCILIATION_HOLD_FOUNDING_STATES`,
    refused by name with ``AggregateReconciliationHold``). Anything else
    is the deadlock this correction removes.
    """

    from hermes_orchestrator.merge import AggregatePrCoordinator as _Coordinator

    allowed = (
        "approved",
        *_Coordinator.REDESIGNATABLE_FOUNDING_STATES,
        *_Coordinator.RECONCILIATION_HOLD_FOUNDING_STATES,
    )
    rows = flow.database.execute(
        "SELECT a.pr_number, r.review_id, r.state FROM aggregate_pull_requests a "
        "LEFT JOIN reviews r ON r.reviewed_sha = a.founding_candidate_sha "
        "AND r.project_key = a.project_key "
        "WHERE a.state = 'finalizing' AND EXISTS (SELECT 1 FROM "
        "aggregate_stack_members m WHERE m.project_key = a.project_key "
        "AND m.pr_number = a.pr_number AND m.state = 'stacked')"
    ).fetchall()
    for row in rows:
        assert row["review_id"] is None or str(row["state"]) in allowed, (
            f"aggregate #{row['pr_number']} is finalizing with a stacked "
            f"member and a founding review in {row['state']!r}, which "
            "neither release nor redesignate can recover"
        )


@pytest.mark.asyncio
async def test_post_finalize_head_drift_leaves_a_stale_founder_refoundable(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Sol correction d68e2f38, required test (a).

    The REAL production path, end to end, with no direct
    ``record_verdict`` call and no SQL-seeded review row: the founder is
    approved through ``MergerTurnService.submit_review``, member one is
    approved and STACKED, ``finalize`` authorizes the exact cumulative
    combined head, and then the aggregate branch's live head moves to the
    corrected founding candidate. The production merge drive observes the
    drift, merges nothing, and marks the founding review ``'stale'`` --
    reaching Sol's terminal tuple ``('finalizing', 'stale', ['stacked'])``
    exactly.

    ``release`` refuses (a reviewed member is stacked and unmerged), and
    ``redesignate_founder`` must therefore succeed: back to
    ``'accepting'`` with ``finalized_head_sha`` cleared, the founder
    binding cleared for the corrected review to fill atomically,
    ``designation_revision`` unchanged so the member ledger stays bound,
    and the member retained and re-proven against real git.
    """

    from hermes_orchestrator.merge import AggregatePrConflict

    repo = _build_real_stack(tmp_path)
    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)
    coordinator = _real_coordinator(flow)
    designation = coordinator.designate("demo", AGGREGATE_PR, by="operator")
    heads: dict[str, str] = {}
    _wire_real_stack_admission(flow, repo, heads, wire_emitter=True)

    await _finalized_with_a_stacked_member(flow, repo, heads, coordinator)

    # 1. The supported post-finalize head drift: the branch moves to the
    #    corrected founding candidate and the merge drive goes 'stale'.
    stuck = await _drift_the_live_head_until_stale(
        flow, coordinator,
        drifted_head=repo.founder_corrected_cumulative, issue_id="ENG-1",
    )
    assert stuck.finalized_head_sha == repo.combined_one
    assert [
        (m.candidate_sha, m.state)
        for m in coordinator.members("demo", AGGREGATE_PR)
    ] == [(repo.member_one, "stacked")]

    # 2. Sol's terminal tuple: release refuses the retained member, so
    #    re-founding is the ONLY recovery and it must not refuse.
    with pytest.raises(AggregatePrConflict, match="stacked but unmerged"):
        coordinator.release("demo")
    _no_stranded_finalizing_aggregate(flow)

    # 3. The durable recovery, in one transaction.
    before_members = [
        (m.candidate_sha, m.stacked_head_sha)
        for m in coordinator.members("demo", AGGREGATE_PR)
    ]
    recovered = coordinator.redesignate_founder(
        "demo", pr_number=AGGREGATE_PR,
        candidate_sha=repo.founder_corrected_cumulative,
        expected_revision=stuck.revision, by="operator",
    )
    assert recovered.state == "accepting"
    assert recovered.finalized_head_sha is None
    assert recovered.founding_review_id is None
    assert recovered.founding_candidate_sha == repo.founder_corrected_cumulative
    assert recovered.head_sha == repo.founder_corrected_cumulative
    assert recovered.revision == stuck.revision + 1
    # The DESIGNATION is unchanged, so every binding taken under it holds.
    assert recovered.designation_revision == designation.designation_revision
    assert [
        (m.candidate_sha, m.stacked_head_sha)
        for m in coordinator.members("demo", AGGREGATE_PR)
    ] == before_members
    assert [
        m.state for m in coordinator.members("demo", AGGREGATE_PR)
    ] == ["stacked"]
    payload = json.loads(
        flow.database.execute(
            "SELECT payload_json FROM events WHERE "
            "event_type = 'aggregate_pr.refounded'"
        ).fetchone()["payload_json"]
    )
    assert payload["prior_state"] == "finalizing"
    assert payload["prior_head_sha"] == repo.combined_one
    assert payload["retained_member_shas"] == [repo.member_one]
    assert payload["retained_member_head_shas"] == [repo.combined_one]
    _no_finalizing_without_an_approved_founder(flow)
    _no_stranded_finalizing_aggregate(flow)
    # And the retained member's own admission binding still names the
    # live designation revision.
    member = _review_row(flow, "ENG-20")
    assert member["stack_state"] == "stacked"
    assert member["aggregate_revision"] == recovered.designation_revision


@pytest.mark.asyncio
async def test_the_refounded_stale_aggregate_merges_and_settles_exactly_once(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Sol correction d68e2f38, required test (b).

    The same scenario, continued to the end through production paths: the
    corrected founding candidate is admitted on the aggregate pull
    request's OWN branch, approved through
    ``MergerTurnService.submit_review``, still fenced while accepting,
    finalized at exactly that head, merged by a REAL squash landing, and
    settled -- the founder and the RETAINED member exactly once each,
    with the aggregate closing.
    """

    from hermes_orchestrator.github import MergeResult as _MergeResult

    repo = _build_real_stack(tmp_path)
    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)
    coordinator = _real_coordinator(flow)
    coordinator.designate("demo", AGGREGATE_PR, by="operator")
    heads: dict[str, str] = {}
    _wire_real_stack_admission(flow, repo, heads, wire_emitter=True)

    await _finalized_with_a_stacked_member(flow, repo, heads, coordinator)
    stuck = await _drift_the_live_head_until_stale(
        flow, coordinator,
        drifted_head=repo.founder_corrected_cumulative, issue_id="ENG-1",
    )
    coordinator.redesignate_founder(
        "demo", pr_number=AGGREGATE_PR,
        candidate_sha=repo.founder_corrected_cumulative,
        expected_revision=stuck.revision, by="operator",
    )

    # The corrected founder enters review through the pull request's own
    # branch -- the ONE surface a founding candidate has -- and its
    # approval is fully persisted and STILL fenced while accepting.
    assert (
        await _submit_through_production(
            flow, repo, heads,
            issue_id="ENG-2", sha=repo.founder_corrected_cumulative,
            branch=AGGREGATE_BRANCH,
        )
    ).kind == "deferred"
    corrected = _review_row(flow, "ENG-2")
    assert corrected["state"] == "approved"
    assert corrected["merge_sha"] is None
    assert coordinator.get("demo").founding_review_id == str(
        corrected["review_id"]
    )
    assert flow.github.merge_calls == []
    await _every_recovery_entry(flow)
    assert flow.github.merge_calls == []

    # Only finalize authorizes the exact corrected head.
    finalized = coordinator.finalize(
        "demo", pr_number=AGGREGATE_PR,
        expected_revision=coordinator.get("demo").revision,
    )
    assert finalized.finalized_head_sha == repo.founder_corrected_cumulative
    _no_finalizing_without_an_approved_founder(flow)

    flow.github.merge_result = _MergeResult(
        repo.corrected_cumulative_squash_sha, already_merged=False
    )
    await _every_recovery_entry(flow)
    # Exactly one merge, at exactly the authorized head.
    assert len(flow.github.merge_calls) == 1
    assert flow.github.merge_calls[0]["expected_head_sha"] == (
        repo.founder_corrected_cumulative
    )
    # Idempotent under every further recovery entry.
    await _every_recovery_entry(flow)
    assert len(flow.github.merge_calls) == 1
    for issue_id in ("ENG-2", "ENG-20"):
        row = _review_row(flow, issue_id)
        assert row["state"] == "merged"
        assert row["merge_sha"] == repo.corrected_cumulative_squash_sha
        assert flow.database.execute(
            "SELECT count(*) AS n FROM events WHERE "
            "event_type = 'merge.proven' AND aggregate_id = ?",
            (str(row["review_id"]),),
        ).fetchone()["n"] == 1
    # The stale original founder never merged anything.
    original = _review_row(flow, "ENG-1")
    assert original["state"] == "stale"
    assert original["merge_sha"] is None
    assert [
        m.state for m in coordinator.members("demo", AGGREGATE_PR)
    ] == ["integrated"]
    assert coordinator.get("demo").state == "closed"


class _RefoundingDuringTheMergeDrive:
    """``ReviewService._live_aggregate_row``, with a hook interposed
    between the merge drive's live pull-request read and its read of the
    aggregate row it will decide authority against.

    The hook commits a ``redesignate_founder`` on a SECOND ``Database``
    over the same file, so the race is genuine SQLite serialization
    rather than an in-process monkeypatch. It fires exactly once, and
    only on a call that is NOT already inside a caller's transaction --
    an interposition inside an open write transaction would deadlock the
    second connection's ``BEGIN IMMEDIATE`` rather than race it.
    """

    def __init__(self, reviews: Any, hook: Any) -> None:
        self._reviews = reviews
        self._inner = reviews._live_aggregate_row
        self._hook = hook
        self.fired = False

    def __call__(self, record: Any, connection: Any | None = None) -> Any:
        if not self.fired and connection is None:
            self.fired = True
            self._hook()
        return self._inner(record, connection)


@pytest.mark.asyncio
async def test_the_stale_transition_and_refounding_race_always_converges(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """Sol correction d68e2f38, required test (d).

    The ``'stale'`` transition (a merge drive observing post-finalize head
    drift) and corrected-founder redesignation both compare-and-set the
    aggregate and review rows in their OWN immediate transactions. No
    ordering may strand the aggregate or lose stacked-member state.

    Three orderings, in sequence on ONE real aggregate over a real git
    repository, with the re-founding committing on a SECOND database
    connection over the same file and a hook interposed inside the merge
    drive's own read sequence, so the race is genuine SQLite
    serialization rather than an in-process monkeypatch:

    A. the re-founding commits INSIDE the drive's gap, BEFORE the drive's
       own ``'stale'`` transition. The founder is still ``approved`` and
       the aggregate ``'finalizing'``, so it is REFUSED with zero writes
       -- an actually approved finalizing founder stays protected even
       under the race -- and the drive's transition to ``'stale'``
       proceeds untouched. This is also WHY "stale after redesignate" can
       never strand the founder: only an ``approved`` review ever reaches
       the ``'stale'`` transition at all, and an ``approved`` founder is
       exactly the one re-founding always refuses;
    B. the ordinary ordering -- the drive has committed ``'stale'`` and
       the re-founding follows it on the other connection. It SUCCEEDS,
       back to ``'accepting'`` with the member retained and
       ``designation_revision`` unchanged;
    C. the inverse -- a merge drive that runs after the committed
       re-founding, with the live head moved BACK to the old authorized
       combined head. It refuses to merge that head, never re-marks the
       replaced founder, and leaves the retained member ledger exactly
       as it was.

    And after all three the aggregate still completes normally: the
    corrected founder is approved, finalized, merged by a REAL squash
    landing, and the retained member settles exactly once.
    """

    from hermes_orchestrator.git import GitVerifier
    from hermes_orchestrator.github import MergeResult as _MergeResult
    from hermes_orchestrator.merge import (
        AggregatePrConflict,
        AggregatePrCoordinator,
    )

    repo = _build_real_stack(tmp_path)
    _use_real_repository(flow, repo)
    await flow.merger.ensure_thread("demo")
    _set_aggregate_pull(flow, repo.founder)
    coordinator = _real_coordinator(flow)
    designation = coordinator.designate("demo", AGGREGATE_PR, by="operator")
    heads: dict[str, str] = {}
    _wire_real_stack_admission(flow, repo, heads, wire_emitter=True)

    other = Database.open(flow.database.path)
    try:
        racing = AggregatePrCoordinator(
            projects=flow.projects,
            github=flow.github,
            git=GitVerifier(),
            database=other,
            now=lambda: NOW,
        )
        await _finalized_with_a_stacked_member(flow, repo, heads, coordinator)

        # --- ordering A: the re-founding commits in the drive's own gap,
        #     while the founder is still approved.
        _set_aggregate_pull(flow, repo.founder_corrected_cumulative)
        stuck = coordinator.get("demo")
        refusals: list[str] = []

        def _refound_on_the_other_connection() -> None:
            try:
                racing.redesignate_founder(
                    "demo", pr_number=AGGREGATE_PR,
                    candidate_sha=repo.founder_corrected_cumulative,
                    expected_revision=racing.get("demo").revision,
                    by="operator",
                )
            except AggregatePrConflict as error:
                refusals.append(str(error))

        hooked = _RefoundingDuringTheMergeDrive(
            flow.reviews, _refound_on_the_other_connection
        )
        flow.reviews._live_aggregate_row = hooked
        try:
            await _every_recovery_entry(flow)
        finally:
            del flow.reviews._live_aggregate_row
        assert hooked.fired is True
        assert len(refusals) == 1
        assert "approved founding review" in refusals[0]
        # The refusal wrote nothing, and the drive's own transition ran
        # exactly as it would have without the race: 'stale', no merge.
        original = _review_row(flow, "ENG-1")
        assert original["state"] == "stale"
        assert original["merge_sha"] is None
        assert flow.github.merge_calls == []
        assert coordinator.get("demo") == stuck
        assert [
            (m.candidate_sha, m.state)
            for m in coordinator.members("demo", AGGREGATE_PR)
        ] == [(repo.member_one, "stacked")]
        with pytest.raises(AggregatePrConflict, match="stacked but unmerged"):
            racing.release("demo")
        _no_stranded_finalizing_aggregate(flow)

        # --- ordering B: the same call, now AFTER the committed 'stale'
        #     transition, on the other connection -- it succeeds.
        recovered = racing.redesignate_founder(
            "demo", pr_number=AGGREGATE_PR,
            candidate_sha=repo.founder_corrected_cumulative,
            expected_revision=racing.get("demo").revision, by="operator",
        )
        assert recovered.state == "accepting"
        assert recovered.finalized_head_sha is None
        assert recovered.founding_review_id is None
        assert recovered.founding_candidate_sha == (
            repo.founder_corrected_cumulative
        )
        assert recovered.head_sha == repo.founder_corrected_cumulative
        assert recovered.revision == stuck.revision + 1
        assert recovered.designation_revision == designation.designation_revision
        # The FIRST connection sees exactly the committed row.
        assert coordinator.get("demo") == recovered
        assert [
            (m.candidate_sha, m.state)
            for m in coordinator.members("demo", AGGREGATE_PR)
        ] == [(repo.member_one, "stacked")]
        _no_finalizing_without_an_approved_founder(flow)
        _no_stranded_finalizing_aggregate(flow)

        # --- ordering C: the live head goes BACK to the old authorized
        #     combined head. A merge drive observing the redesignated
        #     aggregate refuses to merge it, and cannot re-mark the
        #     replaced founder.
        _set_aggregate_pull(flow, repo.combined_one)
        before_members = [
            (m.candidate_sha, m.state, m.stacked_head_sha)
            for m in coordinator.members("demo", AGGREGATE_PR)
        ]
        await _every_recovery_entry(flow)
        assert flow.github.merge_calls == []
        replaced = _review_row(flow, "ENG-1")
        assert replaced["state"] == "stale"
        assert replaced["merge_sha"] is None
        after = coordinator.get("demo")
        assert after.state == "accepting"
        assert after.head_sha == repo.founder_corrected_cumulative
        assert after.founding_candidate_sha == repo.founder_corrected_cumulative
        assert [
            (m.candidate_sha, m.state, m.stacked_head_sha)
            for m in coordinator.members("demo", AGGREGATE_PR)
        ] == before_members
        _no_stranded_finalizing_aggregate(flow)

        # --- and nothing is stranded: the aggregate completes normally.
        _set_aggregate_pull(flow, repo.founder_corrected_cumulative)
        assert (
            await _submit_through_production(
                flow, repo, heads,
                issue_id="ENG-2", sha=repo.founder_corrected_cumulative,
                branch=AGGREGATE_BRANCH,
            )
        ).kind == "deferred"
        coordinator.finalize(
            "demo", pr_number=AGGREGATE_PR,
            expected_revision=coordinator.get("demo").revision,
        )
        flow.github.merge_result = _MergeResult(
            repo.corrected_cumulative_squash_sha, already_merged=False
        )
        await _every_recovery_entry(flow)
        assert len(flow.github.merge_calls) == 1
        assert flow.github.merge_calls[0]["expected_head_sha"] == (
            repo.founder_corrected_cumulative
        )
        for issue_id in ("ENG-2", "ENG-20"):
            row = _review_row(flow, issue_id)
            assert row["state"] == "merged"
            assert row["merge_sha"] == repo.corrected_cumulative_squash_sha
            assert flow.database.execute(
                "SELECT count(*) AS n FROM events WHERE "
                "event_type = 'merge.proven' AND aggregate_id = ?",
                (str(row["review_id"]),),
            ).fetchone()["n"] == 1
        assert [
            m.state for m in coordinator.members("demo", AGGREGATE_PR)
        ] == ["integrated"]
        assert coordinator.get("demo").state == "closed"
    finally:
        other.close()


# ---------------------------------------------------------------------------
# INFRA-361 (Sol correction 0d222b2c, packet 2): the review-custody fence
# over every terminal completion / ownership / lease-reclamation
# authority, and the ONE supported recovery for a submitted verdict whose
# channel or lease outlived it.
# ---------------------------------------------------------------------------


def _turns_holding_settlement(flow: ProductionShapedFlow) -> MergerTurnService:
    """A production ``MergerTurnService`` whose Merger coordinator-action
    reader (INFRA-339's own injected collaborator, wired by
    ``merge_flow.build_merge_flow`` in production) reports a pending
    decision for this exact event.

    ``submit_review`` then persists the verdict through the ordinary
    path and ``_settle_wake`` holds settlement with the non-settling
    ``coordinator_action_pending`` outcome -- so the row is left exactly
    ``'submitted'`` with its wake still outstanding. That is the
    reachable production shape review custody exists for, reached with
    no raw state edit.
    """

    return MergerTurnService(
        database=flow.database,
        projects=flow.projects,
        merger=flow.merger,
        admission=flow.admission,
        reviews=flow.reviews,
        reports=CodexThreadReports(flow.rpc),
        github=flow.github,
        lead=flow.outbox,
        window=flow.window,
        manifest_root=flow.manifest_root,
        now=lambda: NOW,
        delivery=flow.delivery,
        pending_coordinator_action=(
            lambda project_key, issue_id, event_id: "decision-held"
        ),
    )


async def _custody_shape(
    flow: ProductionShapedFlow,
    tmp_path: Path,
    *,
    issue_id: str = "ENG-9",
    sha: str = SHA_A,
    pr_number: int = 14,
) -> dict[str, Any]:
    """Drive the production path to a candidate in EXACT review custody:
    a ``delivered`` wake AND a ``submitted`` (unsettled)
    ``corrections_required`` verdict, with the issue's worktree lease
    still writer ``sol`` at that exact candidate."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage(issue_id, sha, pr_number=pr_number)
    emitted = await flow.emitter.emit("demo", issue_id, verification=(("t", "ok"),))
    leases = WorktreeLeases(flow.database, flow.events)
    lease_id = _register_and_hand_over_to_sol(
        leases,
        tmp_path=tmp_path,
        issue_id=issue_id,
        branch=branch,
        sha=sha,
        reviews=flow.reviews,
    )
    flow.reviews.lease_transfer = leases
    flow.reviews.manifest_root = flow.manifest_root
    outcome = await flow.submit(
        issue_id,
        emitted.event.event_id,
        sha,
        flow.verdict(sha, branch, pr_number, defect=True),
        turns=_turns_holding_settlement(flow),
    )
    assert outcome.kind == "coordinator_action_pending", outcome
    verdict_row = flow.database.execute(
        "SELECT state FROM submitted_verdicts WHERE event_id = ?",
        (emitted.event.event_id,),
    ).fetchone()
    assert verdict_row["state"] == "submitted"
    assert (
        flow.database.scalar(
            "SELECT state FROM wake_deliveries WHERE event_id = ?",
            (emitted.event.event_id,),
        )
        == "delivered"
    )
    return {
        "branch": branch,
        "emitted": emitted,
        "event_id": emitted.event.event_id,
        "issue_id": issue_id,
        "leases": leases,
        "lease_id": lease_id,
        "sha": sha,
    }


def _second_connection(flow: ProductionShapedFlow) -> Database:
    """A genuinely separate connection to the SAME sqlite file, the way a
    second daemon/CLI process holds one."""

    return Database.open(flow.root / "state.db")


@pytest.mark.asyncio
async def test_review_custody_fences_completion_and_cleanup_across_two_connections(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """INFRA-361 required test 1: race the REAL terminal-completion and
    lease-reclamation entry points against verdict persistence on two
    connections, and prove exactly one authority wins.

    A second process's ``QueueService.complete`` /
    ``QueueService.transition(DONE)`` and ``WorktreeLeases.claim_cleanup``
    all refuse with the typed ``review_custody_active`` reason and
    byte-for-byte zero writes while the first connection's candidate is
    in custody. Nothing strands the submitted verdict behind a reclaimed
    lease: once the supported recovery -- run from that SAME second
    connection -- disposes the verdict, the identical completion entry
    point succeeds.
    """

    shape = await _custody_shape(flow, tmp_path)
    event_id = shape["event_id"]

    other = _second_connection(flow)
    try:
        other_events = EventStore(other)
        other_queue = QueueService(
            other, other_events, set(flow.projects), now=lambda: NOW
        )
        other_leases = WorktreeLeases(other, other_events)
        # A checkpoint is the ordinary precondition of a cleanup claim;
        # taken BEFORE the before-snapshots so the fence's own zero-write
        # assertion is about the fence, not about this setup write.
        other_leases.record_checkpoint(
            shape["lease_id"], checkpoint_id="cp-custody", sha=SHA_A, message="wip"
        )

        before = {
            table: _dump_table(flow, table)
            for table in (
                "admitted_issues",
                "submitted_verdicts",
                "wake_deliveries",
                "worktree_leases",
                "work_nodes",
                "reviews",
                "lead_corrections",
            )
        }

        with pytest.raises(ReviewCustodyActive) as completion:
            other_queue.complete(
                "ENG-9", reason="externally finished", evidence="operator"
            )
        assert completion.value.reason == "review_custody_active"
        assert completion.value.custody.event_id == event_id
        assert completion.value.custody.candidate_sha == SHA_A
        assert completion.value.custody.wake_state == "delivered"
        assert completion.value.custody.verdict_state == "submitted"
        assert completion.value.hold_reason == f"review_custody_active:{event_id}"

        with pytest.raises(ReviewCustodyActive):
            other_queue.transition(
                "ENG-9",
                IssueState.DONE,
                actor="codex_merger",
                reason="a competing authority tried to complete this issue",
            )

        with pytest.raises(CleanupBlocked) as cleanup:
            other_leases.claim_cleanup(shape["lease_id"], owner="custodian-1")
        assert "review_custody_active" in str(cleanup.value)
        assert event_id in str(cleanup.value)

        for table, rows in before.items():
            assert _dump_table(flow, table) == rows, table

        # The other connection is also the one that recovers: the
        # supported disposal consumes the exact persisted verdict.
        reviews_b = _reviews_over_a_second_connection(flow)
        reviews_b.manifest_root = flow.manifest_root
        reviews_b.lease_transfer = WorktreeLeases(
            reviews_b.database,  # type: ignore[attr-defined]
            EventStore(reviews_b.database),  # type: ignore[attr-defined]
        )
        result = await reviews_b.recover_submitted_verdict("demo", event_id=event_id)
        assert result["status"] == "recovered"
        assert result["scope"] == "same"

        # Exactly one authority won, and no verdict is stranded: the row
        # is settled, the wake released, and the SAME completion entry
        # point that refused now commits.
        assert (
            flow.database.scalar(
                "SELECT state FROM submitted_verdicts WHERE event_id = ?",
                (event_id,),
            )
            == "settled"
        )
        assert (
            flow.database.scalar(
                "SELECT state FROM wake_deliveries WHERE event_id = ?", (event_id,)
            )
            == "completed"
        )
        issue = other_queue.complete(
            "ENG-9", reason="externally finished", evidence="operator"
        )
        assert issue.state is IssueState.DONE
    finally:
        other.close()


def _disposition_store(flow: ProductionShapedFlow) -> ResidualDispositionStore:
    """The production residual-disposition writer over this flow's own
    database -- exactly what ``CompletionBarrier.dispose_in`` (and so
    ``completion-dispose``) composes."""

    return ResidualDispositionStore(
        flow.database,
        events=flow.events,
        queue=flow.queue,
        work_graph=WorkGraphStore(flow.database, events=flow.events),
    )


def _record_scope_transfer(
    flow: ProductionShapedFlow,
    *,
    issue_id: str,
    successor_issue_id: str,
    idempotency_key: str | None = None,
    store: ResidualDispositionStore | None = None,
) -> str:
    """Apply ONE real ``new_scope`` scope transfer through the PRODUCTION
    writer and return its generated ``disposition_id``.

    ``ResidualDispositionStore.apply_in`` is the exact call
    ``completion-dispose --disposition new_scope`` composes through
    ``CompletionBarrier.dispose_in``: it admits the follow-up issue,
    links the roadmap node, writes the ``residual_dispositions`` row AND
    -- INFRA-361, Sol correction e2327a29 -- journals the
    ``residual_disposition.scope_transferred`` provenance naming every
    wake/candidate/verdict in exact review custody at that instant. That
    provenance is now the ONLY thing that authorizes a moved-scope
    disposal, so these tests drive the real writer rather than seeding a
    row: a seeded row would prove nothing about the binding under test.
    """

    writer = store if store is not None else _disposition_store(flow)
    with flow.database.transaction() as connection:
        outcome = writer.apply_in(
            connection,
            project_key="demo",
            issue_id=issue_id,
            decision=ResidualDecision(
                kind="new_scope",
                decided_by="operator",
                evidence={"note": f"scope moved to {successor_issue_id}"},
                follow_up_issue_id=successor_issue_id,
            ),
            idempotency_key=(
                idempotency_key
                or f"completion-dispose:{issue_id}:new_scope:{successor_issue_id}"
            ),
            follow_up=FollowUpSpec(
                issue_id=successor_issue_id,
                title=f"Follow-up for {issue_id}",
                priority=2,
                node_id=f"roadmap:{successor_issue_id.lower()}",
                deliverable="the moved scope",
            ),
        )
    return outcome.record.disposition_id


@pytest.mark.asyncio
async def test_verdict_recovery_disposes_the_exact_infra284_moved_scope_shape(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """INFRA-361 required test 2: the exact INFRA-284 residue --
    ``delivered`` wake, ``submitted`` corrections verdict, ``uncertain``
    reviewer channel, Done issue, reclaimed lease, and a successor scope
    transfer.

    The wake, the verdict and the channel all reach that state through
    production entry points. The Done write and the lease reclamation
    are reconstructed directly, with intent: the fence added by this very
    change is what makes them unreachable now, and the residue they left
    is exactly what this recovery exists to dispose. Everything the
    recovery itself does runs through its production entry point.
    """

    shape = await _custody_shape(flow, tmp_path)
    event_id = shape["event_id"]

    # A second candidate is queued behind this one and stays ``pending``
    # while the reviewer is held -- the channel eligibility the recovery
    # must restore.
    eng10_branch = flow.stage("ENG-10", SHA_B, pr_number=15)
    queued = await flow.emitter.emit("demo", "ENG-10", verification=(("t", "ok"),))
    # The queued candidate's own lane is handed to Sol exactly as the
    # fable -> sol transfer does, so channel recovery's unrelated
    # ``queue_lease_inconsistent`` precondition is satisfied and the only
    # thing standing between the channel and ready is this verdict.
    _register_and_hand_over_to_sol(
        shape["leases"],
        tmp_path=tmp_path,
        issue_id="ENG-10",
        branch=eng10_branch,
        sha=SHA_B,
    )
    assert (
        flow.database.scalar(
            "SELECT state FROM wake_deliveries WHERE event_id = ?",
            (queued.event.event_id,),
        )
        == "pending"
    )
    assert flow.merger.next_releasable_candidate("demo") is None

    _mark_channel_uncertain(flow)
    # The transfer is applied WHILE this candidate is in exact review
    # custody, so the production writer journals its provenance naming
    # this wake, this candidate and these exact verdict bytes.
    disposition_id = _record_scope_transfer(
        flow, issue_id="ENG-9", successor_issue_id="ENG-350"
    )
    provenance = json.loads(
        str(
            flow.database.scalar(
                "SELECT payload_json FROM events WHERE event_id = ?",
                (scope_transfer_event_id(disposition_id),),
            )
        )
    )
    assert [entry["event_id"] for entry in provenance["custody"]] == [event_id]
    assert provenance["custody"][0]["candidate_sha"] == SHA_A

    # The pre-fence residue: the issue was completed and its lease
    # reclaimed while the verdict was still submitted.
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'done' WHERE issue_id = 'ENG-9'"
        )
        connection.execute(
            "UPDATE worktree_leases SET state = 'reclaimed', reclaimed_at = ? "
            "WHERE lease_id = ?",
            (NOW.isoformat(), shape["lease_id"]),
        )

    # Channel recovery is deadlocked exactly as the incident reports.
    flow.delivery._owner_start = _IdleOwnerProbe()
    with pytest.raises(ChannelRecoveryRefused) as refused:
        await flow.turns.reconcile_uncertain_channel(
            "demo", expected_thread_id="thr_legacy", expected_generation=1
        )
    assert refused.value.reason == "verdict_outstanding"

    verdict_json = flow.database.scalar(
        "SELECT verdict_json FROM submitted_verdicts WHERE event_id = ?", (event_id,)
    )
    expected_digest = hashlib.sha256(verdict_json.encode("utf-8")).hexdigest()
    corrections_before = _dump_table(flow, "lead_corrections")
    reviews_before = _dump_table(flow, "reviews")

    result = await flow.reviews.recover_submitted_verdict(
        "demo",
        event_id=event_id,
        expected_issue_id="ENG-9",
        expected_candidate_sha=SHA_A,
        expected_successor_issue="ENG-350",
        transfer_disposition_id=disposition_id,
    )

    assert result["status"] == "recovered"
    assert result["scope"] == "moved"
    assert result["verdict_digest"] == expected_digest
    assert result["successor_issue_id"] == "ENG-350"
    assert result["transfer_disposition_id"] == disposition_id

    # The EXACT persisted verdict is settled, with an auditable typed
    # disposition naming its digest.
    settled = flow.database.execute(
        "SELECT state, result_json, verdict_json FROM submitted_verdicts "
        "WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    assert settled["state"] == "settled"
    assert settled["verdict_json"] == verdict_json
    stored = json.loads(settled["result_json"])
    assert stored["kind"] == "verdict.disposed_moved_scope"
    assert stored["recovery"]["verdict_digest"] == expected_digest
    assert stored["recovery"]["successor_issue_id"] == "ENG-350"
    assert stored["recovery"]["issue_state"] == "done"

    # The wake is terminally completed/released.
    assert (
        flow.database.scalar(
            "SELECT state FROM wake_deliveries WHERE event_id = ?", (event_id,)
        )
        == "completed"
    )

    # Done and the successor transfer are preserved; nothing reopened.
    assert flow.queue.get("ENG-9").state is IssueState.DONE
    assert (
        flow.database.scalar(
            "SELECT follow_up_issue_id FROM residual_dispositions "
            "WHERE disposition_id = ?",
            (disposition_id,),
        )
        == "ENG-350"
    )
    # No correction is published against moved scope and no new review
    # is invented.
    assert _dump_table(flow, "lead_corrections") == corrections_before
    assert _dump_table(flow, "reviews") == reviews_before

    # Channel eligibility is restored for the next queued candidate.
    assert (
        flow.database.scalar(
            "SELECT count(*) FROM submitted_verdicts "
            "WHERE project_key = 'demo' AND state = 'submitted'"
        )
        == 0
    )
    nxt = flow.merger.next_releasable_candidate("demo")
    assert nxt is not None and nxt.event_id == queued.event.event_id
    channel = await flow.turns.reconcile_uncertain_channel(
        "demo", expected_thread_id="thr_legacy", expected_generation=1
    )
    assert channel.state == "ready"

    # Idempotent replay: the identical disposition, zero new writes.
    rows_before = {
        table: _dump_table(flow, table)
        for table in ("submitted_verdicts", "wake_deliveries", "admitted_issues")
    }
    events_before = int(flow.database.scalar("SELECT count(*) FROM events"))
    again = await flow.reviews.recover_submitted_verdict("demo", event_id=event_id)
    assert again["status"] == "already_recovered"
    assert again["scope"] == "moved"
    assert again["successor_issue_id"] == "ENG-350"
    assert again["verdict_digest"] == expected_digest
    for table, rows in rows_before.items():
        assert _dump_table(flow, table) == rows, table
    assert int(flow.database.scalar("SELECT count(*) FROM events")) == events_before
    assert (
        int(
            flow.database.scalar(
                "SELECT count(*) FROM events WHERE event_type = "
                "'review_custody.recovered'"
            )
        )
        == 1
    )


@pytest.mark.asyncio
async def test_verdict_recovery_settles_same_scope_rework_without_a_ready_channel(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """INFRA-361 required test 3: the same-scope shape -- the issue is
    still in development and its lease is live and Sol-owned at exactly
    this candidate.

    The correction is published exactly once, the exact lease returns to
    Fable exactly once, the wake is completed and the verdict settled --
    with no new reviewer submission and no ready reviewer channel.
    """

    shape = await _custody_shape(flow, tmp_path)
    event_id = shape["event_id"]
    leases = shape["leases"]

    # The reviewer channel is NOT ready: the ordinary settlement paths
    # both refuse from here, which is why this recovery exists.
    _mark_channel_uncertain(flow)
    assert leases.get(shape["lease_id"]).writer_role == "reviewer"
    assert flow.queue.get("ENG-9").state is not IssueState.DONE
    assert not _dump_table(flow, "lead_corrections")

    result = await flow.reviews.recover_submitted_verdict(
        "demo",
        event_id=event_id,
        expected_issue_id="ENG-9",
        expected_candidate_sha=SHA_A,
        expected_thread_id="thr_legacy",
        expected_generation=1,
    )

    assert result["status"] == "recovered"
    assert result["scope"] == "same"
    assert result["review_id"] == f"review:demo:{event_id}"

    # Exactly one correction published, for this exact candidate.
    corrections = _dump_table(flow, "lead_corrections")
    assert len(corrections) == 1
    assert corrections[0]["issue_id"] == "ENG-9"
    assert corrections[0]["reviewed_sha"] == SHA_A

    # The exact lease returned to Fable exactly once.
    returned = leases.get(shape["lease_id"])
    assert returned.writer_role == "builder"
    transferred = [
        event
        for event in _writer_transferred_events(flow)
        if event["from_writer_role"] == "reviewer"
        and event["to_writer_role"] == "builder"
    ]
    assert len(transferred) == 1

    # The wake is completed and the verdict settled as an ordinary
    # corrections_required outcome -- no new submission was needed.
    assert (
        flow.database.scalar(
            "SELECT state FROM wake_deliveries WHERE event_id = ?", (event_id,)
        )
        == "completed"
    )
    settled = flow.database.execute(
        "SELECT state, result_json FROM submitted_verdicts WHERE event_id = ?",
        (event_id,),
    ).fetchone()
    assert settled["state"] == "settled"
    assert json.loads(settled["result_json"])["kind"] == "corrections_required"

    # The issue is back with its lead, and the channel was never ready.
    assert flow.queue.get("ENG-9").state is IssueState.IN_DEVELOPMENT
    assert (
        flow.database.scalar(
            "SELECT state FROM reviewer_channels WHERE project_key = 'demo'"
        )
        == "uncertain"
    )

    # Replay is the identical disposition with zero new writes.
    rows_before = {
        table: _dump_table(flow, table)
        for table in ("submitted_verdicts", "wake_deliveries", "lead_corrections")
    }
    again = await flow.reviews.recover_submitted_verdict("demo", event_id=event_id)
    assert again["status"] == "already_recovered"
    assert again["scope"] == "same"
    for table, rows in rows_before.items():
        assert _dump_table(flow, table) == rows, table
    assert leases.get(shape["lease_id"]).writer_role == "builder"


@pytest.mark.asyncio
async def test_verdict_recovery_refuses_every_mismatch_with_zero_writes(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """INFRA-361 required test 4: a wrong event, candidate, issue,
    thread/generation, conflicting transfer provenance, a different
    submitted verdict, and a concurrent channel/completion mutation each
    refuse with a typed reason and byte-for-byte zero writes, preserving
    the original durable evidence.
    """

    shape = await _custody_shape(flow, tmp_path)
    event_id = shape["event_id"]
    _record_scope_transfer(flow, issue_id="ENG-9", successor_issue_id="ENG-350")

    tables = (
        "submitted_verdicts",
        "wake_deliveries",
        "admitted_issues",
        "worktree_leases",
        "reviews",
        "lead_corrections",
        "residual_dispositions",
        "reviewer_channels",
    )
    before = {table: _dump_table(flow, table) for table in tables}
    events_before = int(flow.database.scalar("SELECT count(*) FROM events"))

    async def _refused(reason: str, **kwargs: Any) -> None:
        with pytest.raises(VerdictRecoveryRefused) as excinfo:
            await flow.reviews.recover_submitted_verdict("demo", **kwargs)
        assert excinfo.value.reason == reason, excinfo.value
        for table, rows in before.items():
            assert _dump_table(flow, table) == rows, (reason, table)
        assert (
            int(flow.database.scalar("SELECT count(*) FROM events")) == events_before
        )

    # Wrong event, wrong issue, wrong candidate sha, wrong thread,
    # wrong generation.
    await _refused("no_submitted_verdict", event_id="evt-does-not-exist")
    await _refused(
        "verdict_identity_mismatch", event_id=event_id, expected_issue_id="ENG-404"
    )
    await _refused(
        "verdict_identity_mismatch", event_id=event_id, expected_candidate_sha=SHA_C
    )
    await _refused(
        "verdict_identity_mismatch", event_id=event_id, expected_thread_id="thr_other"
    )
    await _refused(
        "verdict_identity_mismatch", event_id=event_id, expected_generation=99
    )

    # Conflicting transfer provenance.
    await _refused(
        "transfer_provenance_mismatch",
        event_id=event_id,
        expected_successor_issue="ENG-999",
    )

    # Concurrent channel mutation: the caller pins the generation it
    # observed and a replacement landed first.
    await _refused(
        "channel_generation_moved",
        event_id=event_id,
        expected_channel_generation=7,
    )

    # Concurrent completion mutation: the caller pins the issue state it
    # observed and a real production transition moved it since.
    flow.queue.transition(
        "ENG-9",
        IssueState.PAUSED,
        actor="operator",
        reason="an operator paused the issue while the recovery was composed",
    )
    paused = {table: _dump_table(flow, table) for table in tables}
    paused_events = int(flow.database.scalar("SELECT count(*) FROM events"))
    with pytest.raises(VerdictRecoveryRefused) as moved:
        await flow.reviews.recover_submitted_verdict(
            "demo", event_id=event_id, expected_issue_state="in_development"
        )
    assert moved.value.reason == "completion_state_moved"
    for table, rows in paused.items():
        assert _dump_table(flow, table) == rows, table
    assert int(flow.database.scalar("SELECT count(*) FROM events")) == paused_events

    # A DIFFERENT submitted verdict now occupies the event's single row
    # -- the shape ``submit_review``'s own supersession CAS produces when
    # a fresh submission arrives from a replaced channel binding. A
    # caller pinned to the bytes it observed refuses rather than
    # disposing whatever is there now.
    original_digest = hashlib.sha256(
        str(before["submitted_verdicts"][0]["verdict_json"]).encode("utf-8")
    ).hexdigest()
    superseded = json.loads(
        str(
            flow.database.scalar(
                "SELECT verdict_json FROM submitted_verdicts WHERE event_id = ?",
                (event_id,),
            )
        )
    )
    superseded["packets"][0]["evidence"] = "a different reviewer finding"
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE submitted_verdicts SET verdict_json = ? WHERE event_id = ?",
            (json.dumps(superseded), event_id),
        )
    replaced = {table: _dump_table(flow, table) for table in tables}
    replaced_events = int(flow.database.scalar("SELECT count(*) FROM events"))
    with pytest.raises(VerdictRecoveryRefused) as changed:
        await flow.reviews.recover_submitted_verdict(
            "demo", event_id=event_id, expected_verdict_digest=original_digest
        )
    assert changed.value.reason == "verdict_changed"
    for table, rows in replaced.items():
        assert _dump_table(flow, table) == rows, table
    assert int(flow.database.scalar("SELECT count(*) FROM events")) == replaced_events
# -- INFRA-349, Sol correction a08be9ae packet 1 ------------------------
#
# The approval's Linear projection INTENT must become durable on the same
# connection as the verdict and its settlement, so every committed
# approval carries exactly one recoverable obligation -- and it must be
# proven through ``MergerTurnService.submit_review``, the production entry
# point whose verdict envelope and wake settlement are authoritative.


class _InterruptedBeforeLinear(RuntimeError):
    """A crash at the post-commit boundary, before any live Linear call."""


def _approval_effects(
    flow: ProductionShapedFlow, issue_id: str
) -> list[dict[str, Any]]:
    return [
        {
            "effect_id": str(row["effect_id"]),
            "state": str(row["state"]),
            "request": json.loads(str(row["request_json"])),
            "claim_owner": row["claim_owner"],
        }
        for row in flow.database.execute(
            "SELECT effect_id, state, request_json, claim_owner "
            "FROM external_effects WHERE effect_id LIKE ? ORDER BY effect_id",
            (f"linear:{issue_id}:review:%",),
        ).fetchall()
    ]


def _interrupt_before_linear(flow: ProductionShapedFlow) -> Callable[[], None]:
    """Crash at the exact post-commit boundary the approval transaction
    hands off to -- before ``_project_approved_review`` runs at all, so
    the ONLY possible writer of the projection intent is the approval
    transaction itself."""

    original = flow.reviews._project_approved_review

    async def interrupted(record: Any) -> None:
        raise _InterruptedBeforeLinear(record.review_id)

    flow.reviews._project_approved_review = interrupted  # type: ignore[method-assign]
    return lambda: setattr(flow.reviews, "_project_approved_review", original)


@pytest.mark.asyncio
async def test_submit_review_commits_the_approval_intent_with_the_approval(
    flow: ProductionShapedFlow,
) -> None:
    """Packet 1, required test 1. Through ``MergerTurnService.
    submit_review``, interrupt after the approval transaction would
    commit but BEFORE any live Linear call, and prove the approved
    review, its settlement, the submitted verdict / wake outcome, the
    queue state and exactly ONE pending projection intent are mutually
    consistent -- and then recoverable through the ordinary duplicate
    resubmission.

    Before this correction the intent was created in a THIRD write after
    the approval transaction and after a separate queue-transition
    transaction, so this exact interruption left an approved review,
    a recorded settlement and ZERO approval effects -- the persisted
    production shape."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    event_id = emitted.event.event_id
    submission = _submission(event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14))
    restore = _interrupt_before_linear(flow)

    with pytest.raises(_InterruptedBeforeLinear):
        await flow.turns.submit_review("demo", **submission)

    review_id = f"review:demo:{event_id}"
    review = flow.database.execute(
        "SELECT state, reviewed_sha FROM reviews WHERE review_id = ?", (review_id,)
    ).fetchone()
    assert review is not None
    assert (review["state"], review["reviewed_sha"]) == ("approved", SHA_A)
    settlement = flow.database.execute(
        "SELECT state, candidate_sha, issue_id FROM merge_settlements "
        "WHERE settlement_id = ?",
        (review_id,),
    ).fetchone()
    assert settlement is not None
    assert (settlement["issue_id"], settlement["candidate_sha"]) == ("ENG-9", SHA_A)
    # The queue transition is part of the SAME approval transaction now.
    assert flow.queue.get("ENG-9").state is IssueState.REVIEW
    # The submitted verdict and its wake are consistently NOT settled: the
    # interruption preceded both terminal writes.
    assert _submitted_rows(flow) == [
        (event_id, "submitted", submission["verdict_json"])
    ]
    assert _wake_states(flow)[event_id] != "completed"
    # Nothing external happened at all.
    assert flow.linear.targets == []
    assert flow.github.merge_calls == []
    # ... and exactly ONE pending intent exists, carrying the exact
    # target-only request every replayer agrees on. Only the approval
    # transaction can have written it.
    effects = _approval_effects(flow, "ENG-9")
    assert len(effects) == 1
    assert effects[0]["effect_id"] == f"linear:ENG-9:review:{review_id}"
    assert effects[0]["state"] == "pending"
    assert effects[0]["claim_owner"] is None
    assert effects[0]["request"] == {
        "issue_id": "ENG-9",
        "target": {"status": "Review", "assignee_alias": "operator"},
    }

    # Recoverable: the ordinary recovery boundary -- the one daemon
    # startup, every intake boundary and ``merge-settle`` all cross --
    # converges this exact shape on ONE intent, ONE merge and ONE review,
    # and disposes of the obligation exactly once.
    restore()
    await flow.reviews.resume_settlements("demo")

    assert _review_count(flow) == 1
    assert len(flow.github.merge_calls) == 1
    effects = _approval_effects(flow, "ENG-9")
    assert len(effects) == 1
    assert effects[0]["state"] == "completed"
    assert effects[0]["claim_owner"] is None
    # ... and replaying the identical submission afterwards duplicates
    # nothing at all.
    await flow.turns.submit_review("demo", **submission)
    assert _review_count(flow) == 1
    assert len(flow.github.merge_calls) == 1
    assert _approval_effects(flow, "ENG-9") == effects


@pytest.mark.asyncio
async def test_submit_review_replay_and_recovery_apply_one_linear_mutation(
    flow: ProductionShapedFlow,
) -> None:
    """Packet 1, required test 3. Replay the identical submission AND the
    recovery boundary, BEFORE and AFTER the projection completes, and
    prove ONE deterministic intent and ONE effective Linear mutation.

    The interrupted approval of required test 1 is the "before" state:
    the verdict is durably approved, the merge has not run, and the
    obligation is pending. The recovery boundary applies it once; the
    resubmission then settles the wake and merges; and every further
    replay of either path is a stable no-op."""

    await flow.merger.ensure_thread("demo")
    branch = flow.stage("ENG-9", SHA_A, pr_number=14)
    emitted = await flow.emitter.emit("demo", "ENG-9", verification=(("t", "ok"),))
    event_id = emitted.event.event_id
    review_id = f"review:demo:{event_id}"
    effect_id = f"linear:ENG-9:review:{review_id}"
    submission = _submission(event_id, "ENG-9", SHA_A, flow.verdict(SHA_A, branch, 14))
    restore = _interrupt_before_linear(flow)

    with pytest.raises(_InterruptedBeforeLinear):
        await flow.turns.submit_review("demo", **submission)
    restore()

    assert _approval_effects(flow, "ENG-9") == [
        {
            "effect_id": effect_id,
            "state": "pending",
            "request": {
                "issue_id": "ENG-9",
                "target": {"status": "Review", "assignee_alias": "operator"},
            },
            "claim_owner": None,
        }
    ]
    assert flow.linear.targets == []

    # The recovery boundary, BEFORE the projection completed.
    replayed = await flow.reviews.reconcile_returned_projections("demo")

    assert replayed == (effect_id,)
    assert flow.linear.targets == [("ENG-9", "Review", "operator")]
    assert _approval_effects(flow, "ENG-9")[0]["state"] == "completed"
    assert flow.github.merge_calls == []

    # Replay of the identical submission AFTER the projection completed:
    # the intent is neither re-journaled nor re-applied.
    await flow.turns.submit_review("demo", **submission)

    assert flow.linear.targets.count(("ENG-9", "Review", "operator")) == 1
    assert len(_approval_effects(flow, "ENG-9")) == 1
    assert _approval_effects(flow, "ENG-9")[0]["state"] == "completed"

    # Replay of the recovery boundary, AFTER completion: still one intent,
    # still one effective Linear mutation, and the merge runs exactly once.
    await flow.reviews.resume_settlements("demo")
    assert len(flow.github.merge_calls) == 1
    assert await flow.reviews.reconcile_returned_projections("demo") == ()
    await flow.turns.submit_review("demo", **submission)
    effects = _approval_effects(flow, "ENG-9")
    assert len(effects) == 1
    assert effects[0]["state"] == "completed"
    assert effects[0]["claim_owner"] is None
    assert flow.linear.targets.count(("ENG-9", "Review", "operator")) == 1
    assert _review_count(flow) == 1
    assert len(flow.github.merge_calls) == 1



# INFRA-361 Sol correction e2327a29 packet 2: moved-scope disposal is
# authorized ONLY by an exactly named transfer whose journaled
# ``residual_disposition.scope_transferred`` provenance binds it to THIS
# wake, THIS candidate and THESE verdict bytes. The tests below are the
# required evidence for that binding.


def _reclaim_lease(flow: ProductionShapedFlow, lease_id: str) -> None:
    """The pre-fence residue: the issue's lease was reclaimed while its
    verdict was still in custody.

    Reconstructed with a documented direct write for exactly the reason
    the moved-scope test above states -- the review-custody fence this
    change belongs to is what makes that state unreachable through
    production entry points now.
    """

    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE worktree_leases SET state = 'reclaimed', reclaimed_at = ? "
            "WHERE lease_id = ?",
            (NOW.isoformat(), lease_id),
        )


def _transfer_custody(flow: ProductionShapedFlow, disposition_id: str) -> list[Any]:
    """The custody list one transfer's journaled provenance records."""

    payload = json.loads(
        str(
            flow.database.scalar(
                "SELECT payload_json FROM events WHERE event_id = ?",
                (scope_transfer_event_id(disposition_id),),
            )
        )
    )
    return list(payload["custody"])


@pytest.mark.asyncio
async def test_verdict_recovery_ignores_a_historical_scope_transfer(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """INFRA-361 (Sol correction e2327a29) required test 1: an OLD applied
    ``new_scope`` transfer never authorizes disposal of a LATER
    candidate's corrections verdict.

    The transfer is applied through the production writer BEFORE this
    candidate is ever emitted, so nothing was in review custody and its
    provenance durably records that it bound no reviewed verdict. The
    later submitted verdict's scope did not move: the live lease is still
    sol-owned at exactly this candidate, so the recovery returns the
    SAME-SCOPE rework, claims no successor and no transfer id, and
    refuses with zero writes if an operator tries to name that historical
    row.
    """

    # The parent issue is admitted first so the historical transfer is
    # applied against a real issue -- and before any wake exists, which
    # is exactly what makes it historical.
    flow.stage("ENG-9", SHA_A, pr_number=14)
    historical = _record_scope_transfer(
        flow, issue_id="ENG-9", successor_issue_id="ENG-350"
    )
    assert _transfer_custody(flow, historical) == []

    shape = await _custody_shape(flow, tmp_path)
    event_id = shape["event_id"]

    tables = (
        "submitted_verdicts",
        "wake_deliveries",
        "admitted_issues",
        "worktree_leases",
        "reviews",
        "lead_corrections",
        "residual_dispositions",
    )
    before = {table: _dump_table(flow, table) for table in tables}
    events_before = int(flow.database.scalar("SELECT count(*) FROM events"))

    # Naming the historical transfer refuses: it provably bound no
    # reviewed verdict at all.
    with pytest.raises(VerdictRecoveryRefused) as refused:
        await flow.reviews.recover_submitted_verdict(
            "demo", event_id=event_id, transfer_disposition_id=historical
        )
    assert refused.value.reason == "transfer_provenance_missing"
    for table, rows in before.items():
        assert _dump_table(flow, table) == rows, table
    assert int(flow.database.scalar("SELECT count(*) FROM events")) == events_before

    # And with nothing named, the historical row is simply not consulted:
    # the live sol-owned lease decides, and this is a same-scope rework.
    result = await flow.reviews.recover_submitted_verdict(
        "demo", event_id=event_id, expected_issue_id="ENG-9"
    )
    assert result["status"] == "recovered"
    assert result["scope"] == "same"
    assert result["successor_issue_id"] is None
    assert result["transfer_disposition_id"] is None
    assert result["review_id"] == f"review:demo:{event_id}"

    # The correction really was published back to the lead, and the
    # historical transfer is untouched.
    assert (
        int(
            flow.database.scalar(
                "SELECT count(*) FROM lead_corrections WHERE issue_id = 'ENG-9'"
            )
        )
        == 1
    )
    assert _dump_table(flow, "residual_dispositions") == before[
        "residual_dispositions"
    ]
    assert (
        flow.database.scalar(
            "SELECT writer_role FROM worktree_leases WHERE lease_id = ?",
            (shape["lease_id"],),
        )
        == "builder"
    )


@pytest.mark.asyncio
async def test_verdict_recovery_refuses_a_historical_transfer_without_a_lease(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """The other arm of required test 1: the same historical transfer,
    but the live lease no longer permits a same-scope rework.

    There is nothing to infer from and nothing to guess: the recovery
    refuses with a typed zero-write reason that names the unnamed
    transfer, rather than disposing this candidate's verdict against a
    transfer that never bound it.
    """

    flow.stage("ENG-9", SHA_A, pr_number=14)
    historical = _record_scope_transfer(
        flow, issue_id="ENG-9", successor_issue_id="ENG-350"
    )
    shape = await _custody_shape(flow, tmp_path)
    event_id = shape["event_id"]
    _reclaim_lease(flow, shape["lease_id"])

    tables = (
        "submitted_verdicts",
        "wake_deliveries",
        "admitted_issues",
        "worktree_leases",
        "reviews",
        "lead_corrections",
        "residual_dispositions",
    )
    before = {table: _dump_table(flow, table) for table in tables}
    events_before = int(flow.database.scalar("SELECT count(*) FROM events"))

    with pytest.raises(VerdictRecoveryRefused) as refused:
        await flow.reviews.recover_submitted_verdict("demo", event_id=event_id)
    assert refused.value.reason == "transfer_provenance_missing"
    assert historical in refused.value.detail
    for table, rows in before.items():
        assert _dump_table(flow, table) == rows, table
    assert int(flow.database.scalar("SELECT count(*) FROM events")) == events_before


@pytest.mark.asyncio
async def test_verdict_recovery_binds_moved_scope_to_one_exact_transfer(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """INFRA-361 (Sol correction e2327a29) required test 2: with TWO
    applied ``new_scope`` transfers for one issue, only the exact bound
    transfer and its own successor are accepted.

    Missing, ambiguous, stale, foreign and mismatched identities each
    refuse with a typed reason and byte-for-byte zero writes; the one
    proven transfer disposes the verdict and its successor is the one
    recorded in the receipt.
    """

    shape = await _custody_shape(flow, tmp_path)
    event_id = shape["event_id"]
    _reclaim_lease(flow, shape["lease_id"])
    # A second admitted issue with its own applied transfer, written by
    # the same production writer -- a genuinely FOREIGN transfer rather
    # than a synthesised row.
    flow.stage("ENG-11", SHA_B, pr_number=16)

    first = _record_scope_transfer(
        flow, issue_id="ENG-9", successor_issue_id="ENG-350"
    )
    second = _record_scope_transfer(
        flow, issue_id="ENG-9", successor_issue_id="ENG-351"
    )
    foreign = _record_scope_transfer(
        flow, issue_id="ENG-11", successor_issue_id="ENG-352"
    )
    # Both of this issue's transfers were applied while THIS candidate
    # was in custody, so both bind it -- which is exactly why the newer
    # one supersedes the older.
    for disposition_id in (first, second):
        custody = _transfer_custody(flow, disposition_id)
        assert [entry["event_id"] for entry in custody] == [event_id]
    # The foreign transfer belongs to another issue entirely.
    assert (
        flow.database.scalar(
            "SELECT issue_id FROM residual_dispositions WHERE disposition_id = ?",
            (foreign,),
        )
        == "ENG-11"
    )

    # An ``obsolete`` disposition of the same issue is not a transfer.
    with flow.database.transaction() as connection:
        obsolete = _disposition_store(flow).apply_in(
            connection,
            project_key="demo",
            issue_id="ENG-9",
            decision=ResidualDecision(
                kind="obsolete",
                decided_by="operator",
                evidence={"note": "no longer blocking"},
            ),
            idempotency_key="completion-dispose:ENG-9:obsolete",
            reason="superseded",
        ).record.disposition_id

    tables = (
        "submitted_verdicts",
        "wake_deliveries",
        "admitted_issues",
        "worktree_leases",
        "reviews",
        "lead_corrections",
        "residual_dispositions",
    )
    before = {table: _dump_table(flow, table) for table in tables}
    events_before = int(flow.database.scalar("SELECT count(*) FROM events"))

    async def _refused(reason: str, **kwargs: Any) -> VerdictRecoveryRefused:
        with pytest.raises(VerdictRecoveryRefused) as excinfo:
            await flow.reviews.recover_submitted_verdict("demo", **kwargs)
        assert excinfo.value.reason == reason, excinfo.value
        for table, rows in before.items():
            assert _dump_table(flow, table) == rows, (reason, table)
        assert (
            int(flow.database.scalar("SELECT count(*) FROM events")) == events_before
        )
        return excinfo.value

    # Nothing named, two applied transfers, no sol-owned lease to rework
    # against: ambiguous, never "the newest row wins".
    ambiguous = await _refused("transfer_provenance_ambiguous", event_id=event_id)
    assert "2 applied new_scope transfers" in ambiguous.detail

    # A disposition that does not exist, and one that is not a transfer.
    await _refused(
        "transfer_provenance_missing",
        event_id=event_id,
        transfer_disposition_id="disposition-does-not-exist",
    )
    await _refused(
        "transfer_provenance_missing",
        event_id=event_id,
        transfer_disposition_id=obsolete,
    )

    # The older transfer is superseded by the newer one, which binds the
    # same wake at the same candidate.
    stale = await _refused(
        "transfer_provenance_stale",
        event_id=event_id,
        transfer_disposition_id=first,
    )
    assert second in stale.detail

    # Another issue's transfer never disposes this issue's verdict.
    await _refused(
        "transfer_provenance_foreign",
        event_id=event_id,
        transfer_disposition_id=foreign,
    )

    # The right transfer with the WRONG successor pin.
    await _refused(
        "transfer_provenance_mismatch",
        event_id=event_id,
        transfer_disposition_id=second,
        expected_successor_issue="ENG-350",
    )

    # Only the exactly bound transfer, with its OWN successor, disposes.
    result = await flow.reviews.recover_submitted_verdict(
        "demo",
        event_id=event_id,
        expected_issue_id="ENG-9",
        expected_candidate_sha=SHA_A,
        transfer_disposition_id=second,
        expected_successor_issue="ENG-351",
    )
    assert result["status"] == "recovered"
    assert result["scope"] == "moved"
    assert result["transfer_disposition_id"] == second
    assert result["successor_issue_id"] == "ENG-351"
    settled = json.loads(
        str(
            flow.database.scalar(
                "SELECT result_json FROM submitted_verdicts WHERE event_id = ?",
                (event_id,),
            )
        )
    )
    assert settled["kind"] == "verdict.disposed_moved_scope"
    assert settled["recovery"]["transfer_disposition_id"] == second
    # Every disposition row -- including the one that lost -- is intact,
    # and no correction was published against moved scope.
    assert _dump_table(flow, "residual_dispositions") == before[
        "residual_dispositions"
    ]
    assert _dump_table(flow, "lead_corrections") == before["lead_corrections"]


@pytest.mark.asyncio
async def test_verdict_recovery_refuses_a_transfer_bound_to_other_verdict_bytes(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """The transfer provenance binds the exact verdict DOCUMENT, not only
    the wake: a different submitted verdict now occupying this event's
    row refuses ``transfer_provenance_foreign`` with zero writes.
    """

    shape = await _custody_shape(flow, tmp_path)
    event_id = shape["event_id"]
    _reclaim_lease(flow, shape["lease_id"])
    disposition_id = _record_scope_transfer(
        flow, issue_id="ENG-9", successor_issue_id="ENG-350"
    )
    bound_digest = _transfer_custody(flow, disposition_id)[0]["verdict_digest"]
    assert bound_digest is not None

    # ``submit_review``'s own supersession CAS shape: a fresh submission
    # from a replaced channel binding re-bound this event's single row.
    superseded = json.loads(
        str(
            flow.database.scalar(
                "SELECT verdict_json FROM submitted_verdicts WHERE event_id = ?",
                (event_id,),
            )
        )
    )
    superseded["packets"][0]["evidence"] = "a different reviewer finding"
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE submitted_verdicts SET verdict_json = ? WHERE event_id = ?",
            (json.dumps(superseded), event_id),
        )

    tables = ("submitted_verdicts", "wake_deliveries", "residual_dispositions")
    before = {table: _dump_table(flow, table) for table in tables}
    events_before = int(flow.database.scalar("SELECT count(*) FROM events"))

    with pytest.raises(VerdictRecoveryRefused) as refused:
        await flow.reviews.recover_submitted_verdict(
            "demo", event_id=event_id, transfer_disposition_id=disposition_id
        )
    assert refused.value.reason == "transfer_provenance_foreign"
    assert bound_digest in refused.value.detail
    for table, rows in before.items():
        assert _dump_table(flow, table) == rows, table
    assert int(flow.database.scalar("SELECT count(*) FROM events")) == events_before


@pytest.mark.asyncio
async def test_verdict_recovery_races_transfer_provenance_on_two_connections(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """INFRA-361 (Sol correction e2327a29) required test 3: race the
    insertion of a replacement transfer against the recovery on two
    genuinely separate connections.

    Exactly one compare-and-set wins each way round. While the
    replacement stands, the superseded transfer never authorizes a
    disposal (zero writes); the recovery then wins against the
    replacement, and a LATER transfer written from the second connection
    can no longer rewrite the settled receipt -- replay returns the
    identical disposition id and successor with no duplicate correction,
    wake or event.
    """

    shape = await _custody_shape(flow, tmp_path)
    event_id = shape["event_id"]
    _reclaim_lease(flow, shape["lease_id"])
    first = _record_scope_transfer(
        flow, issue_id="ENG-9", successor_issue_id="ENG-350"
    )

    other = _second_connection(flow)
    try:
        other_events = EventStore(other)
        other_store = ResidualDispositionStore(
            other,
            events=other_events,
            queue=QueueService(
                other, other_events, set(flow.projects), now=lambda: NOW
            ),
            work_graph=WorkGraphStore(other, events=other_events),
        )
        # Round one: the competing writer commits first. It replaces the
        # transfer provenance for this exact wake.
        with other.transaction() as connection:
            replacement = (
                other_store.apply_in(
                    connection,
                    project_key="demo",
                    issue_id="ENG-9",
                    decision=ResidualDecision(
                        kind="new_scope",
                        decided_by="operator",
                        evidence={"note": "scope moved to ENG-351"},
                        follow_up_issue_id="ENG-351",
                    ),
                    idempotency_key="completion-dispose:ENG-9:new_scope:ENG-351",
                    follow_up=FollowUpSpec(
                        issue_id="ENG-351",
                        title="Follow-up for ENG-9",
                        priority=2,
                        node_id="roadmap:eng-351",
                        deliverable="the moved scope",
                    ),
                )
                .record.disposition_id
            )

        tables = (
            "submitted_verdicts",
            "wake_deliveries",
            "reviews",
            "lead_corrections",
            "residual_dispositions",
        )
        before = {table: _dump_table(flow, table) for table in tables}
        events_before = int(flow.database.scalar("SELECT count(*) FROM events"))

        with pytest.raises(VerdictRecoveryRefused) as lost:
            await flow.reviews.recover_submitted_verdict(
                "demo", event_id=event_id, transfer_disposition_id=first
            )
        assert lost.value.reason == "transfer_provenance_stale"
        for table, rows in before.items():
            assert _dump_table(flow, table) == rows, table
        assert (
            int(flow.database.scalar("SELECT count(*) FROM events")) == events_before
        )

        # Round two: the recovery wins against the transfer that stands.
        result = await flow.reviews.recover_submitted_verdict(
            "demo", event_id=event_id, transfer_disposition_id=replacement
        )
        assert result["status"] == "recovered"
        assert result["transfer_disposition_id"] == replacement
        assert result["successor_issue_id"] == "ENG-351"

        # Round three: a THIRD transfer, written from the other
        # connection after the settlement, cannot rewrite the receipt.
        with other.transaction() as connection:
            late = (
                other_store.apply_in(
                    connection,
                    project_key="demo",
                    issue_id="ENG-9",
                    decision=ResidualDecision(
                        kind="new_scope",
                        decided_by="operator",
                        evidence={"note": "scope moved to ENG-352"},
                        follow_up_issue_id="ENG-352",
                    ),
                    idempotency_key="completion-dispose:ENG-9:new_scope:ENG-352",
                    follow_up=FollowUpSpec(
                        issue_id="ENG-352",
                        title="Follow-up for ENG-9",
                        priority=2,
                        node_id="roadmap:eng-352",
                        deliverable="the moved scope",
                    ),
                )
                .record.disposition_id
            )

        settled_tables = {
            table: _dump_table(flow, table)
            for table in ("submitted_verdicts", "wake_deliveries", "lead_corrections")
        }
        settled_events = int(flow.database.scalar("SELECT count(*) FROM events"))
        # Replay of the same call -- named or unnamed -- returns the
        # IDENTICAL disposition id and successor.
        for named in (None, replacement):
            again = await flow.reviews.recover_submitted_verdict(
                "demo", event_id=event_id, transfer_disposition_id=named
            )
            assert again["status"] == "already_recovered"
            assert again["transfer_disposition_id"] == replacement
            assert again["successor_issue_id"] == "ENG-351"
        # A replay naming any OTHER transfer -- the superseded one, or
        # the one written after the settlement -- refuses rather than
        # returning a receipt that looks like it agreed.
        for named in (late, first):
            with pytest.raises(VerdictRecoveryRefused) as mismatch:
                await flow.reviews.recover_submitted_verdict(
                    "demo", event_id=event_id, transfer_disposition_id=named
                )
            assert mismatch.value.reason == "transfer_provenance_mismatch"
        with pytest.raises(VerdictRecoveryRefused) as successor_mismatch:
            await flow.reviews.recover_submitted_verdict(
                "demo", event_id=event_id, expected_successor_issue="ENG-352"
            )
        assert successor_mismatch.value.reason == "transfer_provenance_mismatch"
        for table, rows in settled_tables.items():
            assert _dump_table(flow, table) == rows, table
        assert (
            int(flow.database.scalar("SELECT count(*) FROM events")) == settled_events
        )
        assert (
            int(
                flow.database.scalar(
                    "SELECT count(*) FROM events WHERE event_type = "
                    "'review_custody.recovered'"
                )
            )
            == 1
        )
    finally:
        other.close()


@pytest.mark.asyncio
async def test_verdict_recovery_disposes_terminal_scope_without_a_transfer(
    flow: ProductionShapedFlow, tmp_path: Path
) -> None:
    """A terminal parent issue disposes on its OWN terminal state and
    claims no transfer identity at all.

    Done is preserved, the issue's dispositions are preserved and none of
    them authorized anything: the receipt is
    ``verdict.disposed_terminal_scope`` with no successor and no
    disposition id, and replay returns it identically.
    """

    shape = await _custody_shape(flow, tmp_path)
    event_id = shape["event_id"]
    _reclaim_lease(flow, shape["lease_id"])
    with flow.database.transaction() as connection:
        connection.execute(
            "UPDATE admitted_issues SET state = 'done' WHERE issue_id = 'ENG-9'"
        )

    result = await flow.reviews.recover_submitted_verdict(
        "demo", event_id=event_id, expected_issue_state="done"
    )
    assert result["status"] == "recovered"
    assert result["scope"] == "terminal"
    assert result["successor_issue_id"] is None
    assert result["transfer_disposition_id"] is None
    settled = json.loads(
        str(
            flow.database.scalar(
                "SELECT result_json FROM submitted_verdicts WHERE event_id = ?",
                (event_id,),
            )
        )
    )
    assert settled["kind"] == "verdict.disposed_terminal_scope"
    assert flow.queue.get("ENG-9").state is IssueState.DONE
    assert (
        flow.database.scalar(
            "SELECT state FROM wake_deliveries WHERE event_id = ?", (event_id,)
        )
        == "completed"
    )
    assert _dump_table(flow, "lead_corrections") == []

    events_before = int(flow.database.scalar("SELECT count(*) FROM events"))
    again = await flow.reviews.recover_submitted_verdict("demo", event_id=event_id)
    assert again["status"] == "already_recovered"
    assert again["scope"] == "terminal"
    assert again["transfer_disposition_id"] is None
    assert int(flow.database.scalar("SELECT count(*) FROM events")) == events_before
