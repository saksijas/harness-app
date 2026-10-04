"""GitHub repo picker and repo registration routes (M3c Task 10, mounted by api_router).

- `GET /github/repos`: the signed-in user's repos plus up to MAX_ORGS of
  their organisations', through the daemon's gh (`gh_json`). Each gh call
  has GH_TIMEOUT and the whole listing a deadline; concurrent requests share
  one listing (single flight) and the result is cached CACHE_SECONDS. Only
  slug, visibility and default branch leave this module; names that are not
  a valid `owner/name` are dropped. A gh failure is a short 502 (gh's stderr
  is never read back: it can carry token fragments); with an older listing
  in memory a non-forced request gets that one, marked `stale`.
- `POST /repos`: validated synchronously (`repo_registry.preflight`; 422, or
  409 for a taken alias / directory), then 202 and the clone runs as a
  background task (`repo_registry.add_repo`, which re-checks under its lock).
  One add per alias and per repo at a time (409). Progress is the `repo.*`
  events (subject `repo`, id alias), which the live stream carries.
- `GET /repos/{alias}/add-status`: an add in flight here is `cloning`;
  otherwise the newest `repo.*` event decides.

The orchestrator has no route or tool here: it asks the operator.
"""

import asyncio
import contextlib
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field

from switchboard.activity import redact
from switchboard.core.github import (
    GitHubAuth,
    GitHubError,
    Runner,
    gh_json,
    run_cmd,
)
from switchboard.core.repo_registry import RepoError, add_repo, parse_slug, preflight
from switchboard.core.runs import RunManager

log = logging.getLogger(__name__)

# Read at call time (tests shorten them).
GH_TIMEOUT = 30.0
CACHE_SECONDS = 300.0
MAX_ORGS = 10
LIST_LIMIT = 200
_FIELDS = "nameWithOwner,visibility,defaultBranchRef,isArchived"
_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")
_VISIBILITY = ("public", "private", "internal")
_REASON_MAX = 300

NOT_SET_UP = (
    "GitHub is not set up: gh_config_dir is missing from switchboard.yaml. "
    "fix: see deploy/README.md (GitHub), then run `switchboard doctor`"
)
_GH_FIX = "fix: run `switchboard doctor` (GitHub checks), then refresh"

# Event kind -> add-status state. `repo.add_requested` is this API's own.
_STATES: dict[str, Literal["cloning", "added", "failed"]] = {
    "repo.add_requested": "cloning",
    "repo.clone_started": "cloning",
    "repo.added": "added",
    "repo.add_failed": "failed",
}


class GithubRepoOut(BaseModel):
    slug: str
    visibility: Literal["public", "private", "internal", "unknown"]
    default_branch: str | None
    # A hint for the picker (a `repo.added` for this slug whose alias is
    # still configured, or an alias equal to the repo name); POST decides.
    registered: bool
    alias: str | None


class GithubReposOut(BaseModel):
    repos: list[GithubRepoOut]
    cached_at: str  # UTC, when gh was asked
    stale: bool  # True: refreshing failed; this is the previous listing


class NewRepo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    slug: str = Field(min_length=1, max_length=200)
    alias: str | None = Field(default=None, min_length=1, max_length=100)
    default_branch: str | None = Field(default=None, min_length=1, max_length=250)


class RepoAddOut(BaseModel):
    status: Literal["accepted"]
    alias: str


class RepoAddStatusOut(BaseModel):
    alias: str
    state: Literal["cloning", "added", "failed", "unknown"]
    reason: str | None = None


@dataclass(frozen=True)
class _Row:
    slug: str
    visibility: Literal["public", "private", "internal", "unknown"]
    default_branch: str | None


def _row(raw: Any) -> _Row | None:
    """One `gh repo list` row reduced to what the browser may see; None for
    an archived repo or anything that is not a valid `owner/name`."""
    if not isinstance(raw, dict) or raw.get("isArchived") is not False:
        return None
    try:
        owner, name = parse_slug(str(raw.get("nameWithOwner", "")))
    except RepoError:
        return None
    vis = str(raw.get("visibility", "")).lower()
    ref = raw.get("defaultBranchRef")
    branch = ref.get("name") if isinstance(ref, dict) else None
    return _Row(
        slug=f"{owner}/{name}",
        visibility=vis if vis in _VISIBILITY else "unknown",
        default_branch=branch[:250] if isinstance(branch, str) and branch else None,
    )


def _retrieve(task: asyncio.Task[Any]) -> None:
    """Mark a listing's error as seen even when every waiting request went
    away (no "exception was never retrieved" noise)."""
    if not task.cancelled():
        task.exception()


