"""INFRA-403 acceptance, through the daemon: after a simulated timeout on
the merge call followed by GitHub completing the merge, the review reaches
``merged``, the settlement ``settled`` and the wake ``completed`` with NO
operator action and no state edit.

Both daemon owners, on the production-shaped flow of
``test_reviewer_flow_runtime_parity`` (real SQLite, linked seat / session
/ channel identities, the real ``MergerTurnService`` and ``ReviewService``,
``cli._run_daemon``): the Codex-owner ``MergerSession`` and the seat-routed
``SeatReviewDriver`` whose flow has no Codex RPC at all. The merge itself
runs through the REAL ``GitHubClient`` and merge-effect journal over a
scripted transport, so every merge call is counted.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.claude_merger_delivery import seat_ref_from_active_binding
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.github import (
    MERGE_OUTCOME_WAIT_SECONDS,
    GitHubClient,
    GitHubResponse,
    MergeEffectJournal,
)
from hermes_orchestrator.merge import IntegrationMerge
from hermes_orchestrator.merger_session import (
    MERGE_CONVERGENCE_INTERVAL,
    MergerSession,
    SeatReviewDriver,
)
from tests.integration.test_reviewer_flow_runtime_parity import (
    Candidate,
    ProductionShapedFlow,
    candidate_sha,
    deliver_until_admitted,
    merge_sha_for,
)
from tests.integration.test_reviewer_flow_runtime_parity import flow as flow
from tests.integration.test_reviewer_flow_runtime_parity import stack as stack
from tests.test_github import pull_payload
from tests.test_merge_resolve import PullStateTransport

PR = 41
ISSUE = "ALP-101"
REPOSITORY = "acme/alpha"


class Clock:
    def __init__(self) -> None:
        self.value = datetime.now(UTC)

    def now(self) -> datetime:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += timedelta(seconds=seconds)


def use_the_real_merge_client(
    flow: ProductionShapedFlow, candidate: Candidate, clock: Clock
) -> PullStateTransport:
    """Swap the flow's recording merge fake for the production
    ``GitHubClient`` + journal over a scripted transport."""

    repository = {"full_name": REPOSITORY}
    transport = PullStateTransport(
        pull=pull_payload(
            number=PR,
            head={"sha": candidate.sha, "ref": candidate.branch, "repo": repository},
            base={"ref": "main", "repo": repository},
        ),
        pull_path=f"/repos/{REPOSITORY}/pulls/{PR}",
        expected_sha=candidate.sha,
        merge_sha=merge_sha_for(candidate.sha),
    )
    journal = MergeEffectJournal(flow.database, now=clock.now)
    client = GitHubClient(transport=transport, journal=journal)
    reviews = flow.reviews
    reviews._github = client
    reviews._merge = IntegrationMerge(
        projects=flow.settings.projects, github=client, git=flow.world.git
    )
    reviews._merge_journal = journal
    reviews._now = clock.now
    return transport


def review_row(flow: ProductionShapedFlow) -> dict[str, Any]:
    (review,) = flow.rows("reviews")
    return review


def states(flow: ProductionShapedFlow, candidate: Candidate) -> tuple[str, ...]:
    (settlement,) = flow.rows("merge_settlements")
    (effect,) = flow.rows("github_merge_effects")
    return (
        review_row(flow)["state"],
        settlement["state"],
        effect["state"],
        flow.wake(candidate)["state"],
    )


def submit_with_a_merge_call_that_times_out(
    flow: ProductionShapedFlow, clock: Clock
) -> tuple[Candidate, PullStateTransport]:
    candidate = flow.emit("alpha", ISSUE, candidate_sha("alpha", 1), pr_number=PR)
    deliver_until_admitted(flow, candidate)
    transport = use_the_real_merge_client(flow, candidate, clock)
    transport.puts.append(TimeoutError("The read operation timed out"))

    outcome = flow.submit(candidate)

    # A typed wait, never a failure: the Reviewer's turn is over.
    assert outcome.kind == "deferred"
    assert "merge_outcome_pending" in outcome.reason
    assert states(flow, candidate) == ("approved", "recorded", "attempted", "completed")
    assert transport.put_count == 1
    return candidate, transport


def owner_tick(flow: ProductionShapedFlow, stack: str, clock: Clock) -> Any:
    """One maintenance tick of the project's daemon owner. Seat-routed:
    ``cli._run_daemon`` itself (a fresh daemon per tick). Codex-owner: the
    ``MergerSession.reopen_if_allowed`` call that same loop makes each
    tick (``_run_daemon(once=True)`` builds no session)."""

    if stack == "claude":
        assert flow.merge_flow.rpc is None
        return flow.daemon_tick
    session = MergerSession(
        flow.merge_flow,
        ("alpha",),
        events=EventStore(flow.database),
        database=flow.database,
        now=clock.now,
    )

    def tick() -> None:
        clock.advance(MERGE_CONVERGENCE_INTERVAL.total_seconds())
        asyncio.run(session.reopen_if_allowed())

    return tick


def test_the_daemon_tick_converges_a_timed_out_merge_on_both_stacks(
    flow: ProductionShapedFlow, stack: str
) -> None:
    clock = Clock()
    candidate, transport = submit_with_a_merge_call_that_times_out(flow, clock)
    tick = owner_tick(flow, stack, clock)
    appserver_traffic = len(flow.world.appserver.cli_calls)

    # GitHub is still "in progress": each tick reads once and waits.
    for _ in range(2):
        reads = transport.get_count
        tick()
        assert transport.get_count - reads == 1
        assert states(flow, candidate)[:3] == ("approved", "recorded", "attempted")
    assert transport.put_count == 1

    transport.land()  # GitHub completes the merge of the first call
    tick()

    assert states(flow, candidate) == ("merged", "settled", "completed", "completed")
    assert review_row(flow)["merge_sha"] == merge_sha_for(candidate.sha)
    assert transport.put_count == 1
    assert [
        (row["merge_sha"], row["candidate_sha"]) for row in flow.rows("ci_merge_ledger")
    ] == [(merge_sha_for(candidate.sha), candidate.sha)]
    # Convergence is pure settlement work: the Reviewer got no new input.
    assert len(flow.world.appserver.cli_calls) == appserver_traffic
    settled = flow.snapshot()
    tick()
    assert flow.snapshot() == settled


def test_one_long_running_seat_driver_retries_after_the_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The seat-routed daemon, one driver instance across ticks: the
    merge never completed on GitHub, so after the attempt's lease the
    head-guarded merge is sent again -- exactly once."""

    flow = ProductionShapedFlow(tmp_path, {"alpha": "claude"}, monkeypatch)
    try:
        assert flow.bind_reviewer("alpha").exit_code == 0
        assert flow.merge_flow.rpc is None
        clock = Clock()
        candidate, transport = submit_with_a_merge_call_that_times_out(flow, clock)
        driver = SeatReviewDriver(
            flow.merge_flow,
            ("alpha",),
            seat_ref_for=seat_ref_from_active_binding(
                flow.merge_flow.merger, flow.database, runtime="claude-code"
            ),
            events=EventStore(flow.database),
            database=flow.database,
            now=clock.now,
        )
        monkeypatch.setattr(
            asyncio, "sleep", lambda *a, **k: pytest.fail("the tick never sleeps")
        )

        asyncio.run(driver.tick())  # the restart sweep: reads, waits
        asyncio.run(driver.tick())  # the settlement sweep: reads, waits
        clock.advance(5)
        reads = transport.get_count
        asyncio.run(driver.tick())  # paced: the same situation, no read
        assert transport.get_count == reads
        clock.advance(61)
        asyncio.run(driver.tick())  # re-driven: one read, still waiting
        assert transport.get_count == reads + 1
        assert transport.put_count == 1
        assert states(flow, candidate)[:3] == ("approved", "recorded", "attempted")

        clock.advance(MERGE_OUTCOME_WAIT_SECONDS)
        transport.puts.append("merge")
        asyncio.run(driver.tick())

        assert states(flow, candidate) == (
            "merged",
            "settled",
            "completed",
            "completed",
        )
        assert transport.put_count == 2
    finally:
        flow.close()


