"""The live event stream (server-sent events).

Failure modes pinned here:
1. A reconnect (Last-Event-ID) loses or repeats events, or the header is
   ignored in favour of a stale ?after=.
2. A phone that was asleep all night reconnects with an old cursor and the
   stream replays thousands of tool calls (the client should refetch).
3. A cursor from before a database reset (larger than the last id) waits
   forever for ids that will never come.
4. No heartbeats: proxies drop a quiet stream, and a vanished client keeps
   its slot until the next event.
5. Streams never end: unbounded open connections, and a restart hangs until
   systemd kills the daemon (uvicorn waits for open responses).
6. More concurrent streams than the cap are accepted (including requests
   that pass the check before an earlier one has started streaming); a
   closed, abruptly reset or never-sent stream keeps its slot.
7. The stream is reachable without the Tailscale header (no sign-in: user
   decision, the same locks as the rest of the API).
8. The stream reads SQLite from a worker thread (a sync route or a sync
   iterator runs in the thread pool, concurrently with event-loop
   transactions on the shared connection).
9. A client that stays connected but stops reading (a suspended phone, zero
   TCP window) parks the server's send forever: the generator never resumes
   to check its lifetime, no disconnect is seen, the slot is never freed.
10. A cross-site page holds slots with `fetch(url, {mode: "no-cors"})`: the
    CSRF check skips GET, and the Tailscale header comes along.
"""

import asyncio
import contextlib
import json
import socket
import struct
import threading
import time
from collections.abc import Iterator

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from switchboard.app import build
from switchboard.core import capacity
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web.api import api_router
from switchboard.web.serve import stop_streams_first
from switchboard.web.stream import EventStreams

H = {"Tailscale-User-Login": "me@example.com"}


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def core(tmp_path) -> Core:
    return Core(connect(tmp_path / "db.sqlite"))


def frames(chunks: list[str]) -> list[dict[str, str]]:
    """Parse SSE frames: {"id", "event", "data", "comment"} per frame."""
    parsed = []
    for chunk in "".join(chunks).split("\n\n"):
        if not chunk:
            continue
        frame: dict[str, str] = {}
        for line in chunk.split("\n"):
            if line.startswith(":"):
                frame["comment"] = line[1:].strip()
            else:
                key, _, value = line.partition(": ")
                frame[key] = value
        parsed.append(frame)
    return parsed


async def collect(streams: EventStreams, after, *, polls: int, between=None, feed=None):
    """Run a stream for `polls` sleeps; `between(i)` runs at each sleep.
    workspace Task 2: `feed` (None: the events feed)."""
    chunks: list[str] = []
    count = 0

    async def fake_sleep(_seconds: float) -> None:
        nonlocal count
        count += 1
        if between is not None:
            between(count)
        if count >= polls:
            streams.stop()

    streams._sleep = fake_sleep
    async for chunk in streams.stream(after, feed):
        chunks.append(chunk)
    return frames(chunks)


async def test_without_a_cursor_the_client_is_told_to_reset(core):
    core.record_event("queue", "queue", "queue.reordered", order=[])
    streams = EventStreams(core)
    got = await collect(
        streams, None, polls=2,
        between=lambda i: core.record_event("task", "t_1", "task.queued"),
    )  # fmt: skip
    assert got[0] == {"retry": "3000"}
    assert got[1] == {"id": "1", "event": "reset", "data": '{"id": 1}'}
    assert [json.loads(f["data"])["kind"] for f in got[2:]] == ["task.queued"]
    assert got[2]["id"] == "2"
    assert streams.active == 0


async def test_resume_after_a_cursor_in_order(core):
    for i in range(5):
        core.record_event("run", "r_1", "run.message", text=f"m{i}")
    streams = EventStreams(core, batch=2)
    got = await collect(streams, 2, polls=1)
    assert [f["id"] for f in got[1:]] == ["3", "4", "5"]
    assert json.loads(got[1]["data"]) == {
        "id": 3, "at": json.loads(got[1]["data"])["at"], "subject_type": "run",
        "subject_id": "r_1", "kind": "run.message", "data": {"text": "m2"},
        # repolish Task 8: live frames carry the step the paged activity has
        "step": {"kind": "narration", "icon": "say", "text": "m2", "group": None,
                 "resets_at": None},
        # end repolish Task 8
    }  # fmt: skip


@pytest.mark.parametrize("after", [10, 0])
async def test_a_cursor_from_another_database_or_too_old_resets(core, after):
    for _ in range(4):
        core.record_event("run", "r_1", "run.tool", tool="Bash", summary="ls")
    streams = EventStreams(core, max_backlog=3)
    got = await collect(streams, after, polls=1)
    assert got[1] == {"id": "4", "event": "reset", "data": '{"id": 4}'}
    assert len(got) == 2