class _Picker:
    def __init__(self, auth: GitHubAuth, runner: Runner) -> None:
        self.auth, self.runner = auth, runner
        self._rows: list[_Row] | None = None
        self._at = 0.0
        self._wall = ""
        self._inflight: asyncio.Task[list[_Row]] | None = None

    async def _gh(self, *args: str) -> Any:
        return await gh_json(self.auth, list(args), GH_TIMEOUT, self.runner)

    async def _list(self, *owner: str) -> list[_Row]:
        data = await self._gh(
            "repo", "list", *owner, "--limit", str(LIST_LIMIT), "--json", _FIELDS
        )
        if not isinstance(data, list):
            raise GitHubError("gh repo list returned an unexpected shape")
        return [r for r in map(_row, data) if r is not None]

    async def _orgs(self) -> list[str]:
        data = await self._gh("api", "user/orgs")
        if not isinstance(data, list):
            raise GitHubError("gh api user/orgs returned an unexpected shape")
        logins = [o.get("login") for o in data if isinstance(o, dict)]
        # Validated: a login is passed to gh as an argument, never a flag.
        return [x for x in logins if isinstance(x, str) and _LOGIN.fullmatch(x)][
            :MAX_ORGS
        ]

    async def _fetch(self) -> list[_Row]:
        try:
            async with asyncio.timeout(2 * GH_TIMEOUT + 5):
                mine, orgs = await asyncio.gather(
                    self._list(), self._orgs(), return_exceptions=True
                )
                if isinstance(mine, BaseException):
                    raise mine
                if isinstance(orgs, BaseException):
                    log.warning("listing GitHub organisations failed: %s", orgs)
                    orgs = []
                more = await asyncio.gather(
                    *(self._list(login) for login in orgs), return_exceptions=True
                )
        except TimeoutError:
            raise GitHubError(
                f"GitHub listing timed out after {2 * GH_TIMEOUT + 5:g}s"
            ) from None
        except GitHubError:
            raise
        except Exception as exc:
            log.exception("listing GitHub repos failed")
            raise GitHubError(f"listing failed ({type(exc).__name__})") from None
        merged: dict[str, _Row] = {}
        for login, batch in zip(["", *orgs], [mine, *more], strict=True):
            if isinstance(batch, BaseException):  # one org failing is not fatal
                log.warning("listing GitHub repos of %s failed: %s", login, batch)
                continue
            for row in batch:
                merged.setdefault(row.slug.lower(), row)
        rows = sorted(merged.values(), key=lambda r: r.slug.lower())
        self._rows = rows
        self._at = time.monotonic()
        self._wall = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        return rows

    async def rows(self, refresh: bool) -> tuple[list[_Row], str, bool]:
        """(rows, cached_at, stale). Raises GitHubError when gh cannot be
        read and there is no listing to fall back on (or `refresh`)."""
        cached = self._rows
        if (
            cached is not None
            and not refresh
            and time.monotonic() - self._at < CACHE_SECONDS
        ):
            return cached, self._wall, False
        task = self._inflight
        if task is None or task.done():
            task = self._inflight = asyncio.create_task(self._fetch())
            task.add_done_callback(_retrieve)
        try:
            # Shielded: a client that disconnects does not cancel the listing
            # the other requests are waiting for.
            rows = await asyncio.shield(task)
        except GitHubError:
            if cached is not None and not refresh:
                return cached, self._wall, True
            raise
        return rows, self._wall, False


class RepoAdds:
    """The clones started by `POST /repos`, by alias and by repo. `stop()`
    cancels them at shutdown (add_repo then moves a partial clone aside and
    records `repo.add_failed`)."""

    def __init__(self) -> None:
        self.by_alias: dict[str, asyncio.Task[None]] = {}
        self.by_slug: dict[str, str] = {}

    async def stop(self) -> None:
        tasks = list(self.by_alias.values())
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


