"""The real daemon for the Phase 2b browser flow (web-ui/e2e/p2b.spec.ts).

`uv run python -m tests.e2e.p2b_server --port 8781` (Playwright starts it on a
free port): P2b's `IssuesWorld` (tests/e2e/p2b_harness.py: the bare "GitHub"
remote `octo/app`, the fake `gh` with its issue state, the accounts, repos.yaml
with a validation command, the injected clock, `github_issues` on with the
operator `octo-op`) served by uvicorn with the built dashboard. The delivery
engine, the issues intake, the outbox and the API are the real ones; nothing is
seeded with SQL. The daemon's own `github_issues` job does not run
(`github_issues_autopoll=False`): GitHub acts only when the browser flow says so.

Fakes sit only at the external boundaries: GitHub issues (the fake gh), the
agent runtimes (driven through /_test/agent/*), the orchestrator's model, the
GitHub remote, the validation sandbox, Telegram.

Test controls (test server only, never in the product):
`GET /_test/health`;
`POST /_test/github/issue {number, title, body, labelled_by}` -> `{ref}`: the
open issue `octo/app#<number>` carrying the `switchboard` label that
`labelled_by` ("operator" or "alice") added;
`POST /_test/github/poll` (one forced poll, then the engine's kicked work) ->
the poll status; `POST /_test/github/pump` (the outbox only, what a kick does)
-> the ops;
`POST /_test/agent/plan|build|review|finish` as in m4l_server;
`POST /_test/finish {project, steps}` -> `{match, rendered}`.

/_test/finish writes the browser's steps plus the server's facts (the task,
the brief's source, the issue row's intake, the comment heads GitHub holds, the
ops, any forbidden write) as the `project` entry of
tests/e2e/artifacts/p2b_browser.e2e.json; with SWITCHBOARD_UPDATE_ARTIFACTS=1
it rewrites that entry, otherwise it compares. One world serves both projects
(phone, then desktop); each uses its own issue number.

Failure modes the flow exposes (web-ui/e2e/p2b.spec.ts, in order):
1. Settings not naming the operator after Poll now, or the card widening the
   phone;
2. the issue a teammate labelled not appearing live under "Needs you" after a
   poll, not saying who labelled it, or its title (HTML on purpose) rendered as
   markup;
3. Start not admitting, or the plan gate not appearing;
4. approving not producing the "plan approved" comment, or the task page's rows
   not refreshing after a pump;
5. build, validation, review and the PR not completing for the issue's task, or
   the "pr opened" comment missing;
6. any issue text rendered as HTML, any page wider than the phone, or an axe
   violation in either theme.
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
from switchboard.core.github import github_auth, run_cmd
from switchboard.github_issues import records as grecords
from switchboard.github_issues.api import IssuesApi
from switchboard.github_issues.outbox import GhIssueOutbox, ops_for_task
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.workflow import records
from tests.e2e.m4_harness import Agents, ScriptedBrain, packet
from tests.e2e.m4_server import DIST, BrowserWorld
from tests.e2e.p2b_harness import OPERATOR, SLUG, IssuesWorld

ARTIFACT = Path(__file__).parent / "artifacts" / "p2b_browser.e2e.json"
AGENT_KINDS = ("plan", "build", "review")
LABEL = "switchboard"


class IssuesBrowserWorld(IssuesWorld):
    """`IssuesWorld` served by uvicorn: `BrowserWorld`'s synchronous `call`
    (the controls run on the daemon's own loop) and its `make_app`, with the
    issues job off."""

    call = BrowserWorld.call

    def make_app(self) -> FastAPI:
        settings_path = self.cfg / "switchboard.yaml"
        settings = yaml.safe_load(settings_path.read_text())
        settings["dashboard_dir"] = str(DIST)
        settings_path.write_text(yaml.safe_dump(settings))
        self.config = load_config(self.cfg)
        self.runtimes = self._runtimes(self.config)

        def brain_factory(tools: OrchestratorTools) -> ScriptedBrain:
            self.brain = ScriptedBrain(tools, self)
            return self.brain

        app, manager = build(
            self.config,
            self.runtimes,
            telegram_api=self.telegram,
            brain_factory=brain_factory,
            environ={},
            telegram_min_interval=0.0,
            check_runner=self.check_runner,
            monotonic=self.monotonic,
            judge_client=self.judge,
            github_issues_autopoll=False,
        )
        self.app, self.manager = app, manager
        self.core = manager.core
        self.engine = app.state.engine
        return app


def make_app(state: Path) -> FastAPI:
    if not (DIST / "index.html").is_file():
        raise SystemExit(f"build the dashboard first (pnpm run build): {DIST}")
    w = IssuesBrowserWorld(state, pytest.MonkeyPatch(), github_issues={"max_open": 5})
    app = w.make_app()
    w.set_gh(issues_write=True)  # the fake accepts the one comment POST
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

    def all_ops() -> list[list[Any]]:
        """The ops of the newest delivery's task, in creation order (the world
        serves both projects, each its own task)."""
        task_id = records.get_workflow(w.core, wf_id()).task_id
        return [[o["milestone"], o["state"]] for o in ops_for_task(w.core, task_id)]

    @control.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    # --- GitHub -------------------------------------------------------------

    @control.post("/github/issue")
    async def github_issue(body: dict[str, Any]) -> dict[str, Any]:
        number = int(body["number"])
        actor = (
            OPERATOR
            if body.get("labelled_by", "operator") == "operator"
            else body["labelled_by"]
        )
        w.add_label_event(SLUG, number, actor=actor)
        w.set_issue(
            SLUG,
            number,
            title=body["title"],
            body=body.get("body", ""),
            labels=[LABEL],
            assignees=[{"login": OPERATOR}],
        )
        return {"ref": f"{SLUG}#{number}"}

    @control.post("/github/poll")
    async def github_poll() -> dict[str, Any]:
        st = await w.issues_intake().poll_once(force=True)
        await w.engine.settle()
        return {"last_error": st.last_error, "failures": st.failures}

    @control.post("/github/pump")
    async def github_pump() -> dict[str, Any]:
        w.set_gh(now=w._now())
        api = IssuesApi(github_auth(w.config), run_cmd)
        await GhIssueOutbox(w.core, w.config).pump(api)
        await w.engine.settle()
        return {"ops": all_ops()}

    # --- the agents (as m4l_server) ------------------------------------------

    @control.post("/agent/plan")
    async def plan(body: dict[str, Any]) -> dict[str, Any]:
        _, run = await open_agent_step("plan")
        agents.plan(
            run, md=body["md"], summary=body["summary"], criteria=body["criteria"]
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

    # --- the artifact ---------------------------------------------------------

    @control.post("/finish")
    async def finish(body: dict[str, Any]) -> dict[str, Any]:
        await w.engine.settle()
        wf = wf_id()
        task = w.core.get_task(records.get_workflow(w.core, wf).task_id)
        src = records.task_source(w.core, task.id)
        row = grecords.issue_for_task(w.core, task.id)
        state = w.gh_state()
        number = row.number if row else 0
        comments = (
            state.get("issues", {}).get(f"{SLUG}#{number}", {}).get("comments", [])
        )
        facts = {
            "task": [task.title, task.status],
            "brief": [src.brief["source"], src.brief["external_label"]],
            "issue_row": None if row is None else [row.label, row.intake],
            "comment_heads": [c["body"].split("\n")[0] for c in comments],
            "ops": all_ops(),
            "forbidden_writes": state.get("forbidden", []),
        }
        entry = [*body["steps"], {"step": "server facts", **facts}]
        rendered = json.dumps(entry, sort_keys=True, indent=2) + "\n"
        whole = json.loads(ARTIFACT.read_text()) if ARTIFACT.exists() else {}
        if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
            whole[body["project"]] = entry
            ARTIFACT.write_text(json.dumps(whole, sort_keys=True, indent=2) + "\n")
            whole = json.loads(ARTIFACT.read_text())
        expected = (
            json.dumps(whole.get(body["project"]), sort_keys=True, indent=2) + "\n"
        )
        return {"match": rendered == expected, "rendered": rendered}

    app.include_router(control)
    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8781)
    args = parser.parse_args()
    # A fresh world per run, left in place afterwards (nothing is deleted).
    state = Path(tempfile.mkdtemp(prefix="sb-p2b-"))
    uvicorn.run(make_app(state), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
