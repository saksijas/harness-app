"""The P5a end-to-end harness (Phase 5a, the learning loop, stage A).

`ImproveWorld` is the M4R world (the real daemon in-process, a throwaway state
dir and config) plus what the improvement helpers' scenarios need:

- `transcripts_dir`: a temporary root of synthetic `.jsonl` transcripts
  (`write_transcript`), the only place the Miner is pointed at;
- `script_model(source, answer)`: a scripted answer for the next tool-less
  model call of that source (`scout`, `miner`, `ux`); `model_calls` keeps
  (source, prompt, model) in order;
- `run_job(name)`: one improvement job (`improve_miner`, `improve_scout`,
  `improve_ux`, `improve_bucket`), synchronously;
- `findings()` / `spend_rows()`: the improve tables, for artifacts;
- asks Task 1: `planner_run` / `builder_run` (a delivery's running plan or
  build run), `ask` / `allowed` (a question raised by the run's FakeRuntime
  and answered by the operator through the API), `raise_workflow_question`
  (as an engine raiser stores one) and `rerun` (a job again, due at once).

Ways this harness could make a scenario lie, written down before the code:
1. a model call nobody scripted gets an invented answer (an empty queue must
   raise);
2. a scripted answer for one source is consumed by another source's call;
3. fixtures leak into the operator's real transcripts (the dir is under tmp).
"""

import json
from collections.abc import Sequence  # P5a Task 6
from pathlib import Path
from typing import Any

from switchboard.core.model_call import ModelResult  # P5a Task 4
from switchboard.improve.ux import Capture, UxAnswer  # P5a Task 6
from tests.e2e.legacy_wakes import LEGACY_WAKES  # 057
from tests.e2e.m4r_harness import M4RWorld


class FakeImproveModel:
    """The helpers' tool-less model boundary: per-source queues of answers."""

    def __init__(self) -> None:
        self.answers: dict[str, list[str | BaseException]] = {}
        self.calls: list[tuple[str, str, str]] = []

    def script(self, source: str, answer: str | BaseException) -> None:
        self.answers.setdefault(source, []).append(answer)

    async def ask(self, source: str, prompt: str, *, model: str) -> str:
        self.calls.append((source, prompt, model))
        queue = self.answers.get(source)
        if not queue:
            raise AssertionError(
                f"no scripted answer for source {source!r} (call "
                f"{len(self.calls)}, model {model}): script one with "
                "world.script_model(...)"
            )
        answer = queue.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


# P5a Task 6
class FakeUxJudge:
    """The UX reviewer's model boundary: answers come from the world's
    `ux` queue; `image_calls` keeps the screenshot names each call got."""

    def __init__(self, model: FakeImproveModel, alias: str | None = "claude-a") -> None:
        self.model = model
        self.alias = alias
        self.image_calls: list[list[str]] = []

    def account(self) -> str | None:
        return self.alias

    async def judge(
        self, prompt: str, *, images: Sequence[Path], model: str
    ) -> UxAnswer:
        self.image_calls.append([p.name for p in images])
        return UxAnswer(await self.model.ask("ux", prompt, model=model), 0.12)


class FakeCapturer:
    """The browser boundary: a scripted `Capture` (or `Unavailable`), with
    tiny stand-in files for the screenshots it reports."""

    def __init__(self) -> None:
        self.result: Capture | BaseException = Capture(shots=[], violations=[])
        self.calls: list[tuple[list[str], list[str]]] = []

    async def capture(
        self, routes: list[str], sizes: list[str], out_dir: Path
    ) -> Capture:
        self.calls.append((routes, sizes))
        if isinstance(self.result, BaseException):
            raise self.result
        for shot in self.result.shots:
            shot.path = out_dir / shot.path.name
            shot.path.write_bytes(b"\x89PNG fake")
        return self.result


# end P5a Task 6


# P5a Task 4
class FakeLabelClient:
    """The labelling model's boundary (`model_call.ModelClient`): answers come
    from the world's `miner` queue; `systems` keeps the system prompt of each
    call; `max_tokens` the cap each asked for."""

    def __init__(self, model: FakeImproveModel, alias: str | None = "claude-a") -> None:
        self.model = model
        self.alias = alias
        self.systems: list[str] = []
        self.max_tokens: list[int | None] = []

    def account(self) -> str | None:
        return self.alias

    async def ask(
        self, prompt: str, *, system: str, model: str, max_tokens: int | None = None
    ) -> ModelResult:
        self.systems.append(system)
        self.max_tokens.append(max_tokens)
        # asks Task 3: an asks batch takes its answer from the `asks` queue
        from switchboard.improve import label

        source = "asks" if system == label.ASKS_SYSTEM else "miner"
        # end asks Task 3
        return ModelResult(await self.model.ask(source, prompt, model=model), 0.02)


