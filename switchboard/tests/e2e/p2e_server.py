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
"""

import argparse
import json
import os
import tempfile
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import APIRouter, FastAPI

from tests.e2e import m2b_server, p2e_tasks

ARTIFACT = Path(__file__).parent / "artifacts" / "p2e_task_page.e2e.json"


def make_app(port: int, state: Path) -> FastAPI:
    app = m2b_server.make_app(port, state)
    core = app.state.core
    control = APIRouter(prefix="/_test")
    seeded: dict[str, str] = {}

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
