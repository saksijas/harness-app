"""workspace Task 2: the transcript read API and its per-run stream (spec
2026-10-28-workspace-ui §3): `GET /runs/{id}/transcript`, `/{seq}/body`,
`/transcript/stream`, the legacy fallback, and `EventStreams` generalized
over a feed.

Failure modes, written before the code (AGENTS.md):
1. Paging loses or repeats rows: not newest-last, `before` not exclusive,
   `next_before` set on the last page or missing on a full one, a limit over
   200 accepted.
2. A big tool body is sent whole on the page (a 1 MiB body per row would
   make the page tens of MB), or its preview has no way to the full body; a
   preview cuts a character in half; an agent's message is previewed (text is
   never cut).
3. The body endpoint serves another run's row, or a row that does not exist.
4. An unknown run is a 200 (empty) instead of a 404.
5. An old run (no transcript rows, only events) is served empty instead of
   its events with `legacy: true`; a new run that has said nothing yet is
   called legacy; operator, orchestrator and Core lines lose their source.
6. The per-run stream does not resume after Last-Event-ID (a seq), repeats a
   row, does not reset a cursor that is too far behind or from another run,
   or streams another run's rows.
7. `state` frames are sent on every poll (noise) instead of on a change, or
   not at all when the run's status changes (a turn ends).
8. The per-run streams share the global stream's slots (one phone and two
   desktop tabs starve the dashboard), or have no cap of their own (16).
9. The generalized `EventStreams` changes the global stream's frames.
10. The stream is reachable cross-site or without the Tailscale header.
"""

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from switchboard.core import capacity, transcript
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from switchboard.web.api import api_router
from switchboard.web.stream import EventStreams, Feed
from switchboard.web.transcript_api import PREVIEW_BYTES, run_feed
from tests.test_stream import H, collect

KiB = 1024


@pytest.fixture
def core(tmp_path) -> Core:
    return Core(connect(tmp_path / "db.sqlite"))


def _run(core: Core, title: str = "t") -> str:
    task = core.create_task(title, "app")
    return core.create_run(task.id, "claude", "build", "a", "/w", "b").id


def _say(core: Core, run_id: str, text: str) -> int:
    return transcript.append(core, run_id, "assistant", transcript.text_body(text))


@pytest.fixture
def api(config, core):
    capacity.sync_accounts(core, config.accounts)
    manager = RunManager(core, config, {"claude": FakeRuntime()})
    runs = EventStreams(core, poll_interval=0.01, lifetime=0.05, max_streams=2)
    app = FastAPI()
    app.include_router(api_router(manager, transcript_streams=runs), prefix="/api")
    return TestClient(app), runs


def _page(client, run_id: str, query: str = "") -> dict:
    r = client.get(f"/api/runs/{run_id}/transcript{query}", headers=H)
    assert r.status_code == 200, r.text
    return r.json()


# --- 1: paging ---------------------------------------------------------------


def test_pages_are_newest_last_and_before_is_exclusive(api, core):
    client, _ = api
    run_id = _run(core)
    for i in range(5):
        _say(core, run_id, f"m{i}")
    last = _page(client, run_id, "?limit=2")
    assert [e["seq"] for e in last["entries"]] == [4, 5]
    assert last["next_before"] == 4 and last["legacy"] is False
    middle = _page(client, run_id, "?limit=2&before=4")
    assert [e["body"] for e in middle["entries"]] == ["m1", "m2"]
    first = _page(client, run_id, "?limit=2&before=2")
    assert [e["seq"] for e in first["entries"]] == [1]
    assert first["next_before"] is None
    whole = _page(client, run_id)
    assert [e["seq"] for e in whole["entries"]] == [1, 2, 3, 4, 5]
    assert whole["next_before"] is None


def test_a_limit_over_200_is_refused(api, core):
    client, _ = api
    r = client.get(f"/api/runs/{_run(core)}/transcript?limit=201", headers=H)
    assert r.status_code == 422


# --- 2, 3: previews and bodies ---------------------------------------------------


