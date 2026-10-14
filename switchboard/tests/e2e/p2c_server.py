"""The real daemon for the Phase 2c browser checks (web-ui/e2e/p2c.spec.ts).

`uv run python -m tests.e2e.p2c_server --port 8765`: the Phase 2e world
(tests/e2e/p2e_server.py: the M2b world, the built dashboard, a fake agent
runtime, the real API) plus one control:

`POST /_test/helpers_world` -> `{phone|desktop: ids}`: the helper rows of
tests/e2e/p2c_world.py, seeded once (a second call returns the same ids).
"""

import argparse
import tempfile
from pathlib import Path

import uvicorn
from fastapi import APIRouter, FastAPI

from tests.e2e import p2c_world, p2e_server, p2e_tasks


def make_app(port: int, state: Path) -> FastAPI:
    app = p2e_server.make_app(port, state)
    core = app.state.core
    control = APIRouter(prefix="/_test")
    seeded: dict[str, dict[str, str]] = {}
    p2e_tasks.cool_all(core)

    @control.post("/helpers_world")
    async def helpers_world() -> dict[str, dict[str, str]]:
        if not seeded:
            seeded.update(p2c_world.seed(core))
        return seeded

    app.include_router(control)
    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    state = Path(tempfile.mkdtemp(prefix="sb-p2c-"))
    app = make_app(args.port, state)
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
