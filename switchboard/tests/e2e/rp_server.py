"""The real daemon for the repolish browser flow (web-ui/e2e/rp.spec.ts,
repolish Tasks 12 and 26).

`uv run python -m tests.e2e.rp_server --port 8768` (Playwright starts it on a
free port). `RPWorld` (tests/e2e/rp_harness.py: M4RWorld, FakeRuntime agents
on the scripted clock, the real daemon) builds its world in a throwaway dir
and uvicorn serves the app with the built dashboard. Fakes only at the
external boundaries (agent runtimes, gh, the GitHub remote, Telegram).

The world's helpers are synchronous (`call` runs a function on the daemon's
loop, `api` sends a request): here `ServedClient` stands in for the
TestClient, so `call` goes onto uvicorn's loop from a worker thread and `api`
goes over HTTP to this server. Every control runs the world in a worker
thread (`asyncio.to_thread`), never on the loop itself.

No sign-in (user decision): the browser sends the Tailscale-User-Login header
that `tailscale serve` adds in production.

One world serves both Playwright projects (phone, then desktop). It is built
once, on the first control call, with everything both tests read:
- the scripted build (`RPWorld.scripted_build`: every step kind, a plan, a
  rejected rate limit, four changed files, three under docs/) - the run
  page's story (Task 12);
- a run whose command carried a secret (the raw log shows `GITHUB_TOKEN=***`);
- a delivery with its PR, a permission question (approval), a decision
  question, a failed run, a notice with an HTML canary and an orchestrator
  draft - the Inbox, the chat cards and the crew (Task 26).
Whatever a test changes (a snooze, a grant) it undoes before it ends.

Test controls (test server only, never in the product):
`GET /_test/health`;
`POST /_test/scripted_build` -> `{run_id, task_id, secret_run_id, short_title, now}`;
`POST /_test/inbox_world` -> `{question_key, question_title, approval_id,
question_id, failed_run_id, draft_id, delivered_task_id, now}`;
`POST /_test/finish {project, suite, steps}` -> `{match, rendered}`.

/_test/finish turns the browser's steps plus the server's own facts (the
build's activity kinds and step texts; the Inbox rows) into one entry of
tests/e2e/artifacts/rp_browser.e2e.json, keyed `"<suite> <project>"` so each
project and test compares on its own (ids aliased in order of first
appearance per entry, the temp dir <tmp>, keys sorted; no wall-clock time:
the browser's clock is fixed at the scripted clock). With
SWITCHBOARD_UPDATE_ARTIFACTS=1 it rewrites that entry, otherwise it compares.

Failure modes the flow exposes (web-ui/e2e/rp.spec.ts):
1. a route renders "Not found." or the wrong tab active (cold deep links);
2. a visible interactive element under 44x44, or horizontal scroll at 390px;
3. agent text becomes HTML (the canary `<img src=x>` exists anywhere);
4. the run page loses the story: no status sentence, no plan, a group that
   does not expand, the raw switch not swapping; a secret in the raw log;
5. the tab bar covers the composer;
6. the Inbox scrolls sideways while a row is swiped; a snooze that leaves the
   row; an Undo that does not bring it back;
7. a notice canary or a crew note creating an element; a crew note over 60
   characters;
8. the palette listing a stop/pause/grant command; a Settings page on a phone
   without a way back.
"""

import argparse
import asyncio
import json
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastapi import APIRouter, FastAPI

from switchboard.workflow.routine import escalate_routine
from tests.e2e import m4_harness
from tests.e2e.m4_harness import Aliases, commit_files
from tests.e2e.rp_harness import RPNoticeWorld
from tests.e2e.test_m1_flow import Transcript

