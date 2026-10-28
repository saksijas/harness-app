"""Server-sent events: the live feed of `events` rows for the dashboard.

Each connection polls Core on the event loop (no threads) every
`poll_interval` seconds: one indexed `SELECT ... WHERE id > ?` per stream,
which is cheap for SQLite and catches every writer, including rows written
outside RunManager (capacity), without a notification hook in Core. Reads
only, never inside a transaction, and nothing is awaited between a read and
its result. With at most `max_streams` streams this is a handful of queries
per second.

Protocol:
- `retry: 3000` first, so EventSource reconnects after 3 s.
- Pair Task 3: then `event: hello` with `{"stream_id": "<id>"}` when the
  daemon tracks presence: the page reports what it looks at with
  `POST /api/focus` under that id; the stream's end drops its focus, and the
  tasks nobody looks at any more go to `on_blur` (Telegram sends what it
  held for them).
- Each row is a default ("message") event with `id: <events.id>` and the
  row as JSON; EventSource resends the last id as Last-Event-ID on
  reconnect, and the stream resumes after it.
- `event: reset` (with the current last id) when the client has no cursor,
  an invalid one, or one too far behind (more than `max_backlog` rows): the
  client refetches its views instead of replaying a night of tool calls.
- `: ping` comments as heartbeats, so proxies keep the connection and a
  vanished client is noticed when a write fails.
- A stream ends after `lifetime` seconds (the browser reconnects) and as soon
  as the server shuts down (`stop()`).

workspace Task 2: the rows come from a `Feed` (a `fetch(after, batch)` and
`last()` pair over ids that only grow), so one class serves the global
`events` stream (the default feed) and each run's transcript stream (seq
ids, web/transcript_api.py), each instance its own pool of slots. A feed
with `state` also sends `event: state` frames (no id): first after the
opening frames, then whenever its value changes.
"""

import asyncio
import json
import logging  # Pair Task 3
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import asdict, dataclass  # workspace Task 2: dataclass
from typing import Any

from starlette.responses import StreamingResponse

from switchboard.attention_store import Presence  # Pair Task 3
from switchboard.core.service import Core
from switchboard.core.store import new_id  # Pair Task 3
from switchboard.steps import step_dict  # repolish Task 8

log = logging.getLogger(__name__)  # Pair Task 3

SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


# workspace Task 2
@dataclass(frozen=True)
class Feed:
    """Where a stream's rows come from. `fetch(after, batch)`: at most
    `batch` (id, JSON data) pairs with ids above `after`, in id order;
    `last()`: the newest id (0 with none); `state()`: a JSON value whose
    change is worth a frame, or None for a feed without one. Each is a
    short read on the event loop."""

    fetch: Callable[[int, int], list[tuple[int, str]]]
    last: Callable[[], int]
    state: Callable[[], str] | None = None


def events_feed(core: Core) -> Feed:
    """Every `events` row, with the step the paged activity has."""

    def fetch(after: int, batch: int) -> list[tuple[int, str]]:
        # repolish Task 8: the same step as the paged activity
        return [
            (
                event.id,
                json.dumps({**asdict(event), "step": step_dict(event)}, sort_keys=True),
            )
            for event in core.events_after(after, batch)
        ]

    return Feed(fetch=fetch, last=core.last_event_id)


# end workspace Task 2


