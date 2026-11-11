from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from switchboard.core.service import Core
from switchboard.pr_review.store import PrReviewStore


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def store(core: Core, clock: Clock) -> PrReviewStore:
    return PrReviewStore(core, clock=clock)


def slack(store: PrReviewStore, ts: str = "1.1", pr: int = 7) -> tuple[str, bool]:
    return store.insert_request(
        source="slack",
        requester="U1",
        repo="a/b",
        pr_number=pr,
        slack_channel="C1",
        slack_ts=ts,
    )


def test_duplicate_slack_event_one_request(store: PrReviewStore, core: Core) -> None:
    first, inserted = slack(store)
    second, again = slack(store)
    assert inserted and not again and first == second
    assert (
        core.conn.execute("SELECT COUNT(*) FROM pr_review_requests").fetchone()[0] == 1
    )
    other, fresh = slack(store, pr=8)
    assert fresh and other != first
    assert store.request(first) is not None
    assert [r["request_id"] for r in store.list_requests()] == [other, first]


def test_unique_key_holds_at_the_database(store: PrReviewStore, core: Core) -> None:
    slack(store)
    with pytest.raises(sqlite3.IntegrityError):
        core.conn.execute(
            "INSERT INTO pr_review_requests(request_id, source, slack_channel,"
            " slack_ts, requester, repo, pr_number, state, created_at, updated_at)"
            " VALUES ('x','slack','C1','1.1','U1','a/b',7,'received','t','t')"
        )


def test_expired_lease_requeues_until_max_attempts(
    store: PrReviewStore, clock: Clock
) -> None:
    request_id, _ = slack(store)
    claimed = store.claim_next("w1", lease=timedelta(minutes=5))
    assert claimed is not None and claimed.attempts == 1
    assert store.requeue_expired(max_attempts=2) == []
    clock.now += timedelta(minutes=6)
    assert store.requeue_expired(max_attempts=2) == []
    request = store.request(request_id)
    assert request is not None and request.state == "received"
    again = store.claim_next("w2", lease=timedelta(minutes=5))
    assert again is not None and again.attempts == 2
    clock.now += timedelta(minutes=6)
    assert store.requeue_expired(max_attempts=2) == [request_id]
    request = store.request(request_id)
    assert request is not None and request.state == "failed"


def test_renew_lease_keeps_a_claim_alive(store: PrReviewStore, clock: Clock) -> None:
    request_id, _ = slack(store)
    store.claim_next("w1", lease=timedelta(minutes=5))
    clock.now += timedelta(minutes=4)
    assert store.renew_lease(request_id, "w1", lease=timedelta(minutes=5))
    clock.now += timedelta(minutes=4)
    assert store.requeue_expired(max_attempts=2) == []
    request = store.request(request_id)
    assert request is not None and request.state == "reviewing"
    assert not store.renew_lease(request_id, "someone-else", lease=timedelta(minutes=5))


def run_row(request_id: str) -> dict[str, object]:
    return {
        "run_id": "run-1",
        "request_id": request_id,
        "repo": "a/b",
        "pr_number": 7,
        "head_sha": "abc",
        "release_id": "rel",
        "profile_id": "claude",
        "profile_hash": "h",
        "prompts_hash": "h",
        "code_hash": "h",
        "outcome": "posted",
        "started_at": "t",
        "finished_at": "t",
    }


def test_finish_run_is_one_transaction(store: PrReviewStore, core: Core) -> None:
    request_id, _ = slack(store)
    store.claim_next("w1", lease=timedelta(minutes=5))
    with pytest.raises(Exception):  # noqa: B017 - an unserialisable effect payload
        store.finish(
            request_id,
            request_state="posted",
            detail=None,
            run=run_row(request_id),
            effects=[("github_review", {"bad": object()})],
        )
    assert core.conn.execute("SELECT COUNT(*) FROM pr_review_runs").fetchone()[0] == 0
    request = store.request(request_id)
    assert request is not None and request.state == "reviewing"
    assert not core.conn.in_transaction


def test_finish_run_then_effects_lifecycle(store: PrReviewStore) -> None:
    request_id, _ = slack(store)
    store.claim_next("w1", lease=timedelta(minutes=5))
    run_id = store.finish(
        request_id,
        request_state="posted",
        detail=None,
        run=run_row(request_id),
        effects=[("github_review", {"n": 1}), ("slack_reply", {"n": 2})],
    )
    assert run_id == "run-1"
    effects = store.pending_effects()
    assert [e.operation for e in effects] == ["github_review", "slack_reply"]
    store.complete_effect(effects[0].effect_id, {"id": 5})
    store.fail_effect(effects[1].effect_id, "boom", permanent=False)
    assert [e.attempts for e in store.pending_effects()] == [1]
    store.fail_effect(effects[1].effect_id, "boom", permanent=True)
    assert store.pending_effects() == []
    assert [r["run_id"] for r in store.runs_for(request_id)] == ["run-1"]


def test_claim_never_folds_across_dry_run(core) -> None:
    from datetime import timedelta

    from switchboard.pr_review.store import PrReviewStore

    for first, second in ((True, False), (False, True)):
        store = PrReviewStore(core)
        a, _ = store.insert_request(
            source="cli", requester="x", repo="o/r", pr_number=9, dry_run=first
        )
        b, _ = store.insert_request(
            source="cli", requester="x", repo="o/r", pr_number=9, dry_run=second
        )
        claimed = store.claim_next("w", lease=timedelta(minutes=5))
        assert claimed is not None and claimed.request_id == a
        other = store.request(b)
        assert other is not None and other.state == "received"
        assert other.detail is None
        # Neither swallowed the other: both end up reviewed on their own.
        store.release(a, state="failed", detail="done")
        again = store.claim_next("w", lease=timedelta(minutes=5))
        assert again is not None and again.request_id == b
        store.release(b, state="failed", detail="done")


def test_finish_refuses_a_caller_without_the_lease(
    store: PrReviewStore, core: Core
) -> None:
    """077 F7: only the lease holder records the outcome."""
    from switchboard.pr_review.store import LeaseLost

    request_id, _ = slack(store)
    store.claim_next("w1", lease=timedelta(minutes=5))
    with pytest.raises(LeaseLost):
        store.finish(
            request_id, request_state="posted", detail=None,
            run=run_row(request_id), effects=[("slack_reply", {"n": 1})],
            owner="w2",
        )  # fmt: skip
    with pytest.raises(LeaseLost):
        store.release(request_id, state="received", detail="x", owner="w2")
    assert store.request(request_id).state == "reviewing"  # type: ignore[union-attr]
    assert core.conn.execute("SELECT COUNT(*) FROM pr_review_runs").fetchone()[0] == 0
    assert store.pending_effects() == []
    store.finish(
        request_id, request_state="posted", detail=None, run=run_row(request_id),
        effects=[], owner="w1",
    )  # fmt: skip
    assert store.request(request_id).state == "posted"  # type: ignore[union-attr]
