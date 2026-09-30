import asyncio
import contextlib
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


def build(
    config: Config, runtimes: dict[str, Any] | None = None
) -> tuple[FastAPI, RunManager]:
    config.settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    core = Core(connect(config.settings.db_path))
    capacity.sync_accounts(core, config.accounts)
    if runtimes is None:
        from switchboard.runtimes.claude import ClaudeRuntime

        runtimes = {"claude": ClaudeRuntime()}
    manager = RunManager(core, config, runtimes)
    for runtime in runtimes.values():
        runtime.callbacks = manager

    async def tick_forever() -> None:
        while True:
            await asyncio.sleep(TICK_SECONDS)
            await manager.pump_queue()
            await manager.check_stalls()

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await manager.recover()
        await manager.pump_queue()
        ticker = asyncio.create_task(tick_forever())
        try:
            yield
        finally:
            ticker.cancel()

    app = FastAPI(title="Switchboard", lifespan=lifespan)
    app.include_router(api_router(manager), prefix="/api")
    app.include_router(pages_router(manager))
    return app, manager