ROOT = Path(__file__).resolve().parents[2]  # switchboard/
DIST = ROOT / "web-ui" / "dist"
ARTIFACT = Path(__file__).parent / "artifacts" / "rp_browser.e2e.json"
ACCOUNTS = (*(f"claude-{c}" for c in "abcdefgh"), "codex-a")
SECRET = "ghp_abcdefghijklmnopqrstuvwxyz0123"
SECRET_COMMAND = f"GITHUB_TOKEN={SECRET} uv run pytest -q"
# The build's change: most of it under docs/ (the files summary says "mostly").
CHANGE = {
    "docs/api.md": "# API\n",
    "docs/setup.md": "# Setup\n",
    "docs/usage.md": "# Usage\n",
    "src/switchboard/docs.py": "VERSION = '1.1'\n",
}
NOTICE = 'Account claude-a needs a login <img src=x onerror="alert(1)">'
CALL_TIMEOUT = 120


class ServedClient:
    """The TestClient's stand-in when uvicorn serves the app: `request`/`get`
    go over HTTP to this server; `portal.call` runs on uvicorn's loop."""

    def __init__(self, base_url: str) -> None:
        self.http = httpx.Client(base_url=base_url, timeout=60)
        self.loop: asyncio.AbstractEventLoop | None = None

    def __enter__(self) -> "ServedClient":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.http.close()

    @property
    def portal(self) -> "ServedClient":
        return self

    def call(self, fn: Callable[[], Any]) -> Any:
        assert self.loop is not None, "no control has run on the server yet"
        return asyncio.run_coroutine_threadsafe(fn(), self.loop).result(CALL_TIMEOUT)

    def request(self, method: str, path: str, **kw: Any) -> httpx.Response:
        return self.http.request(method, path, **kw)

    def get(self, path: str, **kw: Any) -> httpx.Response:
        return self.http.get(path, **kw)


def make_world(state: Path, port: int) -> tuple[RPNoticeWorld, FastAPI, ServedClient]:
    if not (DIST / "index.html").is_file():
        raise SystemExit(f"build the dashboard first (pnpm run build): {DIST}")
    w = RPNoticeWorld(state, pytest.MonkeyPatch(), accounts=ACCOUNTS)
    w.edit_settings(max_concurrent_runs=10, dashboard_dir=str(DIST))
    served = ServedClient(f"http://127.0.0.1:{port}")
    real = m4_harness.TestClient
    m4_harness.TestClient = lambda app: served  # type: ignore[assignment,misc]
    try:
        w.start()
    finally:
        m4_harness.TestClient = real  # type: ignore[misc]
    return w, w.app, served


