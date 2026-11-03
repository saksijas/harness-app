"""047: the jam end-to-end harness.

`JamWorld` is the M4 world (the real daemon in-process, a throwaway state
dir and config, a bare "GitHub" remote and the fake gh) plus what the jam
scenarios need:

- `jam(title=None, repo="app")`: `POST /api/jams`, the new jam's id;
- `say(jam_id, text)`: the operator's message, `POST .../messages`;
- `run(jam_id)`: the jam's current run (the API's `run_id`), waited for;
- `reply(jam_id, text)`: the jam agent says `text` and ends its turn, as the
  Claude runtime reports it (`message`, then `turn_finished` with the text);
- `started(jam_id)`: every (spec, prompt) the fake runtime was started with
  for the jam's runs, oldest first.

Ways this harness could make a scenario lie, written down before the code:
1. `run` returns a run of another task, or an old run after a new one
   started;
2. `reply` ends a turn on a run that is not the jam's current one;
3. `started` reads specs of other tasks' runs.
"""

from typing import Any

from tests.e2e.m4_harness import World


class JamWorld(World):
    def jam(self, title: str | None = None, repo: str = "app") -> str:
        body: dict[str, Any] = {"repo": repo}
        if title is not None:
            body["title"] = title
        r = self.api("POST", "/api/jams", json=body)
        assert r.status_code == 201, r.text
        return str(r.json()["jam_id"])

    def detail(self, jam_id: str) -> dict:
        r = self.api("GET", f"/api/jams/{jam_id}")
        assert r.status_code == 200, r.text
        return r.json()

    def say(self, jam_id: str, text: str) -> Any:
        return self.api("POST", f"/api/jams/{jam_id}/messages", json={"text": text})

    def task_of(self, jam_id: str) -> str:
        return str(self.detail(jam_id)["jam"]["task_id"])

    def runs(self, jam_id: str) -> list[Any]:
        task = self.task_of(jam_id)
        return list(reversed(self.call(self.core.list_runs, task_id=task)))

    def run(self, jam_id: str, n: int = 1) -> Any:
        """The jam's current run, once it has at least `n` runs."""
        self.wait(lambda: len(self.runs(jam_id)) >= n, f"run {n} of the jam")
        run_id = self.detail(jam_id)["run_id"]
        return self.call(self.core.get_run, run_id)

    def reply(self, jam_id: str, text: str) -> None:
        run = self.run(jam_id)
        rt = self.fake(run.runtime)
        self.call(rt.say, run.id, text)
        self.call(self.manager.turn_finished, run.id, text)
        self.wait(
            lambda: self.call(self.core.get_run, run.id).status == "idle",
            "the jam run's idle",
        )

    def started(self, jam_id: str) -> list[tuple[Any, str]]:
        ids = {r.id for r in self.runs(jam_id)}
        return [(s, p) for s, p in self.fake("claude").started if s.run_id in ids]

    def resumed(self, jam_id: str) -> list[tuple[Any, str]]:
        ids = {r.id for r in self.runs(jam_id)}
        return [(s, p) for s, p in self.fake("claude").resumed if s.run_id in ids]

    def opened(self, run_id: str) -> tuple[str, Any, str]:
        """("start" or "resume", spec, prompt) of the run's session."""
        rt = self.fake("claude")
        for how, rows in (("start", rt.started), ("resume", rt.resumed)):
            for spec, text in rows:
                if spec.run_id == run_id:
                    return how, spec, text
        raise AssertionError(f"run {run_id} opened no session")

    def system_lines(self, run_id: str) -> list[str]:
        from switchboard.core import transcript

        rows = self.call(transcript.entries, self.core, run_id)
        return [r["body"] for r in rows if r["kind"] == "system"]