async def test_heartbeats_and_lifetime(core):
    clock = Clock()
    streams = EventStreams(core, heartbeat_interval=15, lifetime=60, monotonic=clock)

    async def tick(_seconds: float) -> None:
        clock.t += 10

    streams._sleep = tick
    chunks = [c async for c in streams.stream(core.last_event_id())]
    got = frames(chunks)
    assert [f.get("comment") for f in got[1:]] == ["ping", "ping", "ping"]
    assert clock.t == 60 and streams.active == 0


async def test_a_closed_consumer_frees_its_slot(core):
    streams = EventStreams(core, max_streams=1)
    stream = streams.stream(None)
    await anext(stream)
    assert streams.full()
    await stream.aclose()
    assert streams.active == 0 and not streams.full()


def test_cursor_prefers_the_header_and_rejects_garbage():
    assert EventStreams.cursor("7", 3) == 7
    assert EventStreams.cursor(None, 3) == 3
    assert EventStreams.cursor("abc", 3) is None
    assert EventStreams.cursor("-1", None) is None
    assert EventStreams.cursor(None, None) is None


@pytest.fixture
def api(tmp_path, config, core):
    capacity.sync_accounts(core, config.accounts)
    manager = RunManager(core, config, {"claude": FakeRuntime()})
    streams = EventStreams(core, poll_interval=0.01, lifetime=0.05, max_streams=1)
    app = FastAPI()
    app.include_router(api_router(manager, streams=streams), prefix="/api")
    return TestClient(app), streams


def test_route_streams_with_headers_and_resumes(api, core):
    client, streams = api
    for i in range(3):
        core.record_event("run", "r_1", "run.message", text=f"m{i}")
    r = client.get("/api/events/stream", headers={**H, "Last-Event-ID": "1"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["cache-control"] == "no-cache"
    assert r.headers["x-accel-buffering"] == "no"
    assert [f.get("id") for f in frames([r.text])[1:]] == ["2", "3"]
    by_query = client.get("/api/events/stream?after=2", headers=H)
    assert [f.get("id") for f in frames([by_query.text])[1:]] == ["3"]
    assert client.get("/api/events/stream").status_code == 403
    assert streams.active == 0
    streams.active = 1  # another stream holds the only slot
    full = client.get("/api/events/stream", headers=H)
    assert full.status_code == 503 and full.headers["retry-after"] == "5"


def test_the_stream_reads_the_database_on_the_event_loop(api, core):
    client, _ = api
    core.record_event("task", "t_1", "task.queued")
    reads: list[str] = []

    def on_loop(fn):
        def wrapper(*args, **kwargs):
            asyncio.get_running_loop()  # raises in a thread-pool worker
            reads.append(fn.__name__)
            return fn(*args, **kwargs)

        return wrapper

    core.events_after = on_loop(core.events_after)
    core.last_event_id = on_loop(core.last_event_id)
    r = client.get("/api/events/stream", headers={**H, "Last-Event-ID": "0"})
    assert r.status_code == 200
    assert {"events_after", "last_event_id"} <= set(reads)


def _endpoint(app: FastAPI):
    return next(
        r.endpoint for r in app.routes if getattr(r, "path", "") == "/api/events/stream"
    )


async def test_the_slot_is_taken_before_the_response_is_sent(config, core):
    # Two requests that both pass the check before either starts streaming
    # must not both get a stream; a response that is never delivered (the
    # client is gone before the headers) gives its slot back.
    capacity.sync_accounts(core, config.accounts)
    manager = RunManager(core, config, {"claude": FakeRuntime()})
    streams = EventStreams(core, max_streams=1)
    app = FastAPI()
    app.include_router(api_router(manager, streams=streams), prefix="/api")
    endpoint = _endpoint(app)
    response = await endpoint(after=None, last_event_id=None)
    assert streams.active == 1
    with pytest.raises(HTTPException) as refused:
        await endpoint(after=None, last_event_id=None)
    assert refused.value.status_code == 503

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_message):
        raise OSError("client went away")

    scope = {"type": "http", "asgi": {"spec_version": "2.4"}}
    with pytest.raises(Exception):  # noqa: B017 - starlette wraps the OSError
        await response(scope, receive, send)
    assert streams.active == 0


def test_lifespan_end_stops_the_streams(config):
    app, manager = build(config, runtimes={"claude": FakeRuntime()}, environ={})
    with TestClient(app):
        assert app.state.streams.stopping is False
    assert app.state.streams.stopping is True
    manager.core.conn.close()


@contextlib.contextmanager
def serving(
    app, *, graceful: int
) -> Iterator[tuple[uvicorn.Server, int, threading.Thread]]:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=graceful)
    )
    stop_streams_first(server, app)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]})
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        assert server.started
        yield server, port, thread
    finally:
        server.should_exit = True
        thread.join(15)
        sock.close()
    assert not thread.is_alive()


