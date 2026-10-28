"""The M4 world served by uvicorn for the browser flows (031 Task 14: moved
from the deleted `m4_server`, whose Deliver flow went with Deliver).
`BrowserWorld` is Task 18's `World` (tests/e2e/m4_harness.py) whose `call`
runs on the daemon's own loop and whose app serves the built dashboard
(`DIST`). The m4b, m4l, p2b and mockups servers build on it."""

import asyncio
from pathlib import Path
from typing import Any

import yaml
from fastapi import FastAPI

from switchboard.app import build
from switchboard.config import load_config
from switchboard.orchestrator.tools import OrchestratorTools
from tests.e2e.m4_harness import ScriptedBrain, World

ROOT = Path(__file__).resolve().parents[2]  # switchboard/
DIST = ROOT / "web-ui" / "dist"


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
            monotonic=self.tick,
            mockup_renderer=self.mockup_renderer,  # mockups Task 6
        )
        self.app, self.manager = app, manager
        self.core = manager.core
        self.engine = app.state.engine
        return app
