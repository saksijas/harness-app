"""GitHub repo picker and repo registration routes (M3c Task 10, mounted by api_router).

- `GET /github/repos`: the signed-in user's repos plus up to MAX_ORGS of
  their organisations', through the daemon's gh (`gh_json`). Each gh call
  has GH_TIMEOUT and the whole listing a deadline; concurrent requests share
  one listing (single flight) and the result is cached CACHE_SECONDS. Only
  slug, visibility and default branch leave this module; names that are not
  a valid `owner/name` are dropped. A gh failure is a short 502 (gh's stderr
  is never read back: it can carry token fragments). M3c Task 10 fixes:
  stale-while-revalidate - an expired listing is answered at once, marked
  `stale`, while one background refresh runs; a failure is remembered for
  FAIL_SECONDS (no gh run per request); `refresh=true` always asks gh.
- `POST /repos`: validated synchronously (`repo_registry.preflight`; 422 in
  the app's list shape, or 409 for a taken alias / directory / repo), then
  202 and the clone runs as a background task (`repo_registry.add_repo`,
  which re-checks under its lock; a conflict found there is
  `repo.add_refused`). One add per alias and per repo at a time (409).
  Progress is the `repo.*` events (subject `repo`, id alias), which the live
  stream carries.
- `GET /repos/{alias}/add-status`: an add in flight here is `cloning`; an
  alias in the repo list is `added`, or `needs_root` while RepoGuard refuses
  tasks on it (server mode on Linux: root has not run `root_steps` yet);
  otherwise the newest `repo.*` event decides (a `cloning` that nothing runs
  and nobody holds the registry lock for is `failed`: interrupted).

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
from switchboard.core import repo_guard
from switchboard.core.github import (
    GitHubAuth,
    GitHubError,
    Runner,
    gh_json,
    run_cmd,
)
from switchboard.core.repo_registry import (
    RepoError,
    add_repo,
    lock_free,
    parse_slug,
    preflight,
    registered_slugs,
)
from switchboard.core.runs import RunManager
from switchboard.web.personas_api import error_item

log = logging.getLogger(__name__)

# Read at call time (tests shorten them).
GH_TIMEOUT = 30.0
CACHE_SECONDS = 300.0
FAIL_SECONDS = 60.0  # M3c Task 10 fixes: a failed listing is remembered
MAX_ORGS = 10
LIST_LIMIT = 200
_FIELDS = "nameWithOwner,visibility,defaultBranchRef,isArchived"
_LOGIN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}")
_VISIBILITY = ("public", "private", "internal")
_REASON_MAX = 300

# M3c github login: the fix is the one command (never done from the browser).
NOT_SET_UP = (
    "GitHub is not set up: gh_config_dir is missing from switchboard.yaml. "
    "fix: run `switchboard github login` (on a server as the daemon user), "
    "then restart the daemon"
)
# end M3c github login
_GH_FIX = "fix: run `switchboard doctor` (GitHub checks), then refresh"

# Event kind -> add-status state. `repo.add_requested` and (M3c Task 10
# fixes) `repo.add_refused` are this API's own.
_STATES: dict[str, Literal["cloning", "added", "failed"]] = {
    "repo.add_requested": "cloning",
    "repo.clone_started": "cloning",
    "repo.added": "added",
    "repo.add_failed": "failed",
    "repo.add_refused": "failed",
}
_INTERRUPTED = "interrupted: the daemon stopped"
_NEEDS_ROOT = (
    "registered, but no task starts on it until root runs root_steps "
    "(server mode: chattr +i)"
)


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
    # True: older than the cache window; a refresh runs in the background or
    # the last one failed (M3c Task 10 fixes: stale-while-revalidate).
    stale: bool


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
    # M3c Task 10 fixes: `needs_root` - in the repo list, but RepoGuard
    # refuses tasks on it until root ran `root_steps` (server mode, Linux).
    state: Literal["cloning", "added", "needs_root", "failed", "unknown"]
    reason: str | None = None
    # The commands only root can run (`chattr +i`), from the `repo.added`
    # event; [] in laptop mode. Pending only while `state` is `needs_root`.
    root_steps: list[str] = []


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
    def __init__(
        self, auth: GitHubAuth, runner: Runner, adds: "RepoAdds | None" = None
    ) -> None:
        self.auth, self.runner = auth, runner
        self.adds = adds  # M3c Task 10 fixes: shutdown cancels the listing
        self._rows: list[_Row] | None = None
        self._at = 0.0
        self._wall = ""
        self._inflight: asyncio.Task[list[_Row]] | None = None
        # M3c Task 10 fixes: the last failure (message, monotonic time).
        self._failure: str | None = None
        self._failed_at = 0.0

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
            rows = await self._fetch_rows()
        except GitHubError as exc:
            self._failure, self._failed_at = str(exc), time.monotonic()
            raise
        self._failure = None
        return rows

    async def _fetch_rows(self) -> list[_Row]:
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

    def _start(self) -> asyncio.Task[list[_Row]]:
        """The listing in flight, or a new one (single flight)."""
        task = self._inflight
        if task is None or task.done():
            task = self._inflight = asyncio.create_task(self._fetch())
            task.add_done_callback(_retrieve)
            if self.adds is not None:
                self.adds.track(task)
        return task

    def _failed_recently(self) -> bool:
        return (
            self._failure is not None
            and time.monotonic() - self._failed_at < FAIL_SECONDS
        )

    async def rows(self, refresh: bool) -> tuple[list[_Row], str, bool]:
        """(rows, cached_at, stale). Raises GitHubError when gh cannot be
        read and there is no listing to fall back on (or `refresh`).

        M3c Task 10 fixes: without `refresh`, an expired listing is returned
        at once (`stale`) and one background refresh starts, unless the last
        listing failed less than FAIL_SECONDS ago; with no listing at all, a
        recent failure is answered again without running gh."""
        cached = self._rows
        if not refresh:
            if cached is not None:
                if time.monotonic() - self._at < CACHE_SECONDS:
                    return cached, self._wall, False
                if not self._failed_recently():
                    self._start()
                return cached, self._wall, True
            if self._failed_recently():
                raise GitHubError(self._failure or "listing failed")
        # Shielded: a client that disconnects does not cancel the listing
        # the other requests are waiting for.
        rows = await asyncio.shield(self._start())
        return rows, self._wall, False


class RepoAdds:
    """The clones started by `POST /repos`, by alias and by repo. `stop()`
    cancels them at shutdown (add_repo then moves a partial clone aside and
    records `repo.add_failed`). M3c Task 10 fixes: also the API's other
    background work (`track`): "Check now" probes and the picker's listing."""

    def __init__(self) -> None:
        self.by_alias: dict[str, asyncio.Task[None]] = {}
        self.by_slug: dict[str, str] = {}
        self.background: set[asyncio.Task[Any]] = set()

    def track(self, task: asyncio.Task[Any]) -> None:
        self.background.add(task)
        task.add_done_callback(self.background.discard)

    async def stop(self) -> None:
        tasks = [*self.by_alias.values(), *self.background]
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
    adds = adds if adds is not None else RepoAdds()
    picker = _Picker(auth, runner, adds) if auth is not None else None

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

    def added_steps(alias: str) -> list[str]:
        """`root_steps` of the alias's newest `repo.added` event."""
        row = core.conn.execute(
            "SELECT data_json FROM events WHERE subject_type = 'repo'"
            " AND subject_id = ? AND kind = 'repo.added' ORDER BY id DESC LIMIT 1",
            (alias,),
        ).fetchone()
        try:
            steps = json.loads(row["data_json"]).get("root_steps") if row else None
        except (ValueError, AttributeError):
            steps = None
        if not isinstance(steps, list):
            return []
        return [x for x in steps if isinstance(x, str)][:10]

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
        known = registered_slugs(core, config)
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
            alias = preflight(
                config, body.slug, body.alias, body.default_branch, core=core
            )
            owner, name = parse_slug(body.slug)
        except RepoError as exc:
            if exc.conflict:
                raise HTTPException(409, str(exc)[:500]) from None
            # M3c Task 10 fixes: the app handler's 422 shape. The message is
            # ours (no request input in it), so it keeps up to 500 characters
            # and its `fix:`.
            item = error_item(["body"], "", "value_error") | {"msg": str(exc)[:500]}
            raise HTTPException(422, [item]) from None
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
                    # M3c Task 10 fixes: a conflict found under the lock (the
                    # CLI added this alias meanwhile) is a refusal, not a
                    # failure of the alias that is now registered.
                    core.record_event(
                        "repo",
                        alias,
                        "repo.add_refused" if exc.conflict else "repo.add_failed",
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
                            reason=_INTERRUPTED,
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
        # M3c Task 10 fixes: an alias in the repo list is added (here, by the
        # CLI or by hand), whatever a later refusal recorded; `needs_root`
        # while RepoGuard would refuse a task on it.
        config.reload_repos()
        repo = next((r for r in config.repos if r.alias == alias), None)
        if repo is not None:
            steps = added_steps(alias)
            if await manager.repo_guard.problem(repo) is not None:
                return RepoAddStatusOut(
                    alias=alias,
                    state="needs_root",
                    reason=_NEEDS_ROOT,
                    root_steps=steps or repo_guard.chattr_steps(repo.path),
                )
            return RepoAddStatusOut(alias=alias, state="added", root_steps=steps)
        last = newest(alias)
        if last is None:
            return RepoAddStatusOut(alias=alias, state="unknown")
        kind, data = last
        state = _STATES.get(kind, "unknown")
        if kind == "repo.add_requested":
            # Requested here, but no add is running in this process: the
            # daemon stopped before add_repo started.
            return RepoAddStatusOut(alias=alias, state="failed", reason=_INTERRUPTED)
        if state == "cloning" and lock_free(config):
            # M3c Task 10 fixes: no add runs here and nobody holds the
            # registry lock: the cloning process was killed (SIGKILL).
            return RepoAddStatusOut(alias=alias, state="failed", reason=_INTERRUPTED)
        reason = data.get("reason") if state == "failed" else None
        return RepoAddStatusOut(
            alias=alias,
            state=state,
            reason=str(reason)[:_REASON_MAX] if reason is not None else None,
            root_steps=added_steps(alias) if state == "added" else [],
        )

    return adds
