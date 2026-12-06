"""Pair Task 24: `GET /api/integrations`, Settings -> Integrations.

One read for the GitHub, Telegram and MCP rows. Linear's status stays
`GET /api/linear`.

- GitHub: signed in or not (gh's `auth status`, as `GET /api/github`), and
  per repo with `github` set the two probes of Task 15
  (`doctor.github_repos_checks`: push rights, branch protection) run through
  the daemon's gh. 083 S2: gh is asked only by the background refresher of
  the `integrations.github` snapshot (web/snapshots.py), never inside a
  request; the answer carries the snapshot's `as_of` and `refreshing`. Only
  words, the slug and a short cleaned detail leave this module.
- Telegram: status words and the newest `attention_items.sent_at`; never the
  token, its file's path or the chat id.
- MCP: per repo and runtime the servers the default branch defines
  (`.mcp.json`, `.codex/config.toml` at `default_rev`) united with the live
  pins; `last_used_at` is the newest `run.tool` event named `mcp__<name>__*`
  on a run of that repo's tasks with that runtime.
  H3: the definitions (git reads) are the `integrations.mcp` snapshot's,
  refreshed with the GitHub one; a read before its first fill has no MCP
  rows and says `refreshing`.
- Connectors (Connectors Task 8): one row per listed subscription connector
  and where it loads: the orchestrator's own session (Claude) and each repo
  with `connectors: true`; `last_used_at` from the orchestrator's tool
  events, or the repo's runs' `run.tool` events.

Mounted inside `api_router`, so every route has its login and same-origin
guards.
"""

import asyncio
import weakref  # fullaccess
from typing import Any, Literal  # fullaccess: Any

from fastapi import APIRouter, Request
from pydantic import BaseModel

from switchboard import doctor
from switchboard.core import github_setup as gs
from switchboard.core import mcp_pins
from switchboard.core.github import GitHubAuth, Runner, run_cmd
from switchboard.core.runs import RunManager
from switchboard.core.store import iso
from switchboard.runtimes import connectors as connector_rules  # Connectors T8
from switchboard.steps import clean
from switchboard.web.snapshots import (
    REFRESH_TIMEOUT_S,
    Snapshot,
    SnapshotError,
    Snapshots,
)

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


# orchestrator first: the status counts (workflow/routine.routing_counts)
class RoutedOut(BaseModel):
    orchestrator: int
    operator: int


class QuestionRoutingOut(BaseModel):
    days: int
    orchestrator_answered: int
    reached_operator: int
    escalated: int
    by_kind: dict[str, RoutedOut]


# end orchestrator first


class IntegrationsOut(BaseModel):
    github: GithubIntegrationOut
    telegram: TelegramOut
    mcp: list[McpRowOut]
    connectors: list[ConnectorRowOut] = []  # Connectors Task 8
    accounts_href: str = "/settings/accounts"
    # 083 S2: when the GitHub rows were read (None: not yet), and whether a
    # refresh is running
    as_of: str | None = None
    refreshing: bool = False
    refresh_error: str | None = None  # fix round 1: the last refresh's failure
    # end 083 S2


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


# H3: the git reads (default_rev, cat-file: four per repo and runtime) left
# the request for the `integrations.mcp` snapshot; a read joins its names with
# the live pins and last use, both Core's own rows.
McpDefs = dict[tuple[str, str], frozenset[str]]


def mcp_defs(manager: RunManager) -> McpDefs:
    """Blocking (git reads): the snapshot's fetch runs it off the event loop."""
    return {
        (repo.alias, runtime): frozenset(_defined(repo, runtime))
        for repo in manager.config.repos
        for runtime in RUNTIMES
    }


def mcp_rows(manager: RunManager, defs: McpDefs) -> list[McpRowOut]:
    """Core reads only: `defs` is the snapshot's."""
    out: list[McpRowOut] = []
    for repo in manager.config.repos:
        for runtime in RUNTIMES:
            defined = defs.get((repo.alias, runtime), frozenset())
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


