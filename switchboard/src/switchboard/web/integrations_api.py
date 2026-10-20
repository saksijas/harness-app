"""Pair Task 24: `GET /api/integrations`, Settings -> Integrations.

One read for the GitHub, Telegram and MCP rows. Linear's status stays
`GET /api/linear`.

- GitHub: signed in or not (gh's `auth status`, as `GET /api/github`), and
  per repo with `github` set the two probes of Task 15
  (`doctor.github_repos_checks`: push rights, branch protection) run through
  the daemon's gh. gh is asked at most once per INTEGRATIONS_CACHE_S; only
  words, the slug and a short cleaned detail leave this module.
- Telegram: status words and the newest `attention_items.sent_at`; never the
  token, its file's path or the chat id.
- MCP: per repo and runtime the servers the default branch defines
  (`.mcp.json`, `.codex/config.toml` at `default_rev`) united with the live
  pins; `last_used_at` is the newest `run.tool` event named `mcp__<name>__*`
  on a run of that repo's tasks with that runtime.
- Connectors (Connectors Task 8): one row per listed subscription connector
  and where it loads: the orchestrator's own session (Claude) and each repo
  with `connectors: true`; `last_used_at` from the orchestrator's tool
  events, or the repo's runs' `run.tool` events.

Mounted inside `api_router`, so every route has its login and same-origin
guards.
"""

import asyncio
import time
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel

from switchboard import doctor
from switchboard.core import github_setup as gs
from switchboard.core import mcp_pins
from switchboard.core.github import GitHubAuth, Runner, run_cmd
from switchboard.core.runs import RunManager
from switchboard.runtimes import connectors as connector_rules  # Connectors T8
from switchboard.steps import clean

INTEGRATIONS_CACHE_S = 60  # read at call time (tests change it)
# doctor's sync command runner: the one external boundary of the probes
RUNNER: doctor.Runner = doctor.run_command
RUNTIMES: tuple[Literal["claude", "codex"], ...] = ("claude", "codex")


class IntegrationGithubRepoOut(BaseModel):
    alias: str
    slug: str
    push: Literal["yes", "no", "unknown"]
    protection: Literal["protected", "unprotected", "unreadable"]
    detail: str


class GithubIntegrationOut(BaseModel):
    signed_in: bool
    login: str | None
    repos: list[IntegrationGithubRepoOut]


class TelegramOut(BaseModel):
    configured: bool
    chat_bound: bool
    last_sent_at: str | None


class McpRowOut(BaseModel):
    repo: str
    runtime: Literal["claude", "codex"]
    name: str
    defined: bool
    pinned: bool
    allow_mcp: bool
    last_used_at: str | None


# Connectors Task 8
class ConnectorRowOut(BaseModel):
    runtime: Literal["claude", "codex"]
    name: str
    scope: str  # "orchestrator" | "repo:<alias>"
    last_used_at: str | None


# end Connectors Task 8


class IntegrationsOut(BaseModel):
    github: GithubIntegrationOut
    telegram: TelegramOut
    mcp: list[McpRowOut]
    connectors: list[ConnectorRowOut] = []  # Connectors Task 8
    accounts_href: str = "/settings/accounts"


def _repo_rows(
    checks: list[doctor.Check], manager: RunManager
) -> list[IntegrationGithubRepoOut]:
    by_name = {c.name: c for c in checks}
    out: list[IntegrationGithubRepoOut] = []
    for repo in manager.config.repos:
        push = by_name.get(f"github push rights {repo.alias}")
        prot = by_name.get(f"github branch protection {repo.alias}")
        if push is None or prot is None:
            continue
        if not push.warn:
            push_word: Literal["yes", "no", "unknown"] = "yes"
        elif push.detail.startswith("unreadable"):
            push_word = "unknown"
        else:
            push_word = "no"
        if not prot.warn and "is protected" in prot.detail:
            prot_word: Literal["protected", "unprotected", "unreadable"] = "protected"
        elif prot.detail.startswith("unprotected"):
            prot_word = "unprotected"
        else:
            prot_word = "unreadable"
        shown = prot if push_word == "yes" else push
        out.append(
            IntegrationGithubRepoOut(
                alias=repo.alias,
                slug=str(repo.github),
                push=push_word,
                protection=prot_word,
                detail=_detail(shown.detail),
            )
        )
    return out


def _detail(text: str) -> str:
    """One cleaned line, bounded (steps.clean also redacts secrets)."""
    return clean(text)


def _newest_use(manager: RunManager, repo: str, runtime: str, name: str) -> str | None:
    escaped = name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    like = f"mcp\\_\\_{escaped}\\_\\_%"
    row = manager.core.conn.execute(
        "SELECT MAX(e.at) AS at FROM events e"
        " JOIN runs r ON r.id = e.subject_id AND e.subject_type = 'run'"
        " JOIN tasks t ON t.id = r.task_id"
        " WHERE e.kind = 'run.tool' AND t.repo = ? AND r.runtime = ?"
        " AND json_extract(e.data_json, '$.tool') LIKE ? ESCAPE '\\'",
        (repo, runtime, like),
    ).fetchone()
    return row["at"] if row is not None else None


