"""The real daemon for the Phase 1 browser flow (web-ui/e2e/p1.spec.ts).

`uv run python -m tests.e2e.p1_server --port 8770` (Playwright starts it on a
free port). RPWorld (the real daemon, fakes only at the external boundaries)
serving the built dashboard, as rp_server does. Later Phase 1 tasks add their
worlds and controls here (fenced).

The world: a Claude account with a fresh usage reading, a Claude account whose
reading is 7 h old and a Codex account with a fresh one.

Test controls (test server only): `GET /_test/health`;
`POST /_test/capacity_world` -> `{now}`; `POST /_test/finish
{project, suite, steps}` -> `{match, rendered}`: the browser's steps plus the
server's facts as one entry of tests/e2e/artifacts/p1_browser.e2e.json, keyed
`"<suite> <project>"`; with SWITCHBOARD_UPDATE_ARTIFACTS=1 it rewrites it.

Failure modes the flow exposes (web-ui/e2e/p1.spec.ts):
1. the Accounts card has no capacity rows, or fewer than the accounts;
2. a 7 h old reading renders percents instead of "stale";
3. a fresh reading renders "stale".
"""

import argparse
import asyncio
import json
import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi import APIRouter, FastAPI

from switchboard.core import account_state as st
from tests.e2e import m4_harness
from tests.e2e.rp_harness import RPWorld
from tests.e2e.rp_server import DIST, ServedClient

ARTIFACT = Path(__file__).parent / "artifacts" / "p1_browser.e2e.json"
ACCOUNTS = ("claude-a", "claude-b", "codex-a")


def make_world(state: Path, port: int) -> tuple[RPWorld, FastAPI, ServedClient]:
    if not (DIST / "index.html").is_file():
        raise SystemExit(f"build the dashboard first (pnpm run build): {DIST}")
    w = RPWorld(state, pytest.MonkeyPatch(), accounts=ACCOUNTS)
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
        reset = datetime(2026, 10, 20, 14, 0, tzinfo=UTC)
        windows = [
            st.UsageWindow("session", 42, reset),
            st.UsageWindow("weekly", 61, reset),
        ]
        w.call(st.record_usage, w.core, "claude-b", windows)
        w.clock.advance(timedelta(hours=7))  # claude-b's reading is now 7 h old
        w.call(st.record_usage, w.core, "claude-a", windows)
        w.call(st.record_usage, w.core, "codex-a", windows[1:])
        return {"now": w.clock.now.isoformat()}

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

    @control.post("/capacity_world")
    async def capacity_world() -> dict[str, Any]:
        return await world()

    @control.post("/finish")
    async def finish(body: dict[str, Any]) -> dict[str, Any]:
        await world()
        rows = await asyncio.to_thread(
            lambda: w.api("GET", "/api/accounts").json()["capacity"]
        )
        facts = {
            "capacity": [
                [a["runtime"], a["alias"], a["usage_age_s"], len(a["windows"])]
                for a in rows
            ]
        }
        # P1 Task 10: the report suite's facts are the report API's
        if body["suite"] == "report" and reported:
            rep = await asyncio.to_thread(
                lambda: w.api("GET", f"/api/tasks/{reported['task_id']}/report").json()
            )
            facts = {
                "report": {
                    "title": rep["title"],
                    "pr_url": rep["pr_url"],
                    "slow": [s["step"] for s in rep["steps"] if s["slow"]],
                    "blocked": rep["blocked"],
                    "issues": rep["issues"],
                }
            }
        # end P1 Task 10
        entry = [*body["steps"], {"step": "server facts", **facts}]
        key = f"{body['suite']} {body['project']}"
        rendered = json.dumps(entry, sort_keys=True, indent=2) + "\n"
        whole = json.loads(ARTIFACT.read_text()) if ARTIFACT.exists() else {}
        if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
            whole[key] = entry
            ARTIFACT.write_text(json.dumps(whole, sort_keys=True, indent=2) + "\n")
        expected = json.dumps(whole.get(key), sort_keys=True, indent=2) + "\n"
        return {"match": rendered == expected, "rendered": rendered}

    # P1 Task 10: one delivery with a PR and a slow build, for the report page.
    reported: dict[str, Any] = {}

    def build_report() -> dict[str, Any]:
        tid = w.deliver_one("Queue answers 409")
        builds = w.rows(
            "SELECT id, created_at FROM workflow_steps WHERE kind = 'build'"
        )
        for step in builds:
            late = datetime.fromisoformat(step["created_at"]) + timedelta(hours=2)
            w.call(
                lambda step=step, late=late: w.core.conn.execute(
                    "UPDATE workflow_steps SET finished_at = ? WHERE id = ?",
                    (late.isoformat(timespec="seconds"), step["id"]),
                )
            )
        # 031 Task 14: the delivery's history rows; its PR is its receipt's
        return {"task_id": tid, "pr_url": "https://github.com/octo/app/pull/1"}

    @control.post("/report_world")
    async def report_world() -> dict[str, Any]:
        served.loop = asyncio.get_running_loop()
        async with lock:
            if not reported:
                reported.update(await asyncio.to_thread(build_report))
        return reported

    # end P1 Task 10
    app.include_router(control)
    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8770)
    args = parser.parse_args()
    state = Path(tempfile.mkdtemp(prefix="sb-p1-"))
    uvicorn.run(
        make_app(state, args.port),
        host="127.0.0.1",
        port=args.port,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
