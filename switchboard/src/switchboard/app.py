import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from typing import Any

from fastapi import FastAPI

from switchboard.config import Config
from switchboard.core import capacity
from switchboard.core.runs import RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.web.api import api_router
from switchboard.web.pages import pages_router

TICK_SECONDS = 10
log = logging.getLogger(__name__)


def build(
    config: Config, runtimes: dict[str, Any] | None = None
) -> tuple[FastAPI, RunManager]:
    config.settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    core = Core(connect(config.settings.db_path))
    capacity.sync_accounts(core, config.accounts)
    if runtimes is None:
        from switchboard.runtimes.claude import ClaudeRuntime

        runtimes = {
            "claude": ClaudeRuntime(
                cli_path=config.settings.worker_cli, sandbox=config.settings.sandbox
            )
        }
    manager = RunManager(core, config, runtimes)
    for runtime in runtimes.values():
        runtime.callbacks = manager

    async def tick_forever() -> None:
        while True:
            await asyncio.sleep(TICK_SECONDS)
            try:
                await manager.pump_queue()
                await manager.check_stalls()
            except Exception:
                log.exception("switchboard tick failed; will retry")

    async def close_live_sessions() -> None:
        # Leave DB statuses alone so recover() resumes these runs on next boot.
        for run in core.list_runs(statuses=("running", "waiting", "idle")):
            runtime = runtimes.get(run.runtime)
            try:
                if runtime is not None and runtime.has_session(run.id):
                    await runtime.close(run.id)
            except Exception:
                log.exception("closing session of run %s failed", run.id)

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await manager.recover()
        await manager.pump_queue()
        ticker = asyncio.create_task(tick_forever())
        try:
            yield
        finally:
            ticker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await ticker
            await close_live_sessions()

    app = FastAPI(title="Switchboard", lifespan=lifespan)
    app.include_router(api_router(manager), prefix="/api")
    app.include_router(pages_router(manager))
    return app, manager
