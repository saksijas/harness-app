"""042: a structural code graph for builders and planners (spec
2026-10-29-042, addendum 2026-11-04).

The server is graphify's own `graphify-mcp` in multi-project mode (started
with no graph, every tool takes `project_path`), pinned per repo with 049's
machinery under `@code_graph:<alias>` (`pin_repos`, at daemon start) and
loaded through the one install loader (RunManager adds a `Loaded` entry).
Core keeps the graph fresh: `ensure` fingerprints the worktree and, when it
changed and no rebuild ran within the debounce, runs `graphify update` under
a per-worktree lock in the state dir. No model is ever called
(`GRAPHIFY_BACKEND=none`); a failed build keeps the last good graph.
"""

# 042 Task 1
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import logging
import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from switchboard.core import mcp_pins, worktrees
from switchboard.core.mcp_pins import ServerDef

if TYPE_CHECKING:
    from switchboard.config import CodeGraphSettings, Config, RepoConfig
    from switchboard.core.service import Core

log = logging.getLogger(__name__)

SERVER = "code_graph"
GRAPH_TOOLS = (
    "query_graph", "get_node", "get_neighbors", "get_community", "god_nodes",
    "graph_stats", "shortest_path",
)  # fmt: skip
OUT_DIR = "graphify-out"
FINGERPRINT = ".switchboard-fingerprint"
EXCLUDE_LINE = f"{OUT_DIR}/"
INSTALL_HINT = "uv tool install --force 'graphifyy[mcp]==0.9.32'"
GIT_TIMEOUT = 30.0
PIN_BY = "core:code_graph"


def scope(alias: str) -> str:
    return f"@{SERVER}:{alias}"


def tool_ids() -> frozenset[str]:
    return frozenset(f"mcp__{SERVER}__{t}" for t in GRAPH_TOOLS)


def server_def(settings: CodeGraphSettings) -> ServerDef:
    """The pinned definition: the command only, no argument (a worktree path
    would change per run and name an agent-writable path), one env key."""
    return ServerDef(
        name=SERVER, transport="stdio", command=str(settings.server_path()),
        args=(), url=None, env={"GRAPHIFY_BACKEND": "none"}, cwd=None,
    )  # fmt: skip


def repo_on(config: Config, repo: RepoConfig) -> bool:
    return bool(config.settings.code_graph.enabled and repo.code_graph is True)


def ensure_exclude(repo_path: Path) -> bool:
    """`graphify-out/` in the clone's `info/exclude` (every worktree shares
    it), so no builder commits the graph. True when it was added."""
    path = repo_path / ".git" / "info" / "exclude"
    try:
        text = path.read_text()
    except FileNotFoundError:
        text = ""
    if EXCLUDE_LINE in text.splitlines():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as fh:
        fh.write(
            ("" if not text or text.endswith("\n") else "\n") + EXCLUDE_LINE + "\n"
        )
    return True


def pin_repos(core: Core, config: Config) -> dict[str, str | None]:
    """At daemon start: for each graph-mode repo, the exclude line and the
    server's pin (an unchanged pin is kept). alias -> the problem, or None.
    Never raises: a repo that cannot be pinned runs without the graph."""
    out: dict[str, str | None] = {}
    if not config.settings.code_graph.enabled:
        return out
    d = server_def(config.settings.code_graph)
    roots = mcp_pins.forbidden_roots(config)
    for repo in config.repos:
        if not repo_on(config, repo):
            continue
        try:
            ensure_exclude(repo.path)
            mcp_pins.pin_one(core, scope(repo.alias), "claude", d, PIN_BY, roots=roots)
            out[repo.alias] = None
        except (mcp_pins.PinProblem, OSError) as exc:
            out[repo.alias] = str(exc)
            core.record_event(
                "repo", repo.alias, "code_graph.unavailable", reason=str(exc)[:300]
            )
    return out


def pin_set(core: Core, config: Config, alias: str) -> mcp_pins.PinSet:
    return mcp_pins.pin_set(core, config, scope(alias), "claude")


