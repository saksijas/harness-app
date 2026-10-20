"""The real daemon for the M2b browser end-to-end test (web-ui/e2e).

`uv run python -m tests.e2e.m2b_server --port 8765` (Playwright starts it on
a free port): the app from build() with the built dashboard (web-ui/dist),
the orchestrator on and `max_concurrent_runs: 1`, in a throwaway state dir.
No sign-in and no Web Push (user decisions): the browser sends the
Tailscale-User-Login header that `tailscale serve` adds in production, and
the real require_login / require_same_origin checks stay in force.

Fakes sit only at the external boundaries:

- the agent runtime (FakeRuntime, driven through /_test/agent/*),
- the orchestrator's model (a scripted brain calling the real tools).

Test controls (test server only, never in the product): `GET /_test/health`,
`POST /_test/agent/say {text}`, `POST /_test/agent/tool {tool, input}`,
`POST /_test/agent/write {path, text}` (the agent edits its worktree),
`POST /_test/agent/ask {kind, body}` -> `{question_id}`,
`GET /_test/agent/answer` (what the agent received),
`POST /_test/agent/idle {summary}` (the agent finishes its turn),
`POST /_test/deliveries` -> `{delivered, gate}` (M4 Task 19: two delivery
workflows' rows, for the timeline and plan page at phone width) and
`POST /_test/finish {steps}` -> `{match, rendered}`.

/_test/finish turns the browser's transcript into the deterministic artifact
tests/e2e/artifacts/m2b_flow.e2e.json (task, run and question ids replaced by
stable names, the temp dir by <tmp>, keys sorted); with
SWITCHBOARD_UPDATE_ARTIFACTS=1 it rewrites the file, otherwise it compares.

Failure modes the flow exposes (web-ui/e2e/m2b.spec.ts, in order):
1. /app/ not serving the built dashboard, or the API answering without the
   Tailscale header;
2. the New task form not creating and starting a run;
3. agent text and tool calls not appearing live (SSE) without a reload, or a
   secret in a command reaching the browser;
4. a question not appearing under "Needs you";
5. `a` answering with nothing selected, j + `a` not answering the selected
   question, or the agent not receiving the answer;
6. the answered run not continuing, or its idle state not reaching "Ready to
   inspect" (with the files it changed);
7. the orchestrator's reply not streaming into the chat, or the "Working"
   line sticking under it;
8. the queue order in the UI disagreeing with the server after a reorder;
9. at phone width, the run page (its Setup section holding the repo's long
   hook command and the instructions sent), Personas, New task or Settings
   (M3c: the account list after Check now, and the Add repo form with the
   picker's "GitHub is not set up" message and a long slug) widening the
   page, or the Inbox link scrolling out of the nav after opening Personas;
   M4 Task 19: a delivery's timeline (long SHAs, paths, slug, argv and an
   unbroken output tail) or the plan page (its editor and change sheet)
   widening the page, the plan's bottom bar off screen, or plan HTML
   rendered as elements.
"""

import argparse
import asyncio
import json
import os
import tempfile
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import APIRouter, FastAPI, HTTPException

from switchboard.app import build
from switchboard.config import AccountConfig, Config, RepoConfig, Settings
from switchboard.orchestrator.agent import BrainReply
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.runtimes.fake import FakeRuntime
from tests.e2e import m2b_deliveries  # M4 Task 19
from tests.e2e.test_m1_flow import Transcript
from tests.test_worktrees import _ENV, git, make_repo

ROOT = Path(__file__).resolve().parents[2]  # switchboard/
DIST = ROOT / "web-ui" / "dist"
ARTIFACT = Path(__file__).parent / "artifacts" / "m2b_flow.e2e.json"
LOGIN = "me@example.com"
# A repo hook whose command has no break opportunity: the run's Setup section
# must wrap it at phone width instead of widening the page (step 9).
LONG_HOOK = "./scripts/" + "check-everything-before-the-agent-stops" * 4 + ".sh"


class ScriptedBrain:
    """The orchestrator's model: answers a status question from the snapshot.

    Other wakes (run idle, questions) get no reply, so the chat holds only the
    exchange the browser drives.
    """

    def __init__(self, tools: OrchestratorTools) -> None:
        self.tools = tools

    async def open(self, session_id: str | None) -> None:
        pass

    async def ask(self, prompt: str) -> BrainReply:
        if prompt.startswith("[user_message]") and "how are things" in prompt:
            snapshot = json.loads(prompt.split("\n\nStatus snapshot:\n", 1)[1])
            runs = "; ".join(f"{r['title']} is {r['status']}" for r in snapshot["runs"])
            await self.tools.reply_to_user({"text": f"{runs or 'Nothing runs'}."})
        return BrainReply("orch-e2e", False, "ok")

    async def close(self) -> None:
        pass