# end P5a Task 4


# 032 Task 3: the Research Scout's two boundaries
class FakeCloner:
    """The clone boundary (`study.GitCloner`): writes `files` (path -> text;
    a value starting `symlink:` plants a symlink to the rest) into the dest
    and returns `sha`, or raises `error`. `calls` keeps (url, dest)."""

    def __init__(self) -> None:
        self.files: dict[str, str] = {"README.md": "# A project\n"}
        self.sha = "a" * 40
        self.error: BaseException | None = None
        self.calls: list[tuple[str, Path]] = []

    async def clone(self, url: str, dest: Path) -> str:
        self.calls.append((url, dest))
        if self.error is not None:
            raise self.error
        for rel, text in self.files.items():
            path = dest / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            if text.startswith("symlink:"):
                path.symlink_to(text.removeprefix("symlink:"))
            else:
                path.write_text(text)
        (dest / ".git").mkdir(exist_ok=True)
        (dest / ".git" / "config").write_text("[core]\n")
        return self.sha


class FakeSearch:
    """GitHub discovery's boundary (`study.GhSearch`): query -> html urls;
    `queries` keeps what was asked."""

    def __init__(self) -> None:
        self.answers: dict[str, list[str]] = {}
        self.queries: list[str] = []

    async def __call__(self, query: str) -> list[str]:
        self.queries.append(query)
        return list(self.answers.get(query, []))


# end 032 Task 3


