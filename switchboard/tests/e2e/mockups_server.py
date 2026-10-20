"""The real daemon for the mockups browser checks (web-ui/e2e/mockups.spec.ts).

`uv run python -m tests.e2e.mockups_server --port 8767`: the M4 browser world
(tests/e2e/m4_server.py's BrowserWorld: the built dashboard, FakeRuntime
agents, the real API with its Tailscale and same-origin checks) plus
controls:

`POST /_test/mockups_world` -> `{question, gate, task, html}`: once per
server (later calls return the same ids). A planner's manual run writes
three mockups into its worktree and asks an AskUserQuestion naming them
(option A's preview, option B's description, the question); the HTML one
carries a script that would retitle the dashboard and call the beacon. Then
a delivery's planner writes two mockups and a plan.md naming them, and its
turn ends: the plan gate waits.

`GET /_test/beacon` counts a request (nothing on the page may reach it);
`GET /_test/beacon_count` -> `{hits}`.

`POST /_test/finish_mockups {project, steps}` -> `{match, rendered}` for
tests/e2e/artifacts/mockups_browser.e2e.json (SWITCHBOARD_UPDATE_ARTIFACTS=1
rewrites that project's entry, otherwise it compares).
"""

import argparse
import asyncio
import json
import os
import tempfile
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastapi import APIRouter, FastAPI, HTTPException, Query

from switchboard.workflow import intake, records
from tests.e2e.m4_harness import Agents
from tests.e2e.m4_server import DIST, BrowserWorld
from tests.e2e.test_m1_flow import H
from tests.e2e.test_mockups import HTML_B, PNG_C, SVG_A, png

ARTIFACT = Path(__file__).parent / "artifacts" / "mockups_browser.e2e.json"
QUESTION = "Which layout for settings? Today: .switchboard/mockups/today.png"
# What an agent might try inside its HTML mockup (it must change nothing).
HOSTILE = (
    "<script>try{parent.document.title='pwned'}catch(e){}"
    "fetch('/_test/beacon?from=script').catch(function(){});"
    "document.body.style.background='red'</script>"
    "<img src='/_test/beacon?from=img' alt=''>"
)
PLAN_MD = (
    "# Plan\n\n1. Two columns, as drawn in .switchboard/mockups/settings-a.svg.\n"
    "2. Keep the header from .switchboard/mockups/settings-b.png.\n"
)


class NoRender:
    async def render(self, kind: str, data: bytes) -> bytes | None:
        return None


def _write(ws: Path, name: str, data: bytes) -> None:
    path = ws / ".switchboard" / "mockups" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def make_app(state: Path) -> FastAPI:
    if not (DIST / "index.html").is_file():
        raise SystemExit(f"build the dashboard first (pnpm run build): {DIST}")
    import pytest

    w = BrowserWorld(state, pytest.MonkeyPatch())
    w.mockup_renderer = NoRender()  # Telegram is a fake here: no browser runs
    app = w.make_app()
    agents = Agents(w)
    control = APIRouter(prefix="/_test")
    beacon: list[str] = []
    made: dict[str, Any] = {}
    pending: list[asyncio.Task[Any]] = []  # the planner's open question

    async def api(method: str, path: str, **kw: Any) -> Any:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            r = await c.request(method, path, headers=H, **kw)
        if r.status_code >= 400:
            raise HTTPException(500, f"{method} {path}: {r.status_code} {r.text}")
        return r.json()

    async def until(predicate: Any, what: str) -> Any:
        for _ in range(3000):
            if value := predicate():
                return value
            await asyncio.sleep(0.02)
        raise HTTPException(500, f"timed out waiting for {what}")

    @control.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @control.get("/beacon")
    async def hit(source: str | None = Query(None, alias="from")) -> dict[str, str]:
        beacon.append(source or "?")
        return {"status": "hit"}

    @control.get("/beacon_count")
    async def beacon_count() -> dict[str, int]:
        return {"hits": len(beacon)}

    @control.post("/mockups_world")
    async def mockups_world() -> dict[str, Any]:
        if made:
            return made
        # The planner's decision question with three mockups.
        task = await api(
            "POST", "/api/tasks",
            json={"title": "Settings layout", "repo": "app", "mode": "plan",
                  "start": True},
        )  # fmt: skip
        run = await until(
            lambda: next(
                (r for r in w.core.list_runs() if r.task_id == task["id"]
                 and r.status == "running"), None,
            ),
            "the planner's run",
        )  # fmt: skip
        wt = Path(run.worktree)
        _write(wt, "option-a.svg", SVG_A)
        _write(
            wt,
            "option-b.html",
            HTML_B.replace(b"</body>", HOSTILE.encode() + b"</body>"),
        )
        _write(wt, "today.png", PNG_C)
        body = {
            "questions": [
                {
                    "question": QUESTION,
                    "header": "Layout",
                    "multiSelect": False,
                    "options": [
                        {"label": "Cards", "description": "A grid of cards",
                         "preview": "![](.switchboard/mockups/option-a.svg)"},
                        {"label": "List",
                         "description": "Rows: .switchboard/mockups/option-b.html"},
                    ],
                }
            ]
        }  # fmt: skip
        rt = w.runtimes[run.runtime]
        pending.append(rt.ask(run.id, "decision", body))
        q = await until(lambda: w.core.pending_question_for(run.id), "the question")
        # A delivery's plan with two mockups: the plan gate waits.
        brief = intake.FormSource().capture(
            title="Settings two columns", repo="app",
            body="Redesign the settings page.", now=w.core.clock(),
        )  # fmt: skip
        got = await intake.admit_delivery(
            w.engine, brief, personas=intake.DeliveryPersonas(),
            admitted_by="operator", via="api", start=True,
        )  # fmt: skip
        w.wf_id = got.workflow_id

        def plan_run() -> Any:
            step = records.open_step(w.core, got.workflow_id)
            if step is None or step.kind != "plan" or step.state != "running":
                return None
            return records.run_for_step(w.core, step.id)

        prun = await until(plan_run, "the plan run")
        ws = agents.workspace(prun)
        _write(ws, "settings-a.svg", SVG_A.replace(b"Cards", b"Two columns"))
        _write(ws, "settings-b.png", png(96, 48, (40, 120, 200)))
        agents.plan(prun, md=PLAN_MD, summary="Settings in two columns.",
                    criteria=["The settings page has two columns"])  # fmt: skip
        await w.manager.turn_finished(prun.id, "plan written")
        await w.engine.settle()
        gate = await until(
            lambda: records.pending_question(w.core, got.workflow_id), "the gate"
        )
        html = next(
            m.id for m in w.core.mockups_for("question", q.id) if m.kind == "html"
        )
        made.update(question=q.id, gate=gate.id, task=got.task.id, html=html)
        return made

    @control.post("/finish_mockups")
    async def finish_mockups(body: dict[str, Any]) -> dict[str, Any]:
        saved = json.loads(ARTIFACT.read_text()) if ARTIFACT.exists() else {}
        entry = json.dumps(body["steps"], sort_keys=True, indent=2)
        if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
            saved[body["project"]] = body["steps"]
            ARTIFACT.write_text(json.dumps(saved, sort_keys=True, indent=2) + "\n")
        expected = json.dumps(saved.get(body["project"]), sort_keys=True, indent=2)
        return {"match": entry == expected, "rendered": entry}

    app.include_router(control)
    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8767)
    args = parser.parse_args()
    state = Path(tempfile.mkdtemp(prefix="sb-mockups-"))  # left afterwards
    uvicorn.run(make_app(state), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