# --- freshness ------------------------------------------------------------------


def _git(repo_path: Path, worktree: Path, *args: str) -> str:
    git_dir = repo_path / ".git"
    return worktrees._run_git(
        repo_path, list(args), admin_dir=worktrees._admin_for(git_dir, worktree),
        work_tree=worktree, extra_env=worktrees.NO_GLOBAL_GIT_CONFIG,
        timeout=GIT_TIMEOUT,
    )  # fmt: skip


def _stat(path: Path) -> str:
    try:
        st = path.lstat()
    except OSError:
        return "-"
    return f"{st.st_size}:{st.st_mtime_ns}"


def fingerprint(repo_path: Path, worktree: Path, builder: Path) -> str:
    """HEAD, the status of every changed or untracked path (and its size and
    mtime, so a second edit of a dirty file counts) and the builder's own
    size and mtime (an upgrade rebuilds). The graph's output is left out.
    Blocking (git)."""
    h = hashlib.sha256()
    try:
        head = _git(repo_path, worktree, "rev-parse", "-q", "--verify", "HEAD").strip()
    except worktrees.WorktreeError:
        head = "-"
    status = _git(
        repo_path, worktree, "status", "--porcelain=v1", "-z",
        "--untracked-files=all", "--", ".", f":(exclude){OUT_DIR}",
    )  # fmt: skip
    h.update(f"{head}\0{_stat(builder)}\0".encode())
    for rec in status.split("\0"):
        if len(rec) > 3:
            h.update(rec.encode() + b"\0" + _stat(worktree / rec[3:]).encode() + b"\0")
    return h.hexdigest()


def _build_env(lock_dir: Path) -> dict[str, str]:
    home = lock_dir / "home"
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    return {"PATH": "/usr/bin:/bin", "HOME": str(home), "GRAPHIFY_BACKEND": "none"}


def ensure(
    repo_path: Path,
    worktree: Path,
    settings: CodeGraphSettings,
    lock_dir: Path,
    *,
    last: dict[str, float],
    now: float,
    debounce_s: int | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> str:
    """Make the worktree's graph current: `fresh`, `rebuilt`, `debounced`
    (changed, but a rebuild ran less than the debounce ago), `failed` (the
    last good graph stays) or `missing` (no builder). Blocking."""
    builder = settings.builder_path()
    if not builder.is_file():
        return "missing"
    debounce = settings.rebuild_debounce_s if debounce_s is None else debounce_s
    out = worktree / OUT_DIR
    graph, stored_at = out / "graph.json", out / FINGERPRINT
    try:
        fp = fingerprint(repo_path, worktree, builder)
    except (worktrees.WorktreeError, OSError) as exc:
        log.warning("code graph: no fingerprint of %s: %s", worktree, exc)
        return "failed"

    def stored() -> str | None:
        with contextlib.suppress(OSError):
            return stored_at.read_text().strip()
        return None

    if graph.is_file() and stored() == fp:
        return "fresh"
    key = str(worktree)
    if graph.is_file() and key in last and now - last[key] < debounce:
        return "debounced"
    lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    name = hashlib.sha256(key.encode()).hexdigest()[:24]
    with open(lock_dir / f"{name}.lock", "a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            if graph.is_file() and stored() == fp:  # built while we waited
                return "fresh"
            last[key] = now
            try:
                res = runner(
                    [str(builder), "update", "--force", str(worktree)],
                    cwd=worktree, env=_build_env(lock_dir), capture_output=True,
                    timeout=settings.build_timeout_s, check=False,
                )  # fmt: skip
            except (subprocess.TimeoutExpired, OSError) as exc:
                log.warning("code graph build of %s failed: %s", worktree, exc)
                return "failed"
            if res.returncode != 0 or not graph.is_file():
                log.warning(
                    "code graph build of %s exited %s", worktree, res.returncode
                )
                return "failed"
            tmp = stored_at.with_suffix(".tmp")
            tmp.write_text(fp + "\n")
            os.replace(tmp, stored_at)
            return "rebuilt"
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


# end 042 Task 1
