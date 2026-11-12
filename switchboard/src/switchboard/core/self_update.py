"""060 self-restart: the daemon keeps itself current (switchboard.yaml
`self_update`, on for a macOS laptop by default: config.self_update_enabled).

Every `poll_seconds` the tick checks two things and, when either changed,
asks core/restart.Restarter.request_self (graceful shutdown, then os.execv
of the same argv; running agents are re-attached by recovery):

- **the config** under --config (switchboard.yaml, accounts.yaml,
  pr-review.yaml and the repo list): a file whose bytes changed since the
  daemon started (or that appeared) restarts it, once the new config
  loads, in a fresh interpreter (the code that will run): `load_config`
  and, for pr-review.yaml, `load_pr_review_config` (a missing file is
  fine: the reviewer is off). A config that does not load, a malformed
  pr-review.yaml included, is not applied: logged, one attention item per
  content, and the daemon keeps running (never restarting into a
  disabled reviewer).
- **its own checkout** (the git repository the package runs from): on its
  default branch with no tracked change (untracked files are fine), Core
  fetches origin; when origin's branch moved ahead, it fast-forwards
  (`merge --ff-only` of the fetched branch: `git pull --ff-only` without a
  second fetch). A pyproject.toml or uv.lock change runs `uv sync --locked`
  first; a failed sync does not restart (attention). Web UI sources that
  changed while a built dist is served are named in the restart line (the
  rebuild is the operator's `pnpm run build`; dist files are read from disk
  per request, so no restart is needed for them).

Every git call is the daemon's pinned one (worktrees._run_git: no hooks, no
fsmonitor, no filters from a planted config); when the checkout is also a
registered repo, its .git/config guard must pass first (never warn-only).
"""

import asyncio
import contextlib
import hashlib
import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from switchboard import attention_store
from switchboard.attention import Event
from switchboard.config import Config
from switchboard.core import worktrees
from switchboard.core.restart import Restarter
from switchboard.core.service import Core
from switchboard.web.dashboard import dashboard_built

log = logging.getLogger(__name__)

FETCH_TIMEOUT = 120.0
SYNC_TIMEOUT = 900.0
CHECK_TIMEOUT = 120.0
DEPENDENCY_FILES = ("pyproject.toml", "uv.lock")
NO_PROMPT = {"GIT_TERMINAL_PROMPT": "0"}
# load_config and load_pr_review_config in a fresh interpreter: the code the
# restart will run (077: a malformed pr-review.yaml must not restart the
# daemon into a disabled reviewer; a missing one loads as None)
CHECK = (
    "import sys\n"
    "from pathlib import Path\n"
    "from pydantic import ValidationError\n"
    "from switchboard.config import config_error_text, load_config\n"
    "from switchboard.pr_review.config import (\n"
    "    PrReviewConfigError, load_pr_review_config,\n"
    ")\n"
    "try:\n"
    "    load_config(Path(sys.argv[1]))\n"
    "except ValidationError as exc:\n"
    "    sys.exit(config_error_text(exc))\n"
    "try:\n"
    "    load_pr_review_config(Path(sys.argv[1]))\n"
    "except PrReviewConfigError as exc:\n"
    "    sys.exit(str(exc))\n"
)


class UpdateError(Exception):
    pass


def package_dir() -> Path:
    """The directory holding the running package's pyproject.toml."""
    import switchboard

    return Path(switchboard.__file__).resolve().parents[2]


def find_checkout(start: Path) -> Path | None:
    """The main git checkout holding `start` (a `.git` directory), or None
    (an installed package, or a linked worktree: never pulled)."""
    for d in (start, *start.parents):
        if (d / ".git").is_dir():
            return d
        if (d / ".git").exists():
            return None
    return None