def seat_driver(flow: ProductionShapedFlow, clock: Clock) -> SeatReviewDriver:
    return SeatReviewDriver(
        flow.merge_flow,
        ("alpha",),
        seat_ref_for=seat_ref_from_active_binding(
            flow.merge_flow.merger, flow.database, runtime="claude-code"
        ),
        events=EventStore(flow.database),
        database=flow.database,
        now=clock.now,
    )


def diagnostics(flow: ProductionShapedFlow) -> list[dict[str, Any]]:
    return [
        row for row in flow.rows("events")
        if row["event_type"] == "merger.seat_tick_failed"
    ]


def test_a_permanent_auth_failure_is_a_wait_reported_once_per_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INFRA-403 (I2, then the fourth critique's F2): a 401 (a rotated,
    revoked or unscoped token) on the merge path's pull-request read is
    permanent -- no tick clears it. It is still the typed wait, never a
    failed settlement step (a raise aborted the whole recovery pass), and
    ``ReviewService`` journals it once per (project, error type) per
    process in the seat driver's own ``merger.seat_tick_failed`` shape."""

    flow = ProductionShapedFlow(tmp_path, {"alpha": "claude"}, monkeypatch)
    try:
        assert flow.bind_reviewer("alpha").exit_code == 0
        clock = Clock()
        candidate, transport = submit_with_a_merge_call_that_times_out(flow, clock)
        transport.gets.extend(
            [GitHubResponse(401, {"message": "Bad credentials"})] * 10
        )
        driver = seat_driver(flow, clock)

        outcomes = asyncio.run(driver.tick())

        assert "failed" not in [outcome.action for outcome in outcomes]
        assert len(diagnostics(flow)) == 1
        # Nothing durable moved: the settlement is still resumable and the
        # merge effect still carries the one attempt.
        assert states(flow, candidate)[:3] == ("approved", "recorded", "attempted")
        # The journal stays one per (project, error type) per process.
        clock.advance(MERGE_OUTCOME_WAIT_SECONDS + 61)
        asyncio.run(driver.tick())
        assert len(diagnostics(flow)) == 1
        assert states(flow, candidate)[:3] == ("approved", "recorded", "attempted")
    finally:
        flow.close()