def test_a_restart_is_not_held_up_by_an_open_stream(config):
    app, manager = build(config, runtimes={"claude": FakeRuntime()}, environ={})
    received = threading.Event()
    try:
        with serving(app, graceful=30) as (server, port, thread):

            def listen() -> None:
                url = f"http://127.0.0.1:{port}/api/events/stream"
                try:
                    with httpx.stream("GET", url, headers=H, timeout=30) as r:
                        for _ in r.iter_text():
                            received.set()
                except httpx.HTTPError:
                    pass

            listener = threading.Thread(target=listen)
            listener.start()
            assert received.wait(10)
            began = time.monotonic()
            server.should_exit = True
            thread.join(15)
            stopped_after = time.monotonic() - began
        assert stopped_after < 5  # not the 30 s graceful timeout
        assert app.state.streams.stopping is True  # the lifespan ran too
        listener.join(5)
        assert not listener.is_alive()
    finally:
        manager.core.conn.close()


def open_raw_stream(port: int) -> socket.socket:
    """A stream on a plain socket, read until the first frame arrives."""
    conn = socket.create_connection(("127.0.0.1", port), timeout=10)
    conn.sendall(
        b"GET /api/events/stream HTTP/1.1\r\nHost: sb\r\n"
        b"Tailscale-User-Login: me@example.com\r\n\r\n"
    )
    buffer = b""
    while b"retry: 3000" not in buffer:
        chunk = conn.recv(4096)
        assert chunk, buffer
        buffer += chunk
    assert buffer.startswith(b"HTTP/1.1 200"), buffer
    return conn


def reset(conn: socket.socket) -> None:
    """Abrupt disconnect: RST instead of FIN (a phone dropping off Wi-Fi)."""
    conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    conn.close()


def wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def test_the_ninth_stream_is_refused_and_a_dropped_client_frees_its_slot(config):
    app, manager = build(config, runtimes={"claude": FakeRuntime()}, environ={})
    streams = app.state.streams
    conns: list[socket.socket] = []
    try:
        with serving(app, graceful=30) as (_server, port, _thread):
            conns = [open_raw_stream(port) for _ in range(8)]
            assert streams.active == 8
            url = f"http://127.0.0.1:{port}/api/events/stream"
            ninth = httpx.get(url, headers=H, timeout=10)
            assert ninth.status_code == 503
            assert ninth.headers["retry-after"] == "5"

            reset(conns.pop())
            assert wait_for(lambda: streams.active == 7)
            conns.append(open_raw_stream(port))  # the freed slot is usable
            assert streams.active == 8

            conns.pop().close()  # an orderly close frees its slot as well
            assert wait_for(lambda: streams.active == 7)
        assert streams.active == 0  # shutdown ended every stream
    finally:
        for conn in conns:
            conn.close()
        manager.core.conn.close()


def test_a_cross_site_page_cannot_open_a_stream(api):
    client, streams = api
    url = "/api/events/stream"
    cross = client.get(url, headers={**H, "Sec-Fetch-Site": "cross-site"})
    assert cross.status_code == 403
    other = client.get(url, headers={**H, "Origin": "https://evil.example"})
    assert other.status_code == 403
    assert streams.active == 0
    same = client.get(url, headers={**H, "Sec-Fetch-Site": "same-origin"})
    assert same.status_code == 200
    by_host = client.get(url, headers={**H, "Origin": "http://testserver"})
    assert by_host.status_code == 200


def test_a_client_that_stops_reading_loses_its_slot(config):
    # The stream sends a few MB to a socket whose owner never reads: the
    # server's send blocks on flow control and only the response deadline
    # (lifetime + send_grace) frees the slot.
    app, manager = build(config, runtimes={"claude": FakeRuntime()}, environ={})
    core = manager.core
    streams = app.state.streams
    streams.poll_interval, streams.lifetime, streams.send_grace = 0.01, 0.3, 0.5
    for i in range(200):
        core.record_event("run", "r_1", "run.message", text=f"{i}" + "x" * 20000)
    conn = socket.socket()
    conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    try:
        with serving(app, graceful=2) as (_server, port, _thread):
            conn.connect(("127.0.0.1", port))
            conn.sendall(
                b"GET /api/events/stream HTTP/1.1\r\nHost: sb\r\n"
                b"Tailscale-User-Login: me@example.com\r\nLast-Event-ID: 0\r\n\r\n"
            )
            assert wait_for(lambda: streams.active == 1)
            began = time.monotonic()
            assert wait_for(lambda: streams.active == 0, timeout=5)
            assert time.monotonic() - began < 5
    finally:
        conn.close()
        core.conn.close()
