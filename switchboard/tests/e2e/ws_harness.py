"""The workspace E2E world (spec 2026-10-28-workspace-ui §6; workspace Task
1 starts it): M4RWorld (the real daemon, FakeRuntime agents driven by the
test, the scripted clock) plus a manual run and the run's transcript rows
as stored. Later workspace tasks append their helpers at the end, each in
its own fenced block (`# workspace Task <n>`).

Slice 1 needs a run only, not the Look world's git worktrees
(`look_server.py` `/_test/worktrees_world`): the tree and worktree slices
bring those in when they need them."""

from typing import Any

from tests.e2e.m4r_harness import M4RWorld

# workspace Task 1


class WSWorld(M4RWorld):
    """M4RWorld plus one manual run and its transcript."""

    def manual_run(self, title: str) -> dict:
        """A manual task started through POST /api/tasks; its run row."""
        body = {"title": title, "repo": "app", "start": True}
        r = self.api("POST", "/api/tasks", json=body)
        assert r.status_code == 201, r.text
        tid = r.json()["id"]
        return self.wait(
            lambda: (
                (got := self.api("GET", f"/api/tasks/{tid}").json()["runs"]) and got[0]
            ),
            f"the run of {title!r}",
        )

    def fake_of(self, run: dict) -> Any:
        return self.runtimes[run["runtime"]]

    def transcript_rows(self, run_id: str) -> list[dict]:
        """The run's `run_transcript` rows, oldest first."""
        return self.rows(
            "SELECT seq, kind, source, tool, tool_id, is_error, body, body_bytes"
            " FROM run_transcript WHERE run_id = ? ORDER BY seq",
            run_id,
        )

    def run_events(self, run_id: str) -> list[dict]:
        """The run's `events` rows: kind and the size of their data."""
        return self.rows(
            "SELECT kind, length(data_json) AS size FROM events"
            " WHERE subject_type = 'run' AND subject_id = ? ORDER BY id",
            run_id,
        )


# end workspace Task 1


# workspace Task 2


def run_stream(w: WSWorld, run_id: str, last_event_id: str | None = None) -> list:
    """One poll of GET /runs/{id}/transcript/stream (the run streams' lifetime
    set to 0, so the response ends): its frames, as dicts."""
    from tests.e2e.m4_harness import H
    from tests.test_stream import frames

    assert w.client is not None
    streams = w.app.state.transcript_streams
    lifetime, streams.lifetime = streams.lifetime, 0.0
    headers = dict(H)
    if last_event_id is not None:
        headers["Last-Event-ID"] = last_event_id
    try:
        r = w.client.get(f"/api/runs/{run_id}/transcript/stream", headers=headers)
    finally:
        streams.lifetime = lifetime
    assert r.status_code == 200, r.text
    return frames([r.text])


def page(w: WSWorld, run_id: str, query: str = "") -> dict:
    r = w.api("GET", f"/api/runs/{run_id}/transcript{query}")
    assert r.status_code == 200, r.text
    return r.json()


# end workspace Task 2


# workspace Task 3


class TreeWorld(WSWorld):
    """WSWorld with a second registered repo, `lib` (a plain local clone of
    its own seed; nothing is ever fetched or published from it)."""

    def __init__(self, tmp_path: Any, monkeypatch: Any, **kw: Any) -> None:
        import yaml

        from tests.e2e.m4_harness import commit_files, git

        super().__init__(tmp_path, monkeypatch, **kw)
        self.lib_path = tmp_path / "repos" / "lib"
        self.lib_path.mkdir(parents=True)
        git("init", "-q", "-b", "main", cwd=self.lib_path)
        commit_files(self.lib_path, {"lib.py": "x = 1\n"}, "seed lib", self.clock)
        path = self.cfg / "repos.yaml"
        data = yaml.safe_load(path.read_text())
        data["repos"].append({"alias": "lib", "path": str(self.lib_path)})
        path.write_text(yaml.safe_dump(data))

    def tree(self) -> dict:
        r = self.api("GET", "/api/workspace/tree")
        assert r.status_code == 200, r.text
        return r.json()


# end workspace Task 3
