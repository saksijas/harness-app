"""workspace Task 2, E2E `transcript-stream` and `legacy-run` (spec
2026-10-28-workspace-ui §6) on the real daemon: the per-run stream and the
paged transcript of a manual run, and an old run served from its events.
Artifacts: `artifacts/workspace-transcript-stream.e2e.json`,
`artifacts/workspace-legacy-run.e2e.json`.

Failure modes, written before the code (AGENTS.md):
1. A reconnect with Last-Event-ID loses or repeats a row, or replays from
   the start.
2. A cursor too far behind replays everything instead of a `reset`.
3. A turn's end sends no `state` frame; an unchanged state sends one again.
4. A 17th stream is accepted (the run streams' own cap is 16), or the cap
   takes a slot from the global event stream.
5. The page and the stream disagree on a row (another shape, another seq).
6. An old run with only `run.message` / `run.tool` events is served empty,
   or not marked `legacy`; its operator lines lose their source.
"""

import json

from switchboard.web.transcript_api import run_feed
from tests.e2e.m4_harness import H
from tests.e2e.ws_harness import WSWorld, page, run_stream


def _rows(frames: list[dict]) -> list[dict]:
    return [f for f in frames if "id" in f and "event" not in f]


def _states(frames: list[dict]) -> list[dict]:
    return [json.loads(f["data"]) for f in frames if f.get("event") == "state"]


def test_transcript_stream(tmp_path, monkeypatch):
    w = WSWorld(tmp_path, monkeypatch)
    w.start()
    try:
        run = w.manual_run("Stream a transcript")
        rid, fake = run["id"], w.fake_of(run)
        for text in ("one", "two", "three"):
            w.call(fake.say, rid, text)
        listed = page(w, rid)["entries"]
        # 1, 5: resume after seq 1
        resumed = run_stream(w, rid, "1")
        streamed = [json.loads(f["data"]) for f in _rows(resumed)]
        assert [f["id"] for f in _rows(resumed)] == ["2", "3"]
        assert streamed == listed[1:]
        assert not [f for f in resumed if f.get("event") == "reset"]
        # 2: too far behind
        streams = w.app.state.transcript_streams
        backlog, streams.max_backlog = streams.max_backlog, 2
        try:
            behind = run_stream(w, rid, "0")
        finally:
            streams.max_backlog = backlog
        resets = [f for f in behind if f.get("event") == "reset"]
        assert resets == [{"id": "3", "event": "reset", "data": '{"id": 3}'}]
        assert _rows(behind) == []
        # 3: a turn's end changes the state
        before = _states(run_stream(w, rid, "3"))
        w.call(fake.callbacks.turn_finished, rid, "done")
        w.settle()
        after = _states(run_stream(w, rid, "3"))
        # 4: sixteen open run streams; the seventeenth is refused, the
        # dashboard's own stream is not
        held = [streams.stream(0, run_feed(w.core, rid)) for _ in range(16)]
        for stream in held:
            w.call(anext, stream)
        try:
            refused = w.api("GET", f"/api/runs/{rid}/transcript/stream")
            live = w.app.state.streams
            lifetime, live.lifetime = live.lifetime, 0.0
            try:
                dashboard = w.client.get("/api/events/stream", headers=H)
            finally:
                live.lifetime = lifetime
        finally:
            for stream in held:
                w.call(stream.aclose)
        assert refused.status_code == 503
        assert dashboard.status_code == 200
        assert streams.active == 0
    finally:
        w.stop()

    w.record(
        "1 a reconnect resumes after its seq",
        page=[{"seq": e["seq"], "kind": e["kind"], "body": e["body"]} for e in listed],
        streamed_ids=[f["id"] for f in _rows(resumed)],
        same_as_page=streamed == listed[1:],
    )
    w.record("2 too far behind resets", frames=resets, rows=len(_rows(behind)))
    w.record(
        "3 a turn's end is a state frame",
        before=[s["status"] for s in before],
        after=[s["status"] for s in after],
    )
    w.record(
        "4 the run streams have their own cap",
        seventeenth=refused.status_code,
        retry_after=refused.headers.get("retry-after"),
        dashboard_stream=dashboard.status_code,
    )
    assert [s["status"] for s in before] == ["running"]
    assert [s["status"] for s in after] == ["idle"]
    w.write_artifact("workspace-transcript-stream")


def test_legacy_run(tmp_path, monkeypatch):
    w = WSWorld(tmp_path, monkeypatch)
    w.start()
    try:
        run = w.manual_run("An old run")
        rid = run["id"]

        def history() -> None:
            # what a run from before migration 28 has: events, no transcript
            core = w.core
            core.record_run_message(rid, "Looking at the tests.")
            core.record_run_tool(rid, "Bash", "uv run pytest -q", "tu1")
            core.record_event(
                "run", rid, "run.runtime.tool_result", tool_id="tu1", is_error=True
            )
            core.record_run_message(rid, "[operator] what failed?")

        w.call(history)
        got = page(w, rid)
        stored = w.transcript_rows(rid)
    finally:
        w.stop()
    entries = [
        {k: e[k] for k in ("kind", "source", "tool", "tool_id", "is_error", "body")}
        for e in got["entries"]
    ]
    assert got["legacy"] is True and stored == []
    assert entries == [
        {"kind": "assistant", "source": None, "tool": None, "tool_id": None,
         "is_error": None, "body": "Looking at the tests."},
        {"kind": "tool_use", "source": None, "tool": "Bash", "tool_id": "tu1",
         "is_error": None, "body": "uv run pytest -q"},
        {"kind": "tool_result", "source": None, "tool": None, "tool_id": "tu1",
         "is_error": True, "body": ""},
        {"kind": "user", "source": "operator", "tool": None, "tool_id": None,
         "is_error": None, "body": "what failed?"},
    ]  # fmt: skip
    w.record("1 an old run is served from its events", legacy=True, entries=entries)
    w.write_artifact("workspace-legacy-run")
