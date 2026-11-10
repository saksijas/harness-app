"""Pair Task 22: /api/issues, the Issues page.

`GET /issues?tab=all|me|prs|issues` is one list of GitHub issues and PRs
(every repo with a `github` slug) and Linear issues. It reads through the
existing read-only paths (`IssuesApi.list_updated`/`viewer_login`, whose argv
the allowlist checks, and `LinearClient.discover`/`viewer`, whose GraphQL
documents are fixed), and caches the whole answer for ISSUES_CACHE_S, so
opening the page twice asks GitHub and Linear once. The tab filters the
cached rows.

`POST /issues/start {"ref"}` is the operator's own chat message `Start work
on <ref>.` (ruling S10): the orchestrator then calls `open_task` with the
`issue` (031 Task 14; Deliver's issue tools before), which reads the issue fenced
and links the task to it.
The message carries only the ref that matched REF_RE and a row of the cached
list, never the issue's text (L5).

Issue text is untrusted: titles go through `steps.clean` (one plain line,
tags and controls removed); URLs are rebuilt from the slug and number (GitHub)
or the stored workspace (Linear); assignees are cleaned logins; a source's
failure is one fixed sentence, never the provider's text.

Test seam: `app.state.issues_sources`, when set, is a callable returning
`(IssuesApi | None, LinearClient | None, [problems])` and replaces the
daemon's own sources (tests/e2e/look_server.py).
"""

import asyncio
import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from switchboard.config import Config
from switchboard.core.github import GitHubAuth, Runner, run_cmd
from switchboard.core.service import Core
from switchboard.core.store import iso
from switchboard.github_issues.api import IssuesApi
from switchboard.linear import auth as linear_auth
from switchboard.linear.brief import route as linear_route
from switchboard.linear.client import (
    LinearAuthError,
    LinearClient,
    LinearError,
    LinearRateLimited,
)
from switchboard.prwatch.gh_reads import RateLimited, ReadError
from switchboard.steps import clean
from switchboard.web import cards
from switchboard.web.linear_api import issue_url as linear_issue_url

ISSUES_CACHE_S = 60
LINEAR_PAGES = 2
REF_RE = re.compile(
    r"^(github:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[0-9]+|linear:[A-Z][A-Z0-9]*-[0-9]+)$"
)
_STATE_WORDS = {
    "needs_you": "Needs you",
    "working": "Working",
    "done": "Done",
    "idle": "Idle",
}
Tab = Literal["all", "me", "prs", "issues"]


class IssueRowOut(BaseModel):
    ref: str  # "github:o/r#12" | "linear:ENG-12"
    source: Literal["github", "linear"]
    kind: Literal["issue", "pr"]
    repo: str | None  # the alias whose `github` slug matches; Linear: the routed repo
    title: str  # steps.clean: one plain line
    url: str
    assignees: list[str]
    mine: bool
    status: str  # "Open" | "Open PR" | Linear's state | a linked task's stage word
    updated_at: str
    task_id: str | None


class IssuesOut(BaseModel):
    rows: list[IssueRowOut]
    fetched_at: str
    problems: list[str]


class StartIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ref: str = Field(max_length=200)


class StartedOut(BaseModel):
    status: Literal["queued"]


# --- one source's failure, in our words ---------------------------------------


def _utc(when: datetime | str | None) -> str:
    if isinstance(when, str):
        try:
            when = datetime.fromisoformat(when.replace("Z", "+00:00"))
        except ValueError:
            return ""
    return f" until {when:%H:%M} UTC" if when is not None else ""


def _gh_problem(exc: Exception) -> str:
    if isinstance(exc, RateLimited):
        return f"GitHub: rate limited{_utc(exc.retry_at)}"
    if isinstance(exc, ReadError):
        if exc.kind == "auth":
            return "GitHub: not signed in"
        if exc.kind == "timeout":
            return "GitHub: timed out"
    return "GitHub: could not be read"


def _linear_problem(exc: Exception) -> str:
    if isinstance(exc, LinearAuthError):
        return "Linear: not signed in"
    if isinstance(exc, LinearRateLimited):
        return f"Linear: rate limited{_utc(exc.reset_at)}"
    return "Linear: could not be read"


def _plain(values: Any) -> list[str]:
    out = [clean(v) for v in values]
    return [v for v in out if v]


# --- the rows ------------------------------------------------------------------


