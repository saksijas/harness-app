"""workspace Task 8: the worktree panel's reads (spec 2026-10-28-workspace-ui
§3).

- `GET /worktrees/detail?task_id=` (or `?repo=` for a repo's main
  checkout): the branch, its merge base, ahead/behind, the changed files
  (`worktrees.changed_files`, the run Files panel's list), its commits since
  the default branch (newest first, at most 100) and the task's PR with its
  checks. A main checkout has no files and no ahead/behind: its commits are
  the default branch's latest.
- `GET /worktrees/diff?task_id=&path=`: one changed file's diff. The path
  must be in that task's changed-file list (never a free path); an
  untracked file shows as all added, a symlink as its target's name. Cut at
  1 MiB, with the whole size.

The PR: a PR watch on the task (or on its composed task) gives the PR and
its checks as last judged; else a composed task's own PR, its checks read
from GitHub (`gh pr checks`, the allowlisted read) and cached CHECKS_CACHE_S.
Git runs in a thread behind the laptop's .git/config guard
(`guard_git_config` + `guarded`), as GET /runs/{id}/files does; SQLite stays
on the event loop.
"""

import asyncio
import json
import time
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from switchboard.config import RepoConfig
from switchboard.core import worktrees
from switchboard.core.github import GitHubAuth, GitHubError, Runner, run_cmd
from switchboard.core.runs import RunManager
from switchboard.core.service import Core, NotFound
from switchboard.prwatch import gh_reads
from switchboard.web.models import FileChangeOut
from switchboard.web.workspace_api import composed_of

CHECKS_CACHE_S = 60
MAIN_COMMITS = 20

# (slug, number) -> (read at, checks)
_CHECKS: dict[tuple[str, int], tuple[float, list["PrCheckOut"]]] = {}


def forget_cache() -> None:
    _CHECKS.clear()


class CommitOut(BaseModel):
    sha: str
    subject: str
    author: str
    at: str


class PrCheckOut(BaseModel):
    name: str
    state: str  # pass | fail | pending | skipping | cancel
    url: str | None


class PrDetailOut(BaseModel):
    number: int
    url: str
    state: str | None  # OPEN | MERGED | CLOSED, as last read; None: unknown
    # where the checks come from: the PR watch, GitHub, or nowhere (no read)
    source: Literal["watch", "github", "none"]
    checks: list[PrCheckOut]


# 086 T3 (spec §3, R19-R23): each changed file against the approved plan
class PlanScopeOut(BaseModel):
    version: int  # 1-based, as GET /tasks/{id}/plan numbers it
    path: str  # the plan file, repo-relative


def _approved(
    core: Core, task_id: str
) -> tuple[str, str, str, list[tuple[Path, str | None]]] | None:
    """(composed task id, plan blob, plan path, kept copies oldest first, each
    with the blob its `task.plan_saved` event recorded) when `task_id` is a
    composed task or one of its build agents and its plan is approved
    (auto-approved counts); else None (Core only)."""
    from switchboard.compose import records as compose_records
    from switchboard.web.compose_api import _saved

    composed = composed_of(core, task_id)
    if composed is None:
        return None
    if composed != task_id:
        agent = compose_records.agent(core, task_id)
        if agent.capability != "build":
            return None  # a plan, read or review agent's branch: no expected set
    c = compose_records.get(core, composed)
    if c.plan_approved_at is None or not (c.plan_blob and c.plan_ref):
        return None
    kept = [(s.path, s.blob) for s in _saved(core, composed)]
    return composed, c.plan_blob, c.plan_ref.partition(":")[2], kept


def _scope_flags(
    composed: str,
    blob: str,
    plan_path: str,
    kept: list[tuple[Path, str | None]],
    paths: list[str],
) -> tuple[int, list[bool]] | None:
    """(the approved version, each path's flag) from the approved copy: the
    newest whose event recorded the approved blob, and only that one is read;
    with none, an older event's copies (no blob recorded), newest first. The
    bytes must hash to the blob; None when no copy does. Blocking (file
    reads): a thread."""
    from switchboard.compose import plan_scope
    from switchboard.core import plan_keep
    from switchboard.web.compose_api import _blob_sha

    newest_first = list(reversed(list(enumerate(kept, 1))))
    tagged = [(n, p) for n, (p, b) in newest_first if b == blob]
    candidates = tagged[:1] or [(n, p) for n, (p, b) in newest_first if b is None]
    for n, path in candidates:
        data = plan_keep.read_saved_bytes(path.parents[2], composed, path.name)
        if data is None or _blob_sha(data) != blob:
            continue
        scope = plan_scope.scope_for(blob, data.decode("utf-8", errors="replace"))
        flags = [p != plan_path and plan_scope.outside(scope, p) for p in paths]
        return n, flags
    return None