def uv_sync(pkg: Path) -> str | None:
    """`uv sync --locked` in `pkg`; None on success, else why not."""
    uv = os.environ.get("UV") or shutil.which("uv")
    if not uv:
        return "uv was not found"
    try:
        done = subprocess.run(
            [uv, "sync", "--locked"], cwd=pkg, capture_output=True, text=True,
            timeout=SYNC_TIMEOUT, check=False,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"uv sync failed: {exc}"
    if done.returncode != 0:
        tail = (done.stderr or done.stdout).strip().splitlines()[-3:]
        return "uv sync failed: " + " ".join(tail)
    return None


def config_problem(config_dir: Path) -> str | None:
    """Whether `config_dir` loads in a fresh interpreter: None, or why not."""
    try:
        done = subprocess.run(
            [sys.executable, "-c", CHECK, str(config_dir)], capture_output=True,
            text=True, timeout=CHECK_TIMEOUT, check=False,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"the config check did not run: {exc}"
    if done.returncode == 0:
        return None
    lines = done.stderr.strip().splitlines()
    return (lines[-1] if lines else "it does not load")[:500]


class SelfUpdate:
    def __init__(
        self,
        core: Core,
        config: Config,
        restarter: Restarter,
        *,
        config_dir: Path,
        checkout: Path | None,
        package_dir: Path | None,
        sync: Callable[[Path], str | None] = uv_sync,
    ) -> None:
        self.core, self.config, self.restarter = core, config, restarter
        self.config_dir = config_dir
        self.checkout, self.package_dir, self.sync = checkout, package_dir, sync
        self.baseline = self._config_sig()
        self.rejected: dict[str, str | None] | None = None
        self._skip: str | None = None

    # --- the config -------------------------------------------------------------

    def _config_files(self) -> list[Path]:
        repos = self.config.settings.repos_file or self.config_dir / "repos.yaml"
        # 077: pr-review.yaml too (cutover and rollback edit it); a file that
        # appears where there was none is a change (its hash was None)
        names = ("switchboard.yaml", "accounts.yaml", "pr-review.yaml")
        return [*(self.config_dir / n for n in names), repos]

    def _config_sig(self) -> dict[str, str | None]:
        out: dict[str, str | None] = {}
        for path in self._config_files():
            try:
                out[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                out[path.name] = None
        return out

    def _changed_config(self) -> list[str]:
        sig = self._config_sig()
        if sig == self.baseline or sig == self.rejected:
            return []
        return [name for name in sig if sig[name] != self.baseline.get(name)]

    # --- the operator's eye ------------------------------------------------------

    def _attention(self, key: str, text: str) -> None:
        """One notice per key (core.notice), on Telegram when bound."""
        from switchboard.prwatch import notices

        log.warning("%s", text)
        if attention_store.item_for_key(self.core, key) is not None:
            return
        with self.core.tx():
            channel = "telegram" if notices.bound(self.core) else "web"
            message_id = self.core._record_message_tx(
                "core_to_user", channel, text, kind="notice"
            )
            attention_store.record_tx(
                self.core,
                Event("core.notice", key, None, self.core.clock()),
                message_id=message_id,
            )
        notices.post(self.core, message_id)

    def _skipping(self, why: str | None) -> None:
        if why != self._skip and why is not None:
            log.info("self-update: not pulling: %s", why)
        self._skip = why

    # --- the checkout -----------------------------------------------------------

    def _git(self, *args: str, timeout: float = worktrees.GIT_TIMEOUT_SECONDS) -> str:
        assert self.checkout is not None
        return worktrees._run_git(
            self.checkout, list(args), timeout=timeout, extra_env=NO_PROMPT
        )

    def _pull(self) -> tuple[str, str, list[str], str] | None:
        """Blocking. (old, new, changed paths, branch) after a fast-forward,
        or None when there is nothing to pull or it may not be pulled."""
        try:
            branch = self._git("symbolic-ref", "--quiet", "--short", "HEAD")
        except worktrees.WorktreeError:
            self._skipping("HEAD is detached")
            return None
        try:
            default = self._git(
                "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"
            ).removeprefix("origin/")
        except worktrees.WorktreeError:
            default = "main"
        if branch != default:
            self._skipping(f"on {branch}, not {default}")
            return None
        if self._git("status", "--porcelain", "--untracked-files=no"):
            self._skipping("the checkout has uncommitted changes")
            return None
        self._git("fetch", "--quiet", "origin", default, timeout=FETCH_TIMEOUT)
        old = self._git("rev-parse", "HEAD")
        new = self._git("rev-parse", f"refs/remotes/origin/{default}")
        if old == new:
            self._skipping(None)
            return None
        try:
            self._git("merge-base", "--is-ancestor", old, new)
        except worktrees.WorktreeError:
            self._skipping(f"{default} has local commits origin does not")
            return None
        self._skipping(None)
        self._git("merge", "--ff-only", "--quiet", new, timeout=FETCH_TIMEOUT)
        changed = self._git("diff", "--name-only", "--no-renames", old, new)
        return old, new, changed.splitlines(), default

    async def _guarded_pull(self) -> tuple[str, str, list[str], str] | None:
        assert self.checkout is not None
        real = self.checkout.resolve()
        repo = next((r for r in self.config.repos if r.path.resolve() == real), None)
        with worktrees.guard_scope():
            if repo is not None:
                expected = await worktrees.guard_git_config(
                    self.core, repo, self.config, warn_only=False
                )
                worktrees.hold(repo, expected)
            return await asyncio.to_thread(self._pull)

    def _rel(self) -> str:
        if self.checkout is None or self.package_dir is None:
            return ""
        with contextlib.suppress(ValueError):
            rel = self.package_dir.resolve().relative_to(self.checkout.resolve())
            return "" if str(rel) == "." else f"{rel}/"
        return ""

    # --- the tick ------------------------------------------------------------------

    async def tick(self) -> None:
        r = self.restarter
        if r.requested is not None or r.pending is not None:
            return
        reasons: list[str] = []
        changed_files = self._changed_config()
        if changed_files:
            reasons.append(f"{', '.join(changed_files)} changed")
        if self.checkout is not None:
            try:
                pulled = await self._guarded_pull()
            except worktrees.WorktreeError as exc:
                log.warning("self-update: the pull failed: %s", exc)
                pulled = None
            if pulled is not None:
                why = await self._after_pull(*pulled)
                if why is None:
                    return
                reasons.append(why)
        if not reasons:
            return
        problem = await asyncio.to_thread(config_problem, self.config_dir)
        if problem is not None:
            self.rejected = self._config_sig()
            digest = hashlib.sha256(
                repr(sorted(self.rejected.items())).encode()
            ).hexdigest()[:16]
            self._attention(
                f"self_update:config:{digest}",
                f"Switchboard did not restart ({'; '.join(reasons)}): the "
                f"config in {self.config_dir} does not load: {problem}. It keeps "
                "running on the config it started with.",
            )
            return
        reason = "; ".join(reasons)
        log.warning("self-update: restarting: %s", reason)
        minutes = self.config.settings.self_update.max_wait_minutes
        r.request_self(f"self_{os.urandom(6).hex()}", reason, wait_seconds=minutes * 60)

    async def _after_pull(
        self, old: str, new: str, changed: list[str], branch: str
    ) -> str | None:
        """The reason for the restart after a pull, or None when it must not
        restart (a failed sync: attention)."""
        count = await asyncio.to_thread(
            self._git, "rev-list", "--count", f"{old}..{new}"
        )
        n = int(count or 0)
        why = f"pulled {branch} {old[:7]}..{new[:7]}, {n} commit{'s' if n != 1 else ''}"
        rel = self._rel()
        deps = {f"{rel}{name}" for name in DEPENDENCY_FILES}
        if self.package_dir is not None and deps & set(changed):
            problem = await asyncio.to_thread(self.sync, self.package_dir)
            if problem is not None:
                self._attention(
                    f"self_update:sync:{new}",
                    f"Switchboard pulled {branch} ({old[:7]}..{new[:7]}) but did "
                    f"not restart: {problem}. Run `uv sync` in {self.package_dir}, "
                    "then `switchboard restart`.",
                )
                return None
            why += ", dependencies synced"
        web = f"{rel}web-ui/"
        if any(p.startswith(web) for p in changed) and dashboard_built(
            self.config.settings.dashboard_path
        ):
            why += (
                "; the web UI sources changed: rebuild it with "
                f"`cd {self.package_dir}/web-ui && pnpm install --frozen-lockfile"
                " && pnpm run build`"  # 087 final fix: new deps (mermaid)
            )
        return why

    async def forever(self) -> None:
        while True:
            await asyncio.sleep(self.config.settings.self_update.poll_seconds)
            try:
                await self.tick()
            except Exception:
                log.exception("the self-update tick failed; it tries again")


def build(core: Core, config: Config, restarter: Restarter) -> SelfUpdate | None:
    """The daemon's self-update, or None when it has no --config dir."""
    if config.config_dir is None:
        return None
    pkg = package_dir()
    checkout = find_checkout(pkg)
    if checkout is None:
        log.info("self-update: %s is not a git checkout; config watch only", pkg)
    return SelfUpdate(
        core, config, restarter,
        config_dir=Path(config.config_dir), checkout=checkout, package_dir=pkg,
    )  # fmt: skip
