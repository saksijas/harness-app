"""The PR reviewer's service in the daemon (077 Task 9): Slack intake, the
review workers, the outbox and the restart drain.

Ported from Harness ``worker``/``serve`` behaviour and the runbook. The
review itself is a fake (``run_review`` has its own tests) that runs in the
service's worker thread and reaches the store only through the callbacks
the service hands it; GitHub is the real :class:`GhGitHub` over a fake
``gh``, so replay-by-marker and the 422 fallback are the real ones.

Ways it could fail, written down first:
1. a Slack event delivered twice makes two requests;
2. a lost GitHub response and a restart post the review twice;
3. a restart cuts a running review short (busy() does not list it);
4. a bad pr-review.yaml or a missing Slack token stops the daemon, or says
   nothing, or says it more than once;
5. more than ``review_concurrency`` reviews run, or one PR twice at once;
6. a quiet mode hides a failure;
7. every login held reads as a plain failure, without when it frees.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import threading
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from switchboard.channels.slack import SlackEvent
from switchboard.config import Config
from switchboard.core import restart
from switchboard.core.service import Core
from switchboard.pr_review import service as service_module
from switchboard.pr_review import sessions
from switchboard.pr_review.config import LimitsConfig, PrReviewConfig, SlackConfig
from switchboard.pr_review.github import GhGitHub, GhResult, PullRequest
from switchboard.pr_review.markers import marker_line
from switchboard.pr_review.render import ReviewDraft
from switchboard.pr_review.review import ReviewOutcome, run_review
from switchboard.pr_review.service import PrReviewService

BOT = "U0BOT"
CHANNEL = "C0REVIEW"
USER = "U0ANA"
REPO = "jo-solutions/jo-loans"
SHA = "a" * 40
REL = "abc123"
AT = f"<@{BOT}>"


def pr_url(number: int = 7, repo: str = REPO) -> str:
    return f"https://github.com/{repo}/pull/{number}"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 11, 11, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


class FakeSlack:
    def __init__(self) -> None:
        self.replies: list[tuple[str, str | None, str]] = []
        self.marks: list[tuple[str, str, str]] = []  # (+/-, ts, name)
        self.backlog: list[SlackEvent] = []
        self.started = self.stopped = False

    async def bot_user_id(self) -> str:
        return BOT

    async def display_name(self, user: str) -> str:
        return "Ana"

    async def reply(self, channel: str, thread_ts: str | None, text: str) -> str:
        self.replies.append((channel, thread_ts, text))
        return "9.9"

    async def react(self, channel: str, ts: str, name: str) -> None:
        self.marks.append(("+", ts, name))

    async def unreact(self, channel: str, ts: str, name: str) -> None:
        self.marks.append(("-", ts, name))

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def catch_up(self, channels: Sequence[str], hours: float) -> list[SlackEvent]:
        return list(self.backlog)

    def texts(self, ts: str | None = None) -> list[str]:
        return [t for _, thread, t in self.replies if ts is None or thread == ts]


class FakeGh:
    """``gh`` for :class:`GhGitHub`: reviews live here; each POST takes the
    next scripted result (``ok``, ``lose`` -- posted, response lost --,
    ``502`` or ``422``)."""

    def __init__(self, *script: str, state: str = "open") -> None:
        self.script = list(script)
        self.reviews: list[dict[str, Any]] = []
        self.posts: list[dict[str, Any]] = []
        self.state = state
        #: Set: every POST waits for it (a post in flight).
        self.hold: threading.Event | None = None
        self.posting = threading.Event()

    def __call__(self, argv: Sequence[str], stdin: str | None) -> GhResult:
        argv = list(argv)
        if argv[:2] == ["api", "user"]:
            return GhResult(0, json.dumps({"login": "sb-bot"}), "")
        if "POST" in argv:
            self.posting.set()
            if self.hold is not None:
                assert self.hold.wait(5)
            payload = json.loads(stdin or "{}")
            self.posts.append(payload)
            mode = self.script.pop(0) if self.script else "ok"
            if mode == "502":
                return GhResult(1, "", "gh: HTTP 502")
            if mode == "422":
                return GhResult(1, json.dumps({"message": "bad line"}), "gh: HTTP 422")
            rid = len(self.reviews) + 1
            self.reviews.append(
                {
                    "id": rid,
                    "user": {"login": "sb-bot"},
                    "body": payload["body"],
                    "html_url": f"https://github.com/{REPO}/pull/7#review-{rid}",
                }
            )
            if mode == "lose":
                return GhResult(124, "", "gh timed out after 120s")
            return GhResult(0, json.dumps({"id": rid, "html_url": f"u/{rid}"}), "")
        if "--paginate" in argv and argv[-1].split("?")[0].endswith("/reviews"):
            return GhResult(0, json.dumps([self.reviews]), "")
        if argv[:2] == ["api", f"repos/{REPO}/pulls/7"]:
            return GhResult(
                0,
                json.dumps(
                    {
                        "title": "t",
                        "body": "",
                        "user": {"login": "dev"},
                        "head": {"sha": SHA, "ref": "f"},
                        "base": {"sha": "b" * 40, "ref": "main"},
                        "state": "closed",
                        "merged": self.state == "merged",
                    }
                ),
                "",
            )
        return GhResult(1, "", f"unexpected gh call {argv[:3]}")


def pull(number: int = 7, sha: str = SHA, state: str = "open") -> PullRequest:
    owner, name = REPO.split("/")
    from switchboard.pr_review.github import PrRef

    return PullRequest(
        ref=PrRef(owner, name, number),
        title="t",
        body="",
        author="dev",
        head_sha=sha,
        base_sha="b" * 40,
        head_ref="f",
        base_ref="main",
        state=state,
    )


def ready(
    kw: dict[str, Any], status: str = "needs-changes", sha: str = SHA
) -> ReviewOutcome:
    number = kw["ref"].number
    draft = ReviewDraft(
        commit_id=sha,
        body=f"review inline\n{marker_line(sha, REL)}",
        comments=({"path": "a.ts", "line": 1, "body": "F1"},),
        body_without_inline=f"review in body\n{marker_line(sha, REL)}",
    )
    return ReviewOutcome(
        "ready",
        False,
        f"1 finding(s) · {status}",
        pr=pull(number, sha=sha),
        release=REL,
        profile_id=kw["profile_id"],
        profile_hash="p",
        prompts_hash="q",
        code="c",
        merge_base="m" * 40,
        final_status=status,
        draft=draft,
    )


class FakeReview:
    """``run_review`` stand-in. ``script(kw)`` answers; ``models`` counts the
    reviews that would have called a model (a ``ready`` or a plain
    ``failed``). It records the thread it ran on."""

    def __init__(self, script: Callable[[dict[str, Any]], ReviewOutcome]) -> None:
        self.script = script
        self.calls: list[dict[str, Any]] = []
        self.threads: set[int] = set()
        self.models = 0

    def __call__(self, **kw: Any) -> ReviewOutcome:
        self.calls.append(kw)
        self.threads.add(threading.get_ident())
        outcome = self.script(kw)
        if outcome.outcome == "ready":
            self.models += 1
        return outcome


def dedup_then_ready(kw: dict[str, Any]) -> ReviewOutcome:
    """What ``run_review`` does before a model call, through the service's
    store callbacks: an already-posted head, then an unposted review."""

    url = kw["already_posted"](SHA, REL if kw["force"] else None)
    if url:
        return ReviewOutcome(
            "duplicate",
            False,
            "already reviewed",
            pr=pull(kw["ref"].number),
            release=REL,
            profile_id=kw["profile_id"],
            duplicate_url=url,
        )
    effect = kw["unposted_review"](SHA, REL)
    if effect:
        return ReviewOutcome(
            "repost",
            False,
            "a finished review of this head is posted again",
            pr=pull(kw["ref"].number),
            release=REL,
            repost_effect=effect,
        )
    return ready(kw)


def make_cfg(**over: Any) -> PrReviewConfig:
    slack = over.pop("slack", {})
    limits = over.pop("limits", {})
    return PrReviewConfig(
        enabled=True,
        repos=(REPO,),
        slack=SlackConfig(channels=(CHANNEL,), requesters=(USER,), **slack),
        limits=LimitsConfig(**limits),
        **over,
    )


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def world(core: Core, config: Config, clock: Clock, tmp_path: Path):
    def make(
        review: FakeReview | Callable[..., ReviewOutcome] | None = None,
        gh: FakeGh | None = None,
        restarter: Any = None,
        **cfg: Any,
    ) -> SimpleNamespace:
        slack = FakeSlack()
        gh = gh or FakeGh()
        review = review or FakeReview(ready)
        service = PrReviewService(
            core,
            config,
            make_cfg(**cfg),
            slack,  # type: ignore[arg-type]
            clock=clock,
            github=GhGitHub(gh, sleep=lambda _s: None),
            review=review,
            sessions=lambda profile: _no_sessions,
            restarter=restarter,
            state_dir=tmp_path / "state",
            poll_seconds=0.01,
        )
        return SimpleNamespace(service=service, slack=slack, gh=gh, review=review)

    return make


def _no_sessions(role: str) -> Any:
    raise AssertionError("no model session may be built in this test")


def mention(
    ts: str, text: str, *, thread: str | None = None, user: str = USER, channel=CHANNEL
) -> SlackEvent:
    return SlackEvent(
        channel=channel, ts=ts, user=user, text=f"{AT} {text}", thread_ts=thread
    )


async def settle(w: SimpleNamespace, rounds: int = 6) -> None:
    """Claim, review and drain the outbox until nothing moves."""

    for _ in range(rounds):
        await w.service.dispatch_once()
        await w.service.settle()
        await w.service.drain_effects()


def states(w: SimpleNamespace) -> dict[str, str]:
    return {
        r["slack_ts"]: r["state"]
        for r in w.service.store.list_requests(limit=100)
        if r["slack_ts"]
    }


# -- intake ----------------------------------------------------------------------


async def test_duplicate_slack_event_one_request(world) -> None:
    w = world()
    first = await w.service.submit(mention("1.1", pr_url()))
    # A Socket Mode retry, then catch-up overlapping live delivery.
    again = await w.service.submit(mention("1.1", pr_url()))
    w.slack.backlog = [mention("1.1", pr_url())]
    await w.service.catch_up()
    assert len(first) == 1 and again == []
    assert len(w.service.store.list_requests()) == 1
    await w.service.drain_effects()
    assert w.slack.marks == [("+", "1.1", "eyes")]


async def test_refusals_are_answered_once_and_create_nothing(world) -> None:
    w = world()
    await w.service.submit(mention("1.1", pr_url(), channel="C0OTHER"))
    await w.service.submit(mention("1.2", pr_url(), user="U0EVE"))
    await w.service.submit(mention("1.3", pr_url(repo="other/repo")))
    await w.service.submit(mention("1.3", pr_url(repo="other/repo")))
    await w.service.submit(mention("1.4", "hello review-emoji"))
    assert w.service.store.list_requests() == []
    texts = w.slack.texts()
    assert texts[0] == "PR review is not enabled in this channel."
    assert "requester list" in texts[1]
    assert texts[2] == f"I only review {REPO}; not other/repo."
    assert texts[3].startswith("Mention me with a PR link")
    assert len(texts) == 4  # the replayed refusal is not answered twice
    assert w.slack.marks == [("+", "1.4", "question")]


# -- the worker --------------------------------------------------------------------


async def test_fold_queued_requests_into_newest(world) -> None:
    w = world(review=FakeReview(ready))
    await w.service.submit(mention("1.1", pr_url()))
    await w.service.submit(mention("1.2", f"{pr_url()} re-review"))
    await settle(w)
    assert len(w.review.calls) == 1
    assert w.review.calls[0]["force"] is True  # the folded ask is inherited
    assert states(w) == {"1.1": "duplicate", "1.2": "posted"}
    assert any(
        t.startswith("Folded into a newer request") for t in w.slack.texts("1.1")
    )
    assert any(t.startswith("💬 0 finding(s)") for t in w.slack.texts("1.2"))


async def test_failed_request_retaken_within_24h(world, clock) -> None:
    w = world(review=FakeReview(ready))
    store = w.service.store
    old, _ = store.insert_request(
        source="slack", requester=USER, repo=REPO, pr_number=7,
        slack_channel=CHANNEL, slack_ts="0.5", state="failed", detail="boom",
    )  # fmt: skip
    clock.advance(hours=25)
    recent, _ = store.insert_request(
        source="slack", requester=USER, repo=REPO, pr_number=7,
        slack_channel=CHANNEL, slack_ts="0.9", state="failed", detail="boom",
    )  # fmt: skip
    clock.advance(hours=1)
    [new] = await w.service.submit(mention("1.1", pr_url()))
    await settle(w)
    assert store.request(recent).detail == f"retaken by {new} · boom"
    assert store.request(old).detail == "boom"  # older than 24h: left alone
    on_recent = [(op, name) for op, ts, name in w.slack.marks if ts == "0.9"]
    assert on_recent[:2] == [("-", "warning"), ("+", "eyes")]
    assert ("+", "speech_balloon") in on_recent and on_recent[-1] == ("-", "eyes")
    assert not [m for m in w.slack.marks if m[1] == "0.5"]


async def test_merged_pr_refused_no_model_call(world) -> None:
    gh = FakeGh(state="merged")
    w = world(review=run_review, gh=gh)  # the real review, no sessions
    await w.service.submit(mention("1.1", pr_url()))
    await settle(w)
    assert states(w) == {"1.1": "refused"}
    assert w.slack.texts("1.1")[-1] == (
        f"⏭️ Skipped {REPO}#7: it is already merged, so nothing was reviewed."
    )
    assert ("+", "1.1", "no_entry_sign") in w.slack.marks
    assert gh.posts == []


async def test_duplicate_head_links_existing(world) -> None:
    w = world(review=FakeReview(dedup_then_ready))
    await w.service.submit(mention("1.1", pr_url()))
    await settle(w)
    assert states(w) == {"1.1": "posted"}
    await w.service.submit(mention("2.1", pr_url()))
    await settle(w)
    assert states(w)["2.1"] == "duplicate"
    reply = w.slack.texts("2.1")[-1]
    assert reply.startswith("Already reviewed this head: <u/1|review ↗>.")
    assert w.review.models == 1 and len(w.gh.posts) == 1


async def test_failed_post_replayed_without_model(world, clock) -> None:
    gh = FakeGh("502", "502", "502", "502", "502")
    w = world(review=FakeReview(dedup_then_ready), gh=gh)
    await w.service.submit(mention("1.1", pr_url()))
    for wait in (0, 0, 60, 300, 600):
        clock.advance(seconds=wait)
        await settle(w, rounds=1)
    await settle(w)
    assert states(w) == {"1.1": "failed"}
    assert "could not be posted" in w.slack.texts("1.1")[-1]
    [run] = w.service.store.runs_for(w.service.store.list_requests()[0]["request_id"])
    assert run["outcome"] == "failed" and run["error"].startswith("posting failed:")
    # The next request for the head posts the kept review: no model call.
    await w.service.submit(mention("2.1", pr_url()))
    await settle(w)
    assert states(w)["2.1"] == "posted"
    assert w.review.models == 1 and len(gh.posts) == 6 and len(gh.reviews) == 1
    assert w.slack.texts("2.1")[-1].startswith("💬")
    assert w.service.store.runs_for(run["request_id"])[0]["outcome"] == "posted"


async def test_lost_response_then_restart_never_double_posts(
    world, core, config, clock, tmp_path
) -> None:
    gh = FakeGh("lose")
    w = world(review=FakeReview(ready), gh=gh)
    await w.service.submit(mention("1.1", pr_url()))
    await w.service.dispatch_once()
    await w.service.settle()
    await w.service.drain_effects()  # posted on GitHub, the response lost
    assert len(gh.posts) == 1
    await w.service.stop()
    # The daemon restarts: a new service on the same journal and GitHub.
    again = world(review=FakeReview(ready), gh=gh)
    await again.service.start()
    try:
        for _ in range(4):
            await again.service.drain_effects()
    finally:
        await again.service.stop()
    assert len(gh.posts) == 1 and len(gh.reviews) == 1
    [request] = again.service.store.list_requests()
    [run] = again.service.store.runs_for(request["request_id"])
    assert run["outcome"] == "posted" and run["github_review_id"] == 1
    assert again.slack.texts("1.1")[-1].startswith("💬")


async def test_post_retry_schedule_0_1_5_10_then_body_only(world, clock) -> None:
    gh = FakeGh("502", "502", "502", "502", "ok")
    w = world(review=FakeReview(ready), gh=gh)
    await w.service.submit(mention("1.1", pr_url()))
    await w.service.dispatch_once()
    await w.service.settle()
    tried = []
    for step in [0, 0, 59, 1, 299, 1, 599, 1]:
        clock.advance(seconds=step)
        await w.service.drain_effects()
        tried.append(len(gh.posts))
    # at once, the immediate retry, then after 1, 5 and 10 minutes
    assert tried == [1, 2, 2, 3, 3, 4, 4, 5]
    assert all(p["comments"] for p in gh.posts[:4])
    assert gh.posts[4]["comments"] == []
    assert gh.posts[4]["body"].startswith("review in body")
    assert states(w) == {"1.1": "posted"}


@pytest.mark.parametrize("mode", ["review-emoji", "review-silent"])
async def test_modes_emoji_silent_failures_still_loud(world, mode) -> None:
    def script(kw: dict[str, Any]) -> ReviewOutcome:
        if kw["ref"].number == 8:
            return ReviewOutcome("failed", False, "the diff is empty")
        return ready(kw, status="merge-ready")

    w = world(review=FakeReview(script))
    await w.service.submit(mention("1.1", f"{pr_url()} {mode}"))
    await w.service.submit(mention("2.1", f"{pr_url(8)} {mode}"))
    await settle(w)
    assert states(w) == {"1.1": "posted", "2.1": "failed"}
    assert w.slack.texts("1.1") == []  # quiet: no thread replies on success
    ok_marks = [(op, name) for op, ts, name in w.slack.marks if ts == "1.1"]
    if mode == "review-emoji":
        assert ok_marks == [("+", "eyes"), ("+", "white_check_mark"), ("-", "eyes")]
    else:
        assert ok_marks == []
    # A failure is never quiet: ❌ and the reason in the thread.
    assert w.slack.texts("2.1") == [f"⚠️ Review of {REPO}#8 failed: the diff is empty"]
    assert ("+", "2.1", "x") in w.slack.marks


async def test_restart_waits_for_running_review(world, core, config) -> None:
    gate = threading.Event()

    def script(kw: dict[str, Any]) -> ReviewOutcome:
        assert gate.wait(5)
        return ready(kw)

    manager = SimpleNamespace(_moving=set(), _opening={})
    restarter = restart.Restarter(core, config, manager)
    w = world(review=FakeReview(script), restarter=restarter)
    await w.service.submit(mention("1.1", pr_url()))
    await w.service.submit(mention("2.1", pr_url(8)))
    assert await w.service.dispatch_once() == 2
    await asyncio.sleep(0.05)
    assert "pr-review jo-loans#7" in restarter.busy()
    assert "pr-review jo-loans#8" in restarter.busy()
    # A pending restart drains: nothing new is claimed meanwhile.
    restarter.pending = "r1"
    await w.service.submit(mention("3.1", pr_url(9)))
    assert await w.service.dispatch_once() == 0
    gate.set()
    await w.service.settle()
    assert restarter.busy() == []
    assert w.review.threads and threading.get_ident() not in w.review.threads


def model_process(kw: dict[str, Any]) -> ReviewOutcome:
    """A review whose model CLI runs until it is killed (its own session,
    like a real one)."""

    result = sessions.run_process(
        ["sleep", "30"], cwd=Path("/"), env={"PATH": "/bin:/usr/bin"}, stdin="",
        timeout_s=30,
    )  # fmt: skip
    return ReviewOutcome("failed", False, f"model exited {result.code}")


async def wait_for(predicate: Callable[[], bool], seconds: float = 5.0) -> None:
    for _ in range(int(seconds / 0.01)):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


async def test_drain_minutes_bounds_the_wait(world, core, config, monkeypatch) -> None:
    restarter = restart.Restarter(
        core, config, SimpleNamespace(_moving=set(), _opening={})
    )
    w = world(review=FakeReview(model_process), restarter=restarter, drain_minutes=1)
    ticks = itertools.count(0, 30)
    monkeypatch.setattr(service_module, "monotonic", lambda: float(next(ticks)))
    [rid] = await w.service.submit(mention("1.1", pr_url()))
    await w.service.dispatch_once()
    await wait_for(lambda: bool(sessions.live_process_groups()))
    assert restarter.busy() == ["pr-review jo-loans#7"]
    restarter.pending = "r1"
    await wait_for(lambda: not restarter.busy())  # held no longer than drain
    await asyncio.wait_for(w.service.settle(), 10)  # its model was ended
    # Its model process was ended, and the review is requeued, not failed.
    assert sessions.live_process_groups() == []
    request = w.service.store.request(rid)
    assert request.state == "received" and "restart" in request.detail
    assert request.attempts == 0  # 077 F8: a cut review keeps its attempts
    assert w.slack.texts("1.1") == []  # no failure reply for a cut-off


async def test_stop_kills_model_processes_and_requeues(world) -> None:
    w = world(review=FakeReview(model_process))
    w.service.kill_grace_s = 0.5
    [rid] = await w.service.submit(mention("1.1", pr_url()))
    await w.service.start()
    await wait_for(lambda: bool(sessions.live_process_groups()))
    [group] = sessions.live_process_groups()
    await w.service.stop()
    await wait_for(lambda: sessions.live_process_groups() == [])
    with pytest.raises(ProcessLookupError):
        os.killpg(group, 0)
    assert w.service.store.request(rid).state == "received"
    assert w.service.store.request(rid).attempts == 0  # 077 F8: not counted


async def test_post_in_flight_holds_the_restart(world, core, config) -> None:
    restarter = restart.Restarter(
        core, config, SimpleNamespace(_moving=set(), _opening={})
    )
    gh = FakeGh()
    gh.hold = threading.Event()
    w = world(review=FakeReview(ready), gh=gh, restarter=restarter)
    await w.service.submit(mention("1.1", pr_url()))
    await w.service.dispatch_once()
    await w.service.settle()
    drain = asyncio.create_task(w.service.drain_effects())
    await wait_for(gh.posting.is_set)
    assert "pr-review post jo-loans#7" in restarter.busy()
    restarter.pending = "r1"
    assert restarter.blocking() == ["pr-review post jo-loans#7"]
    gh.hold.set()
    await drain
    assert restarter.busy() == [] and len(gh.posts) == 1


async def test_single_instance_lock_second_refused_nothing_requeued(
    world, tmp_path
) -> None:
    first = world()
    await first.service.start()
    try:
        # A review the live daemon is running (no lease expiry to requeue it).
        rid, _ = first.service.store.insert_request(
            source="slack", requester=USER, repo=REPO, pr_number=7,
            slack_channel=CHANNEL, slack_ts="1.1", state="reviewing",
        )  # fmt: skip
        second = world()
        with pytest.raises(service_module.ServiceRefused):
            await second.service.start()
        assert second.slack.started is False
        assert second.service.store.request(rid).state == "reviewing"
    finally:
        await first.service.stop()
    # Released on stop: the next daemon takes it.
    third = world()
    await third.service.start()
    await third.service.stop()


async def test_concurrency_cap_3_same_pr_serial(world) -> None:
    gate = threading.Event()
    running: list[int] = []
    peak: list[int] = []
    lock = threading.Lock()

    def script(kw: dict[str, Any]) -> ReviewOutcome:
        with lock:
            running.append(kw["ref"].number)
            peak.append(len(running))
        assert gate.wait(5)
        with lock:
            running.remove(kw["ref"].number)
            sha = f"{len(peak):040x}"  # each review a new head
        return ready(kw, sha=sha)

    w = world(review=FakeReview(script))
    await w.service.submit(mention("1.1", pr_url(1)))
    assert await w.service.dispatch_once() == 1
    for ts, number in (("1.2", 1), ("2.1", 2), ("3.1", 3), ("4.1", 4)):
        await w.service.submit(mention(ts, pr_url(number)))
    assert await w.service.dispatch_once() == 2  # cap 3; PR 1 is busy
    await asyncio.sleep(0.05)
    assert sorted(running) == [1, 2, 3]
    s = states(w)
    assert s["1.2"] == "received" and s["4.1"] == "received"
    gate.set()
    await settle(w)
    assert max(peak) == 3
    assert [kw["ref"].number for kw in w.review.calls].count(1) == 2
    assert set(states(w).values()) == {"posted"}


async def test_all_logins_held_reply_says_unavailable_until(world) -> None:
    reset = datetime(2026, 11, 11, 14, 40, tzinfo=UTC)

    def script(kw: dict[str, Any]) -> ReviewOutcome:
        return ReviewOutcome(
            "failed",
            True,
            "reviewer failed: no reviewer login is usable now",
            unavailable=True,
            available_at=reset,
        )

    w = world(review=FakeReview(script))
    await w.service.submit(mention("1.1", pr_url()))
    await settle(w)
    assert states(w) == {"1.1": "failed"}
    assert len(w.review.calls) == 2  # max_attempts
    assert w.slack.texts("1.1")[-1] == (
        f"⚠️ Review of {REPO}#7 is unavailable until 2026-11-11 14:40 UTC"
        " (every reviewer login is at its usage limit). "
        "Say `re-review` in this thread after that."
    )


async def test_rereview_in_thread_reviews_the_threads_pr(world) -> None:
    w = world(review=FakeReview(ready))
    await w.service.submit(mention("1.1", f"{pr_url()} review-emoji"))
    await settle(w)
    [again] = await w.service.submit(mention("1.5", "re-review full", thread="1.1"))
    request = w.service.store.request(again)
    assert (request.repo, request.pr_number) == (REPO, 7)
    assert request.force and request.scope == "full" and request.notify == "emoji"


# -- in the daemon -------------------------------------------------------------------


def _notices(core: Core) -> list[str]:
    return [
        row[0]
        for row in core.conn.execute(
            "SELECT text FROM messages WHERE kind = 'notice' ORDER BY rowid"
        )
    ]


@pytest.mark.parametrize(
    ("yaml_text", "secret_ok", "expected"),
    [
        ("enabled: true\nrepos: [a/b]\nslack: {channels: [nope]}\n", True, "pr-review"),
        (
            "enabled: true\nrepos: [a/b]\n"
            "slack: {channels: [C0REVIEW], requesters: [U0ANA]}\n",
            False,
            "Slack token",
        ),
        ("enabled: false\nrepos: [a/b]\n", True, None),
    ],
)
def test_config_error_one_notice_daemon_starts(
    config, tmp_path, monkeypatch, yaml_text, secret_ok, expected
) -> None:
    from fastapi.testclient import TestClient

    from switchboard.app import build
    from switchboard.pr_review import secrets
    from switchboard.runtimes.fake import FakeRuntime

    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    (config_dir / "pr-review.yaml").write_text(yaml_text)
    config._config_dir = config_dir

    def resolve(ref: Any) -> str:
        if not secret_ok:
            raise secrets.SecretMissing(ref.describe() + " is missing or empty")
        return "xoxb-secret"

    monkeypatch.setattr(service_module, "resolve_secret", resolve)
    app, manager = build(config, runtimes={"claude": FakeRuntime()})
    with TestClient(app) as client:
        assert client.get("/api/tasks", headers={
            "Tailscale-User-Login": "me@example.com"}).status_code == 200  # fmt: skip
    notices = [n for n in _notices(manager.core) if "PR review" in n]
    if expected is None:
        assert notices == []
    else:
        assert len(notices) == 1 and expected in notices[0]
        assert "xoxb" not in notices[0]


def test_failed_start_one_notice_daemon_starts(config, tmp_path, monkeypatch) -> None:
    from fastapi.testclient import TestClient

    from switchboard.app import build
    from switchboard.runtimes.fake import FakeRuntime

    started: list[str] = []

    class Refused:
        async def start(self) -> None:
            started.append("start")
            raise service_module.ServiceRefused(
                "another Switchboard daemon serves PR review from /s/pr-review"
            )

        async def stop(self) -> None:
            started.append("stop")

    monkeypatch.setattr(
        service_module, "from_config", lambda *a, **k: (Refused(), None)
    )
    app, manager = build(config, runtimes={"claude": FakeRuntime()})
    with TestClient(app):
        pass
    notices = [n for n in _notices(manager.core) if "PR review" in n]
    assert notices == [
        "PR review is off: another Switchboard daemon serves PR review from "
        "/s/pr-review."
    ]
    assert started == ["start", "stop"]  # stopped once, at the failed start


# -- 077 T10 fix: a dry-run request is never posted ------------------------------


async def test_a_dry_run_request_claimed_by_a_worker_posts_nothing(world) -> None:
    """A CLI --dry-run row that went back to ``received`` (an error, an
    expired lease) and is claimed by the daemon's worker is still a dry run."""

    w = world()
    store = w.service.store
    request_id, _ = store.insert_request(
        source="cli", requester="cli:x", repo=REPO, pr_number=7, dry_run=True
    )
    await settle(w)
    assert w.gh.posts == [] and w.gh.reviews == []
    request = store.request(request_id)
    assert request is not None and request.state == "dry_run"
    assert store.pending_effects() == []
    assert w.review.models == 1