async def plan_flags(
    core: Core, task_id: str, files: list[FileChangeOut]
) -> PlanScopeOut | None:
    """Fill each file's `outside_plan` from the approved plan; the plan, or
    None (every flag stays None: no approved plan to compare with)."""
    found = _approved(core, task_id)
    if found is None:
        return None
    composed, blob, plan_path, kept = found
    got = await asyncio.to_thread(
        _scope_flags, composed, blob, plan_path, kept, [f.path for f in files]
    )
    if got is None:
        return None
    version, flags = got
    for f, flag in zip(files, flags, strict=True):
        f.outside_plan = flag
    return PlanScopeOut(version=version, path=plan_path)


# end 086 T3


class WorktreeDetailOut(BaseModel):
    branch: str | None
    base: str | None  # the merge base with the default branch (short)
    ahead: int | None
    behind: int | None
    files: list[FileChangeOut]
    total: int  # changed files, before the list's cap
    commits: list[CommitOut]
    pr: PrDetailOut | None
    error: str | None  # why the git part could not be read
    # 086 T3: the approved plan `outside_plan` was computed against
    plan: PlanScopeOut | None = None
    # end 086 T3


class FileDiffOut(BaseModel):
    path: str
    diff: str
    binary: bool
    bytes: int
    truncated: bool


# workspace Task 9: the target of a file:line link (GET /worktrees/file)
FILE_WINDOW = 200  # lines each side of the asked line


class FileViewOut(BaseModel):
    path: str
    text: str  # the window's lines, redacted (activity.redact)
    start_line: int  # the window's first line, from 1
    line: int | None  # the asked line, clamped to the file; None: none asked
    total_lines: int


def file_window(path: str, text: str, line: int | None) -> FileViewOut:
    """The lines around `line` (±FILE_WINDOW; from the top with no line),
    through redact: a worktree file can hold a credential."""
    from switchboard.activity import redact

    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    total = len(lines)
    target = None if line is None else max(1, min(line, total))
    centre = target or 1
    start = max(1, centre - FILE_WINDOW)
    end = min(total, centre + FILE_WINDOW)
    shown = "\n".join(lines[start - 1 : end])
    return FileViewOut(
        path=path, text=redact(shown), start_line=start, line=target,
        total_lines=total,
    )  # fmt: skip


# end workspace Task 9


def _watch_pr(core: Core, task_ids: list[str]) -> PrDetailOut | None:
    marks = ", ".join("?" * len(task_ids))
    row = core.conn.execute(
        f"SELECT * FROM pr_watches WHERE task_id IN ({marks})"
        " ORDER BY state = 'stopped', updated_at DESC LIMIT 1",
        task_ids,
    ).fetchone()
    if row is None:
        return None
    try:
        judged = json.loads(row["checks_json"] or "[]")
    except ValueError:
        judged = []
    checks = [
        PrCheckOut(name=str(c[0]), state=str(c[1]), url=None)
        for c in judged
        if isinstance(c, list) and len(c) == 2
    ]
    return PrDetailOut(
        number=row["number"], url=row["url"], state=row["pr_state"],
        source="watch", checks=checks,
    )  # fmt: skip


async def _github_checks(
    auth: GitHubAuth | None,
    runner: Runner,
    slug: str | None,
    number: int,
    clock: Callable[[], float],
) -> list[PrCheckOut] | None:
    if auth is None or not slug:
        return None
    hit = _CHECKS.get((slug, number))
    if hit is not None and clock() - hit[0] < CHECKS_CACHE_S:
        return hit[1]
    try:
        read = await gh_reads.pr_checks(auth, slug, number, runner=runner)
    except (GitHubError, ValueError):
        return None
    checks = [PrCheckOut(name=c.name, state=c.bucket, url=None) for c in read.all]
    _CHECKS[(slug, number)] = (clock(), checks)
    return checks


async def task_pr(
    core: Core,
    task_id: str,
    auth: GitHubAuth | None,
    runner: Runner,
    clock: Callable[[], float],
) -> PrDetailOut | None:
    composed = composed_of(core, task_id)
    owners = [task_id] if composed in (None, task_id) else [task_id, composed]
    if (watched := _watch_pr(core, owners)) is not None:
        return watched
    if composed is None:
        return None
    row = core.conn.execute(
        "SELECT c.pr_url, c.pr_number, w.repo_slug FROM composed_tasks c"
        " LEFT JOIN workflows w ON w.id = c.workflow_id WHERE c.task_id = ?",
        (composed,),
    ).fetchone()
    if row is None or row["pr_url"] is None or row["pr_number"] is None:
        return None
    checks = await _github_checks(
        auth, runner, row["repo_slug"], int(row["pr_number"]), clock
    )
    return PrDetailOut(
        number=int(row["pr_number"]), url=row["pr_url"], state=None,
        source="github" if checks is not None else "none", checks=checks or [],
    )  # fmt: skip


def _read_task(
    repo: RepoConfig, worktree: Path | None, branch: str
) -> tuple[worktrees.ChangedFiles, tuple[int, int], list[worktrees.Commit]]:
    return (
        worktrees.changed_files(repo, worktree, branch),
        worktrees.ahead_behind(repo, branch),
        worktrees.commits(repo, branch),
    )