async def _github_rows(
    config: Config, gh: IssuesApi, problems: list[str]
) -> list[IssueRowOut]:
    repos = {}
    for repo in config.repos:
        if repo.github and repo.github.casefold() not in repos:
            repos[repo.github.casefold()] = repo
    if not repos:
        return []
    viewer: str | None = None
    try:
        viewer = (await gh.viewer_login()).casefold()
    except (ReadError, RateLimited) as exc:
        problems.append(_gh_problem(exc))
        if isinstance(exc, RateLimited) or exc.kind == "auth":
            return []
    rows: list[IssueRowOut] = []
    for repo in repos.values():
        slug = repo.github or ""
        try:
            listed = await gh.list_updated(
                slug, label=None, assignee=None, since=None, include_prs=True
            )
        except (ReadError, RateLimited) as exc:
            line = _gh_problem(exc)
            if line not in problems:
                problems.append(line)
            if isinstance(exc, RateLimited) or exc.kind == "auth":
                break
            continue
        if listed.truncated:
            problems.append(f"GitHub: {slug} has more open items than are shown")
        for item in listed.issues:
            logins = _plain(item.assignees)
            rows.append(
                IssueRowOut(
                    ref=f"github:{slug}#{item.number}",
                    source="github",
                    kind="pr" if item.is_pr else "issue",
                    repo=repo.alias,
                    title=clean(item.title) or f"{slug}#{item.number}",
                    url=f"https://github.com/{slug}/"
                    f"{'pull' if item.is_pr else 'issues'}/{item.number}",
                    assignees=logins,
                    mine=viewer is not None
                    and viewer in {a.casefold() for a in logins},
                    status="Open PR" if item.is_pr else "Open",
                    updated_at=clean(item.updated_at),
                    task_id=None,
                )
            )
    return rows


async def _linear_rows(
    config: Config, client: LinearClient, problems: list[str]
) -> list[IssueRowOut]:
    label = config.settings.linear.label
    rows: list[IssueRowOut] = []
    try:
        me = await client.viewer()
        after: str | None = None
        for _ in range(LINEAR_PAGES):
            page = await client.discover(label=label, since=None, after=after)
            for node in page.nodes:
                mine = node.assignee_id is not None and node.assignee_id == me.id
                routed = linear_route(node, config.repos)
                rows.append(
                    IssueRowOut(
                        ref=f"linear:{node.identifier}",
                        source="linear",
                        kind="issue",
                        repo=routed.repo,
                        title=clean(node.title) or node.identifier,
                        url=linear_issue_url(node.identifier, node.url) or "",
                        assignees=(
                            _plain([me.name])
                            if mine
                            else (["Someone else"] if node.assignee_id else [])
                        ),
                        mine=mine,
                        status=clean(node.state_name) or "Open",
                        updated_at=clean(node.updated_at),
                        task_id=None,
                    )
                )
            if not page.has_next or page.end_cursor is None:
                break
            after = page.end_cursor
    except LinearError as exc:
        problems.append(_linear_problem(exc))
        return []
    return rows


async def issue_rows(
    core: Core,
    config: Config,
    gh: IssuesApi | None,
    linear: LinearClient | None,
    *,
    problems: list[str] | None = None,
) -> IssuesOut:
    """Every GitHub issue and PR of the repos with a `github` slug, and every
    Linear issue carrying the intake label, each source read on its own: one
    that fails leaves the other's rows and adds one problem line. `problems`
    are lines the caller already has (a source that could not even start)."""
    lines = list(problems or [])
    rows: list[IssueRowOut] = []
    if gh is not None:
        rows += await _github_rows(config, gh, lines)
    elif any(r.github for r in config.repos):
        lines.append("GitHub: not signed in")
    if linear is not None:
        rows += await _linear_rows(config, linear, lines)
    rows.sort(key=lambda r: r.updated_at, reverse=True)  # stable: ties keep order
    return IssuesOut(rows=rows, fetched_at=iso(core.clock()), problems=lines)


def _links(core: Core, config: Config) -> dict[str, tuple[str, str]]:
    """ref -> (task id, stage word) of the tasks made from an issue."""
    found = core.conn.execute(
        "SELECT id, github_issue, linear_id FROM tasks"
        " WHERE github_issue IS NOT NULL OR linear_id IS NOT NULL ORDER BY rowid"
    ).fetchall()
    refs: dict[str, str] = {}
    for r in found:
        if r["github_issue"]:
            refs[f"github:{r['github_issue']}".casefold()] = r["id"]
        if r["linear_id"]:
            refs[f"linear:{r['linear_id']}".casefold()] = r["id"]
    states = {
        c.task_id: _STATE_WORDS.get(c.state, "Open")
        for c in cards.cards_for(core, config, set(refs.values()), core.clock())
    }
    return {k: (t, states.get(t, "Open")) for k, t in refs.items()}


