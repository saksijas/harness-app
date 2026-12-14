"""The PR reviewer inside the daemon (077): Slack intake, the review
workers, the outbox, and the restart drain. Replaces Harness
``pr-review serve`` (its gateway, worker threads and outbox thread).

* **Intake** (:meth:`PrReviewService.submit`): a Slack mention becomes
  ``pr_review_requests`` rows, marked 👀. The service, not the channel,
  enforces the channel, requester and repository allowlists; a refusal or
  the help text is answered at once. A Slack event delivered twice (a
  Socket Mode retry, catch-up overlapping live delivery) is one request:
  the store's key is (channel, ts, repo, pr).
* **Workers** (:meth:`PrReviewService.dispatch_once`): up to
  ``limits.review_concurrency`` reviews at once; the store never claims a
  PR that is already being reviewed, so one PR's reviews run one after the
  other. Each review runs in a worker thread inside
  ``restart.in_flight("pr-review <repo>#<n>")``, so a restart waits for it
  (at most ``drain_minutes`` once the restart is pending), and a pending
  restart claims nothing new.
* **Outbox** (:meth:`PrReviewService.drain_effects`): posts the GitHub
  review (:class:`~switchboard.pr_review.worker.Poster`) and sends the
  Slack replies and reactions.

Threads: the store (Core's one SQLite connection) is used on the event
loop only. The review engine runs in a daemon thread and reaches the store
through callbacks that hop back onto the loop; its model sessions reach the
fleet through a :class:`LoopFleet` over a :class:`CoreFleet` built here, on
the loop's thread.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import json
import logging
import os
import signal
import socket
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import timedelta
from pathlib import Path
from time import monotonic
from typing import IO, Any, Final, TypeVar

from switchboard.channels.slack import SlackChannel, SlackError, SlackEvent
from switchboard.config import Config
from switchboard.core import restart
from switchboard.core.service import Core
from switchboard.pr_review.config import (
    ExecutionProfile,
    PrReviewConfig,
    PrReviewConfigError,
    load_pr_review_config,
)
from switchboard.pr_review.github import GH_TIMEOUT_SECONDS, GhGitHub, configure_gh
from switchboard.pr_review.grammar import (
    QUIET_EMOJI,
    Help,
    Mention,
    help_text,
    parse_mention,
)
from switchboard.pr_review.logins import CoreFleet, LoopFleet, session_factory
from switchboard.pr_review.review import ReviewOutcome, run_review
from switchboard.pr_review.secrets import SecretMissing, resolve_secret
from switchboard.pr_review.sessions import Session, live_process_groups
from switchboard.pr_review.store import (
    LeaseLost,
    PrReviewStore,
    ReviewRequest,
    new_id,
    utc_now,
)
from switchboard.pr_review.worker import (
    Poster,
    ProfileUnknown,
    announce_claim,
    announce_lease_failures,
    choose_profile,
    drain_effects,
    record_internal_error,
    record_outcome,
    ref_of,
    requester_label,
    slack_effects,
)
from switchboard.pr_review.workspace import Workspaces

_LOGGER = logging.getLogger("switchboard.pr_review")
#: Seconds the worker and outbox loops sleep when nothing woke them.
IDLE_SECONDS: Final = 2.0
#: Seconds between checks on a running review (its lease, the drain).
POLL_SECONDS: Final = 1.0
#: How long a review thread waits for the loop to answer a store callback.
CALLBACK_TIMEOUT_S: Final = 60.0
#: Refused or help-answered mentions remembered, so a replay is not answered
#: twice (they leave no request row behind).
_ANSWERED_MAX: Final = 500
OFF: Final = "PR review is off"
#: Seconds a model process gets after SIGTERM before SIGKILL.
KILL_GRACE_S: Final = 3.0
#: 077 F8: a restart holds for a review this long past drain_minutes, so the
#: service cuts the review (and requeues it) before the restarter stops waiting.
DRAIN_MARGIN_S: Final = 60.0
#: 077 F9: stop() waits this long for a GitHub post in flight (gh's timeout).
POST_WAIT_S: Final = GH_TIMEOUT_SECONDS
LOCK_FILE: Final = "serve.lock"
#: 077 F2: the reviewer's state for `pr-review doctor` (another process):
#: {pid, running, connected, last_event_at, updated_at}, under the state dir's
#: pr-review/, rewritten every STATUS_EVERY_S while it runs.
STATUS_FILE: Final = "service.json"
STATUS_EVERY_S: Final = 30.0


class ServiceRefused(Exception):
    """The service cannot start (another daemon serves this state dir)."""


T = TypeVar("T")
Sessions = Callable[[ExecutionProfile], Callable[[str], Session]]


def _owner() -> str:
    # A random part: after an ``execv`` restart the pid is the same.
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:6]}"


def in_daemon_thread[R](
    loop: asyncio.AbstractEventLoop, call: Callable[[], R]
) -> asyncio.Future[R]:
    """Run ``call`` on a daemon thread. Unlike ``asyncio.to_thread`` the
    thread never holds up the daemon's exit: a review cut off by a shutdown
    is reviewed again after the restart."""

    future: asyncio.Future[R] = loop.create_future()

    def settle(result: R | None, error: BaseException | None) -> None:
        if future.done():
            return
        if error is not None:
            future.set_exception(error)
        else:
            future.set_result(result)  # type: ignore[arg-type]

    def run() -> None:
        try:
            result, error = call(), None
        except BaseException as caught:  # handed to the awaiting coroutine
            result, error = None, caught
        with contextlib.suppress(RuntimeError):  # the loop has closed
            loop.call_soon_threadsafe(settle, result, error)

    threading.Thread(target=run, name="pr-review", daemon=True).start()
    return future


class PrReviewService:
    def __init__(
        self,
        core: Core,
        config: Config,
        cfg: PrReviewConfig,
        slack: SlackChannel | None,
        *,
        clock: Callable[[], Any] = utc_now,
        github: GhGitHub | None = None,
        review: Callable[..., ReviewOutcome] = run_review,
        sessions: Sessions | None = None,
        restarter: restart.Restarter | None = None,
        state_dir: Path | None = None,
        poll_seconds: float = POLL_SECONDS,
        idle_seconds: float = IDLE_SECONDS,
    ) -> None:
        self.core = core
        self.config = config
        self.cfg = cfg
        self.slack = slack
        self.store = PrReviewStore(core, clock=clock)
        self.github = github or GhGitHub()
        self.poster = Poster(self.github, cfg)
        self.restarter = restarter
        self.state_dir = state_dir or config.settings.db_path.parent
        self.owner = _owner()
        self._review = review
        self._sessions_override = sessions
        self._poll_s = poll_seconds
        self._idle_s = idle_seconds
        self._lease = timedelta(minutes=cfg.limits.lease_minutes)
        self._active: dict[str, asyncio.Task[None]] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._answered: dict[tuple[str, str], None] = {}
        self._bot_user: str | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._fleet: LoopFleet | None = None
        self._wake = asyncio.Event()
        self._outbox_wake = asyncio.Event()
        self._outbox_lock = asyncio.Lock()
        self._draining_since: float | None = None
        self._lock_file: IO[str] | None = None
        #: Reviews whose model processes the drain ended: requeued, not
        #: recorded (their failure is the restart's, not the review's).
        self._cut_off: set[str] = set()
        self._models_cut = False
        self.kill_grace_s = KILL_GRACE_S
        #: 077 F9: GitHub posts under way, and stop() has begun.
        self._posting = 0
        self._stopping = False
        self._running = False  # 077 F2: between a start and a stop

    @property
    def root(self) -> Path:
        return self.state_dir / "pr-review"

    # -- 077 F2: what the PR reviews page and doctor show ------------------------

    @property
    def running(self) -> bool:
        return self._running

    @property
    def connected(self) -> bool:
        """The Slack Socket Mode connection is open."""

        return bool(getattr(self.slack, "connected", False))

    @property
    def last_event_at(self) -> float | None:
        """When (epoch seconds) Slack last sent anything on the socket."""

        last = getattr(self.slack, "last_event_at", None)
        return float(last) if isinstance(last, (int, float)) else None

    def write_status(self) -> None:
        status = {
            "pid": os.getpid(),
            "running": self.running,
            "connected": self.connected,
            "last_event_at": self.last_event_at,
            "updated_at": time.time(),
        }
        path = self.root / STATUS_FILE
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(status))
            tmp.replace(path)
        except OSError as error:
            _LOGGER.warning("pr-review status not written: %s", error)

    async def _status_forever(self) -> None:
        while True:
            self.write_status()
            await asyncio.sleep(STATUS_EVERY_S)

    def _bind(self) -> asyncio.AbstractEventLoop:
        """Bind to the running loop (Core's thread). The CoreFleet is built
        here, on that thread: its guard refuses any other."""

        loop = asyncio.get_running_loop()
        if self._loop is not loop:
            self._loop = loop
            self._fleet = LoopFleet(CoreFleet(self.core), loop)
        return loop

    # -- lifecycle ---------------------------------------------------------------

    def _take_lock(self) -> None:
        """One reviewer per state directory (Harness's single-instance
        lock): held for the service's life, released on stop or exit."""

        path = self.root / LOCK_FILE
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(path, "w")  # noqa: SIM115 -- held until stop()
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            handle.close()
            raise ServiceRefused(
                f"another Switchboard daemon serves PR review from {path.parent}"
            ) from None
        self._lock_file = handle

    def _release_lock(self) -> None:
        handle, self._lock_file = self._lock_file, None
        if handle is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(handle, fcntl.LOCK_UN)
            handle.close()

    async def start(self) -> None:
        """Raises :class:`ServiceRefused` (nothing started, nothing
        requeued) when another daemon holds the state directory."""

        self._bind()
        self._take_lock()
        self._stopping = False
        if self.slack is not None:
            try:
                await self._bot_user_id()  # auth.test: a rejected token stops here
            except SlackError as error:
                if not error.retryable:
                    self._release_lock()
                    raise
                _LOGGER.warning("slack auth.test failed: %s", error)
        self._requeue_orphans()
        if self.slack is not None:
            await self.slack.start()
        self._tasks = [
            asyncio.create_task(
                self._forever("worker", self.dispatch_once, self._wake)
            ),
            asyncio.create_task(
                self._forever("outbox", self.drain_effects, self._outbox_wake)
            ),
            asyncio.create_task(self.catch_up()),
            asyncio.create_task(self._status_forever()),
        ]
        self._running = True
        self.write_status()

    async def stop(self) -> None:
        if self.slack is not None:
            with contextlib.suppress(Exception):
                await self.slack.stop()
        # 077 F9: a POST that left is journaled before the outbox is
        # cancelled (up to gh's own timeout); no new one starts meanwhile.
        self._stopping = True
        loop = asyncio.get_running_loop()
        deadline = loop.time() + POST_WAIT_S
        while self._posting and loop.time() < deadline:
            await asyncio.sleep(0.05)
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        running = [(rid, t) for rid, t in self._active.items() if not t.done()]
        for _, task in running:
            task.cancel()
        await asyncio.gather(*tasks, *(t for _, t in running), return_exceptions=True)
        # A review cut off by the stop is reviewed again after the restart;
        # its model processes (own sessions: they would outlive an exec)
        # end now instead of spending quota on a dropped review.
        for request_id, _ in running:
            request = self.store.request(request_id)
            if request is not None and request.state == "reviewing":
                self.store.release(
                    request_id,
                    state="received",
                    detail="the daemon stopped during the review; it runs again",
                    refund_attempt=True,
                )
        await self.kill_models()
        if self._running:
            self._running = False
            self.write_status()
        self._release_lock()

    async def kill_models(self) -> None:
        """SIGTERM every live model process group, then SIGKILL what is
        left after :attr:`kill_grace_s`."""

        groups = live_process_groups()
        if not groups:
            return
        for group in groups:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(group, signal.SIGTERM)
        deadline = monotonic() + self.kill_grace_s
        while monotonic() < deadline and set(groups) & set(live_process_groups()):
            await asyncio.sleep(0.05)
        for group in set(groups) & set(live_process_groups()):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(group, signal.SIGKILL)

    def _requeue_orphans(self) -> None:
        """Reviews the previous daemon left ``reviewing`` (one daemon per
        state directory) go back to the queue now, not at lease expiry."""

        max_attempts = self.cfg.limits.max_attempts
        failed: list[str] = []
        for row in self.store.list_requests(state="reviewing", limit=1000):
            if row["lease_owner"] == self.owner:
                continue
            # A CLI run (`switchboard pr-review run`) is its own process and
            # may still be reviewing: its lease expiry requeues it (077 F7).
            if ":cli-" in (row["lease_owner"] or ""):
                continue
            if int(row["attempts"]) >= max_attempts:
                self.store.release(
                    row["request_id"],
                    state="failed",
                    detail="the review worker stopped responding",
                )
                failed.append(row["request_id"])
            else:
                self.store.release(
                    row["request_id"],
                    state="received",
                    detail="the daemon restarted during the review",
                )
        announce_lease_failures(self.store, failed)

    async def _forever(
        self, name: str, step: Callable[[], Awaitable[int]], wake: asyncio.Event
    ) -> None:
        while True:
            try:
                await step()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                _LOGGER.warning(
                    "pr-review %s step failed: %s", name, type(error).__name__
                )
            wake.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(wake.wait(), self._idle_s)

    def _kick(self) -> None:
        self._wake.set()

    def _kick_outbox(self) -> None:
        self._outbox_wake.set()

    async def settle(self) -> None:
        """Wait for every running review (tests, the CLI)."""

        while self._active:
            await asyncio.gather(*self._active.values(), return_exceptions=True)

    # -- intake ------------------------------------------------------------------

    async def _bot_user_id(self) -> str:
        if self._bot_user is None:
            assert self.slack is not None
            self._bot_user = await self.slack.bot_user_id()
        return self._bot_user

    async def catch_up(self) -> int:
        """Mentions from the last ``slack.catch_up_hours`` the journal has
        not seen. Only requests are taken up: a refusal or help answer is
        not sent again for an old message."""

        if self.slack is None:
            return 0
        try:
            events = await self.slack.catch_up(
                self.cfg.slack.channels, self.cfg.slack.catch_up_hours
            )
        except Exception as error:
            _LOGGER.warning("pr-review catch-up failed: %s", type(error).__name__)
            return 0
        created = 0
        for event in events:
            if self.store.slack_message_seen(event.channel, event.ts):
                continue
            created += len(await self.submit(event, answer=False))
        return created

    async def submit(self, event: SlackEvent, *, answer: bool = True) -> list[str]:
        """One mention: the new request ids (none for a refusal, the help
        answer, a replay or a mention inside a quote)."""

        self._bind()
        try:
            created = await self._handle(event, answer=answer)
        except Exception as error:
            _LOGGER.warning("pr-review intake failed: %s", type(error).__name__)
            return []
        if created:
            self._kick()
            self._kick_outbox()
        return created

    async def _answer(
        self, event: SlackEvent, text: str, outcome: str, notify: str | None
    ) -> None:
        """Answer a mention that is not a request: a refusal or the help
        text. It is never the normal path, so it is replied to in every mode;
        ``review-emoji`` and ``review-silent`` also mark it (🚫 or ❓)."""

        key = (event.channel, event.ts)
        if key in self._answered or self.store.slack_message_seen(*key):
            return
        self._answered[key] = None
        while len(self._answered) > _ANSWERED_MAX:
            self._answered.pop(next(iter(self._answered)))
        assert self.slack is not None
        if notify in ("emoji", "silent"):
            try:
                await self.slack.react(event.channel, event.ts, QUIET_EMOJI[outcome])
            except SlackError as error:
                _LOGGER.warning("slack reaction failed: %s", error)
        try:
            await self.slack.reply(event.channel, event.thread_ts or event.ts, text)
        except SlackError as error:
            _LOGGER.warning("slack reply failed: %s", error)

    async def _handle(self, event: SlackEvent, *, answer: bool) -> list[str]:
        cfg = self.cfg
        parsed = parse_mention(event.text, bot_user=await self._bot_user_id())
        if not isinstance(parsed, (Mention, Help)):
            return []  # a mention only inside a quote
        notify = parsed.mode.removeprefix("review-") if parsed.mode else None

        async def reply(text: str, outcome: str) -> list[str]:
            if answer:
                await self._answer(event, text, outcome, notify)
            return []

        if event.channel not in cfg.slack.channels:
            return await reply("PR review is not enabled in this channel.", "refused")
        if not cfg.allows_requester(event.user):
            return await reply(
                "Sorry, you are not on this Switchboard's PR review requester list "
                "(reviews post under the operator's GitHub account).",
                "refused",
            )
        if isinstance(parsed, Help):
            return await reply(help_text(cfg.repos), "help")
        profile_id = parsed.profile
        context: tuple[str, ...] = tuple(parsed.context)
        targets: list[tuple[str, int]] = []
        if not parsed.prs:  # ``re-review`` in a thread: that thread's PR
            prior = (
                self.store.latest_in_thread(event.channel, event.thread_ts)
                if event.thread_ts
                else None
            )
            if prior is None:
                return await reply(help_text(cfg.repos), "help")
            targets = [(prior.repo, prior.pr_number)]
            profile_id = profile_id or prior.profile_id
            context = context or prior.context_paths
            notify = notify or prior.notify
        else:
            unserved: list[str] = []
            for ref in parsed.prs:
                repo = cfg.serves(ref.owner, ref.repo)
                if repo is None:
                    unserved.append(ref.full_name)
                else:
                    targets.append((repo, ref.number))
            if not targets:
                return await reply(
                    f"I only review {', '.join(cfg.repos)}; "
                    f"not {', '.join(sorted(set(unserved)))}.",
                    "refused",
                )
        notify = notify or "thread"
        name = await self._display_name(event.user)
        created: list[str] = []
        for repo, number in targets:
            request_id, inserted = self.store.insert_request(
                source="slack",
                requester=event.user,
                requester_name=name,
                repo=repo,
                pr_number=number,
                slack_channel=event.channel,
                slack_ts=event.ts,
                thread_ts=event.thread_ts,
                profile_id=profile_id,
                context_paths=context,
                force=parsed.rereview,
                notify=notify,
                scope="full" if parsed.full else "auto",
                # Stored at receipt: a config flip later cannot change it.
                dry_run=self.cfg.slack.dry_run,
            )
            if not inserted:
                continue
            created.append(request_id)
            if notify != "silent":
                self.store.enqueue(
                    request_id,
                    "claim",
                    "slack_reaction_add",
                    {"channel": event.channel, "ts": event.ts, "name": "eyes"},
                )
        return created

    async def _display_name(self, user: str) -> str:
        lookup = getattr(self.slack, "display_name", None)
        if lookup is None:
            return user
        try:
            return str(await lookup(user))
        except Exception:
            return user

    # -- the workers ------------------------------------------------------------

    def _draining(self) -> bool:
        """A restart is pending or under way: claim nothing new."""

        r = self.restarter
        waiting = r is not None and (r.pending is not None or r.requested is not None)
        if not waiting:
            self._draining_since = None
            self._models_cut = False
        elif self._draining_since is None:
            self._draining_since = monotonic()
        return waiting

    def _drain_spent(self) -> bool:
        """The restart has waited ``drain_minutes`` for reviews in flight."""

        return (
            self._draining()
            and self._draining_since is not None
            and monotonic() - self._draining_since >= self.cfg.drain_minutes * 60
        )

    async def dispatch_once(self) -> int:
        """Requeue expired leases, then claim up to the concurrency cap.
        Returns how many reviews it started."""

        self._bind()
        store = self.store
        announce_lease_failures(
            store, store.requeue_expired(max_attempts=self.cfg.limits.max_attempts)
        )
        if self._draining():
            return 0
        started = 0
        while len(self._active) < self.cfg.limits.review_concurrency:
            request = store.claim_next(self.owner, lease=self._lease)
            if request is None:
                break
            self._active[request.request_id] = asyncio.create_task(
                self._work(request), name=f"pr-review {request.request_id}"
            )
            started += 1
        return started

    async def _work(self, request: ReviewRequest) -> None:
        try:
            announce_claim(self.store, request)
            self._kick_outbox()
            await self._process(request)
        except asyncio.CancelledError:
            raise
        except LeaseLost:
            # Another worker holds it now (the lease expired): its outcome
            # is the one recorded, this one is dropped.
            _LOGGER.warning("pr-review %s: the lease was lost", request.request_id)
        except Exception as error:
            _LOGGER.warning(
                "pr-review %s failed: %s", request.request_id, type(error).__name__
            )
            with contextlib.suppress(LeaseLost):
                record_internal_error(
                    self.store, self.cfg, request, error, owner=self.owner
                )
        finally:
            self._active.pop(request.request_id, None)
            self._kick()
            self._kick_outbox()

    def _sessions(self, profile: ExecutionProfile) -> Callable[[str], Session]:
        if self._sessions_override is not None:
            return self._sessions_override(profile)
        assert self._fleet is not None
        return session_factory(profile, self.cfg, self.config, self._fleet)

    def _from_thread(self, call: Callable[..., T]) -> Callable[..., T]:
        """``call`` (a store read) for the review thread: run on the loop."""

        loop = self._loop
        assert loop is not None

        def hop(*args: Any) -> T:
            async def run() -> T:
                return call(*args)

            return asyncio.run_coroutine_threadsafe(run(), loop).result(
                CALLBACK_TIMEOUT_S
            )

        return hop

    def _stamp(self) -> str:
        return self.store.clock().isoformat(timespec="seconds")

    async def _process(self, request: ReviewRequest) -> None:
        store = self.store
        ref = ref_of(request.repo, request.pr_number)
        started = self._stamp()
        try:
            profile_id, profile = choose_profile(
                self.cfg, self.config, request.profile_id
            )
        except ProfileUnknown as error:
            store.finish(
                request.request_id,
                request_state="failed",
                detail=f"profile_unknown: {error}",
                run=None,
                effects=slack_effects(
                    request, f"⚠️ Can't review {ref}: {error}", outcome="failed"
                ),
                owner=self.owner,
            )
            return
        sessions = self._sessions(profile)
        if (
            request.source == "slack"
            and request.notify == "thread"
            and request.attempts == 1
        ):
            store.enqueue(
                request.request_id,
                "status",
                "slack_reply",
                {
                    "channel": request.slack_channel,
                    "thread_ts": request.reply_thread,
                    "text": f"reviewing {ref} · profile `{profile_id}`",
                },
            )
            self._kick_outbox()

        def already_posted(head: str, release: str | None) -> str | None:
            row = store.posted_run(request.repo, request.pr_number, head, release)
            return (row[1] or ref.url) if row else None

        kwargs: dict[str, Any] = {
            "config": self.cfg,
            "state_dir": self.state_dir,
            "ref": ref,
            "requester_label": requester_label(request),
            "profile_id": profile_id,
            "profile": profile,
            "sessions": sessions,
            "github": self.github,
            "workspaces": Workspaces(self.root),
            "scratch_dir": self.root / "runs" / new_id("scratch"),
            "lifecycle": {
                "owner_role": "pr_review_worker",
                "owner_ref": request.request_id,
                "purpose": "pr_review",
                "phase": f"{request.repo}#{request.pr_number}"
                f":attempt-{request.attempts}",
                "isolation_reason": "different_base",
                "closeout": "function_exit",
            },
            "context_paths": request.context_paths,
            "force": request.force,
            "scope": request.scope,
            "previous_review": self._from_thread(
                lambda head: store.previous_review(
                    request.repo, request.pr_number, head
                )
            ),
            "unposted_review": self._from_thread(
                lambda head, release: store.unposted_review(
                    request.repo, request.pr_number, head, release
                )
            ),
            "latest_review": self._from_thread(
                lambda head: store.latest_posted(request.repo, request.pr_number, head)
            ),
            "already_posted": self._from_thread(already_posted),
        }
        label = f"pr-review {request.repo.split('/', 1)[-1]}#{request.pr_number}"
        outcome = await self._held(
            label, lambda: self._review(**kwargs), request=request
        )
        if request.request_id in self._cut_off:
            self._cut_off.discard(request.request_id)
            store.release(
                request.request_id,
                state="received",
                detail="cut off by a daemon restart; it runs again",
                owner=self.owner,
                refund_attempt=True,
            )
            return
        record_outcome(
            store,
            self.cfg,
            request,
            outcome,
            started=started,
            finished=self._stamp(),
            owner=self.owner,
        )

    async def _held(
        self,
        label: str,
        call: Callable[[], T],
        *,
        request: ReviewRequest | None = None,
    ) -> T:
        """Run ``call`` in a thread inside ``restart.in_flight(label)`` (a
        review, renewing ``request``'s lease, or a GitHub post). Once a
        restart has waited ``drain_minutes`` it stops holding it; a review
        then has its model processes ended and is requeued."""

        loop = self._bind()
        future = in_daemon_thread(loop, call)
        renew_every = self._lease.total_seconds() / 3
        try:
            with contextlib.ExitStack() as hold:
                # 077 F8: a config or self-update restart waits up to
                # drain_minutes for it (past self_update.max_wait_minutes);
                # the margin lets the drain below cut it first.
                hold.enter_context(
                    restart.in_flight(
                        label,
                        min_wait_s=self.cfg.drain_minutes * 60 + DRAIN_MARGIN_S,
                    )
                )
                renewed = monotonic()
                while True:
                    done, _ = await asyncio.wait({future}, timeout=self._poll_s)
                    if done:
                        return future.result()
                    now = monotonic()
                    if request is not None and now - renewed >= renew_every:
                        self.store.renew_lease(
                            request.request_id, self.owner, lease=self._lease
                        )
                        renewed = now
                    if self._drain_spent():
                        hold.close()
                        if request is not None:
                            self._cut_off.add(request.request_id)
                            if not self._models_cut:
                                self._models_cut = True
                                await self.kill_models()
        finally:
            future.cancel()  # cut off (a stop): its late result is dropped

    # -- the outbox ---------------------------------------------------------------

    async def drain_effects(self) -> int:
        self._bind()

        async def run_post(
            label: str, call: Callable[[], dict[str, Any]]
        ) -> dict[str, Any]:
            self._posting += 1
            try:
                return await self._held(label, call)
            finally:
                self._posting -= 1

        def may_post() -> bool:
            # 077 F9: no new post once a restart is pending or stop() began
            return not self._stopping and not self._draining()

        async with self._outbox_lock:
            return await drain_effects(
                self.store,
                self.poster,
                self.slack,
                run_post=run_post,
                may_post=may_post,
            )


# -- in the daemon ------------------------------------------------------------------


def start_failed_text(error: BaseException) -> str:
    """The Home notice for a reviewer whose ``start`` raised: a refusal
    says why; anything else is named by type only (no payloads)."""

    if isinstance(error, ServiceRefused):
        return f"{OFF}: {error}."
    if isinstance(error, SlackError):  # "method: code", never a token
        return f"{OFF}: Slack refused the bot token ({error})."
    return f"{OFF}: it did not start ({type(error).__name__})."


def from_config(
    core: Core,
    config: Config,
    *,
    restarter: restart.Restarter | None = None,
) -> tuple[PrReviewService | None, str | None]:
    """The service ``app.py`` starts, or None with the one Home notice to
    send. Off (no notice) without ``pr-review.yaml`` or with ``enabled:
    false``. Fails closed, with a notice, on a bad file, a missing Slack
    token or no gh login: the daemon starts either way."""

    config_dir = config.config_dir
    if config_dir is None:
        return None, None
    try:
        cfg = load_pr_review_config(config_dir)
    except PrReviewConfigError as error:
        return None, f"{OFF}: {error}"
    if cfg is None or not cfg.enabled:
        return None, None
    if not cfg.slack.channels or not cfg.slack.requesters:
        return None, (
            f"{OFF}: pr-review.yaml must list slack.channels and slack.requesters."
        )
    try:
        app_token = resolve_secret(cfg.slack.app_token)
        bot_token = resolve_secret(cfg.slack.bot_token)
    except SecretMissing as error:
        return None, (
            f"{OFF}: a Slack token is unavailable ({error.ref_text}). "
            "`switchboard doctor` names the fix."
        )
    if not configure_gh(config):
        return None, f"{OFF}: gh_config_dir is not set, so reviews cannot post."
    holder: dict[str, PrReviewService] = {}

    async def on_mention(event: SlackEvent) -> None:
        await holder["service"].submit(event)

    slack = SlackChannel(app_token, bot_token, on_mention)
    service = PrReviewService(core, config, cfg, slack, restarter=restarter)
    holder["service"] = service
    return service, None