def worktree_detail_router(
    manager: RunManager,
    *,
    github: GitHubAuth | None = None,
    gh_runner: Runner = run_cmd,
    clock: Callable[[], float] = time.monotonic,
) -> APIRouter:
    """Mounted inside `api_router` (its Tailscale + same-origin guards)."""
    core, config = manager.core, manager.config
    router = APIRouter()

    def _repo(alias: str) -> RepoConfig:
        try:
            return config.repo(alias)
        except KeyError as exc:
            raise HTTPException(404, f"not found: no repo {alias}") from exc

    def _task(task_id: str) -> Any:
        try:
            return core.get_task(task_id)
        except NotFound as exc:
            raise HTTPException(404, f"not found: {exc}") from exc

    @router.get("/worktrees/detail", responses={404: {}, 422: {}})
    async def worktree_detail(
        task_id: str | None = None, repo: str | None = None
    ) -> WorktreeDetailOut:
        if (task_id is None) == (repo is None):
            raise HTTPException(422, "pass one of task_id and repo")
        if repo is not None:
            cfg = _repo(repo)
            try:
                sha = await worktrees.guard_git_config(core, cfg, config)
                with worktrees.guarded(cfg, sha):
                    log = await asyncio.to_thread(
                        worktrees.commits, cfg, cfg.default_branch,
                        since_default=False, limit=MAIN_COMMITS,
                    )  # fmt: skip
                error = None
            except worktrees.WorktreeError as exc:
                log, error = [], str(exc)[:500]
            return WorktreeDetailOut(
                branch=cfg.default_branch, base=None, ahead=None, behind=None,
                files=[], total=0, commits=[CommitOut(**asdict(c)) for c in log],
                pr=None, error=error,
            )  # fmt: skip
        assert task_id is not None
        task = _task(task_id)
        pr = await task_pr(core, task_id, github, gh_runner, clock)
        if not task.branch:
            return WorktreeDetailOut(
                branch=None, base=None, ahead=None, behind=None, files=[], total=0,
                commits=[], pr=pr, error="no branch yet",
            )  # fmt: skip
        try:
            cfg = config.repo(task.repo)
            worktree = Path(task.worktree) if task.worktree else None
            sha = await worktrees.guard_git_config(core, cfg, config)
            with worktrees.guarded(cfg, sha):
                changed, (ahead, behind), log = await asyncio.to_thread(
                    _read_task, cfg, worktree, task.branch
                )
        except (KeyError, worktrees.WorktreeError) as exc:
            return WorktreeDetailOut(
                branch=task.branch, base=None, ahead=None, behind=None, files=[],
                total=0, commits=[], pr=pr, error=str(exc)[:500],
            )  # fmt: skip
        files = [FileChangeOut(**asdict(f)) for f in changed.files]
        plan = await plan_flags(core, task_id, files)  # 086 T3
        return WorktreeDetailOut(
            branch=task.branch, base=changed.base, ahead=ahead, behind=behind,
            files=files, total=changed.total,
            commits=[CommitOut(**asdict(c)) for c in log], pr=pr, error=None,
            plan=plan,
        )  # fmt: skip

    @router.get("/worktrees/diff", responses={404: {}, 409: {}})
    async def worktree_diff(
        task_id: str = Query(min_length=1), path: str = Query(min_length=1)
    ) -> FileDiffOut:
        task = _task(task_id)
        if not task.branch:
            raise HTTPException(404, "not found: the task has no branch")
        try:
            cfg = config.repo(task.repo)
            worktree = Path(task.worktree) if task.worktree else None
            sha = await worktrees.guard_git_config(core, cfg, config)
            with worktrees.guarded(cfg, sha):
                changed = await asyncio.to_thread(
                    worktrees.changed_files, cfg, worktree, task.branch
                )
                listed = {f.path: f for f in changed.files}
                if path not in listed:
                    raise HTTPException(404, "not found: not a changed file")
                got = await asyncio.to_thread(
                    worktrees.file_diff, cfg, worktree, task.branch, path,
                    untracked=listed[path].untracked,
                )  # fmt: skip
        except (KeyError, worktrees.WorktreeError) as exc:
            raise HTTPException(409, str(exc)[:500]) from exc
        return FileDiffOut(**asdict(got))

    # workspace Task 9
    @router.get("/worktrees/file", responses={404: {}, 409: {}})
    async def worktree_file(
        task_id: str = Query(min_length=1),
        path: str = Query(min_length=1),
        line: int | None = Query(default=None, ge=1),
    ) -> FileViewOut:
        task = _task(task_id)
        parts = worktrees.worktree_relpath(path)
        if not task.worktree or parts is None:
            raise HTTPException(404, "not found: no such file in the worktree")
        try:
            data = await asyncio.to_thread(
                worktrees.read_worktree_file, Path(task.worktree), parts
            )
        except worktrees.FileRefused as exc:
            raise HTTPException(409, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(404, "not found: no such file in the worktree") from exc
        return file_window(path, data.decode("utf-8", "replace"), line)

    # end workspace Task 9
    return router