def test_a_rate_limited_waiting_merge_never_blocks_another_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F2: ``submit_review`` runs ``resume_settlements`` BEFORE it records
    the verdict. One waiting merge whose pull-request read answers
    GitHub's rate-limit 403 (for up to an hour) must not raise out of an
    unrelated candidate's verdict submission."""

    flow = ProductionShapedFlow(tmp_path, {"alpha": "claude"}, monkeypatch)
    try:
        assert flow.bind_reviewer("alpha").exit_code == 0
        clock = Clock()
        _waiting, transport = submit_with_a_merge_call_that_times_out(flow, clock)
        transport.gets.extend(
            [GitHubResponse(403, {"message": "API rate limit exceeded"})] * 50
        )
        other = flow.emit("alpha", "ALP-102", candidate_sha("alpha", 2), pr_number=42)
        deliver_until_admitted(flow, other)

        outcome = flow.submit(other, defect=True)

        assert outcome.kind != "deferred", outcome
        assert flow.wake(other)["state"] == "completed"
        assert diagnostics(flow) == []
        waiting_review = [
            row for row in flow.rows("reviews") if row["issue_id"] == ISSUE
        ]
        assert [row["state"] for row in waiting_review] == ["approved"]
        assert transport.put_count == 1
    finally:
        flow.close()