def test_a_big_tool_body_is_a_preview_with_its_url(api, core):
    client, _ = api
    run_id = _run(core)
    output = "é" * (40 * KiB)  # 80 KiB of two-byte characters
    transcript.append(
        core, run_id, "tool_result", transcript.tool_body(output), tool_id="t1",
        is_error=False,
    )  # fmt: skip
    message = "word " * (10 * KiB)  # 50 KB of text: never cut
    _say(core, run_id, message)
    tool, said = _page(client, run_id)["entries"]
    assert tool["preview"] is True
    assert len(tool["body"].encode()) <= PREVIEW_BYTES
    assert output.startswith(tool["body"]) and tool["body"]
    assert tool["body_bytes"] == len(output.encode())
    assert tool["body_url"] == f"/api/runs/{run_id}/transcript/1/body"
    full = client.get(tool["body_url"], headers=H)
    assert full.status_code == 200
    assert full.headers["content-type"].startswith("text/plain")
    assert full.text == output
    assert said["preview"] is False and said["body_url"] is None
    assert said["body"] == message


def test_a_small_tool_body_comes_whole(api, core):
    client, _ = api
    run_id = _run(core)
    transcript.append(
        core, run_id, "tool_use", transcript.tool_body({"command": "ls"}),
        tool="Bash", tool_id="t1",
    )  # fmt: skip
    [entry] = _page(client, run_id)["entries"]
    assert entry["preview"] is False and entry["body_url"] is None
    assert json.loads(entry["body"]) == {"command": "ls"}
    assert (entry["tool"], entry["tool_id"], entry["is_error"]) == ("Bash", "t1", None)


def test_the_body_endpoint_serves_only_its_own_runs_rows(api, core):
    client, _ = api
    one, two = _run(core, "one"), _run(core, "two")
    _say(core, one, "mine")
    assert client.get(f"/api/runs/{one}/transcript/1/body", headers=H).text == "mine"
    assert (
        client.get(f"/api/runs/{two}/transcript/1/body", headers=H).status_code == 404
    )
    assert (
        client.get(f"/api/runs/{one}/transcript/9/body", headers=H).status_code == 404
    )


# --- 4: unknown run ------------------------------------------------------------


@pytest.mark.parametrize(
    "path", ["transcript", "transcript/1/body", "transcript/stream"]
)
def test_an_unknown_run_is_404(api, path):
    client, _ = api
    assert client.get(f"/api/runs/r_nope/{path}", headers=H).status_code == 404


# --- 5: legacy -------------------------------------------------------------------


def test_an_old_run_is_served_from_its_events(api, core):
    client, _ = api
    run_id = _run(core)
    core.record_event("run", run_id, "run.step_prompt", text="Build it")
    core.record_run_message(run_id, "On it.")
    core.record_run_tool(run_id, "Bash", "uv run pytest", "tu1")
    core.record_event(
        "run", run_id, "run.runtime.tool_result", tool_id="tu1", is_error=True
    )
    core.record_run_message(run_id, "[operator] why?")
    core.record_run_message(run_id, "[orchestrator] go on")
    core.record_run_message(run_id, "[switchboard] plugin x was not loaded")
    core.record_event("run", run_id, "run.status", status="idle")  # not a row
    page = _page(client, run_id)
    assert page["legacy"] is True
    rows = [
        (e["kind"], e["source"], e["tool"], e["tool_id"], e["is_error"], e["body"])
        for e in page["entries"]
    ]
    assert rows == [
        ("user", "step", None, None, None, "Build it"),
        ("assistant", None, None, None, None, "On it."),
        ("tool_use", None, "Bash", "tu1", None, "uv run pytest"),
        ("tool_result", None, None, "tu1", True, ""),
        ("user", "operator", None, None, None, "why?"),
        ("user", "orchestrator", None, None, None, "go on"),
        ("system", None, None, None, None, "[switchboard] plugin x was not loaded"),
    ]
    seqs = [e["seq"] for e in page["entries"]]
    assert seqs == sorted(seqs)
    older = _page(client, run_id, f"?before={seqs[2]}&limit=1")
    assert [e["body"] for e in older["entries"]] == ["On it."]
    assert older["legacy"] is True


def test_a_new_run_with_nothing_yet_is_not_legacy(api, core):
    client, _ = api
    page = _page(client, _run(core))
    assert page == {"entries": [], "next_before": None, "legacy": False}


# --- 6, 7, 9: the feed and the stream ---------------------------------------------


async def test_the_run_feed_resumes_after_a_seq_and_skips_other_runs(core):
    one, two = _run(core, "one"), _run(core, "two")
    for i in range(3):
        _say(core, one, f"m{i}")
        _say(core, two, f"other{i}")
    streams = EventStreams(core, batch=2)
    got = await collect(streams, 1, polls=1, feed=run_feed(core, one))
    rows = [f for f in got if "id" in f and "event" not in f]
    assert [f["id"] for f in rows] == ["2", "3"]
    assert [json.loads(f["data"])["body"] for f in rows] == ["m1", "m2"]


