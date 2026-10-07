"""The real daemon for the M5 browser flow (web-ui/e2e/m5.spec.ts, M5 Task 16).

`uv run python -m tests.e2e.m5_server --port 8768` (Playwright starts it on a
free port): M4's `World` (tests/e2e/m4_harness.py) with `executor="langgraph"`
builds its world in a throwaway dir - the bare "GitHub" remote `octo/app`
behind Switchboard's own remote gitconfig, the fake `gh` on PATH, the
accounts, repos.yaml with a validation command, the injected clock - and this
module serves the app from `build()` with the built dashboard under uvicorn
instead of `TestClient`. The delivery engine is the real one and every
delivery is pinned to the real LangGraph executor (`deliver/1`): chat ->
`create_delivery` -> graph thread -> plan -> plan gate -> build -> Core freeze
-> Core validation -> review -> push + PR through the fake gh. The graph saves
are written by the real saver into `graph-saves.sqlite` in the throwaway state
dir (not the crashing saver of the in-process harness: there is no crash here).
Nothing is seeded with SQL.

No sign-in and no Web Push (user decisions): the browser sends the
Tailscale-User-Login header that `tailscale serve` adds in production, and the
real require_login / require_same_origin checks stay in force.

Fakes sit only at the external boundaries (the harness's): the agent runtimes
(FakeRuntime, driven through /_test/agent/*), the orchestrator's model
(`ScriptedBrain`, calling the real tools; here it also replies in the chat),
gh, the GitHub remote, the validation sandbox, Telegram. The M5 socket guard
runs in this daemon too: any non-loopback connection is refused and recorded.

Test controls (test server only, never in the product), each acting on the
delivery's current open agent step and its run:
`GET /_test/health`;
`POST /_test/agent/plan {md, summary, criteria}` (plan.json + plan.md);
`POST /_test/agent/build {files, message, summary}` (commit in the build
worktree + build.json);
`POST /_test/agent/review {verdict, summary}` (verdict.json echoing the
step's binding);
`POST /_test/agent/finish` (the run's turn ends; the engine's kicked work is
settled) -> `{kind, state}` of the next open step;
`POST /_test/finish {steps}` -> `{match, rendered}`.

/_test/finish turns the browser's transcript plus the server's own facts (the
harness snapshot: steps, candidates, validations, verdicts, ops, PRs, Telegram;
the executor Core pinned, the graph thread's graph and divergence count, the
graph's own trace of (node, step, action) saves, the acceptance checks, the
non-loopback connections refused) into tests/e2e/artifacts/m5_browser.e2e.json
(ids, SHAs and digests aliased in order of first appearance, the temp dir <tmp>,
keys sorted; no wall-clock time, no save ids, no invocation counts); with
SWITCHBOARD_UPDATE_ARTIFACTS=1 it rewrites the file, otherwise it compares.

Failure modes the flow exposes (web-ui/e2e/m5.spec.ts, in order):
1. the delivery not pinned to LangGraph (the chip says Python, or nothing, or
   another graph version), or the Settings table not showing the acceptance
   that admitted it (a check failed, a check missing, "not started");
2. the chip or the panel lagging Core: the highlighted node not where the
   graph is paused after build and validation, the wait reason missing, the
   panel opened without making its one request, a Python-style page (no panel)
   for a LangGraph delivery;
3. the graph acting twice: a second run for a step, a second candidate or PR,
   a second Telegram message, a divergence between the save and Core;
4. agent text (HTML in the plan or its summary) reaching the chip, the panel
   or the Settings table as elements; any page, the panel or Settings wider
   than the phone, a long id or reason (served as the API's real answer made
   longer) not wrapping;
5. the chip not reading "finished" after the PR, the PR missing from the
   timeline or the inbox "Delivered" section, a live node left in the panel.
"""

import argparse
import asyncio
import json
import os
import tempfile
from pathlib import Path
from typing import Any