def make_app(port: int, state: Path) -> FastAPI:
    for key in ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"):
        os.environ[key] = _ENV[key]
    if not (DIST / "index.html").is_file():
        raise SystemExit(f"build the dashboard first (pnpm run build): {DIST}")
    make_repo(state / "repo")
    hook = {"type": "command", "command": LONG_HOOK}
    settings = {"hooks": {"Stop": [{"hooks": [hook]}]}}
    (state / "repo" / ".claude").mkdir()
    (state / "repo" / ".claude" / "settings.json").write_text(json.dumps(settings))
    git("add", ".claude/settings.json", cwd=state / "repo")
    git(
        "-c", "user.email=t@t", "-c", "user.name=t",
        "commit", "-m", "a repo hook", cwd=state / "repo",
    )  # fmt: skip
    config = Config(
        settings=Settings(
            db_path=state / "sb.db",
            worktree_root=state / "worktrees",
            tailscale_login=LOGIN,
            max_concurrent_runs=1,  # later tasks queue behind a running one
            web_base_url=f"http://localhost:{port}",
            orchestrator_enabled=True,
            dashboard_dir=DIST,
        ),
        accounts=[
            AccountConfig(alias="claude-a", provider="claude", config_dir=state / "ca")
        ],
        repos=[RepoConfig(alias="app", path=state / "repo")],
    )
    fake = FakeRuntime()
    app, manager = build(
        config, runtimes={"claude": fake}, environ={}, brain_factory=ScriptedBrain
    )
    core = manager.core
    asked: list[asyncio.Task[dict[str, Any]]] = []
    control = APIRouter(prefix="/_test")

    def first_run() -> Any:
        """The flow's agent: the run of the first task (whatever its status)."""
        task = core.conn.execute("SELECT id FROM tasks ORDER BY rowid").fetchone()
        runs = core.list_runs(task_id=task["id"]) if task else []
        if not runs:
            raise HTTPException(409, "no run yet")
        return runs[0]

    @control.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @control.post("/agent/say")
    async def say(body: dict[str, Any]) -> dict[str, str]:
        await fake.say(first_run().id, body["text"])
        return {"status": "ok"}

    @control.post("/agent/tool")
    async def use_tool(body: dict[str, Any]) -> dict[str, str]:
        await fake.use_tool(first_run().id, body["tool"], body["input"])
        return {"status": "ok"}

    @control.post("/agent/write")
    async def write(body: dict[str, Any]) -> dict[str, str]:
        worktree = Path(first_run().worktree or "")
        target = (worktree / body["path"]).resolve()
        if not target.is_relative_to(worktree.resolve()):
            raise HTTPException(400, "outside the worktree")
        target.write_text(body["text"])
        return {"status": "ok"}

    @control.post("/agent/ask")
    async def ask(body: dict[str, Any]) -> dict[str, str]:
        run_id = first_run().id
        asked.append(fake.ask(run_id, body["kind"], body["body"]))
        for _ in range(500):
            if (q := core.pending_question_for(run_id)) is not None:
                return {"question_id": q.id}
            await asyncio.sleep(0.01)
        raise HTTPException(500, "question never raised")

    @control.get("/agent/answer")
    async def agent_answer() -> dict[str, Any]:
        """What the agent received for its last question (waits up to 10 s)."""
        return await asyncio.wait_for(asyncio.shield(asked[-1]), 10)

    @control.post("/agent/idle")
    async def idle(body: dict[str, Any]) -> dict[str, str]:
        await fake.callbacks.turn_finished(first_run().id, body["summary"])
        return {"status": "ok"}

    # M4 Task 19: two delivery workflows for the phone-width checks of the
    # timeline and the plan page (tests/e2e/m2b_deliveries.py).
    @control.post("/deliveries")
    async def deliveries() -> dict[str, str]:
        return m2b_deliveries.seed(core)

    # end M4 Task 19

    @control.post("/finish")
    async def finish(body: dict[str, Any]) -> dict[str, Any]:
        tr = Transcript(state)
        rows = core.conn.execute("SELECT id, title FROM tasks ORDER BY rowid")
        for row in rows.fetchall():
            tr.alias(row["id"], f"<task {row['title']}>")
            for run in core.list_runs(task_id=row["id"]):
                tr.alias(run.id, f"<run of {row['title']}>")
        questions = core.conn.execute("SELECT id FROM questions ORDER BY rowid")
        for n, row in enumerate(questions.fetchall(), start=1):
            tr.alias(row["id"], f"<question {n}>")
        for step in body["steps"]:
            tr.add(step.pop("step"), **step)
        rendered = json.dumps(tr.steps, sort_keys=True, indent=2) + "\n"
        if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
            ARTIFACT.write_text(rendered)
        expected = ARTIFACT.read_text() if ARTIFACT.exists() else ""
        return {"match": rendered == expected, "rendered": rendered}

    app.include_router(control)
    app.state.core = core  # P2e Task 4: tests/e2e/p2e_server.py seeds through it
    app.state.manager = manager  # Pair Task 24: look_server reads the config through it
    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    # A fresh state dir per run, left in place afterwards (nothing is deleted).
    state = Path(tempfile.mkdtemp(prefix="sb-m2b-"))
    app = make_app(args.port, state)
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