class ImproveWorld(M4RWorld):
    improve_enabled = True

    def __init__(self, tmp_path: Path, monkeypatch: Any, **kw: Any) -> None:
        super().__init__(tmp_path, monkeypatch, **kw)
        # 031 Task 14: Improve starts composed tasks (B replaced Deliver)
        self.edit_settings(compose={"enabled": True, **LEGACY_WAKES})
        self.transcripts_dir = tmp_path / "transcripts"
        self.transcripts_dir.mkdir()
        self.model = FakeImproveModel()
        # P5a Task 6
        self.ux_judge = FakeUxJudge(self.model)
        self.ux_capturer = FakeCapturer()
        # end P5a Task 6
        self.label_client = FakeLabelClient(self.model)  # P5a Task 4
        # 032 Task 3
        self.cloner = FakeCloner()
        self.search = FakeSearch()
        # end 032 Task 3

    def script_model(self, source: str, answer: str | BaseException) -> None:
        self.model.script(source, answer)

    @property
    def model_calls(self) -> list[tuple[str, str, str]]:
        return self.model.calls

    def write_transcript(
        self, session: str, events: list[dict[str, Any]], project: str = "proj"
    ) -> Path:
        path = self.transcripts_dir / project / f"{session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(e) + "\n" for e in events))
        return path

    # P5a Task 9
    def start(self) -> Any:
        """The daemon, with the improvement jobs on this world's fakes."""
        client = super().start()
        runner = self.app.state.jobs
        # The daemon's own tick must not run these jobs behind a scenario's
        # back: they are taken off the runner and driven by `run_job` alone.
        self.improve_job_names = {n for n in runner._jobs if n.startswith("improve_")}
        self.improve_jobs = {n: runner._jobs.pop(n) for n in self.improve_job_names}
        jobs = self.app.state.improve_jobs
        jobs.label_client = self.label_client
        jobs.ux_judge = self.ux_judge
        jobs.capturer = self.ux_capturer
        jobs.miner_roots = lambda: [self.transcripts_dir]
        jobs.study_cloner = self.cloner  # 032 Task 3
        jobs.study_search = self.search  # 032 Task 3
        return client

    def run_job(self, name: str) -> Any:
        """One registered job, now and to its end (the runner's due-ness is
        its own business; the job's own `*_every_days` check still applies)."""
        job = self.improve_jobs[name]
        return self.call(job.run, self.core, self.clock())

    # end P5a Task 9

    # P5a gate: the test thread must never touch the daemon's SQLite
    # connection itself. A transaction opened here interleaves statement by
    # statement with the loop thread's own (a stray COMMIT or ROLLBACK, a lost
    # write), which made scenarios flake under load. Everything goes through
    # `call`, so it runs on the daemon's loop like the product's own writes.
    def findings(self, state: str | None = None) -> list[dict[str, Any]]:
        from switchboard.improve import store

        return self.call(
            lambda: [dict(r) for r in store.findings(self.core.conn, state=state)]
        )

    def spend_rows(self) -> list[dict[str, Any]]:
        sql = "SELECT * FROM improve_spend ORDER BY id"
        return self.call(lambda: [dict(r) for r in self.core.conn.execute(sql)])

    def add_spend(self, source: str, usd: float, model: str = "m") -> None:
        from switchboard.improve import store

        def write() -> None:
            with self.core.tx():
                store.record_spend_tx(
                    self.core.conn,
                    source=source,
                    model=model,
                    usd=usd,
                    now=self.clock(),
                )

        self.call(write)

    def clear_spend(self) -> None:
        def write() -> None:
            with self.core.tx():
                self.core.conn.execute("DELETE FROM improve_spend")

        self.call(write)

    def in_tx(self, fn: Any) -> Any:
        """`fn(conn)` inside one transaction, on the daemon's loop."""

        def write() -> Any:
            with self.core.tx():
                return fn(self.core.conn)

        return self.call(write)

    # asks Task 1: questions raised and answered through the real paths.
    def planner_run(self, title: str) -> dict[str, Any]:
        """The Planner's manual run, started from the dashboard: its run row.
        031 Task 14: a delivery's plan run before."""
        return self._manual_run(title, "plan")

    def builder_run(self, title: str) -> dict[str, Any]:
        """The Builder's manual run, started from the dashboard: its run
        row. 031 Task 14: a delivery's build run before."""
        return self._manual_run(title, "code")

    def _manual_run(self, title: str, mode: str) -> dict[str, Any]:
        r = self.api(
            "POST",
            "/api/tasks",
            json={"title": title, "repo": "app", "body": "Make POST /queue answer 409.",
                  "mode": mode, "start": True},
        )  # fmt: skip
        assert r.status_code == 201, r.text
        tid = r.json()["id"]
        run = self.wait(
            lambda: next(
                iter(self.api("GET", f"/api/tasks/{tid}").json()["runs"]), None
            ),
            f"{title}'s run",
        )
        self.wait(
            lambda: self.call(self.core.get_run, run["id"]).status == "running",
            f"{title}'s run running",
        )
        return run  # type: ignore[no-any-return]

    def ask(self, run: dict[str, Any], kind: str, body: dict[str, Any]) -> Any:
        """The run's FakeRuntime raises a question (`RunManager.question`):
        (the asyncio task that resolves to its answer, the question id)."""
        from tests.e2e.m4_harness import asked

        return asked(self, run["id"], kind, body)

    def ask_answered(
        self, run: dict[str, Any], kind: str, body: dict[str, Any], answer: dict
    ) -> str:
        """`ask`, then the operator answers it through the API; the run gets
        the answer. The question id."""
        from tests.e2e.m4_harness import task_result

        task, qid = self.ask(run, kind, body)
        r = self.answer(qid, answer)
        assert r.status_code == 200, r.text
        task_result(self, task, f"the answer to {qid}")
        return qid  # type: ignore[no-any-return]

    def allowed(
        self, run: dict[str, Any], tool: str, tool_input: dict, allow: bool = True
    ) -> str:
        """A permission request the operator allows (or denies)."""
        body = {"tool": tool, "input": tool_input}
        return self.ask_answered(run, "permission", body, {"allow": allow})

    def raise_workflow_question(self, kind: str, body: dict[str, Any]) -> str:
        """A workflow question on an open composed task's workflow (031 Task
        14: a delivery's before), as an engine raiser stores it
        (`workflow.questions.raise_tx`)."""
        from switchboard.compose import admit
        from switchboard.workflow import questions

        got = self.call(
            lambda: admit.admit_composed(
                self.core, self.config, title="Asks", repo="app", goal="g",
                started_by="operator", origin="dashboard",
            )
        )  # fmt: skip
        assert got.error is None, got.error
        wf_id = got.workflow_id
        self.wf_id = wf_id

        def write() -> str:
            with self.core.tx():
                return questions.raise_tx(
                    self.core, wf_id=wf_id, step_id=None, kind=kind, body=body
                )

        return self.call(write)  # type: ignore[no-any-return]

    def rerun(self, name: str = "improve_asks") -> Any:
        """The job again, its `*_every_days` stamp cleared (due at once)."""
        self.call(
            self.core.set_kv, f"improve.{name.removeprefix('improve_')}.done", None
        )
        return self.run_job(name)

    def asks_findings(self, state: str | None = None) -> list[dict[str, Any]]:
        return [f for f in self.findings(state) if f["source"] == "asks"]

    # end asks Task 1
