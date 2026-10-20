"""The real daemon for the M4 browser flow (web-ui/e2e/m4.spec.ts, Task 24).

`uv run python -m tests.e2e.m4_server --port 8766` (Playwright starts it on a
free port): Task 18's `World` (tests/e2e/m4_harness.py) builds its world in a
throwaway dir - the bare "GitHub" remote `octo/app` behind Switchboard's own
remote gitconfig, the fake `gh` on PATH, the accounts, repos.yaml with a
validation command, the injected clock - and this module serves the app from
`build()` with the built dashboard under uvicorn instead of `TestClient`. The
delivery engine is the real one: chat -> `create_delivery` -> plan step ->
plan gate -> build -> Core freeze -> Core validation (DirectCheckRunner, the
sandbox's stand-in) -> review -> correction -> re-review -> push + PR through
the fake gh. Nothing is seeded with SQL.

No sign-in and no Web Push (user decisions): the browser sends the
Tailscale-User-Login header that `tailscale serve` adds in production, and the
real require_login / require_same_origin checks stay in force.

Fakes sit only at the external boundaries (the harness's): the agent runtimes
(FakeRuntime for claude and codex, driven through /_test/agent/*), the
orchestrator's model (`ScriptedBrain`, calling the real tools; here it also
replies in the chat), gh, the GitHub remote, the validation sandbox, Telegram.

Test controls (test server only, never in the product), each acting on the
delivery's current open agent step and its run:
`GET /_test/health`;
`POST /_test/agent/plan {md, summary, criteria}` (plan.json + plan.md);
`POST /_test/agent/build {files, message, summary, addressed}` (commit in the
build worktree + build.json; `addressed` maps a packet id `pN` of the step's
correction set to `[status, note]`);
`POST /_test/agent/review {verdict, summary, packets, resolved}` (verdict.json
echoing the step's binding; each packet `[pN, file, line_start, line_end,
summary_plain]` is made schema-valid by the harness's `packet()`; `resolved`
maps `pN` of the re-reviewed verdict to a note);
`POST /_test/agent/finish` (the run's turn ends; the engine's kicked work is
settled) -> `{kind, state}` of the next open step;
`POST /_test/finish {steps}` -> `{match, rendered}`.

/_test/finish turns the browser's transcript plus the server's own facts (the
harness snapshot: steps, candidates, validations, verdicts, ops, PRs,
Telegram; the plan versions and which one was approved) into
tests/e2e/artifacts/m4_browser.e2e.json (ids, SHAs and digests aliased in
order of first appearance, 7- and 12-character prefixes too, the temp dir
<tmp>, keys sorted); with SWITCHBOARD_UPDATE_ARTIFACTS=1 it rewrites the
file, otherwise it compares.

Failure modes the flow exposes (web-ui/e2e/m4.spec.ts, in order):
1. the chat not reaching the orchestrator, `create_delivery` not starting a
   plan, or the orchestrator's reply not reaching the chat;
2. the plan gate not appearing in "Needs you" live (SSE) with its task;
3. raw HTML from the plan (or any agent text) becoming elements (`img`,
   `script`, an `onerror` that runs); the plan page, its editor or the
   sticky bar widening the phone viewport or leaving the screen;
4. Edit + Save not making a new operator version, or Approve approving the
   agent's version instead of the edited one;
5. the timeline not filling live through build, candidate, validation and
   review rounds (two packets with `summary_plain` and `file:line`, cycle 1
   of 5, the correction build);
6. the PR missing from the timeline or the inbox "Delivered" section, or not
   marked ready for review; a page wider than the phone anywhere.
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
from tests.e2e.m4_harness import Agents, ScriptedBrain, World, packet

ROOT = Path(__file__).resolve().parents[2]  # switchboard/
DIST = ROOT / "web-ui" / "dist"
ARTIFACT_NAME = "m4_browser"
AGENT_KINDS = ("plan", "build", "review")
# The line the operator writes into the plan in the browser (m4.spec.ts).
EDITED_LINE = "2. Add a test for the locked and the unlocked case."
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
    """`World` served by uvicorn: the test controls run on the daemon's own
    event loop, so `call` runs synchronous readers in place."""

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
            mockup_renderer=self.mockup_renderer,  # mockups Task 6
        )
        self.app, self.manager = app, manager
        self.core = manager.core
        self.engine = app.state.engine
        return app


def make_app(state: Path) -> FastAPI:
    if not (DIST / "index.html").is_file():
        raise SystemExit(f"build the dashboard first (pnpm run build): {DIST}")
    w = BrowserWorld(state, pytest.MonkeyPatch())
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
        refs = {
            p["ref"].rsplit("/", 1)[1]: p["ref"]
            for p in (step.input.get("correction_set") or {}).get("packets", [])
        }
        addressed = [
            {"packet_id": refs[pid], "status": status, "note": note}
            for pid, (status, note) in body.get("addressed", {}).items()
        ]
        head = agents.build(
            run,
            files=body["files"],
            message=body["message"],
            summary=body["summary"],
            addressed=addressed,
        )
        return {"head": head, "purpose": step.purpose}

    @control.post("/agent/review")
    async def review(body: dict[str, Any]) -> dict[str, Any]:
        step, run = await open_agent_step("review")
        of = step.input.get("rereview_of")
        resolved = [
            {"packet_id": f"{of}/{pid}", "status": "resolved", "note": note}
            for pid, note in body.get("resolved", {}).items()
        ]
        agents.review(
            run,
            verdict=body["verdict"],
            summary=body["summary"],
            packets=[
                packet(pid, file, (start, end), summary)
                for pid, file, start, end, summary in body.get("packets", [])
            ],
            resolved=resolved,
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
        task = w.core.get_task(records.get_workflow(w.core, wf).task_id)
        plans = w.core.conn.execute(
            "SELECT o.id, o.version, o.author, o.status FROM step_outputs o"
            " JOIN workflow_steps s ON s.id = o.step_id"
            " WHERE s.workflow_id = ? AND o.kind = 'plan' ORDER BY o.rowid",
            (wf,),
        ).fetchall()
        approved = records.get_workflow(w.core, wf).approved_plan_id
        # The builder got the approved (operator-edited) plan.
        build_runs = {
            r.id
            for st in records.steps_of(w.core, wf)
            if st.kind == "build" and st.purpose == "initial"
            for r in [records.run_for_step(w.core, st.id)]
            if r is not None
        }
        started = w.fake("claude").started
        build_prompts = [p for s, p in started if s.run_id in build_runs]
        facts = {
            "task": [task.id, task.title, task.status],
            "build_prompt_has_the_edited_plan": [
                EDITED_LINE in p for p in build_prompts
            ],
            "plans": [
                [p["version"], p["author"], p["status"], p["id"] == approved]
                for p in plans
            ],
            "brain_calls": [[c["tool"], c["is_error"]] for c in w.brain_calls],
            **snap,
            "remote_branch": w.remote_sha(f"sb/{task.id}"),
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
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    # A fresh world per run, left in place afterwards (nothing is deleted).
    state = Path(tempfile.mkdtemp(prefix="sb-m4-"))
    app = make_app(state)
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