async def test_the_outbox_refuses_a_github_review_of_a_dry_run_request(world) -> None:
    w = world()
    store = w.service.store
    request_id, _ = store.insert_request(
        source="cli", requester="cli:x", repo=REPO, pr_number=7, dry_run=True
    )
    store.enqueue(
        request_id,
        "post",
        "github_review",
        {
            "repo": REPO,
            "pr": 7,
            "commit_id": SHA,
            "release": REL,
            "body": "b",
            "body_without_inline": "b",
            "comments": [],
            "event": "COMMENT",
        },
    )
    assert await w.service.drain_effects() == 0
    assert w.gh.posts == []
    assert store.pending_effects() == []


async def test_slack_dry_run_is_stored_at_receipt(world) -> None:
    w = world(slack={"dry_run": True})
    (request_id,) = await w.service.submit(mention("1.1", pr_url()))
    request = w.service.store.request(request_id)
    assert request is not None and request.dry_run is True
    await settle(w)
    assert w.gh.posts == []
    assert w.service.store.request(request_id).state == "dry_run"  # type: ignore[union-attr]


async def test_a_dry_run_request_with_an_unposted_review_posts_nothing(world) -> None:
    from switchboard.pr_review.worker import record_outcome

    w = world()
    store = w.service.store
    store.insert_request(
        source="cli", requester="cli:x", repo=REPO, pr_number=7, dry_run=True
    )
    request = store.claim_next("t", lease=timedelta(minutes=5))
    assert request is not None and request.dry_run
    outcome = ReviewOutcome(
        "repost",
        False,
        "a finished review of this head is posted again",
        pr=pull(7),
        release=REL,
        repost_effect="run0:00:github_review",
    )
    state = record_outcome(
        store, w.service.cfg, request, outcome, started="s", finished="f"
    )
    assert state == "dry_run"
    assert store.pending_effects() == []
    await w.service.drain_effects()
    assert w.gh.posts == []