def linked(core: Core, config: Config, out: IssuesOut) -> IssuesOut:
    """`out` with each row's task and stage word from the tasks table (read
    on every request: a Start shows at once, whatever the cache holds)."""
    links = _links(core, config)
    rows = []
    for row in out.rows:
        hit = links.get(row.ref.casefold())
        rows.append(
            row.model_copy(update={"task_id": hit[0], "status": hit[1]}) if hit else row
        )
    return out.model_copy(update={"rows": rows})


def tab_rows(rows: list[IssueRowOut], tab: Tab) -> list[IssueRowOut]:
    if tab == "me":
        return [r for r in rows if r.mine]
    if tab == "prs":
        return [r for r in rows if r.kind == "pr"]
    if tab == "issues":
        return [r for r in rows if r.kind == "issue"]
    return rows


# --- the daemon's own sources --------------------------------------------------

Sources = Callable[[], tuple[IssuesApi | None, LinearClient | None, list[str]]]


def daemon_sources(
    config: Callable[[], Config],
    github: Callable[[], GitHubAuth | None],
    runner: Runner,
    linear: Callable[[], Any] | None,
) -> Sources:
    def make() -> tuple[IssuesApi | None, LinearClient | None, list[str]]:
        auth = github()
        gh = None if auth is None else IssuesApi(auth, runner)
        problems: list[str] = []
        client: LinearClient | None = None
        intake = linear() if linear is not None else None
        if intake is not None:
            key = linear_auth.read_key(config())
            if key.key is None:
                if key.fingerprint != "off":
                    problems.append("Linear: not signed in")
            elif intake.status().paused_for(key):
                problems.append("Linear: not signed in")
            else:
                try:
                    client = LinearClient(key.key, transport=intake.transport)
                except LinearAuthError:
                    problems.append("Linear: not signed in")
        return gh, client, problems

    return make


def issues_router(
    core: Core,
    config: Callable[[], Config],
    chat: Callable[[str], Awaitable[None]] | None,
    *,
    github: Callable[[], GitHubAuth | None] = lambda: None,
    gh_runner: Runner = run_cmd,
    linear: Callable[[], Any] | None = None,
) -> APIRouter:
    """`chat` is the callable behind `POST /api/chat` (None: the orchestrator
    is off); `config()` the live config."""
    router = APIRouter()
    daemon = daemon_sources(config, github, gh_runner, linear)
    cache: dict[str, Any] = {"at": None, "out": None, "from": None}
    lock = asyncio.Lock()

    async def fetch(request: Request) -> IssuesOut:
        """The cached list (one read per ISSUES_CACHE_S, shared by callers).
        053: kept for the sources that gave it: an answer read before the
        test seam set its sources is not served after."""
        async with lock:
            now = core.clock()
            override = getattr(request.app.state, "issues_sources", None)
            sources = override or daemon
            at: datetime | None = cache["at"]
            fresh = at is not None and 0 <= (now - at).total_seconds() < ISSUES_CACHE_S
            if fresh and cache["from"] is sources:
                return cache["out"]
            gh, client, problems = sources()
            try:
                out = await issue_rows(core, config(), gh, client, problems=problems)
            finally:
                if client is not None:
                    await client.aclose()
            cache["at"], cache["out"], cache["from"] = now, out, sources
            return out

    @router.get("/issues")
    async def list_issues(
        request: Request, tab: Annotated[Tab, Query()] = "all"
    ) -> IssuesOut:
        out = linked(core, config(), await fetch(request))
        return out.model_copy(update={"rows": tab_rows(out.rows, tab)})

    @router.post(
        "/issues/start",
        status_code=202,
        responses={
            404: {"description": "that ref is not in the list"},
            409: {"description": "it already has a task, or the orchestrator is off"},
            422: {"description": "not a github: or linear: ref"},
        },
    )
    async def start_work(body: StartIn, request: Request) -> StartedOut:
        if REF_RE.fullmatch(body.ref) is None:
            raise HTTPException(422, "that is not an issue ref")
        if chat is None:
            raise HTTPException(409, "the orchestrator is off")
        out = linked(core, config(), await fetch(request))
        row = next((r for r in out.rows if r.ref == body.ref), None)
        if row is None:
            raise HTTPException(404, "that issue is not in the list")
        if row.task_id is not None:
            raise HTTPException(409, "that issue already has a task")
        if row.kind == "pr":
            raise HTTPException(409, "a pull request is not started from here")
        # the operator's own message: the validated ref and nothing else (L5)
        await chat(f"Start work on {body.ref}.")
        return StartedOut(status="queued")

    return router
