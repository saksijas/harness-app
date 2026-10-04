"""`GET /api/github`: is the daemon signed in to GitHub (M3c github login).

Read-only. The login itself never happens in the browser (the token must
never pass through the web app): when not signed in, `fix` is the CLI
command to run. gh's answer is cached CACHE_SECONDS (one probe at a time;
concurrent requests share it); only `configured`, `signed_in`, the
validated login name and `fix` leave this module, never gh's output.
"""

import asyncio
import time

from fastapi import APIRouter
from pydantic import BaseModel

from switchboard.config import Config
from switchboard.core import github_setup as gs
from switchboard.core.github import GitHubAuth, Runner, run_cmd

# Read at call time (tests change it).
CACHE_SECONDS = 30.0
RESTART = "then restart the daemon"


class GithubStatusOut(BaseModel):
    # gh_config_dir is set in the config the daemon started with.
    configured: bool
    signed_in: bool
    login: str | None
    # The CLI command to run when not signed in (never done from the browser).
    fix: str | None


def add_status_route(
    router: APIRouter,
    config: Config,
    auth: GitHubAuth | None,
    runner: Runner = run_cmd,
    config_hint: str | None = None,
) -> None:
    lock = asyncio.Lock()
    cache: dict[str, tuple[float, gs.GhStatus]] = {}

    def fix() -> str:
        name, _ = gs.current_user()  # the daemon runs as its own user
        return gs.login_fix(config, name, config_hint)

    async def probe(auth: GitHubAuth) -> gs.GhStatus:
        async with lock:
            hit = cache.get("status")
            if hit is not None and time.monotonic() - hit[0] < CACHE_SECONDS:
                return hit[1]
            status = await gs.probe(auth, runner)
            cache["status"] = (time.monotonic(), status)
            return status

    @router.get("/github")
    async def github_status() -> GithubStatusOut:
        if auth is None:
            return GithubStatusOut(
                configured=False,
                signed_in=False,
                login=None,
                fix=f"{fix()}, {RESTART}",
            )
        status = await probe(auth)
        return GithubStatusOut(
            configured=True,
            signed_in=status.signed_in,
            login=status.login if status.signed_in else None,
            fix=None if status.signed_in else fix(),
        )