# -- 077 F7: a daemon start never takes over a live CLI review ----------------------


async def test_a_daemon_start_leaves_a_live_cli_review_alone(world) -> None:
    w = world()
    store = w.service.store
    cli_row = store.insert_claimed(
        "host:42:cli-abc123", timedelta(minutes=30), source="cli",
        requester="cli:me", repo=REPO, pr_number=7, dry_run=True,
    )  # fmt: skip
    orphan, _ = store.insert_request(
        source="slack", requester=USER, repo=REPO, pr_number=8,
        slack_channel=CHANNEL, slack_ts="1.1", state="reviewing",
    )  # fmt: skip
    await w.service.start()
    await w.service.stop()
    assert store.request(cli_row.request_id).state == "reviewing"
    assert store.request(orphan).state == "received"


# -- 077 F8: a self-update restart waits drain_minutes for a review ----------------


async def test_a_15_minute_review_outlasts_the_self_update_wait(
    world, core, config, monkeypatch
) -> None:
    now = [0.0]
    monkeypatch.setattr(restart, "time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(service_module, "monotonic", lambda: now[0])
    gate = threading.Event()

    def fifteen_minutes(kw: dict[str, Any]) -> ReviewOutcome:
        assert gate.wait(10)
        return ready(kw)

    restarter = restart.Restarter(
        core, config, SimpleNamespace(_moving=set(), _opening={})
    )
    w = world(review=FakeReview(fifteen_minutes), restarter=restarter)  # drain 20
    [rid] = await w.service.submit(mention("1.1", pr_url()))
    await w.service.dispatch_once()
    await wait_for(lambda: "pr-review jo-loans#7" in restarter.busy())
    # self_update.max_wait_minutes (10) is the request's own wait
    assert (
        restarter.request_self("r1", "pr-review.yaml changed", wait_seconds=600)[
            "status"
        ]
        == "pending"
    )
    now[0] = 15 * 60.0
    await asyncio.sleep(0.05)  # the service polls its review
    assert restarter.blocking() == ["pr-review jo-loans#7"]
    gate.set()
    await w.service.settle()
    request = w.service.store.request(rid)
    assert request.state != "received" and request.attempts == 1
    assert restarter.blocking() == []


# -- 077 F9: a restart never orphans a GitHub post ----------------------------------


async def test_a_pending_restart_starts_no_new_post(world, core, config) -> None:
    restarter = restart.Restarter(
        core, config, SimpleNamespace(_moving=set(), _opening={})
    )
    w = world(restarter=restarter)
    await w.service.submit(mention("1.1", pr_url()))
    await w.service.dispatch_once()
    await w.service.settle()
    restarter.pending = "r1"
    await w.service.drain_effects()
    assert w.gh.posts == []
    pending = [e.operation for e in w.service.store.pending_effects()]
    assert "github_review" in pending
    restarter.pending = None  # after the restart: the post goes out
    await w.service.drain_effects()
    assert len(w.gh.posts) == 1


async def test_stop_waits_for_a_post_in_flight(world) -> None:
    gh = FakeGh()
    gh.hold = threading.Event()
    w = world(gh=gh)
    [rid] = await w.service.submit(mention("1.1", pr_url()))
    await w.service.dispatch_once()
    await w.service.settle()
    drain = asyncio.create_task(w.service.drain_effects())
    await wait_for(gh.posting.is_set)
    stopping = asyncio.create_task(w.service.stop())
    await asyncio.sleep(0.2)
    assert not stopping.done()  # waits for the POST, does not cut it
    gh.hold.set()
    await asyncio.wait_for(stopping, 5)
    await drain
    assert len(gh.posts) == 1
    (run,) = w.service.store.runs_for(rid)
    assert run["github_review_url"]  # journaled, not orphaned


# -- 077 F11: a refusal is never quiet --------------------------------------------


@pytest.mark.parametrize("mode", ["review-emoji", "review-silent"])
async def test_a_refusal_in_a_quiet_mode_still_replies(world, mode) -> None:
    w = world(review=run_review, gh=FakeGh(state="merged"))
    await w.service.submit(mention("1.1", f"{pr_url()} {mode}"))
    await settle(w)
    assert states(w) == {"1.1": "refused"}
    assert w.slack.texts("1.1") == [
        f"⏭️ Skipped {REPO}#7: it is already merged, so nothing was reviewed."
    ]
    assert ("+", "1.1", "no_entry_sign") in w.slack.marks


# -- 077 F2: the reviewer says whether it runs and whether Slack is connected ------


async def test_running_connected_and_the_status_file(world, tmp_path) -> None:
    w = world()
    w.slack.connected, w.slack.last_event_at = True, 1_762_855_200.0
    assert w.service.running is False
    await w.service.start()
    try:
        assert w.service.running is True and w.service.connected is True
        assert w.service.last_event_at == 1_762_855_200.0
        status = json.loads((w.service.root / service_module.STATUS_FILE).read_text())
        assert status["pid"] == os.getpid()
        assert status["running"] is True and status["connected"] is True
        assert status["last_event_at"] == 1_762_855_200.0
    finally:
        await w.service.stop()
    assert w.service.running is False
    status = json.loads((w.service.root / service_module.STATUS_FILE).read_text())
    assert status["running"] is False


# -- 077 F16: an unexpected error fails one effect's attempt, not the pass -------


async def test_a_type_error_on_one_effect_does_not_block_the_next(world) -> None:
    w = world()
    store = w.service.store
    rid, _ = store.insert_request(
        source="slack", requester=USER, repo=REPO, pr_number=7,
        slack_channel=CHANNEL, slack_ts="1.1", state="posted",
    )  # fmt: skip
    store.enqueue(rid, "a", "github_review", {"repo": REPO, "pr": None})  # TypeError
    store.enqueue(
        rid, "b", "slack_reply", {"channel": CHANNEL, "thread_ts": "1.1", "text": "hi"}
    )
    assert await w.service.drain_effects() == 1
    assert w.slack.texts("1.1") == ["hi"]
    rows = dict(
        core_rows
        for core_rows in store.core.conn.execute(
            "SELECT operation, attempts FROM pr_review_effects WHERE request_id = ?",
            (rid,),
        ).fetchall()
    )
    assert rows == {"github_review": 1, "slack_reply": 1}
    (effect,) = store.pending_effects()  # one attempt spent, retried later
    assert effect.operation == "github_review"
