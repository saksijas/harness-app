"""049 Task 6: MCP servers installed from chat, on the dashboard (spec §9).

- `GET /api/mcp-installs?state=open|active|all`: rows without values (the
  scope, definition keys, package, state, tools, error, the re-pin diff and
  which keys are filled);
- `POST /api/mcp-installs/{id}/secrets` `{values: {key: value}}`: only
  declared keys, each one line of at most 8 KB; never echoed back;
- `POST /api/mcp-installs/{id}/approve|deny|retry|discard`.

404 unknown, 409 wrong state, 400 a bad value. Mounted by app.py under /api
with the login and same-origin guards.
"""

# 049 Task 6
from typing import Any, Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from switchboard.core import mcp_installs as mi
from switchboard.core.service import NotFound
from switchboard.steps import clean

MAX_LISTED = 100


class McpToolOut(BaseModel):
    name: str
    read_only: bool


class McpPackageOut(BaseModel):
    manager: str
    package: str
    version: str | None = None


class McpInstallOut(BaseModel):
    id: str
    scope: str
    scope_label: str
    name: str
    action: Literal["install", "remove"]
    transport: str
    command: str | None
    args: list[str]
    url: str | None
    env_keys: list[str]
    header_keys: list[str]
    filled_keys: list[str]
    package: McpPackageOut | None
    state: str
    tools: list[McpToolOut] | None
    error: str | None
    diff: dict[str, Any] | None
    created_at: str


class McpInstallsOut(BaseModel):
    installs: list[McpInstallOut]


class McpSecretsIn(BaseModel):
    values: dict[str, str] = Field(max_length=64)


def install_out(installer: mi.McpInstaller, row: mi.Install) -> McpInstallOut:
    d = row.definition
    pkg = row.package
    return McpInstallOut(
        id=row.id,
        scope=row.scope,
        scope_label=mi.scope_label(row.scope),
        name=row.name,
        action=row.action,  # type: ignore[arg-type]
        transport=d.get("transport") or "stdio",
        command=d.get("command"),
        args=[clean(a) for a in d.get("args") or ()],
        url=d.get("url"),
        env_keys=row.env_keys,
        header_keys=row.header_keys,
        filled_keys=sorted(mi.filled_keys(installer.config, row)),
        package=None
        if pkg is None
        else McpPackageOut(
            manager=pkg["manager"], package=pkg["package"], version=pkg.get("version")
        ),
        state=row.state,
        tools=None if row.tools is None else [McpToolOut(**t) for t in row.tools],
        error=clean(row.probe_error) if row.probe_error else None,
        diff=installer.diff(row),
        created_at=row.created_at,
    )


def mcp_installs_router(installer: mi.McpInstaller) -> APIRouter:
    router = APIRouter()
    core = installer.core

    def call(fn: Any, *args: Any) -> mi.Install:
        try:
            return fn(*args)
        except NotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except mi.WrongState as exc:
            raise HTTPException(409, str(exc)) from exc
        except mi.InstallError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.get("/mcp-installs")
    async def list_installs(
        state: Literal["open", "active", "all"] = "open",
    ) -> McpInstallsOut:
        states = {
            "open": mi.OPEN_STATES,
            "active": frozenset({"active"}),
            "all": None,
        }[state]
        rows = mi.list_installs(core, states)[-MAX_LISTED:]
        return McpInstallsOut(installs=[install_out(installer, r) for r in rows])

    def answer(row: mi.Install, kick: bool) -> McpInstallOut:
        if kick and row.state in mi.WORK_STATES:
            installer.kick(row.id)
        return install_out(installer, row)

    @router.post(
        "/mcp-installs/{install_id}/secrets", responses={400: {}, 404: {}, 409: {}}
    )
    async def secrets(install_id: str, body: McpSecretsIn) -> McpInstallOut:
        return answer(call(installer.save_secrets, install_id, body.values), True)

    @router.post("/mcp-installs/{install_id}/approve", responses={404: {}, 409: {}})
    async def approve(install_id: str) -> McpInstallOut:
        return answer(call(installer.approve, install_id, "operator"), False)

    @router.post("/mcp-installs/{install_id}/deny", responses={404: {}, 409: {}})
    async def deny(install_id: str) -> McpInstallOut:
        return answer(call(installer.deny, install_id, "operator"), False)

    @router.post("/mcp-installs/{install_id}/retry", responses={404: {}, 409: {}})
    async def retry(install_id: str) -> McpInstallOut:
        return answer(call(installer.retry, install_id), True)

    @router.post("/mcp-installs/{install_id}/discard", responses={404: {}, 409: {}})
    async def discard(install_id: str) -> McpInstallOut:
        return answer(call(installer.discard, install_id, "operator"), False)

    return router


# end 049 Task 6
