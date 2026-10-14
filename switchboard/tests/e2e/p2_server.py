"""The real daemon for the Phase 2 browser flow (web-ui/e2e/p2.spec.ts).

`uv run python -m tests.e2e.p2_server --port 8780` (Playwright starts it on a
free port). `P2World` (the real daemon, fakes only at the external
boundaries) serving the built dashboard, as p1_server does.

The world: two manual PR watches, `octo/app#7` (watching, two open comments,
checks passed) and `octo/app#9` (parked after five failed reads).

Test controls (test server only): `GET /_test/health`;
`POST /_test/watch_world` -> `{now}`; `POST /_test/finish {project, suite,
steps}` -> `{match, rendered}`: the browser's steps plus the server's facts
(the watch rows) as one entry of tests/e2e/artifacts/p2_browser.e2e.json,
keyed `"<suite> <project>"`; with SWITCHBOARD_UPDATE_ARTIFACTS=1 it rewrites
it. Whatever a test changes it puts back before it ends, so the second
project (desktop) finds the same world.

Failure modes the flow exposes (web-ui/e2e/p2.spec.ts):
1. the Inbox lists no watch, or lists a stopped one;
2. Stop does not stop the watch on the server, or leaves the row;
3. a parked watch has no Re-watch, or Re-watch leaves it parked;
4. the list scrolls the page sideways at 390px.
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
from fastapi import APIRouter, FastAPI

from tests.e2e import m4_harness
from tests.e2e.p2_harness import P2World
from tests.e2e.rp_server import DIST, ServedClient

ARTIFACT = Path(__file__).parent / "artifacts" / "p2_browser.e2e.json"


def make_world(state: Path, port: int) -> tuple[P2World, FastAPI, ServedClient]:
    if not (DIST / "index.html").is_file():
        raise SystemExit(f"build the dashboard first (pnpm run build): {DIST}")
    w = P2World(state, pytest.MonkeyPatch())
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
        seven = w.watch_manual(7)
        nine = w.call(
            lambda: w.core.start_watch(
                slug="octo/app", number=9, url="https://github.com/octo/app/pull/9",
                task_id=None, origin="manual", settings=w.config.settings.pr_watch,
            )[0].id
        )  # fmt: skip
        w.call(
            lambda: w.core.conn.execute(
                "UPDATE pr_watches SET checks = 'passed', pr_state = 'OPEN'"
                " WHERE id = ?",
                (seven,),
            )
        )
        w.call(
            lambda: w.core.conn.execute(
                "UPDATE pr_watches SET state = 'parked', errors = 5,"
                " last_error = 'failed' WHERE id = ?",
                (nine,),
            )
        )
        w.call(
            lambda: w.core.conn.executemany(
                "INSERT INTO pr_watch_items (watch_id, kind, gh_id, author,"
                " association, body, created_at, baseline)"
                " VALUES (?, 'issue_comment', ?, 'alice', 'MEMBER', 'x', ?, 0)",
                [(seven, 1, "2026-10-05T09:00:00+00:00"),
                 (seven, 2, "2026-10-05T09:00:00+00:00")],
            )
        )  # fmt: skip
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

    @control.post("/watch_world")
    async def watch_world() -> dict[str, Any]:
        out = await world()
        # put the world back for the second project
        await asyncio.to_thread(
            lambda: w.call(
                lambda: w.core.conn.execute(
                    "UPDATE pr_watches SET state = CASE number WHEN 9 THEN 'parked'"
                    " ELSE 'watching' END, stop_reason = NULL, errors ="
                    " CASE number WHEN 9 THEN 5 ELSE 0 END, last_error ="
                    " CASE number WHEN 9 THEN 'failed' ELSE NULL END"
                )
            )
        )
        return out

    @control.post("/finish")
    async def finish(body: dict[str, Any]) -> dict[str, Any]:
        await world()
        rows = await asyncio.to_thread(w.watch_rows)
        facts = {
            "watches": [
                [r["number"], r["state"], r["stop_reason"], r["errors"]] for r in rows
            ]
        }
        entry = [*body["steps"], {"step": "server facts", **facts}]
        key = f"{body['suite']} {body['project']}"
        rendered = json.dumps(entry, sort_keys=True, indent=2) + "\n"
        whole = json.loads(ARTIFACT.read_text()) if ARTIFACT.exists() else {}
        if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
            whole[key] = entry
            ARTIFACT.write_text(json.dumps(whole, sort_keys=True, indent=2) + "\n")
        expected = json.dumps(whole.get(key), sort_keys=True, indent=2) + "\n"
        return {"match": rendered == expected, "rendered": rendered}

    app.include_router(control)
    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8780)
    args = parser.parse_args()
    state = Path(tempfile.mkdtemp(prefix="sb-p2-"))
    uvicorn.run(
        make_app(state, args.port),
        host="127.0.0.1",
        port=args.port,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