import pytest
import uvicorn
import yaml
from fastapi import APIRouter, FastAPI, HTTPException

from switchboard.app import build
from switchboard.config import load_config
from switchboard.orchestrator.agent import BrainReply
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.workflow import records
from tests.e2e import m5_harness
from tests.e2e.m4_harness import Agents, ScriptedBrain, World, packet

ROOT = Path(__file__).resolve().parents[2]  # switchboard/
DIST = ROOT / "web-ui" / "dist"
ARTIFACT_NAME = "m5_browser"
AGENT_KINDS = ("plan", "build", "review")
REPLY = (
    "Started the delivery. A planner writes the plan first; nothing is built"
    " until you approve it."
)


class ChatBrain(ScriptedBrain):
    """The harness's scripted model, plus a chat reply after it created the
    delivery (the operator sees the orchestrator answer in the chat)."""

    async def ask(self, prompt: str) -> BrainReply:
        before = len(self.w.brain_calls)
        reply = await super().ask(prompt)
        made = [
            c
            for c in self.w.brain_calls[before:]
            if c["tool"] == "create_delivery" and not c["is_error"]
        ]
        if made:
            await self.call("reply_to_user", {"text": REPLY})
        return reply


class BrowserWorld(World):
    """`World(executor="langgraph")` served by uvicorn: the test controls run on
    the daemon's own event loop, so `call` runs synchronous readers in place."""

    def call(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        out = fn(*args, **kwargs)
        if asyncio.iscoroutine(out):
            out.close()
            raise TypeError("await coroutines directly on the server's loop")
        return out

    def make_app(self) -> FastAPI:
        settings_path = self.cfg / "switchboard.yaml"
        settings = yaml.safe_load(settings_path.read_text())
        settings["dashboard_dir"] = str(DIST)
        settings_path.write_text(yaml.safe_dump(settings))
        self.config = load_config(self.cfg)
        self.runtimes = self._runtimes(self.config)

        def brain_factory(tools: OrchestratorTools) -> ChatBrain:
            self.brain = ChatBrain(tools, self)
            return self.brain

        app, manager = build(
            self.config,
            self.runtimes,
            telegram_api=self.telegram,
            brain_factory=brain_factory,
            environ={},
            telegram_min_interval=0.0,
            check_runner=self.check_runner,
            monotonic=self.tick,
        )
        self.app, self.manager = app, manager
        self.core = manager.core
        self.engine = app.state.engine
        return app


def make_app(state: Path) -> FastAPI:
    if not (DIST / "index.html").is_file():
        raise SystemExit(f"build the dashboard first (pnpm run build): {DIST}")
    mp = pytest.MonkeyPatch()
    m5_harness.install_socket_guard(mp)
    w = BrowserWorld(state, mp, executor="langgraph")
    app = w.make_app()
    agents = Agents(w)
    control = APIRouter(prefix="/_test")

    def wf_id() -> str:
        row = w.core.conn.execute(
            "SELECT id FROM workflows ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        if row is None:
            raise HTTPException(409, "no delivery yet")
        w.wf_id = row["id"]
        return row["id"]

    async def open_agent_step(kind: str | None = None) -> tuple[Any, Any]:
        """The delivery's open agent step (of `kind`) and its run; waits for
        the engine to start it (up to 60 s)."""
        for _ in range(3000):
            step = records.open_step(w.core, wf_id())
            if step and step.kind in AGENT_KINDS and (kind in (None, step.kind)):
                run = records.run_for_step(w.core, step.id)
                if run is not None and step.state == "running":
                    return step, run
            await asyncio.sleep(0.02)
        raise HTTPException(409, f"no open {kind or 'agent'} step")

    def open_state() -> dict[str, Any]:
        step = records.open_step(w.core, wf_id())
        wf = records.get_workflow(w.core, wf_id())
        return {
            "workflow": wf.status,
            "open": None if step is None else [step.kind, step.state],
        }

    @control.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @control.post("/agent/plan")
    async def plan(body: dict[str, Any]) -> dict[str, Any]:
        _, run = await open_agent_step("plan")
        agents.plan(
            run,
            md=body["md"],
            summary=body["summary"],
            criteria=body["criteria"],
        )
        return {"status": "ok"}

    @control.post("/agent/build")
    async def build_(body: dict[str, Any]) -> dict[str, Any]:
        step, run = await open_agent_step("build")
        head = agents.build(
            run,
            files=body["files"],
            message=body["message"],
            summary=body["summary"],
            addressed=[],
        )
        return {"head": head, "purpose": step.purpose}

    @control.post("/agent/review")
    async def review(body: dict[str, Any]) -> dict[str, Any]:
        _, run = await open_agent_step("review")
        agents.review(
            run,
            verdict=body["verdict"],
            summary=body["summary"],
            packets=[
                packet(pid, file, (start, end), summary)
                for pid, file, start, end, summary in body.get("packets", [])
            ],
            resolved=[],
        )
        return {"status": "ok"}

    @control.post("/agent/finish")
    async def finish_turn() -> dict[str, Any]:
        _, run = await open_agent_step()
        await w.manager.turn_finished(run.id, "done")
        await w.engine.settle()
        return open_state()

    @control.post("/finish")
    async def finish(body: dict[str, Any]) -> dict[str, Any]:
        await w.engine.settle()
        wf = wf_id()
        snap = w.snapshot()
        workflow = records.get_workflow(w.core, wf)
        task = w.core.get_task(workflow.task_id)
        thread = records.graph_thread(w.core, wf)
        # The graph's own saves (oldest first, distinct), read through the
        # engine's executor: (last node, step, last action) only. Raw: the
        # ids are aliased with the browser's, in order of first appearance.
        saved = await asyncio.wait_for(m5_harness._read_facts(w), 20)
        trace: list[list[Any]] = []
        for row in saved["trace"]:
            if row not in trace:
                trace.append(row)
        acceptance = w.engine.executor_status["langgraph"]
        facts = {
            "task": [task.id, task.title, task.status],
            "brain_calls": [[c["tool"], c["is_error"]] for c in w.brain_calls],
            **snap,
            "remote_branch": w.remote_sha(f"sb/{task.id}"),
            "executor": {
                "pinned": [workflow.executor, workflow.executor_version],
                "thread_graph": thread.graph if thread else None,
                "diverged": thread.diverged if thread else None,
                "acceptance": [[c.name, c.ok] for c in acceptance.checks],
                "acceptance_passed": acceptance.passed,
                "graph_trace": trace,
                "outbound_connections": m5_harness.outbound(),
            },
        }
        # Aliases in a fixed order: the server's facts first, then each
        # browser step; short prefixes as the dashboard shows them.
        w.aliases.scan(facts)
        for real, name in list(w.aliases.seen.items()):
            if name.startswith("sha"):
                w.transcript.alias(real[:7], f"{name}:7")
            elif name.startswith("dig"):
                w.transcript.alias(real.removeprefix("sha256:")[:12], f"{name}:12")
        for step in body["steps"]:
            w.aliases.scan(step)
            w.transcript.add(step.pop("step"), **step)
        w.transcript.add("server facts", **facts)
        rendered = json.dumps(w.transcript.steps, sort_keys=True, indent=2) + "\n"
        artifact = Path(__file__).parent / "artifacts" / f"{ARTIFACT_NAME}.e2e.json"
        if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
            artifact.write_text(rendered)
        expected = artifact.read_text() if artifact.exists() else ""
        return {"match": rendered == expected, "rendered": rendered}

    app.include_router(control)
    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8768)
    args = parser.parse_args()
    # A fresh world per run, left in place afterwards (nothing is deleted).
    state = Path(tempfile.mkdtemp(prefix="sb-m5-"))
    app = make_app(state)
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