@pytest.mark.parametrize("after", [None, 9, 0])
async def test_a_cursor_missing_from_another_run_or_too_old_resets(core, after):
    run_id = _run(core)
    for i in range(4):
        _say(core, run_id, f"m{i}")
    streams = EventStreams(core, max_backlog=3)
    got = await collect(streams, after, polls=1, feed=run_feed(core, run_id))
    assert {"id": "4", "event": "reset", "data": '{"id": 4}'} in got
    assert not [f for f in got if "id" in f and "event" not in f]


async def test_a_state_frame_comes_first_and_then_only_on_a_change(core):
    run_id = _run(core)
    core.set_run_status(run_id, "running")

    def between(i: int) -> None:
        if i == 2:
            core.set_run_status(run_id, "idle")  # the turn ends

    streams = EventStreams(core)
    got = await collect(
        streams, 0, polls=4, between=between, feed=run_feed(core, run_id)
    )
    states = [json.loads(f["data"]) for f in got if f.get("event") == "state"]
    assert [s["status"] for s in states] == ["running", "idle"]


async def test_a_feed_is_any_fetch_and_last_pair(core):
    rows = [(1, '{"n": 1}'), (2, '{"n": 2}'), (3, '{"n": 3}')]
    feed = Feed(
        fetch=lambda after, batch: [r for r in rows if r[0] > after][:batch],
        last=lambda: rows[-1][0],
    )
    got = await collect(EventStreams(core), 1, polls=1, feed=feed)
    assert [(f["id"], f["data"]) for f in got[1:]] == [
        ("2", '{"n": 2}'),
        ("3", '{"n": 3}'),
    ]


# --- 6, 8, 10: the route ------------------------------------------------------------


def test_the_route_streams_rows_by_seq_and_resumes(api, core):
    client, runs = api
    run_id = _run(core)
    for i in range(3):
        _say(core, run_id, f"m{i}")
    url = f"/api/runs/{run_id}/transcript/stream"
    r = client.get(url, headers={**H, "Last-Event-ID": "1"})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    got = [f for f in _frames(r.text) if "id" in f and "event" not in f]
    assert [f["id"] for f in got] == ["2", "3"]
    assert json.loads(got[0]["data"])["body"] == "m1"
    by_query = client.get(f"{url}?after=2", headers=H)
    assert [
        f["id"] for f in _frames(by_query.text) if "event" not in f and "id" in f
    ] == ["3"]
    assert runs.active == 0


def test_the_route_is_same_origin_and_signed_in(api, core):
    client, runs = api
    url = f"/api/runs/{_run(core)}/transcript/stream"
    assert client.get(url).status_code == 403
    cross = client.get(url, headers={**H, "Sec-Fetch-Site": "cross-site"})
    assert cross.status_code == 403
    assert runs.active == 0


def test_the_daemon_gives_run_streams_their_own_pool_of_16(config):
    from switchboard.app import build

    app, manager = build(config, runtimes={"claude": FakeRuntime()}, environ={})
    try:
        runs, live = app.state.transcript_streams, app.state.streams
        assert runs is not live
        assert runs.max_streams == 16 and live.max_streams == 8
        assert runs.presence is None  # no hello, no focus for a run's stream
    finally:
        manager.core.conn.close()


async def test_a_full_pool_refuses_a_run_stream_with_503(api, core):
    client, runs = api
    run_id = _run(core)
    held = [runs.stream(0, run_feed(core, run_id)) for _ in range(2)]
    for stream in held:
        await anext(stream)
    try:
        r = client.get(f"/api/runs/{run_id}/transcript/stream", headers=H)
        assert r.status_code == 503 and r.headers["retry-after"] == "5"
    finally:
        for stream in held:
            await stream.aclose()


def _frames(text: str) -> list[dict[str, str]]:
    from tests.test_stream import frames

    return frames([text])


async def test_a_restart_ends_the_run_streams_too(config):
    # failure mode 8: an open run stream holds a restart up as the global one
    # would (uvicorn waits for open responses before the lifespan ends)
    from types import SimpleNamespace

    from switchboard.web.serve import stop_streams_first

    live, runs = EventStreams(None), EventStreams(None)
    called = []

    async def original(sockets=None):
        called.append(sockets)

    server = SimpleNamespace(shutdown=original)
    app = SimpleNamespace(state=SimpleNamespace(streams=live, transcript_streams=runs))
    stop_streams_first(server, app)
    await server.shutdown(sockets=None)
    assert live.stopping and runs.stopping and called == [None]