def _defined(repo: object, runtime: str) -> set[str]:
    """Server names the repo's default branch defines (none when it cannot be
    read: no branch, a bad file)."""
    try:
        _, sha = mcp_pins.default_rev(repo)  # type: ignore[arg-type]
        read = (
            mcp_pins.read_claude_defs_at
            if runtime == "claude"
            else mcp_pins.read_codex_defs_at
        )
        return {d.name for d in read(repo, sha)}  # type: ignore[arg-type]
    except Exception:
        return set()


# Connectors Task 8
def _like(prefix: str) -> str:
    escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return escaped + "%"


def _connector_prefix(runtime: str, name: str) -> str:
    if runtime == "claude":
        return f"mcp__{connector_rules.claude_server(name)}__"
    return connector_rules.codex_tool_id(name, "")


def _orchestrator_use(manager: RunManager, prefix: str) -> str | None:
    row = manager.core.conn.execute(
        "SELECT MAX(at) AS at FROM events WHERE subject_type = 'orchestrator'"
        " AND kind = 'orchestrator.tool'"
        " AND json_extract(data_json, '$.tool') LIKE ? ESCAPE '\\'",
        (_like(prefix),),
    ).fetchone()
    return row["at"] if row is not None else None


def _repo_use(manager: RunManager, repo: str, runtime: str, prefix: str) -> str | None:
    row = manager.core.conn.execute(
        "SELECT MAX(e.at) AS at FROM events e"
        " JOIN runs r ON r.id = e.subject_id AND e.subject_type = 'run'"
        " JOIN tasks t ON t.id = r.task_id"
        " WHERE e.kind = 'run.tool' AND t.repo = ? AND r.runtime = ?"
        " AND json_extract(e.data_json, '$.tool') LIKE ? ESCAPE '\\'",
        (repo, runtime, _like(prefix)),
    ).fetchone()
    return row["at"] if row is not None else None


def connector_rows(manager: RunManager) -> list[ConnectorRowOut]:
    settings = manager.config.settings
    c = settings.connectors
    out: list[ConnectorRowOut] = []
    for runtime in RUNTIMES:
        for name in c.names(runtime):
            prefix = _connector_prefix(runtime, name)
            if runtime == "claude" and settings.orchestrator_on:
                out.append(
                    ConnectorRowOut(
                        runtime=runtime,
                        name=clean(name),
                        scope="orchestrator",
                        last_used_at=_orchestrator_use(manager, prefix),
                    )
                )
            for repo in manager.config.repos:
                if not repo.connectors:
                    continue
                out.append(
                    ConnectorRowOut(
                        runtime=runtime,
                        name=clean(name),
                        scope=f"repo:{repo.alias}",
                        last_used_at=_repo_use(manager, repo.alias, runtime, prefix),
                    )
                )
    return out


# end Connectors Task 8


def mcp_rows(manager: RunManager) -> list[McpRowOut]:
    """Blocking (git reads): run it off the event loop."""
    out: list[McpRowOut] = []
    for repo in manager.config.repos:
        for runtime in RUNTIMES:
            defined = _defined(repo, runtime)
            pinned = set(mcp_pins.live_pins(manager.core, repo.alias, runtime))
            for name in sorted(defined | pinned):
                out.append(
                    McpRowOut(
                        repo=repo.alias,
                        runtime=runtime,
                        name=clean(name),
                        defined=name in defined,
                        pinned=name in pinned,
                        allow_mcp=repo.allow_mcp,
                        last_used_at=_newest_use(manager, repo.alias, runtime, name),
                    )
                )
    return out


def integrations_router(
    manager: RunManager, auth: GitHubAuth | None, runner: Runner = run_cmd
) -> APIRouter:
    router = APIRouter()
    lock = asyncio.Lock()
    cache: dict[str, tuple[float, GithubIntegrationOut]] = {}

    async def github() -> GithubIntegrationOut:
        async with lock:
            hit = cache.get("github")
            if hit is not None and time.monotonic() - hit[0] < INTEGRATIONS_CACHE_S:
                return hit[1]
            signed_in, login = False, None
            if auth is not None:
                try:
                    status = await gs.probe(auth, runner)
                    signed_in = status.signed_in
                    login = status.login if status.signed_in else None
                except Exception:
                    signed_in, login = False, None
            checks = await asyncio.to_thread(
                doctor.github_repos_checks,
                manager.config,
                RUNNER,
                daemon_user=gs.current_user()[0],
            )
            got = GithubIntegrationOut(
                signed_in=signed_in, login=login, repos=_repo_rows(checks, manager)
            )
            cache["github"] = (time.monotonic(), got)
            return got

    @router.get("/integrations")
    async def get_integrations(request: Request) -> IntegrationsOut:
        settings = manager.config.settings
        sent = manager.core.conn.execute(
            "SELECT MAX(sent_at) AS at FROM attention_items"
        ).fetchone()
        return IntegrationsOut(
            github=await github(),
            telegram=TelegramOut(
                configured=getattr(request.app.state, "telegram", None) is not None,
                chat_bound=settings.telegram_chat_id is not None,
                last_sent_at=sent["at"] if sent is not None else None,
            ),
            mcp=await asyncio.to_thread(mcp_rows, manager),
            connectors=connector_rows(manager),  # Connectors Task 8
        )

    return router
