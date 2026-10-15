"""The real daemon for the Phase 2e browser checks (web-ui/e2e/p2e.spec.ts).

`uv run python -m tests.e2e.p2e_server --port 8765`: the M2b world
(tests/e2e/m2b_server.py: the built dashboard, a fake agent runtime, the
real API and its Tailscale and same-origin checks) plus one control:

`POST /_test/task_states` -> `{world: task id}`: P2e Task 4's ten tasks, one
per state of the plan's Review Focus 2 (tests/e2e/p2e_tasks.py). Seeded once;
a second call returns the same ids (the desktop project reuses the phone's).

`POST /_test/finish_states {project, pages}` -> `{match, rendered}`: what the
browser read on each task page (pill, sentence, action, stepper, open card,
the phone's first screen) as the `project` entry of
tests/e2e/artifacts/p2e_task_page.e2e.json; with SWITCHBOARD_UPDATE_ARTIFACTS=1
it rewrites that entry, otherwise it compares.

P2e Task 5: `POST /_test/home_world` -> `{world: task id}` (Task 4's states
plus tests/e2e/p2e_home_world.py), and `POST /_test/finish_home {project,
steps}` -> `{match, rendered}` for tests/e2e/artifacts/p2e_home_browser.e2e.json.
Every account cools down from start-up (p2e_tasks.cool_all), so capacity
reads the same whatever test runs first.
"""

import argparse
import json
import os
import tempfile
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import APIRouter, FastAPI

from tests.e2e import m2b_server, p2e_home_world, p2e_tasks  # P2e Task 5: home world

ARTIFACT = Path(__file__).parent / "artifacts" / "p2e_task_page.e2e.json"
# P2e Task 5
HOME_ARTIFACT = Path(__file__).parent / "artifacts" / "p2e_home_browser.e2e.json"


def make_app(port: int, state: Path) -> FastAPI:
    app = m2b_server.make_app(port, state)
    core = app.state.core
    control = APIRouter(prefix="/_test")
    seeded: dict[str, str] = {}
    p2e_tasks.cool_all(core)  # P2e Task 5: the same capacity for every test
    home: dict[str, str] = {}  # P2e Task 5

    @control.post("/task_states")
    async def task_states() -> dict[str, str]:
        if not seeded:
            seeded.update(p2e_tasks.seed(core))
        return seeded

    @control.post("/finish_states")
    async def finish_states(body: dict[str, Any]) -> dict[str, Any]:
        saved = json.loads(ARTIFACT.read_text()) if ARTIFACT.exists() else {}
        entry = json.dumps(body["pages"], sort_keys=True, indent=2)
        if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
            saved[body["project"]] = body["pages"]
            ARTIFACT.write_text(json.dumps(saved, sort_keys=True, indent=2) + "\n")
        expected = json.dumps(saved.get(body["project"]), sort_keys=True, indent=2)
        return {"match": entry == expected, "rendered": entry}

    # P2e Task 5: Home's world (Task 4's states plus a watched PR and a usage
    # reading), seeded once; and Home's artifact, one entry per project.
    @control.post("/home_world")
    async def home_world() -> dict[str, str]:
        if not seeded:
            seeded.update(p2e_tasks.seed(core))
        if not home:
            home.update(p2e_home_world.seed(core))
        return {**seeded, **home}

    @control.post("/finish_home")
    async def finish_home(body: dict[str, Any]) -> dict[str, Any]:
        saved = json.loads(HOME_ARTIFACT.read_text()) if HOME_ARTIFACT.exists() else {}
        entry = json.dumps(body["steps"], sort_keys=True, indent=2)
        if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
            saved[body["project"]] = body["steps"]
            HOME_ARTIFACT.write_text(json.dumps(saved, sort_keys=True, indent=2) + "\n")
        expected = json.dumps(saved.get(body["project"]), sort_keys=True, indent=2)
        return {"match": entry == expected, "rendered": entry}

    # end P2e Task 5
    # P2e Task 10 fix round 1: a stack review for the route sweep
    stack: dict[str, str] = {}

    @control.post("/stack_review")
    async def stack_review() -> dict[str, str]:
        if not stack:
            stack["id"] = p2e_tasks.seed_stack_review(core)
        return stack

    # end P2e Task 10 fix round 1
    app.include_router(control)
    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    state = Path(tempfile.mkdtemp(prefix="sb-p2e-"))  # left in place afterwards
    app = make_app(args.port, state)
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