# end H3


# fullaccess: the snapshot is shared by the route and the orchestrator's
# `integrations_status` tool (one gh snapshot per daemon).
class IntegrationsReader:
    """083 S2: GitHub's probes live in a snapshot a background refresher
    fills; the rest is read fresh from Core on every call."""

    def __init__(
        self,
        manager: RunManager,
        auth: GitHubAuth | None,
        runner: Runner,
        snapshots: Snapshots | None = None,
    ):
        self.manager, self.auth, self.runner = manager, auth, runner
        self.github_snap: Snapshot[GithubIntegrationOut] = Snapshot(
            "integrations.github",
            self._fetch_github,
            GithubIntegrationOut(signed_in=False, login=None, repos=[]),
            clock=manager.core.clock,
            timeout=REFRESH_TIMEOUT_S,
        )
        # H3: the default branches' MCP definitions (git reads)
        self.mcp_snap: Snapshot[McpDefs | None] = Snapshot(
            "integrations.mcp",
            self._fetch_mcp,
            None,
            clock=manager.core.clock,
            timeout=REFRESH_TIMEOUT_S,
        )
        # end H3
        if snapshots is not None:
            snapshots.add(self.github_snap)
            snapshots.add(self.mcp_snap)  # H3
        # fix round 1: the doctor probes' thread; one at a time (a timed-out
        # refresh leaves it running, and a thread cannot be cancelled)
        self._probes: asyncio.Future[list[doctor.Check]] | None = None
        self._defs: asyncio.Future[McpDefs] | None = None  # H3

    # H3: one at a time, like the probes (a thread cannot be cancelled)
    async def _fetch_mcp(self) -> McpDefs:
        if self._defs is not None and not self._defs.done():
            raise SnapshotError("the last MCP read is still running")
        self._defs = asyncio.ensure_future(asyncio.to_thread(mcp_defs, self.manager))
        return await asyncio.shield(self._defs)

    # end H3

    async def _fetch_github(self) -> GithubIntegrationOut:
        manager, auth, runner = self.manager, self.auth, self.runner
        signed_in, login = False, None
        if auth is not None:
            try:
                status = await gs.probe(auth, runner)
                signed_in = status.signed_in
                login = status.login if status.signed_in else None
            except Exception:
                signed_in, login = False, None
        if self._probes is not None and not self._probes.done():
            raise SnapshotError("the last GitHub check is still running")
        self._probes = asyncio.ensure_future(
            asyncio.to_thread(
                doctor.github_repos_checks,
                manager.config,
                RUNNER,
                daemon_user=gs.current_user()[0],
            )
        )
        # shielded: a timeout ends this wait, not the future, which stays
        # pending until the thread has returned
        checks = await asyncio.shield(self._probes)
        return GithubIntegrationOut(
            signed_in=signed_in, login=login, repos=_repo_rows(checks, manager)
        )

    async def snapshot(
        self, *, telegram_configured: bool, wait: bool = False
    ) -> IntegrationsOut:
        """`wait`: fill the GitHub snapshot first when it never was (the
        orchestrator's tool; a request never waits)."""
        manager = self.manager
        settings = manager.config.settings
        if wait:
            await self.github_snap.ready()
            await self.mcp_snap.ready()  # H3
        github, as_of, refreshing = self.github_snap.get()
        # H3: before the first fill there are no MCP rows (a pin alone would
        # read "not on the default branch"); `refreshing` covers both
        defs, _, mcp_refreshing = self.mcp_snap.get()
        refreshing = refreshing or mcp_refreshing
        # end H3
        sent = manager.core.conn.execute(
            "SELECT MAX(sent_at) AS at FROM attention_items"
        ).fetchone()
        return IntegrationsOut(
            github=github,
            telegram=TelegramOut(
                configured=telegram_configured,
                chat_bound=settings.telegram_chat_id is not None,
                last_sent_at=sent["at"] if sent is not None else None,
            ),
            mcp=mcp_rows(manager, defs) if defs is not None else [],  # H3
            connectors=connector_rows(manager),  # Connectors Task 8
            as_of=iso(as_of) if as_of is not None else None,  # 083 S2
            refreshing=refreshing,  # 083 S2
            refresh_error=self.github_snap.last_error
            or self.mcp_snap.last_error,  # fix round 1; H3
        )