def add_routes(
    router: APIRouter,
    manager: RunManager,
    auth: GitHubAuth | None,
    runner: Runner = run_cmd,
    adds: RepoAdds | None = None,
) -> RepoAdds:
    core, config = manager.core, manager.config
    picker = _Picker(auth, runner) if auth is not None else None
    adds = adds if adds is not None else RepoAdds()

    def newest(alias: str) -> tuple[str, dict[str, Any]] | None:
        row = core.conn.execute(
            "SELECT kind, data_json FROM events WHERE subject_type = 'repo'"
            " AND subject_id = ? ORDER BY id DESC LIMIT 1",
            (alias,),
        ).fetchone()
        if row is None:
            return None
        try:
            data = json.loads(row["data_json"])
        except ValueError:
            data = {}
        return row["kind"], data if isinstance(data, dict) else {}

    def registered_slugs() -> dict[str, str]:
        """lower-cased slug -> alias, for adds whose alias is still configured."""
        aliases = {r.alias for r in config.repos}
        out: dict[str, str] = {}
        for r in core.conn.execute(
            "SELECT subject_id, data_json FROM events WHERE kind = 'repo.added'"
            " AND subject_type = 'repo' ORDER BY id"
        ):
            try:
                slug = json.loads(r["data_json"]).get("slug")
            except (ValueError, AttributeError):
                continue
            if isinstance(slug, str) and r["subject_id"] in aliases:
                out[slug.lower()] = r["subject_id"]
        return out

    @router.get(
        "/github/repos",
        responses={409: {"description": "GitHub is not set up"}, 502: {}},
    )
    async def github_repos(refresh: bool = False) -> GithubReposOut:
        if picker is None:
            raise HTTPException(409, NOT_SET_UP)
        try:
            rows, at, stale = await picker.rows(refresh)
        except GitHubError as exc:
            # GitHubError never carries gh's stderr; redacted and cut anyway.
            msg = redact(str(exc))[:200]
            raise HTTPException(
                502, f"GitHub could not be read: {msg}. {_GH_FIX}"
            ) from None
        known = registered_slugs()
        aliases = {r.alias for r in config.repos}
        out = []
        for row in rows:
            name = row.slug.split("/", 1)[1]
            alias = known.get(row.slug.lower()) or (name if name in aliases else None)
            out.append(
                GithubRepoOut(
                    slug=row.slug,
                    visibility=row.visibility,
                    default_branch=row.default_branch,
                    registered=alias is not None,
                    alias=alias,
                )
            )
        return GithubReposOut(repos=out, cached_at=at, stale=stale)

    @router.post(
        "/repos",
        status_code=202,
        responses={409: {"description": "taken, in flight, or GitHub not set up"}},
    )
    async def add_repo_route(body: NewRepo) -> RepoAddOut:
        if auth is None:
            raise HTTPException(409, NOT_SET_UP)
        # Synchronous from here to the task start: no other request can slip
        # between the checks and the in-flight registration.
        try:
            alias = preflight(config, body.slug, body.alias, body.default_branch)
            owner, name = parse_slug(body.slug)
        except RepoError as exc:
            raise HTTPException(409 if exc.conflict else 422, str(exc)[:500]) from None
        slug = f"{owner}/{name}"
        if alias in adds.by_alias or slug.lower() in adds.by_slug:
            other = adds.by_slug.get(slug.lower(), alias)
            raise HTTPException(
                409, f"{slug} is already being added (as {other!r}); wait for it"
            )
        core.record_event("repo", alias, "repo.add_requested", slug=slug, via="api")

        async def work() -> None:
            try:
                await add_repo(
                    config,
                    auth,
                    slug,
                    alias=alias,
                    default_branch=body.default_branch,
                    core=core,
                )
            except RepoError as exc:
                if not exc.recorded:
                    core.record_event(
                        "repo",
                        alias,
                        "repo.add_failed",
                        slug=slug,
                        reason=redact(str(exc))[:_REASON_MAX],
                    )
            except Exception:
                log.exception("adding repo %s failed", slug)
                core.record_event(
                    "repo",
                    alias,
                    "repo.add_failed",
                    slug=slug,
                    reason="unexpected error; see the daemon log",
                )
            except asyncio.CancelledError:
                last = newest(alias)
                if last is None or _STATES.get(last[0]) == "cloning":
                    # Cancelled before add_repo recorded anything (waiting
                    # for its lock): close the record. Nothing was cloned.
                    with contextlib.suppress(Exception):
                        core.record_event(
                            "repo",
                            alias,
                            "repo.add_failed",
                            slug=slug,
                            reason="interrupted: the daemon stopped",
                        )
                raise
            finally:
                adds.by_alias.pop(alias, None)
                adds.by_slug.pop(slug.lower(), None)

        adds.by_alias[alias] = asyncio.create_task(work())
        adds.by_slug[slug.lower()] = alias
        return RepoAddOut(status="accepted", alias=alias)

    @router.get("/repos/{alias}/add-status")
    async def add_status(alias: str = Path(max_length=100)) -> RepoAddStatusOut:
        if alias in adds.by_alias:
            return RepoAddStatusOut(alias=alias, state="cloning")
        last = newest(alias)
        if last is None:
            state = (
                "added" if any(r.alias == alias for r in config.repos) else "unknown"
            )
            return RepoAddStatusOut(alias=alias, state=state)
        kind, data = last
        state = _STATES.get(kind, "unknown")
        if kind == "repo.add_requested":
            # Requested here, but no add is running in this process: the
            # daemon stopped before add_repo started.
            return RepoAddStatusOut(
                alias=alias, state="failed", reason="interrupted: the daemon stopped"
            )
        reason = data.get("reason") if state == "failed" else None
        return RepoAddStatusOut(
            alias=alias,
            state=state,
            reason=str(reason)[:_REASON_MAX] if reason is not None else None,
        )

    return adds