def make_app(state: Path, port: int) -> FastAPI:
    w, app, served = make_world(state, port)
    built: dict[str, Any] = {}
    lock = asyncio.Lock()

    def build_all() -> dict[str, Any]:
        """Everything both tests read, once (see the module docstring)."""
        delivered = w.deliver_one("Fix the docs link")
        # 083 T8: Deliver's watch is gone with Deliver; the palette's "Stop watching #1"
        # reads a PR watch, so the world starts the one a delivery used to
        w.call(
            lambda: w.core.start_watch(
                slug="octo/app", number=1, url="https://github.com/octo/app/pull/1",
                task_id=delivered, origin="delivery",
                settings=w.config.settings.pr_watch,
            )
        )  # fmt: skip
        build = w.scripted_build()
        ws = Path(w.call(w.core.get_run, build["id"]).worktree)  # 031 Task 14: manual
        commit_files(ws, CHANGE, "docs: match the code", w.clock)
        secret = w.manual_run("Run the tests")
        w.agents.use_tool(secret, "Bash", {"command": SECRET_COMMAND})
        pusher = w.manual_run("Push the branch")
        approval = w.ask(
            pusher, "permission", {"tool": "Bash", "input": {"command": "git push"}}
        )
        asker = w.manual_run("Pick a name")
        question = w.ask(
            asker,
            "decision",
            {"question": "Which name?", "options": ["alpha", "beta"]},
        )
        # 083 T8: questions go to the orchestrator first (b5032e47); the Inbox lists
        # a decision only once it is escalated, as the orchestrator would do
        w.call(
            escalate_routine, w.manager, question, "needs your call", by="orchestrator",
            why="a name is a taste choice", recommendation="alpha",
        )  # fmt: skip
        failed = w.manual_run("Crash on start")
        w.fail(failed)
        # 083 T8 fix round 1: the failure question goes to the orchestrator first too
        # (b5032e47); escalated, it is the stuck run in Needs you again
        crash = w.call(w.core.pending_question_for, failed["id"])
        assert crash is not None, "the crash raised no failure question"
        w.call(
            escalate_routine, w.manager, crash.id, "needs your call", by="orchestrator",
            why="the builder stopped after an error", recommendation="retry",
        )  # fmt: skip
        w.send_notice(NOTICE)
        got = w.call(
            w.brain.call, "create_task", {"title": "Tidy the changelog", "repo": "app"}
        )
        assert not got.get("is_error"), got
        draft = json.loads(got["content"][0]["text"])["task_id"]
        w.settle()
        runs = w.api("GET", "/api/overview").json()["runs"]
        short = next(r["short_title"] for r in runs if r["id"] == build["id"])
        items = w.api("GET", "/api/inbox/items?cleared=false").json()["items"]
        q = next(i for i in items if i["question_id"] == question)
        return {
            "run_id": build["id"],
            "task_id": build["task_id"],
            "secret_run_id": secret["id"],
            "short_title": short,
            "question_key": q["key"],
            "question_title": q["title"],
            "approval_id": approval,
            "question_id": question,
            "failed_run_id": failed["id"],
            "draft_id": draft,
            "delivered_task_id": delivered,
            "now": w.clock.now.isoformat(),
        }

    async def world() -> dict[str, Any]:
        served.loop = asyncio.get_running_loop()
        async with lock:
            if not built:
                built.update(await asyncio.to_thread(build_all))
        return built

    control = APIRouter(prefix="/_test")

    @control.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @control.post("/scripted_build")
    async def scripted_build() -> dict[str, Any]:
        b = await world()
        keys = ("run_id", "task_id", "secret_run_id", "short_title", "now")
        return {k: b[k] for k in keys}

    @control.post("/inbox_world")
    async def inbox_world() -> dict[str, Any]:
        return await world()

    @control.post("/finish")
    async def finish(body: dict[str, Any]) -> dict[str, Any]:
        b = await world()
        facts = await asyncio.to_thread(server_facts, w, b, body["suite"])
        key = f"{body['suite']} {body['project']}"
        transcript = Transcript(w.tmp)
        transcript.alias(str(w.tmp.resolve()), "<tmp>")
        aliases = Aliases(transcript)
        aliases.scan(facts)
        for step in body["steps"]:
            aliases.scan(step)
            transcript.add(step.pop("step"), **step)
        transcript.add("server facts", **facts)
        entry = transcript.steps
        rendered = json.dumps(entry, sort_keys=True, indent=2) + "\n"
        whole = json.loads(ARTIFACT.read_text()) if ARTIFACT.exists() else {}
        if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
            whole[key] = entry
            ARTIFACT.write_text(json.dumps(whole, sort_keys=True, indent=2) + "\n")
        expected = json.dumps(whole.get(key), sort_keys=True, indent=2) + "\n"
        return {"match": rendered == expected, "rendered": rendered}

    app.include_router(control)
    return app


def server_facts(w: RPNoticeWorld, b: dict[str, Any], suite: str) -> dict[str, Any]:
    """What the server holds, Core values only (no times)."""
    if suite == "shell":
        events = w.activity(b["run_id"])
        secret = w.activity(b["secret_run_id"])
        return {
            "run_kinds": [e["kind"] for e in events],
            "run_steps": [
                [e["step"]["kind"], e["step"]["text"]] for e in events if e.get("step")
            ],
            "secret_in_activity": any(SECRET in json.dumps(e) for e in secret),
        }
    items = w.api("GET", "/api/inbox/items?cleared=false").json()["items"]
    grants = w.api("GET", "/api/grants").json()
    return {
        "inbox": [[i["section"], i["kind"], i["title"]] for i in items],
        "grants_in_force": [g["text"] for g in grants["active"]],
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8768)
    args = parser.parse_args()
    # A fresh world per run, left in place afterwards (nothing is deleted).
    state = Path(tempfile.mkdtemp(prefix="sb-rp-"))
    app = make_app(state, args.port)
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