_READERS: "weakref.WeakKeyDictionary[RunManager, IntegrationsReader]" = (
    weakref.WeakKeyDictionary()
)


def reader_for(
    manager: RunManager,
    auth: GitHubAuth | None,
    runner: Runner = run_cmd,
    snapshots: Snapshots | None = None,
) -> IntegrationsReader:
    """The daemon's one reader (and gh snapshot) for `manager`."""
    got = _READERS.get(manager)
    if got is None:
        got = _READERS[manager] = IntegrationsReader(manager, auth, runner, snapshots)
    elif snapshots is not None and got.github_snap.name not in snapshots.by_name:
        snapshots.add(got.github_snap)
        snapshots.add(got.mcp_snap)  # H3
    return got


async def integrations_snapshot(
    manager: RunManager,
    auth: GitHubAuth | None,
    runner: Runner = run_cmd,
    *,
    telegram_configured: bool,
) -> IntegrationsOut:
    """The orchestrator's `integrations_status`: it waits for a first fill."""
    return await reader_for(manager, auth, runner).snapshot(
        telegram_configured=telegram_configured, wait=True
    )


def status_words(snap: IntegrationsOut, linear: Any) -> dict[str, Any]:
    """The orchestrator's view: status words only. Never a token, a token
    file's path or the chat id; GitHub's per-repo detail lines are left out
    (a gh message can name a path). `linear`: web/linear_api.LinearStatusOut."""
    if not linear.on:
        linear_status = "off"
    elif linear.last_error or not linear.signed_in:
        linear_status = "error"
    else:
        linear_status = "on"
    # fix round 1: GitHub never read is "unknown", not "not signed in"
    known = snap.as_of is not None
    return {
        "github": {
            "status": "read" if known else "unknown",
            "refreshing": snap.refreshing,
            "refresh_error": snap.refresh_error,
            "signed_in": snap.github.signed_in if known else None,
            "login": snap.github.login,
            "repos": [
                {
                    "alias": r.alias,
                    "slug": r.slug,
                    "push": r.push,
                    "protection": r.protection,
                }
                for r in snap.github.repos
            ],
        },
        "telegram": snap.telegram.model_dump(),
        "mcp": [r.model_dump() for r in snap.mcp],
        "connectors": [r.model_dump() for r in snap.connectors],
        "linear": {
            "status": linear_status,
            "configured": linear.configured,
            "signed_in": linear.signed_in,
            "last_poll_at": linear.last_poll_at,
            "open": linear.open,
        },
    }


# end fullaccess


def integrations_router(
    manager: RunManager,
    auth: GitHubAuth | None,
    runner: Runner = run_cmd,
    snapshots: Snapshots | None = None,  # 083 S2
) -> APIRouter:
    router = APIRouter()
    reader = reader_for(manager, auth, runner, snapshots)  # fullaccess: shared

    @router.get("/integrations")
    async def get_integrations(request: Request) -> IntegrationsOut:
        return await reader.snapshot(
            telegram_configured=getattr(request.app.state, "telegram", None)
            is not None
        )

    # 083 S2: Refresh starts the snapshot's refresh and answers at once
    @router.post("/integrations/refresh", status_code=202)
    async def refresh_integrations(request: Request) -> IntegrationsOut:
        reader.github_snap.kick()
        reader.mcp_snap.kick()  # H3
        return await get_integrations(request)

    # end 083 S2

    # orchestrator first: who workers' questions ended with
    @router.get("/question-routing")
    async def get_question_routing() -> QuestionRoutingOut:
        from switchboard.workflow.routine import routing_counts

        return QuestionRoutingOut(**routing_counts(manager.core))

    # end orchestrator first

    return router