class EventStreams:
    def __init__(
        self,
        core: Core,
        *,
        max_streams: int = 8,
        poll_interval: float = 0.5,
        heartbeat_interval: float = 15.0,
        lifetime: float = 900.0,
        batch: int = 200,
        max_backlog: int = 1000,
        send_grace: float = 30.0,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        # Pair Task 3: the daemon's Presence and what to do with the tasks a
        # closed stream stopped looking at (None: no hello, no presence)
        presence: Presence | None = None,
        on_blur: Callable[[list[str]], None] | None = None,
    ) -> None:
        self.presence = presence
        self.on_blur = on_blur
        # end Pair Task 3
        self.core = core
        self.max_streams = max_streams
        self.poll_interval = poll_interval
        self.heartbeat_interval = heartbeat_interval
        self.lifetime = lifetime
        self.batch = batch
        self.max_backlog = max_backlog
        self.send_grace = send_grace
        self._monotonic = monotonic
        self._sleep = sleep
        self.active = 0
        self.stopping = False

    def full(self) -> bool:
        return self.active >= self.max_streams

    def stop(self) -> None:
        """End every stream at its next poll (server shutdown).

        Permanent: there is no restart; streams opened afterwards end right
        after their first frames. Only the lifespan's end calls it."""
        self.stopping = True

    @staticmethod
    def cursor(last_event_id: str | None, after: int | None) -> int | None:
        """Where to resume: the Last-Event-ID header wins over ?after=."""
        raw = last_event_id if last_event_id is not None else after
        try:
            value = int(raw) if raw is not None else None
        except (TypeError, ValueError):
            return None
        return value if value is not None and value >= 0 else None

    async def stream(
        self, after: int | None, feed: Feed | None = None
    ) -> AsyncIterator[str]:
        """The slot is taken on the first `anext` (before the first yield) and
        given back when the generator finishes, fails or is closed. `feed`:
        the events feed when None (workspace Task 2)."""
        feed = feed if feed is not None else events_feed(self.core)
        self.active += 1
        stream_id: str | None = None  # Pair Task 3
        try:
            yield "retry: 3000\n\n"
            # Pair Task 3
            if self.presence is not None:
                stream_id = new_id("st")
                self.presence.focus(stream_id, None)
                hello = json.dumps({"stream_id": stream_id})
                yield f"event: hello\ndata: {hello}\n\n"
            # end Pair Task 3
            last = feed.last()
            if after is None or after > last or last - after > self.max_backlog:
                after = last
                yield f"id: {last}\nevent: reset\ndata: {json.dumps({'id': last})}\n\n"
            started = quiet_since = self._monotonic()
            sent_state: str | None = None  # workspace Task 2
            while not self.stopping:
                # workspace Task 2: a state frame first, then on each change
                if feed.state is not None and (state := feed.state()) != sent_state:
                    sent_state = state
                    yield f"event: state\ndata: {state}\n\n"
                events = feed.fetch(after, self.batch)
                for event_id, data in events:
                    after = event_id
                    yield f"id: {event_id}\ndata: {data}\n\n"
                # end workspace Task 2
                now = self._monotonic()
                if events:
                    quiet_since = now
                elif now - quiet_since >= self.heartbeat_interval:
                    quiet_since = now
                    yield ": ping\n\n"
                if now - started >= self.lifetime:
                    return
                if len(events) < self.batch:
                    await self._sleep(self.poll_interval)
        finally:
            self.active -= 1
            # Pair Task 3
            if stream_id is not None and self.presence is not None:
                lost = self.presence.drop(stream_id)
                if lost and self.on_blur is not None:
                    try:
                        self.on_blur(lost)
                    except Exception:
                        log.exception("releasing held Telegram texts failed")
            # end Pair Task 3

    async def open(
        self,
        after: int | None,
        feed: Feed | None = None,  # workspace Task 2
    ) -> "EventStreamResponse | None":
        """A response holding a slot, or None when every slot is taken.

        The check and the slot are taken in one event-loop step (nothing is
        awaited in between; the generator runs to its first yield without
        awaiting), so two requests cannot both pass the check before either
        starts streaming.
        """
        if self.full():
            return None
        body = self.stream(after, feed)
        first = await anext(body)
        return EventStreamResponse(
            body, first, deadline=self.lifetime + self.send_grace
        )


class EventStreamResponse(StreamingResponse):
    """A text/event-stream response that always closes its stream generator.

    Closing it gives the slot back even when the response is never streamed
    (the client went away before the headers were sent). `deadline` bounds
    the whole response: a client that stays connected but stops reading
    parks the send on flow control, the generator never resumes to check
    its lifetime, and no disconnect arrives; the deadline frees the slot.
    """

    def __init__(
        self, body: AsyncIterator[str], first: str, *, deadline: float
    ) -> None:
        self._body = body
        self._deadline = deadline

        async def chained() -> AsyncIterator[str]:
            yield first
            async for chunk in body:
                yield chunk

        super().__init__(chained(), media_type="text/event-stream", headers=SSE_HEADERS)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            async with asyncio.timeout(self._deadline):
                await super().__call__(scope, receive, send)
        except TimeoutError:
            pass  # the server closes the connection: the response is incomplete
        finally:
            await self._body.aclose()  # type: ignore[attr-defined]
