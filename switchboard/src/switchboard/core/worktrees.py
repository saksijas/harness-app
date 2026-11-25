import asyncio  # M4S Task 13
import contextlib
import contextvars  # M4S final fix D
import errno  # M4S Task 13
import hashlib  # M4S Task 13
import logging
import os
import re  # M4 Task 4
import signal
import stat
import subprocess
import weakref  # fullaccess
from collections.abc import (  # fix D: Iterator; fullaccess: Callable
    Callable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any  # M4S Task 13; fix D: Any

from switchboard.config import (  # M4S Task 13: Config
    Config,
    RepoConfig,
    repo_full_access,  # fullaccess
)
from switchboard.core.store import checkpoint_passive
from switchboard.runtimes.env import is_scrubbed

# M4S Task 13
if TYPE_CHECKING:
    from switchboard.core.service import Core
# end M4S Task 13

log = logging.getLogger(__name__)


class WorktreeError(Exception):
    pass


# Workers can write inside the repo's .git (sandboxed commits); the daemon must
# never execute anything from there as its own user: command-line -c beats the
# repo's .git/config, so a planted core.hooksPath / core.fsmonitor is ignored.
_SAFE = (
    *("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"),
    # M4 final security review (I1): a worker-planted
    # .git/objects/info/commit-graph can name another root tree (or parents)
    # for a commit; git then reads that instead of the commit object. Every
    # daemon git call reads the commit objects themselves. (M11: the graft
    # advice GIT_GRAFT_FILE=/dev/null would print is noise.)
    *("-c", "core.commitGraph=false", "-c", "advice.graftFileDeprecated=false"),
    # M4S Task 20: no command recurses into a submodule (checkout, reset,
    # read-tree, grep, fetch, push), a tree-to-tree patch never opens one
    # (`diff.submodule=log|diff` would), and no attribute comes from the
    # daemon user's ~/.config/git/attributes, which git reads even with
    # GIT_CONFIG_GLOBAL=/dev/null (system attributes: ATTR_ENV).
    *("-c", "submodule.recurse=false", "-c", "diff.submodule=short"),
    *("-c", "core.attributesFile=/dev/null"),
    # end M4S Task 20
    # M4S final fix D (review Important 7): `merge.renormalize` makes
    # merge-tree (the publish step's conflict check) run clean/smudge
    # filters; `log.showSignature` makes a log or show run `gpg.program`.
    # Neither is ever wanted by the daemon, and no daemon call signs.
    *("-c", "merge.renormalize=false", "-c", "log.showSignature=false"),
    *("-c", "commit.gpgSign=false", "-c", "tag.gpgSign=false"),
    *("-c", f"gpg.program={os.devnull}", "-c", f"gpg.ssh.program={os.devnull}"),
    *("-c", f"gpg.x509.program={os.devnull}"),
    # end M4S final fix D
)


# M4S Task 20: nested repositories, attributes and merge drivers.
#
# A build run can stage a nested repository in its worktree: a directory
# with its own .git, added to the index as a gitlink (mode 160000).
# `git status`, or a diff against the work tree, then runs `git status`
# inside it as the daemon user with THAT repository's config, so its clean
# filter executes (M4R Task 6). The -c values in _SAFE reach that child (git
# keeps GIT_CONFIG_PARAMETERS for a submodule), so its core.fsmonitor and
# core.hooksPath stay off; its filter.* do not. `diff.ignoreSubmodules=all`
# from config is not enough: a worker's .gitmodules `ignore = none` beats
# it. Only the command-line --ignore-submodules=all holds, so `daemon_git`
# (every _run_git and gitops._git_raw call) adds it to each work-tree
# compare, and refuses a command that writes a task worktree or its index
# (git enters a nested repository there too: `git add -A` does).
#
# `merge-tree` (the freeze's and the publish step's conflict check) runs a
# merge driver defined in the repo's config for any path an attribute
# assigns it to: the main checkout's .gitattributes, the worker-writable
# .git/info/attributes (which nothing can switch off) or
# ~/.config/git/attributes. Every driver the call's config defines is
# replaced for that call by `git merge-file` (the built-in 3-way merge, as
# GitHub merges), so no configured driver program ever runs there.
IGNORE_SUBMODULES = "--ignore-submodules=all"
# Commands that always compare the index or a work tree.
_COMPARES = frozenset({"status", "diff-files", "diff-index"})
# Commands the daemon never runs in a task worktree.
WORKTREE_WRITERS = frozenset(
    {
        "add", "am", "apply", "checkout", "checkout-index", "cherry-pick",
        "clean", "commit", "merge", "mv", "pull", "read-tree", "rebase",
        "reset", "restore", "revert", "rm", "sparse-checkout", "stash",
        "submodule", "switch", "update-index",
    }
)  # fmt: skip
_MERGES = frozenset({"merge-tree", "merge", "cherry-pick", "rebase", "revert", "am"})
NEUTRAL_MERGE_DRIVER = "git merge-file --marker-size=%L %A %O %B"
MAX_MERGE_DRIVERS = 256
# No system-wide attributes file (GIT_CONFIG_NOSYSTEM does not cover it).
ATTR_ENV = {"GIT_ATTR_NOSYSTEM": "1"}


def submodule_args(args: Sequence[str], work_tree: Path | None) -> list[str]:
    """`args` with --ignore-submodules after the subcommand where git could
    enter a nested repository: `all` for a work-tree compare (status,
    diff-files, diff-index, and `diff` with a work tree); `dirty` for a
    repo-side `diff` (a tree-to-tree read keeps showing gitlinks; a diff
    against the main checkout still never enters one). A weaker value from
    the caller, or a worktree-writing command in a task worktree, raises
    WorktreeError."""
    if not args:
        return []
    cmd, rest = args[0], list(args[1:])
    if work_tree is not None and cmd in WORKTREE_WRITERS:
        raise WorktreeError(
            f"the daemon never runs `git {cmd}` in a task worktree (M4S): it "
            "writes the worktree or its index, and git would enter a nested "
            "repository there"
        )
    if cmd not in _COMPARES and cmd != "diff":
        return [cmd, *rest]
    strict = cmd in _COMPARES or work_tree is not None
    wanted = IGNORE_SUBMODULES if strict else "--ignore-submodules=dirty"
    options = rest[: rest.index("--")] if "--" in rest else rest
    given = [
        a for a in options if a.split("=", 1)[0] == "--ignore-submodules"
    ]  # fmt: skip
    for flag in given:
        if flag not in (IGNORE_SUBMODULES, "--ignore-submodules", wanted):
            raise WorktreeError(
                f"`git {cmd} {flag}` could enter a nested repository; the "
                f"daemon only runs it with {wanted} (M4S)"
            )
    return [cmd, *rest] if given else [cmd, wanted, *rest]


def _merge_driver_names(env: Mapping[str, str], cwd: Path) -> list[str]:
    """Every `merge.<name>.driver` key the call's config defines (the repo's
    config and its includes, the command line). Blocking; WorktreeError
    when the config cannot be listed (the caller fails closed)."""
    argv = ["git", *_SAFE, "-C", str(cwd), "config", "--name-only", "-z"]
    argv += ["--get-regexp", r"^merge\..+\.driver$"]
    try:
        code, out, err = _run_bounded(argv, env, GIT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise WorktreeError("git config timed out listing merge drivers") from exc
    if code == 1 and not out:
        return []
    if code != 0:
        raise WorktreeError(
            f"the repo's merge drivers cannot be listed: {err.strip()[:200]}"
        )
    names = [n for n in out.split("\0") if n.strip()]
    if len(names) > MAX_MERGE_DRIVERS:
        raise WorktreeError(f"the repo's config defines {len(names)} merge drivers")
    return names


def daemon_git(
    config_args: Sequence[str],
    args: Sequence[str],
    env: Mapping[str, str],
    *,
    cwd: Path,
    work_tree: Path | None,
) -> tuple[list[str], dict[str, str]]:
    """(argv, env) of one daemon git call: `config_args`, the pin (_SAFE,
    and diff.ignoreSubmodules=all with a work tree), `-C cwd`, then
    `submodule_args(args)`; no system attributes; for a merging command,
    every configured merge driver replaced. Blocking for a merge (it lists
    the drivers); raises WorktreeError."""
    sub = submodule_args(args, work_tree)
    full = {**env, **ATTR_ENV}
    if sub and sub[0] in _MERGES and (names := _merge_driver_names(full, cwd)):
        full["GIT_CONFIG_COUNT"] = str(len(names))
        for i, name in enumerate(names):
            full[f"GIT_CONFIG_KEY_{i}"] = name
            full[f"GIT_CONFIG_VALUE_{i}"] = NEUTRAL_MERGE_DRIVER
    worktree_off = ("-c", "diff.ignoreSubmodules=all") if work_tree else ()
    argv = ["git", *config_args, *_SAFE, *worktree_off, "-C", str(cwd), *sub]
    recheck_guard(full)  # M4S final fix D: right before the caller runs git
    return argv, full


# end M4S Task 20


GIT_TIMEOUT_SECONDS = 10.0
BASE_FETCH_TIMEOUT_SECONDS = 120.0  # 088 T13: ensure_worktree(base=...)
MAX_CHANGED_FILES = 200
_DIFF = ("--numstat", "-z", "--no-renames", "--no-ext-diff", "--no-textconv")


def _git(repo: Path, *args: str, timeout: float | None = None) -> str:
    return _run_git(repo, list(args), timeout=timeout)


def _run_git(
    repo: Path,
    args: list[str],
    *,
    admin_dir: Path | None = None,
    work_tree: Path | None = None,
    timeout: float | None = None,
    # M3c Task 8 (core/github.run_git_authed): `-c` credential settings and
    # GH_CONFIG_DIR & co. The pin below still wins over both.
    config_args: Sequence[str] = (),
    extra_env: Mapping[str, str] | None = None,
) -> str:
    """git in `repo`, pinned to its real .git. Blocking (it waits up to
    `timeout`, then kills git's whole process group, helpers included): run
    it from a thread or a sync path, never on the event loop."""
    # .git itself stays group-writable, so a worker could also plant
    # .git/commondir pointing at a git dir it controls; git would then read
    # that dir's config and info/attributes (a filter driver runs during our
    # checkout). Only the GIT_COMMON_DIR variable overrides a commondir file,
    # so both GIT_DIR and GIT_COMMON_DIR are pinned to the repo's own .git.
    # With GIT_DIR set the work tree is the cwd, which -C makes the repo.
    # Pinning keeps config (filter drivers) on the real, immutable .git/config,
    # but git's ref store still follows a commondir file (git 2.54), so a main
    # repository that has one is refused outright: it is never legitimate.
    #
    # Read-only queries inside a task worktree (`admin_dir` is its
    # .git/worktrees/<name>, `work_tree` the checkout) pin the same way: the
    # worktree's own `.git` file and the admin dir's `commondir`/`gitdir`
    # files, all writable by the worker, are never followed, and
    # GIT_OPTIONAL_LOCKS=0 keeps `git diff` from rewriting the index.
    #
    # git's ref store also follows the admin dir's `commondir` (git 2.54, M3b
    # re-review A1): one repointed at another git dir makes the branch (and
    # HEAD) resolve there. Such a query is refused, like a main commondir.
    git_dir = repo.absolute() / ".git"
    # M4 Task 4: the two planted-commondir checks, factored out unchanged so
    # workflow/gitops._git_raw applies exactly the same refusals.
    refuse_planted(git_dir, admin_dir)
    # end M4 Task 4
    base: Mapping[str, str] = os.environ
    if extra_env is not None:
        # M3c security review: an authed call (run_git_authed) must not hand
        # the daemon's own GH_TOKEN / GITHUB_TOKEN & co. to `gh auth
        # git-credential`, where they would beat the pinned config dir.
        base = {k: v for k, v in os.environ.items() if not is_scrubbed(k)}
    env = {
        **base,
        **(extra_env or {}),
        **_pinned_env(git_dir, admin_dir, work_tree),
    }
    # M4S Task 20: submodules, attributes and merge drivers (daemon_git).
    argv, env = daemon_git(
        config_args, args, env, cwd=work_tree or repo, work_tree=work_tree
    )
    # end M4S Task 20
    try:
        code, out, err = _run_bounded(argv, env, timeout)
    except subprocess.TimeoutExpired as exc:
        raise WorktreeError(f"git {args[0]} timed out after {timeout}s") from exc
    if code != 0:
        raise WorktreeError(err.strip() or f"git {' '.join(args)} failed")
    return out.strip()


KILL_GRACE_SECONDS = 2.0


def _kill_group(proc: subprocess.Popen[str]) -> None:
    """SIGTERM the process group, then SIGKILL it after a grace period: git's
    children (git-remote-https, `gh auth git-credential`, an alias's shell)
    are in the group too and would outlive a plain proc.kill()."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGTERM)
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(KILL_GRACE_SECONDS)
    # Unconditionally: a child that ignores SIGTERM outlives git itself.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()
    for pipe in (proc.stdout, proc.stderr):
        if pipe is not None:
            with contextlib.suppress(OSError):
                pipe.close()


def _run_bounded(
    argv: list[str],
    env: Mapping[str, str],
    timeout: float | None,
    input: str | None = None,  # 065 scan skips what GitHub holds: --stdin
) -> tuple[int, str, str]:
    """(returncode, stdout, stderr) of argv in its own session.

    Blocking (up to `timeout` plus the kill grace): call it from a thread or
    a sync path, never on the event loop. On timeout (or any interruption) the
    whole process group is killed and subprocess.TimeoutExpired propagates."""
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL if input is None else subprocess.PIPE,  # 065
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        # Paths are worker-chosen bytes; an undecodable one is shown with
        # U+FFFD instead of failing the whole query.
        errors="replace",
        env=dict(env),
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(input=input, timeout=timeout)  # 065: input
    except BaseException:
        _kill_group(proc)
        raise
    return proc.returncode, out, err


MAX_COMMONDIR_BYTES = 4096


def admin_commondir_ok(git_dir: Path, admin_dir: Path) -> bool:
    """True if `<admin_dir>/commondir` points at the real `git_dir`.

    git writes `../..`; an absolute path that resolves to `git_dir` is also
    accepted. Missing, a symlink, not a plain file, oversized, unreadable or
    pointing anywhere else: False. GIT_COMMON_DIR does not beat this file for
    refs (git 2.54), so a repointed one makes the task's branch and HEAD
    resolve in a git dir the worker controls. Never raises."""
    try:
        fd = os.open(admin_dir / "commondir", os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_COMMONDIR_BYTES:
            return False
        raw = os.read(fd, MAX_COMMONDIR_BYTES + 1)
    except OSError:
        return False
    finally:
        os.close(fd)
    try:
        text = raw.decode().strip()
    except UnicodeDecodeError:
        return False
    if text == "../..":
        return True
    if not text or "\n" in text or "\0" in text:
        return False
    try:
        target = Path(text) if Path(text).is_absolute() else admin_dir / text
        return target.resolve() == git_dir.resolve()
    except (OSError, ValueError, RuntimeError):
        return False


def _admin_for(git_dir: Path, worktree: Path) -> Path | None:
    """The task's admin dir, or None when `worktree` is the main checkout
    itself (laptop runs and live tests work in the repo, not a worktree)."""
    try:
        if worktree.resolve() == git_dir.resolve().parent:
            return None
    except (OSError, RuntimeError):
        pass
    return git_dir / "worktrees" / worktree.name


def pin_problem(git_dir: Path, worktree: Path) -> str | None:
    """Why git cannot be pinned to the real `git_dir` for `worktree`, or None.

    Blocking (runs `git config`). The pin (`_pinned_env`) keeps config on the
    real .git; it does not hold when the task's admin dir is missing, the main
    .git has a (planted) commondir, the admin dir's commondir points elsewhere
    (refs follow it), or the repo enables `extensions.worktreeConfig` (git then
    also reads the worker-writable `worktrees/<task>/config.worktree`)."""
    admin = _admin_for(git_dir, worktree)
    if admin is not None and not admin.is_dir():
        return f"{admin} is missing"
    if os.path.lexists(git_dir / "commondir"):
        return f"{git_dir}/commondir exists (a main repository never has one)"
    if admin is not None and not admin_commondir_ok(git_dir, admin):
        return f"{admin}/commondir does not point at {git_dir}"
    if worktree_config_enabled(git_dir):
        return f"{git_dir}/config enables extensions.worktreeConfig"
    return None


# M4 security: see _pinned_env.
NO_REPLACE_GIT_ENV = {"GIT_NO_REPLACE_OBJECTS": "1", "GIT_GRAFT_FILE": os.devnull}


def _pinned_env(
    git_dir: Path, admin_dir: Path | None, work_tree: Path | None
) -> dict[str, str]:
    """The variables that pin git to the repo's real .git (see _run_git)."""
    env = {
        "GIT_DIR": str(admin_dir or git_dir),
        "GIT_COMMON_DIR": str(git_dir),
        # A system-wide filter (`git lfs install --system`) would run for any
        # path a committed .gitattributes assigns to it.
        "GIT_CONFIG_NOSYSTEM": "1",
        # M4 security
        # A worker can write .git/refs/replace/* and .git/info/grafts: with
        # them, git shows a benign object (or parent) in place of the real
        # one, so a review or measurement would see one commit while a push
        # sends another. Every daemon git call reads the real objects.
        **NO_REPLACE_GIT_ENV,
        # end M4 security
    }
    if work_tree is not None:
        env["GIT_WORK_TREE"] = str(work_tree)
        env["GIT_OPTIONAL_LOCKS"] = "0"
        # The daemon user's global config may define filters (git-lfs) that a
        # worker's .gitattributes can assign to any path; a read-only query
        # needs none of it.
        env["GIT_CONFIG_GLOBAL"] = os.devnull
    return env


# Set on top of the real config for a read-only run's own git commands: a
# command-line setting (GIT_CONFIG_KEY_n) beats every config file. Not here:
# `diff.external=` (empty) makes git try to run "" and every `git diff` fail;
# with config pinned to the real, immutable .git/config, an external diff can
# only come from the operator, and `--ext-diff` is not an allowed option.
READONLY_GIT_CONFIG = (
    ("core.fsmonitor", "false"),
    ("core.hooksPath", os.devnull),
    ("core.pager", "cat"),
    # M4 security: the reviewer's own git reads the real objects, never a
    # worker-planted replace ref (grafts: GIT_GRAFT_FILE in _pinned_env).
    ("core.useReplaceRefs", "false"),
    # M4 final security review (I1): nor a planted commit-graph (see _SAFE).
    ("core.commitGraph", "false"),
)


def readonly_git_env(
    git_dir: Path | None, worktree: Path
) -> tuple[dict[str, str], bool]:
    """(env, pinned) for a read-only run's CLI in `worktree` (M3b review I3).

    A build run of the same task may write the repo's .git (all but hooks/
    and config) and the worktree: it can plant a git dir of its own and point
    `.git/worktrees/<task>/commondir` (or the worktree's `.git` file) at it,
    so a later auto-allowed `git status` would read that dir's config and run
    its `core.fsmonitor`. The env pins git like `_run_git` does: GIT_DIR is
    the task's admin dir, GIT_COMMON_DIR the real .git (only the variable
    beats a commondir file), no system/global config, no optional locks, and
    hooks/fsmonitor/pager forced off.

    `pinned` is False when the pin cannot hold, and then no `git` command may
    be auto-allowed: no git dir known, or `pin_problem` names a reason (the
    admin dir is missing, the main .git has a (planted) commondir, the admin
    dir's commondir points elsewhere (M3b re-review A1: refs follow it), or
    the repo enables `extensions.worktreeConfig`). Blocking.
    """
    if git_dir is None:
        return {}, False
    git_dir = git_dir.absolute()
    worktree = worktree.absolute()
    env = _pinned_env(git_dir, _admin_for(git_dir, worktree), worktree)
    env["GIT_PAGER"] = "cat"
    # M4 Task 10: command-line safe.directory for exactly this run's checkout
    # and its repo (never `*`): GIT_CONFIG_GLOBAL=/dev/null hides the worker
    # user's own entries, and on a server the repo and worktrees belong to
    # switchboard:sbwork while sbworker/sbcodex run git (spec §19).
    # deploy/codex-worker admits no other safe.directory value.
    pairs = (
        *READONLY_GIT_CONFIG,
        ("safe.directory", str(worktree)),
        ("safe.directory", str(git_dir.parent)),
    )
    env.update(_config_env(pairs))
    # end M4 Task 10
    # M4S Task 20: with the pin holding, a nested repository still refuses
    # the start (nested_repo_problem): the CLI's own `git status` runs
    # whether or not git commands are auto-allowed.
    pinned = pin_problem(git_dir, worktree) is None
    if pinned and (problem := nested_repo_problem(git_dir, worktree)):
        raise WorktreeError(
            f"[switchboard] refused to start a read-only run: {problem}"
        )
    return env, pinned
    # end M4S Task 20


# Set for a build run's CLI and its commands (M3b re-review A2). Only what
# cannot run a program: the worker's global config stays (commits need
# user.*), so no GIT_CONFIG_GLOBAL / GIT_CONFIG_NOSYSTEM here.
BUILD_GIT_CONFIG = (
    ("core.fsmonitor", "false"),
    ("core.hooksPath", os.devnull),
    ("core.useReplaceRefs", "false"),  # M4 security (see READONLY_GIT_CONFIG)
    ("core.commitGraph", "false"),  # M4 final security review (I1)
    # M4S Task 8: an empty `credential.helper` clears every helper git
    # collected before it: system, global (osxkeychain, `store`, gh's
    # URL-scoped `credential.https://github.com.helper`) and the repo's own,
    # so a builder's git never answers with the operator's credential.
    # Command-line config is read after every file, so it must stay a
    # GIT_CONFIG pair (and last). deploy/codex-worker admits only this empty
    # value. readonly_git_env needs none: it already drops system and global
    # config, and a server's .git/config is immutable.
    ("credential.helper", ""),
    # end M4S Task 8
)


def _config_env(pairs: tuple[tuple[str, str], ...]) -> dict[str, str]:
    env = {"GIT_CONFIG_COUNT": str(len(pairs))}
    for i, (key, value) in enumerate(pairs):
        env[f"GIT_CONFIG_KEY_{i}"] = key
        env[f"GIT_CONFIG_VALUE_{i}"] = value
    return env


def build_git_env(
    git_dir: Path | None, worktree: Path, *, full_access: bool = False
) -> dict[str, str]:
    """The git pin for a build run's CLI in `worktree` (M3b re-review A2).

    The Claude CLI (and the Codex app-server) runs `git status`/`git log`
    itself, outside the sandbox, at session start. A build command may write
    the worktree and the repo's .git (all but hooks/ and config), so it could
    repoint the worktree's `.git` file or the admin dir's commondir at a git
    dir of its own whose `core.fsmonitor` the next session's git would run.
    GIT_DIR / GIT_COMMON_DIR / GIT_WORK_TREE keep git on the real .git, and
    command-line config turns fsmonitor and hooks off.

    Raises WorktreeError when the pin cannot hold (`pin_problem`): starting
    unpinned is exactly the exploit, and a degraded pin would follow planted
    refs, so the session is refused and the operator told what to fix.
    Returns {} when `git_dir` is not a repository (no `config` file: tests
    and fakes); a real repo's .git/config is immutable on the host, so a
    worker cannot make its repo look like that. Blocking.

    t_20436f1534d6: with `full_access` (a full-access build run) only the
    config pairs: every command inherits the env, and a test suite's own
    `git init`/`git config`/`git commit` in a temp dir followed GIT_DIR /
    GIT_WORK_TREE into the shared .git (core.worktree, core.bare, refs). The
    location pin keeps a sandboxed agent from steering the CLI's unsandboxed
    startup git; a full-access agent already runs unsandboxed as the
    operator, so there it protects nothing. git finds the worktree from its
    own `.git` file. The refusals below still apply.
    """
    if git_dir is None or not (git_dir / "config").is_file():
        return {}
    git_dir = git_dir.absolute()
    worktree = worktree.absolute()
    if problem := pin_problem(git_dir, worktree):
        raise WorktreeError(
            f"[switchboard] refused to start a build run: {problem}, so git "
            "cannot be pinned to the repository's real .git and the agent's "
            "own git calls could run a program a worker planted. Fix it (for "
            "a planted commondir: remove it, or write `../..` into the "
            "task's), review the task, then start the run again."
        )
    # M4S Task 20: the CLI's own `git status` would enter a nested repository.
    if problem := nested_repo_problem(git_dir, worktree):
        raise WorktreeError(f"[switchboard] refused to start a build run: {problem}")
    # end M4S Task 20
    # t_20436f1534d6
    if full_access:
        return _config_env(BUILD_GIT_CONFIG)
    # end t_20436f1534d6
    env = {
        "GIT_DIR": str(_admin_for(git_dir, worktree) or git_dir),
        "GIT_COMMON_DIR": str(git_dir),
        "GIT_WORK_TREE": str(worktree),
    }
    env.update(_config_env(BUILD_GIT_CONFIG))
    return env


# M4S Task 20
MAX_NESTED_SHOWN = 3


def nested_repo_problem(git_dir: Path, worktree: Path) -> str | None:
    """Why no agent CLI may start in `worktree`, or None: its index holds a
    gitlink whose directory has its own `.git` (a nested repository a build
    staged or committed, or a populated submodule). The CLI (and the Codex
    app-server) runs `git status` itself at session start, outside the
    sandbox (on a laptop as the operator): git would run `git status` inside
    that repository with its config, and a planted clean filter would run.
    No config can stop it there (.gitmodules `ignore = none` beats
    diff.ignoreSubmodules), so the session is refused. A fresh checkout
    (plan, check, review) has empty gitlink directories and passes. Reads
    the index only (`ls-files --stage`), pinned. No index file holds no
    gitlink (git status then enters nothing): None without running git.
    Blocking."""
    admin = _admin_for(git_dir, worktree)
    if not os.path.lexists((admin or git_dir) / "index"):
        return None
    try:
        out = _run_git(
            git_dir.parent,
            ["ls-files", "--stage", "-z"],
            admin_dir=admin,
            work_tree=worktree,
            extra_env=NO_GLOBAL_GIT_CONFIG,
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except WorktreeError as exc:
        return f"the index of {worktree} cannot be read ({str(exc)[:200]})"
    nested = []
    for record in out.split("\0"):
        meta, _, path = record.partition("\t")
        if not path or not meta.startswith("160000 "):
            continue
        if os.path.lexists(worktree / path / ".git"):
            nested.append(path)
    if not nested:
        return None
    shown = ", ".join(nested[:MAX_NESTED_SHOWN])
    extra = len(nested) - MAX_NESTED_SHOWN
    more = f" and {extra} more" if extra > 0 else ""
    return (
        f"{worktree} holds a nested git repository at {shown}{more} (a gitlink "
        "whose directory has its own .git): the agent's own `git status` would "
        "run that repository's config (a filter) outside the sandbox. Fix: "
        "move its .git aside (or unstage it: `git rm --cached <path>`), review "
        "the task, then start the run again"
    )


# end M4S Task 20


def worktree_config_enabled(git_dir: Path) -> bool:
    """True if the repo's own config sets extensions.worktreeConfig, or if
    that cannot be read (fail closed). Reads only <git_dir>/config (git reads
    `extensions.*` from that file alone, without includes)."""
    env = {
        **os.environ,
        **_pinned_env(git_dir, None, None),
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    try:
        proc = subprocess.run(
            [
                "git",
                *_SAFE,
                *("config", "--file", str(git_dir / "config")),
                *("--type=bool", "--get", "extensions.worktreeConfig"),
            ],
            capture_output=True,
            text=True,
            env=env,
            cwd=git_dir,
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return True
    if proc.returncode == 1 and not proc.stdout.strip():
        return False  # not set
    return proc.returncode != 0 or proc.stdout.strip() != "false"


def config_includes(git_dir: Path) -> list[str] | None:
    """The `include.path` / `includeIf.*` keys in <git_dir>/config (names
    only, includes not followed), or None if the file cannot be read. An
    include pulls config (a filter driver, an fsmonitor) from another file,
    which may be one a worker can write (anything inside .git but config and
    hooks/). Doctor flags them (M3b re-review A5)."""
    env = {
        **os.environ,
        **_pinned_env(git_dir, None, None),
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    try:
        proc = subprocess.run(
            [
                "git",
                *_SAFE,
                *("config", "--file", str(git_dir / "config")),
                *("--no-includes", "--name-only", "--list"),
            ],
            capture_output=True,
            text=True,
            errors="replace",
            env=env,
            cwd=git_dir,
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return [
        name
        for name in proc.stdout.splitlines()
        if name.lower() == "include.path" or name.lower().startswith("includeif.")
    ]


@dataclass(frozen=True)
class FileChange:
    path: str
    added: int | None  # None: binary, or not tracked yet
    deleted: int | None
    untracked: bool = False


@dataclass(frozen=True)
class ChangedFiles:
    base: str  # merge base of the default branch and the task branch
    files: list[FileChange]  # at most MAX_CHANGED_FILES
    total: int


def _numstat(output: str) -> list[FileChange]:
    changes = []
    for record in output.split("\0"):
        if not record.strip():
            continue
        added, deleted, path = record.strip("\n").split("\t", 2)
        changes.append(
            FileChange(
                path=path,
                added=None if added == "-" else int(added),
                deleted=None if deleted == "-" else int(deleted),
            )
        )
    return changes


def changed_files(repo: RepoConfig, worktree: Path | None, branch: str) -> ChangedFiles:
    """Files the task changed: committed on `branch` since it left the default
    branch, plus (while the worktree exists) uncommitted and untracked files.

    Read-only and bounded (timeout, MAX_CHANGED_FILES). Blocking: call it with
    asyncio.to_thread (it touches no database).
    """
    t = GIT_TIMEOUT_SECONDS
    # M4S final fix D: never the daemon user's global config (_no_global).
    base = _no_global(repo.path, ["merge-base", repo.default_branch, branch], t)
    admin = None
    if worktree is not None and worktree.is_dir():
        admin = repo.path.absolute() / ".git" / "worktrees" / worktree.name
    if admin is not None and admin.is_dir():
        live = {"admin_dir": admin, "work_tree": worktree, "timeout": t}
        files = _numstat(_run_git(repo.path, ["diff", *_DIFF, base, "--"], **live))
        others = ["ls-files", "-z", "--others", "--exclude-standard"]
        files += [
            FileChange(path=path, added=None, deleted=None, untracked=True)
            for path in _run_git(repo.path, others, **live).split("\0")
            if path
        ]
    else:  # the task was closed: only what was committed
        diff = _no_global(repo.path, ["diff", *_DIFF, base, branch, "--"], t)
        files = _numstat(diff)
    kept = files[:MAX_CHANGED_FILES]
    return ChangedFiles(base=base[:12], files=kept, total=len(files))


# workspace Task 3
def ahead_behind(repo: RepoConfig, branch: str) -> tuple[int, int]:
    """(ahead, behind) of `branch` against the repo's default branch: its
    commits the default branch lacks, and the other way round. Read-only, no
    global config, bounded. Blocking: call it with asyncio.to_thread."""
    out = _no_global(
        repo.path,
        ["rev-list", "--left-right", "--count", f"{repo.default_branch}...{branch}"],
        GIT_TIMEOUT_SECONDS,
    )
    behind, ahead = (int(n) for n in out.split())
    return ahead, behind


# end workspace Task 3


# workspace Task 8: the worktree panel's reads (spec 2026-10-28-workspace-ui
# §3). Read-only, pinned and bounded like changed_files; blocking (call them
# with asyncio.to_thread). The diff endpoint only ever asks for a path that
# is in changed_files' list: these never take a free path from a request.
MAX_COMMITS = 100
DIFF_CAP = 1024 * 1024  # bytes of diff text sent; the rest is cut
_SEP, _END = "\x1f", "\x1e"


@dataclass(frozen=True)
class Commit:
    sha: str
    subject: str
    author: str
    at: str  # ISO 8601, the author date


@dataclass(frozen=True)
class FileDiff:
    path: str
    diff: str  # unified diff text, at most DIFF_CAP bytes; "" for binary
    binary: bool
    bytes: int  # the diff's whole size (an untracked file: the file's)
    truncated: bool


def commits(
    repo: RepoConfig,
    branch: str,
    *,
    since_default: bool = True,
    limit: int = MAX_COMMITS,
) -> list[Commit]:
    """`branch`'s commits the default branch lacks, newest first (or, with
    `since_default=False`, its latest `limit` commits)."""
    span = f"{repo.default_branch}..{branch}" if since_default else branch
    fmt = _SEP.join(("%H", "%s", "%an", "%aI")) + _END
    out = _no_global(
        repo.path,
        ["log", f"--max-count={limit}", f"--format={fmt}", span, "--"],
        GIT_TIMEOUT_SECONDS,
    )
    found = []
    for record in out.split(_END):
        parts = record.strip("\n").split(_SEP)
        if len(parts) == 4:
            found.append(Commit(*parts))
    return found


def _cut(text: str) -> tuple[str, int, bool]:
    data = text.encode("utf-8", "replace")
    if len(data) <= DIFF_CAP:
        return text, len(data), False
    cut = data[:DIFF_CAP].rfind(b"\n")
    kept = data[: cut if cut > 0 else DIFF_CAP].decode("utf-8", "ignore")
    return kept, len(data), True


def _untracked(worktree: Path, path: str) -> FileDiff:
    """An untracked file as all added. Never follows a symlink: no part of
    the path may be one, and a symlink itself shows as its target's name
    (as git shows one), never its target's content."""
    import stat

    rel = Path(path)
    if rel.is_absolute() or ".." in rel.parts:
        raise WorktreeError(f"not a worktree path: {path}")
    head = f"--- /dev/null\n+++ b/{path}\n"
    # review fix: opened from the worktree down with O_NOFOLLOW (directory by
    # directory, then the file), so a part swapped for a symlink after the
    # changed-file listing is refused, never followed
    fds: list[int] = []
    try:
        try:
            fds.append(os.open(worktree, os.O_RDONLY | os.O_DIRECTORY))
            for part in rel.parts[:-1]:
                flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                fds.append(os.open(part, flags, dir_fd=fds[-1]))
            st = os.stat(rel.name, dir_fd=fds[-1], follow_symlinks=False)
            if stat.S_ISLNK(st.st_mode):
                line = f"+{os.readlink(rel.name, dir_fd=fds[-1])}"
                body = f"{head}@@ -0,0 +1 @@\n{line}"
                return FileDiff(path, body, False, len(line), False)
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            fds.append(os.open(rel.name, flags, dir_fd=fds[-1]))
        except OSError as exc:  # ELOOP (a symlink), ENOTDIR, ENOENT, ...
            raise WorktreeError(f"not a worktree file: {path}") from exc
        st = os.fstat(fds[-1])
        if not stat.S_ISREG(st.st_mode):
            raise WorktreeError(f"not a file: {path}")
        size = st.st_size
        data = os.read(fds[-1], DIFF_CAP + 1)
    finally:
        for fd in reversed(fds):
            os.close(fd)
    if b"\0" in data[:8192]:
        return FileDiff(path, "", True, size, False)
    lines = data.decode("utf-8", "replace").splitlines()
    body = "\n".join(f"+{line}" for line in lines)
    kept, whole, cut = _cut(f"{head}@@ -0,0 +1,{len(lines)} @@\n{body}")
    return FileDiff(path, kept, False, max(whole, size), cut or size > DIFF_CAP)


def file_diff(
    repo: RepoConfig,
    worktree: Path | None,
    branch: str,
    path: str,
    *,
    untracked: bool,
) -> FileDiff:
    """One changed file's diff against the merge base of the default branch
    and `branch` (an uncommitted change included while the worktree lives);
    an untracked file as all added."""
    t = GIT_TIMEOUT_SECONDS
    base = _no_global(repo.path, ["merge-base", repo.default_branch, branch], t)
    admin = None
    if worktree is not None and worktree.is_dir():
        admin = repo.path.absolute() / ".git" / "worktrees" / worktree.name
    live = admin is not None and admin.is_dir()
    if untracked:
        if not live or worktree is None:
            raise WorktreeError("the worktree is gone")
        return _untracked(worktree, path)
    args = ["diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames"]
    spec = f":(literal){path}"  # review fix: a file name, never a pattern
    if live:
        pin = {"admin_dir": admin, "work_tree": worktree, "timeout": t}
        out = _run_git(repo.path, [*args, base, "--", spec], **pin)
    else:
        out = _no_global(repo.path, [*args, base, branch, "--", spec], t)
    if any(line.startswith("Binary files ") for line in out.splitlines()[:6]):
        return FileDiff(path, "", True, len(out.encode()), False)
    kept, whole, cut = _cut(out)
    return FileDiff(path, kept, False, whole, cut)


# end workspace Task 8


# workspace Task 9: a file in a worktree, for file:line links (spec §3). The
# same safe walk as plan_keep.read_plan: every directory opened with
# O_NOFOLLOW from the worktree down, the file with O_NOFOLLOW, then refused
# unless it is a regular file with one link. Never a path outside the
# worktree, never under .git. Blocking: call it with asyncio.to_thread.
FILE_READ_CAP = 8 * 1024 * 1024


class FileRefused(WorktreeError):
    """The file is there but not shown (a symlink, a hard link, binary...)."""


def worktree_relpath(path: str) -> tuple[str, ...] | None:
    """The parts of a relative path inside a worktree; None for anything
    else (absolute, empty parts, `.`/`..`, or any `.git` in any case: a
    case-insensitive file system opens `.GIT` as `.git`, and a nested one is
    a submodule's)."""
    if not path or path.startswith("/") or "\\" in path or "\0" in path:
        return None
    parts = tuple(path.split("/"))
    if any(p in ("", ".", "..") or p.casefold() == ".git" for p in parts):
        return None
    return parts


def read_worktree_file(worktree: Path, parts: tuple[str, ...]) -> bytes:
    """The file at `parts` under `worktree`, at most FILE_READ_CAP bytes.
    FileNotFoundError when it is not there; FileRefused for a symlink on the
    way or at the end, a non-regular file, a hard-linked or a bigger one."""
    import stat

    fds: list[int] = []
    try:
        try:
            fds.append(os.open(worktree, os.O_RDONLY | os.O_DIRECTORY))
            for part in parts[:-1]:
                fds.append(
                    os.open(
                        part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=fds[-1],
                    )
                )  # fmt: skip
            fd = os.open(
                parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fds[-1]
            )
            fds.append(fd)
        except FileNotFoundError:
            raise
        except OSError as exc:  # ELOOP (a symlink), ENOTDIR, ...
            raise FileRefused("a symlink or not a plain path: not shown") from exc
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise FileRefused("not a regular file")
        if st.st_nlink > 1:
            raise FileRefused("a hard-linked file: not shown")
        if st.st_size > FILE_READ_CAP:
            raise FileRefused("too large to show (over 8 MB)")
        chunks, left = [], FILE_READ_CAP + 1
        while left > 0 and (chunk := os.read(fd, min(left, 1 << 16))):
            chunks.append(chunk)
            left -= len(chunk)
        data = b"".join(chunks)
        if len(data) > FILE_READ_CAP:
            raise FileRefused("too large to show (over 8 MB)")
        if b"\0" in data[:8192]:
            raise FileRefused("a binary file: not shown")
        return data
    finally:
        for f in reversed(fds):
            os.close(f)


# end workspace Task 9


def ensure_worktree(
    repo: RepoConfig,
    root: Path,
    task_id: str,
    *,
    git_config: str | None = None,  # M4S Task 13: see check_git_config
    base: str | None = None,  # 088 T13: a crew loop's `origin/staging`
    branch: str | None = None,  # 091 Task 1: a native task's named branch
) -> tuple[Path, str]:
    branch = branch or f"sb/{task_id}"  # 091 Task 1
    path = root / repo.alias / task_id
    if path.exists():
        exclude_artifacts(repo)
        return path, branch
    check_git_config(repo, git_config)  # M4S Task 13: before any git runs
    path.parent.mkdir(parents=True, exist_ok=True)
    # Drop registrations whose directory was deleted out from under git.
    # M4S final fix D: these calls never read the daemon user's global
    # config (a filter there would run on the checkout), and the worktree's
    # links stay absolute (ABSOLUTE_LINKS).
    _no_global(repo.path, ["worktree", "prune"], None)
    # 088 T13: a named base is fetched first, then branched from (never
    # tracked); a fetch that fails leaves the base as it was (logged)
    if base is not None:
        try:
            _no_global(
                repo.path,
                ["fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "origin"],
                BASE_FETCH_TIMEOUT_SECONDS,
            )
        except WorktreeError as exc:
            log.warning("fetching origin for %s failed: %s", task_id, exc)
        check_git_config(repo, git_config)
        _no_global(
            repo.path,
            ["worktree", "add", "--no-track", "-b", branch, str(path), base],
            None,
        )
        exclude_artifacts(repo)
        return path, branch
    # end 088 T13
    check_git_config(repo, git_config)  # M4S Task 13: right before the add
    if _no_global(repo.path, ["branch", "--list", branch], None):
        _no_global(repo.path, ["worktree", "add", str(path), branch], None)
    else:
        # --no-track: never record upstream tracking in .git/config (immutable
        # on the host), even if default_branch names a remote-tracking ref.
        _no_global(
            repo.path,
            [
                *("worktree", "add", "--no-track", "-b", branch),
                *(str(path), repo.default_branch),
            ],
            None,
        )
    # end M4S final fix D
    exclude_artifacts(repo)
    return path, branch


def exclude_artifacts(repo: RepoConfig) -> None:
    """Keep read-only roles' .switchboard/ out of `git status` and commits.

    Best effort: a planted symlink or an unwritable info/ dir is refused by
    _ensure_excluded and only logged (the artifacts may then show in
    `git status`); it never stops a run from starting."""
    try:
        _ensure_excluded(repo.path / ".git" / "info", EXCLUDE_LINE)
    except OSError as exc:
        log.warning("could not keep .switchboard/ out of git in %s: %s", repo.path, exc)


def release_worktree(repo: RepoConfig, path: Path) -> None:
    if not path.exists():
        return
    # --force must stay: without it git first runs `git status` in the worktree
    # to look for changes, following the worktree's .git file, commondir and
    # config, all of which the worker can write. With --force git deletes the
    # directory without that check (the branch keeps every commit).
    # M4S final fix D: without the daemon user's global config.
    _no_global(repo.path, ["worktree", "remove", "--force", str(path)], None)


# M4 Task 4
def refuse_planted(git_dir: Path, admin_dir: Path | None) -> None:
    """The planted-commondir refusals of `_run_git` (see its comments): a main
    .git with a commondir file, or an admin dir whose commondir does not point
    at the real .git, raises WorktreeError. Never followed, never repaired."""
    if os.path.lexists(git_dir / "commondir"):
        raise WorktreeError(
            f"{git_dir}/commondir exists: a main repository never has one, so "
            "it was planted; remove it (and review the repo) before continuing"
        )
    if admin_dir is not None and not admin_commondir_ok(git_dir, admin_dir):
        raise WorktreeError(
            f"{admin_dir}/commondir does not point at {git_dir} (planted?): "
            "write `../..` into it (and review the task) before continuing"
        )


# Plan review I1: a checkout (or read) of a worker-written commit runs the
# commit's .gitattributes; with no global or system config, only the repo's
# immutable .git/config can define the filter, merge driver or lfs hook that
# such an attribute names.
# M4 security: no replace refs or grafts either (also in _pinned_env).
NO_GLOBAL_GIT_CONFIG = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    **NO_REPLACE_GIT_ENV,
}
_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_TASK_ID = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,99}$")


def _quiet(repo: RepoConfig, *args: str) -> str:
    """M4 final security review (M11): a pinned call with no global or system
    config and the usual timeout (gitops._read's twin, which cannot be
    imported here)."""
    return _run_git(
        repo.path,
        list(args),
        extra_env=NO_GLOBAL_GIT_CONFIG,
        timeout=GIT_TIMEOUT_SECONDS,
    )


# M4S final fix D (review Important 7, product review P2)
# `worktree.useRelativePaths` (git >= 2.48, from any config) would write a
# relative gitdir into the worktree's .git file and the admin dir's gitdir;
# Switchboard's pins and checks read them as absolute paths.
ABSOLUTE_LINKS = ("-c", "worktree.useRelativePaths=false")


def _no_global(repo: Path, args: list[str], timeout: float | None) -> str:
    """A pinned call with no global or system config (NO_GLOBAL_GIT_CONFIG)
    for the worktree calls that used to read the daemon user's ~/.gitconfig
    (`_git`); a `worktree` command also keeps its links absolute."""
    extra = ABSOLUTE_LINKS if args and args[0] == "worktree" else ()
    return _run_git(
        repo,
        args,
        extra_env=NO_GLOBAL_GIT_CONFIG,
        timeout=timeout,
        config_args=extra,
    )


# end M4S final fix D


def ensure_worktree_at(
    repo: RepoConfig,
    root: Path,
    task_id: str,
    start_sha: str,
    *,
    git_config: str | None = None,  # M4S Task 13: see check_git_config
    branch: str | None = None,  # P2 Task 6
) -> tuple[Path, str]:
    """The task worktree on branch sb/<task_id>, which a delivery starts at the
    freshly fetched `start_sha` (spec §3.2), not the local default branch. An
    existing path or branch is reused as is (recovery). Blocking.

    P2 Task 6: with `branch` (a fix delivery continuing a PR's branch
    `sb/<original task>`), see `_existing_branch_at`."""
    if not _HEX40.fullmatch(start_sha):
        raise ValueError(f"start_sha must be 40 hex characters, got {start_sha!r}")
    if not _TASK_ID.fullmatch(task_id) or ".." in task_id:
        raise ValueError(f"unsafe task id for a branch name: {task_id!r}")
    # P2 Task 6
    if branch is not None:
        sb, _, owner = branch.partition("/")
        # Orchestrator control: a delivery targeting an existing branch
        # (workflow/targets.py) passes that branch: any safe name but the
        # repo's default branch.
        if (sb != "sb" or not _TASK_ID.fullmatch(owner) or ".." in owner) and (
            not _target_branch_ok(branch) or branch == repo.default_branch
        ):
            raise ValueError(f"unsafe branch for a fix delivery: {branch!r}")
        # end Orchestrator control
    else:
        branch = f"sb/{task_id}"
    # end P2 Task 6
    path = root / repo.alias / task_id
    if path.exists():
        exclude_artifacts(repo)
        return path, branch
    check_git_config(repo, git_config)  # M4S Task 13: before any git runs
    path.parent.mkdir(parents=True, exist_ok=True)
    _quiet(repo, "worktree", "prune")  # M4 final security review (M11)
    # A reused branch holds worker commits: check them out without the daemon
    # user's global/system config (I1). --no-track: nothing into .git/config.
    if _quiet(repo, "branch", "--list", branch):
        if branch != f"sb/{task_id}":  # P2 Task 6
            _existing_branch_at(repo, branch, start_sha)
        args = ["worktree", "add", str(path), branch]
    else:
        args = ["worktree", "add", "--no-track", "-b", branch, str(path), start_sha]
    check_git_config(repo, git_config)  # M4S Task 13: right before the add
    _run_git(
        repo.path,
        args,
        extra_env=NO_GLOBAL_GIT_CONFIG,
        timeout=GIT_TIMEOUT_SECONDS * 6,
        config_args=ABSOLUTE_LINKS,  # M4S final fix D
    )
    exclude_artifacts(repo)
    return path, branch


# Orchestrator control
_TARGET_BRANCH = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")


def _target_branch_ok(name: str) -> bool:
    """gitops._branch's rules (a name git and Switchboard both take as is)."""
    return bool(
        _TARGET_BRANCH.fullmatch(name)
        and ".." not in name
        and "//" not in name
        and not name.startswith(("-", "/", "."))
        and not name.endswith(("/", ".", ".lock"))
    )


# end Orchestrator control


# P2 Task 6
def _existing_branch_at(repo: RepoConfig, branch: str, start_sha: str) -> None:
    """A fix delivery's local `branch` (left by the original delivery) must be
    at `start_sha` (the PR head Core fetched and checked) before the build
    worktree checks it out. Behind it: fast-forwarded (compare-and-set on the
    old value; no commit is lost). Anything else (local commits the PR head
    lacks) is refused, never reset."""
    ref = f"refs/heads/{branch}"
    listed = _quiet(repo, "worktree", "list", "--porcelain")
    held = [
        block.splitlines()[0].removeprefix("worktree ")
        for block in listed.split("\n\n")
        if f"branch {ref}" in block.splitlines()
    ]
    if held:
        raise WorktreeError(
            f"the branch {branch} is still checked out in {held[0]} (the original "
            "delivery's worktree?); close that task or remove the worktree, then "
            "retry"
        )
    local = _quiet(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
    if not _HEX40.fullmatch(local):
        raise WorktreeError(f"could not read the local branch {branch}: {local!r}")
    if local == start_sha:
        return
    if _quiet(repo, "merge-base", local, start_sha) != local:
        raise WorktreeError(
            f"the local branch {branch} is at {local[:12]}, which the PR head "
            f"{start_sha[:12]} does not contain: it holds commits that are not on "
            "GitHub; remove or rename the local branch (after saving what you "
            "need), then retry"
        )
    _quiet(repo, "update-ref", ref, start_sha, local)


# end P2 Task 6


def add_detached(
    repo: RepoConfig,
    path: Path,
    sha: str,
    *,
    git_config: str | None = None,  # M4S Task 13: see check_git_config
) -> Path:
    """A checkout of `sha` with no branch (plan, check and review workspaces).
    A path that exists is refused: a workspace is never reused for another
    SHA. Blocking."""
    if not _HEX40.fullmatch(sha):
        raise ValueError(f"sha must be 40 hex characters, got {sha!r}")
    if os.path.lexists(path):
        raise WorktreeError(f"{path} already exists")
    check_git_config(repo, git_config)  # M4S Task 13: before any git runs
    path.parent.mkdir(parents=True, exist_ok=True)
    _quiet(repo, "worktree", "prune")  # M4 final security review (M11)
    check_git_config(repo, git_config)  # M4S Task 13: right before the add
    _run_git(
        repo.path,
        ["worktree", "add", "--detach", str(path), sha],
        extra_env=NO_GLOBAL_GIT_CONFIG,
        timeout=GIT_TIMEOUT_SECONDS * 6,
        config_args=ABSOLUTE_LINKS,  # M4S final fix D
    )
    exclude_artifacts(repo)
    return path


# end M4 Task 4


# P2c Task 3: a helper's checkout. The head is read from the main repo's ref
# store (pinned, no global config), never through the parent's worktree; the
# checkout is detached at that SHA, so the helper has no branch to commit to
# or push.
_HELPER_BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")


def branch_head(repo: RepoConfig, branch: str) -> str | None:
    """The commit `refs/heads/<branch>` points at, or None (no such branch,
    an unsafe name, or git refused). Blocking."""
    if not _HELPER_BRANCH.fullmatch(branch) or ".." in branch:
        return None
    try:
        out = _quiet(repo, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}")
    except WorktreeError:
        return None
    return out if _HEX40.fullmatch(out) else None


def helper_checkout(
    repo: RepoConfig,
    root: Path,
    task_id: str,
    sha: str,
    *,
    git_config: str | None = None,
) -> Path:
    """The helper child task's detached, read-only checkout of `sha` at
    `<root>/<repo>/<task_id>` (where its task's worktree would be, so closing
    the task removes it). A path that exists is refused (add_detached).
    Blocking."""
    if not _TASK_ID.fullmatch(task_id):
        raise WorktreeError(f"bad task id {task_id!r}")
    return add_detached(repo, root / repo.alias / task_id, sha, git_config=git_config)


# end P2c Task 3


# M4S Task 13
# The laptop .git/config guard (M4S spec §8, S16). On a laptop (no
# worker_user) a worker may be able to write the repo's .git/config (a Codex
# run, an approved escape; the M4 final security review M7 accepted that
# risk for laptops). A filter driver, core.sshCommand, core.fsmonitor or an
# include planted there runs as the operator the next time the daemon's git,
# or an agent CLI's own `git status` outside the sandbox, reads the file.
# Core records the file's sha256 (repo_guards, migration 8) at `repo add`,
# at the first start after the upgrade or at first use, and refuses on a
# mismatch until the operator runs `switchboard repo trust-git-config`.
# Servers keep .git/config `chattr +i` (doctor, RepoGuard) and skip all of it.
#
# SQLite is read and written on the event loop only (guard_git_config,
# record_*). A thread's `git worktree add` gets the hash the loop confirmed
# and re-hashes right before git runs (check_git_config), so a write in
# between is refused too. What the hash cannot cover is refused outright:
# an include (the included file is not hashed) and extensions.worktreeConfig
# (git then also reads config.worktree files a build run can write).

MAX_GIT_CONFIG_BYTES = 1 << 20
GUARD_EVENT = "repo.git_config_trusted"
# Not "repo": the add-status API reads a repo's newest "repo" event.
GUARD_SUBJECT = "repo_guard"
GUARD_BY = ("repo_add", "upgrade", "operator")
# fullaccess: the orchestrator's trust_git_config, on the operator's message
GUARD_BY = (*GUARD_BY, "orchestrator")
# end fullaccess
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


class GitConfigRefused(WorktreeError):
    """The guard refused. `kind`: changed | unusable | missing | unrecorded
    | includes | worktree_config. The message names paths and the alias,
    never a config value (it reaches events, questions and the API)."""

    def __init__(self, message: str, *, alias: str, kind: str) -> None:
        super().__init__(message)
        self.alias = alias
        self.kind = kind


def guard_applies(config: Config) -> bool:
    """Laptop mode only: a server's .git/config is immutable (chattr +i)."""
    return not config.settings.worker_user


def _config_bytes(git_dir: Path) -> bytes | None:
    """The bytes of `<git_dir>/config`, or None when there is no such file.
    Opened with O_NOFOLLOW (a link could point at a file a worker controls)
    and O_NONBLOCK (a FIFO must not hang the caller). A link, anything but a
    regular file, more than MAX_GIT_CONFIG_BYTES or an unreadable file
    raises WorktreeError with the reason, never the content. Blocking."""
    path = git_dir / "config"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP or os.path.islink(path):
            raise WorktreeError(f"{path} is a symbolic link") from exc
        raise WorktreeError(f"{path} cannot be read ({exc.strerror})") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise WorktreeError(f"{path} is not a regular file")
        chunks: list[bytes] = []
        total = 0
        while chunk := os.read(fd, 65536):
            total += len(chunk)
            if total > MAX_GIT_CONFIG_BYTES:
                raise WorktreeError(f"{path} is larger than 1 MiB")
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError as exc:
        raise WorktreeError(f"{path} cannot be read ({exc.strerror})") from exc
    finally:
        os.close(fd)


def git_config_sha256(git_dir: Path) -> str:
    """The guard's hash of `<git_dir>/config` (M4S final fix D: of its
    canonical form, `canonical_sha256`). A missing file, a link or anything
    but a small regular file git can parse raises WorktreeError. Blocking."""
    data = _config_bytes(git_dir)
    if data is None:
        raise WorktreeError(f"{git_dir / 'config'} does not exist")
    return canonical_sha256(data)


# M4S final fix D (product review P2): the guard tripped on the operator's
# own git: `git push -u` (branch.<b>.remote/merge), VS Code
# (branch.<b>.vscode-merge-base), `gh repo set-default`
# (remote.<r>.gh-resolved), `git remote set-url`. The guard hashes a
# canonical form instead of the bytes: git's own parse of the file (`git
# config --file - --no-includes --list -z`: names normalised, comments and
# layout gone, nothing executed), in file order, without those keys. A
# remote's url and fetch values are left out, but the remote itself is kept,
# so a new remote (`git remote add`) still counts; a url with a transport
# helper (`ext::`, `<helper>::`) keeps its value. Every other key, the
# remote's other keys (uploadpack, receivepack, vcs, proxy) included,
# counts. M4's remote-config refusals (gitops.remote_config_problem) read
# the file themselves and are unchanged.
CANON_VERSION = b"switchboard-git-config-canon-v1"
_BRANCH_HARMLESS = frozenset({"remote", "merge", "pushremote", "vscode-merge-base"})
_REMOTE_KEPT_AS_NAME = frozenset({"url", "fetch"})
MAX_CANON_CACHE = 256
# sha256 of the bytes -> (canonical sha256, leaked_keys) (t_20436f1534d6: the
# leaked keys come from the same parse)
_CANON_CACHE: dict[str, tuple[str, tuple[str, ...]]] = {}


def canonical_entries(data: bytes) -> list[bytes]:
    """The entries the guard hashes (`name\\nvalue`, or `name`), in file
    order. WorktreeError when git cannot parse the file. Blocking."""
    env = {
        **{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    argv = ["git", *_SAFE, "config", "--file", "-", "--no-includes", "--list", "-z"]
    try:
        proc = subprocess.run(
            argv,
            input=data,
            capture_output=True,
            env=env,
            cwd="/",
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise WorktreeError(f"git cannot read the .git/config ({exc})") from exc
    if proc.returncode != 0:
        why = proc.stderr.decode(errors="replace").strip()[:200]
        raise WorktreeError(f"git cannot parse the .git/config ({why})")
    out: list[bytes] = []
    named: set[bytes] = set()
    for entry in proc.stdout.split(b"\0"):
        if not entry:
            continue
        name, _, value = entry.partition(b"\n")
        section, _, rest = name.partition(b".")
        sub, _, key = rest.rpartition(b".")
        sec, k = section.lower(), key.decode(errors="replace").lower()
        if sec == b"branch" and sub and k in _BRANCH_HARMLESS:
            continue
        if sec == b"remote" and sub and k == "gh-resolved":
            continue
        plain = k == "fetch" or b"::" not in value  # no transport helper
        if sec == b"remote" and sub and k in _REMOTE_KEPT_AS_NAME and plain:
            marker = b"remote." + sub
            if marker not in named:
                named.add(marker)
                out.append(marker)
            continue
        out.append(entry)
    return out


def canonical_sha256(data: bytes) -> str:
    """The guard's hash of a .git/config's bytes (see canonical_entries).
    Cached by the bytes' own sha256. Blocking (one git call per new file)."""
    return canonical_state(data)[0]


def canonical_state(data: bytes) -> tuple[str, tuple[str, ...]]:
    """(canonical_sha256, leaked_keys) from one parse of the bytes (cached as
    canonical_sha256 is). Blocking (one git call per new file)."""
    raw = hashlib.sha256(data).hexdigest()
    if (hit := _CANON_CACHE.get(raw)) is not None:
        return hit
    digest = hashlib.sha256(CANON_VERSION)
    entries = canonical_entries(data)
    for entry in entries:
        digest.update(b"\0" + entry)
    got = (digest.hexdigest(), leaked_keys(entries))  # t_20436f1534d6
    if len(_CANON_CACHE) >= MAX_CANON_CACHE:
        _CANON_CACHE.clear()
    _CANON_CACHE[raw] = got
    return got


# end M4S final fix D


# t_20436f1534d6: what a leaked build-run pin writes. A test or command that
# ran `git init` elsewhere with a build run's GIT_DIR / GIT_WORK_TREE set
# wrote core.worktree (and often core.bare = true) into the shared config.
_TRUE = frozenset({"true", "yes", "on", "1"})


def leaked_keys(entries: list[bytes]) -> tuple[str, ...]:
    """The key names (never values) among canonical_entries that look like
    a leaked git pin: core.worktree, and core.bare when true."""
    keys = set()
    for entry in entries:
        name, sep, value = entry.partition(b"\n")
        if name == b"core.worktree":
            keys.add("core.worktree")
        # a key with no `=` is true
        elif name == b"core.bare" and (
            not sep or value.decode(errors="replace").lower() in _TRUE
        ):
            keys.add("core.bare")
    return tuple(sorted(keys))


LEAKED_PIN_HINT = (
    "It sets {keys}: this looks like a leaked git pin (a test or command "
    "that ran git elsewhere with a build run's GIT_DIR / GIT_WORK_TREE wrote "
    "into this repository), so do not trust this change: unset those keys "
    "(and check for stray branches and worktrees), then run {trust}."
)


# end t_20436f1534d6


@dataclass(frozen=True)
class ConfigState:
    """What the guard read: `data` None means no file (not a repository) or
    an `unusable` one; `extra` is (kind, keys) for settings that come from a
    file the hash does not cover."""

    path: Path
    data: bytes | None
    unusable: str | None = None
    extra: tuple[str, str] | None = None
    canonical: str | None = None  # M4S final fix D: canonical_sha256(data)
    leaked: tuple[str, ...] = ()  # t_20436f1534d6: leaked_keys, same parse

    @property
    def sha256(self) -> str | None:
        # M4S final fix D: the canonical hash (computed when the file is
        # read), never the raw bytes'.
        if self.data is None:
            return None
        return self.canonical or canonical_sha256(self.data)
        # end M4S final fix D


def read_config_state(repo: RepoConfig) -> ConfigState:
    """Read `<repo>/.git/config` for the guard. Blocking (file IO and two
    `git config --file` reads, includes never followed, nothing executed)."""
    git_dir = repo.path.absolute() / ".git"
    path = git_dir / "config"
    try:
        data = _config_bytes(git_dir)
    except WorktreeError as exc:
        return ConfigState(path, None, unusable=str(exc))
    if data is None:
        return ConfigState(path, None)
    includes = config_includes(git_dir)
    if includes is None:
        return ConfigState(path, None, unusable=f"git cannot read {path}")
    # M4S final fix D: the canonical hash, from the bytes just read.
    # t_20436f1534d6: and the leaked-pin keys, from the same parse
    try:
        canon, leaked = canonical_state(data)
    except WorktreeError:
        return ConfigState(path, None, unusable=f"git cannot read {path}")
    if includes:
        keys = ", ".join(sorted(set(includes)))[:200]
        return ConfigState(
            path, data, extra=("includes", keys), canonical=canon, leaked=leaked
        )
    if worktree_config_enabled(git_dir):
        return ConfigState(
            path,
            data,
            extra=("worktree_config", "extensions.worktreeConfig"),
            canonical=canon,
            leaked=leaked,
        )
    return ConfigState(path, data, canonical=canon, leaked=leaked)
    # end M4S final fix D


def _trust(repo: RepoConfig) -> str:
    return f"`switchboard repo trust-git-config {repo.alias}`"


def _refusal(repo: RepoConfig, state: ConfigState, kind: str, when: str = "") -> str:
    """The refusal text: one path each (it is cut at 500 to 2000 characters
    where it is shown), the fix last, never a config value."""
    if kind == "changed":  # M4S spec §8, verbatim
        # M4S final fix D (product review P2): the operator's own git can
        # change it too (keys it only bookkeeps are not counted).
        text = (
            "the repository's .git/config changed since Switchboard recorded it "
            "(you or a build run changed it; a build run may have written a "
            "filter or hook setting); review it with "
            f"`git -C {repo.path} config --list --show-origin`, then run "
            f"{_trust(repo)}"
        )
        # end M4S final fix D
        # t_20436f1534d6: name the likely cause (read with the file)
        if state.leaked:
            keys = ", ".join(state.leaked)
            hint = LEAKED_PIN_HINT.format(keys=keys, trust=_trust(repo))
            text = f"{text}. {hint}"
        return text
        # end t_20436f1534d6
    if kind == "unusable":
        return (
            f"{state.unusable}: Switchboard runs no git and starts no agent on "
            f"{repo.alias} (a link or special file can hide what git reads); "
            f"fix: put back a plain .git/config file, then run {_trust(repo)}"
        )
    if kind == "missing":
        return (
            f"{state.path} is missing, but Switchboard recorded it{when} (a "
            f"build run may have moved it); fix: put it back, then run "
            f"{_trust(repo)}"
        )
    if kind == "unrecorded":
        return (
            f"no .git/config guard is recorded for {repo.alias} yet (the daemon "
            "records one at its next start or first use); fix: restart the "
            f"daemon, or review it and run {_trust(repo)}"
        )
    if kind == "includes":
        keys = state.extra[1] if state.extra else "include.path"
        return (
            f"{state.path} includes other files ({keys}); Switchboard hashes "
            ".git/config only, so it cannot vouch for the included settings (a "
            "build run may be able to write that file); fix: move what you need "
            "into .git/config itself, remove the include (`git config --unset "
            "include.path`, or `--remove-section` for an includeIf), then run "
            f"{_trust(repo)}"
        )
    return (
        f"{state.path} enables extensions.worktreeConfig, so git also reads "
        "config.worktree files a build run can write; fix: move what you need "
        "into .git/config itself, run `git config --unset "
        f"extensions.worktreeConfig`, then run {_trust(repo)}"
    )


def _refused(
    repo: RepoConfig, state: ConfigState, kind: str, when: str = ""
) -> GitConfigRefused:
    return GitConfigRefused(
        _refusal(repo, state, kind, when), alias=repo.alias, kind=kind
    )


@dataclass(frozen=True)
class GuardRow:
    repo: str
    sha256: str
    recorded_at: str
    recorded_by: str


def guard_row(core: "Core", alias: str) -> GuardRow | None:
    """The recorded guard of `alias`. Event loop only (SQLite)."""
    row = core.conn.execute(
        "SELECT repo, git_config_sha256, recorded_at, recorded_by"
        " FROM repo_guards WHERE repo = ?",
        (alias,),
    ).fetchone()
    if row is None:
        return None
    return GuardRow(row[0], row[1], row[2], row[3])


def record_git_config(
    core: "Core", alias: str, sha256: str, by: str, *, only_if_missing: bool = False
) -> bool:
    """Record `sha256` as the trusted .git/config of `alias`, with
    `repo.git_config_trusted` (repo, sha256, previous, by) in the same
    transaction. `only_if_missing`: a row that exists stays (False). The row
    is replaced, never deleted; the events keep every earlier hash. Event
    loop only (Core is the only writer)."""
    if by not in GUARD_BY:
        raise ValueError(f"recorded_by must be one of {GUARD_BY}, got {by!r}")
    if not _HEX64.fullmatch(sha256):
        raise ValueError("sha256 must be 64 lowercase hex characters")
    with core.tx() as conn:
        old = conn.execute(
            "SELECT git_config_sha256 FROM repo_guards WHERE repo = ?", (alias,)
        ).fetchone()
        if old is not None and only_if_missing:
            return False
        conn.execute(
            "INSERT INTO repo_guards (repo, git_config_sha256, recorded_at,"
            " recorded_by) VALUES (?, ?, ?, ?) ON CONFLICT(repo) DO UPDATE SET"
            " git_config_sha256 = excluded.git_config_sha256,"
            " recorded_at = excluded.recorded_at,"
            " recorded_by = excluded.recorded_by",
            (alias, sha256, core.now(), by),
        )
        core._event(
            GUARD_SUBJECT,
            alias,
            GUARD_EVENT,
            repo=alias,
            sha256=sha256,
            previous=old[0] if old is not None else None,
            by=by,
        )
    checkpoint_passive(core.conn)  # doctor reads the file, not the WAL
    return True


def trusted_copy_dir(config: Config) -> Path:
    """`<state dir>/git/trusted-config`: a copy of every .git/config Core
    recorded, named by its sha256 (written once, never overwritten), so
    `trust-git-config` can show the operator what changed."""
    return config.settings.db_path.parent / "git" / "trusted-config"


def save_trusted_copy(config: Config, data: bytes) -> Path | None:
    """Keep `data` as `<trusted_copy_dir>/<sha256>.config` (0600, dirs 0700).
    Best effort: the hash in repo_guards is what the guard compares; a copy
    that cannot be written is logged and the diff falls back to the whole
    file. Blocking."""
    # M4S final fix D: named by the guard's (canonical) hash.
    try:
        name = f"{canonical_sha256(data)}.config"
    except WorktreeError as exc:
        log.warning("could not keep a copy of a trusted .git/config: %s", exc)
        return None
    # end M4S final fix D
    d = trusted_copy_dir(config)
    try:
        for p in (d.parent, d):
            with contextlib.suppress(FileExistsError):
                os.mkdir(p, 0o700)
        dir_fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            try:
                fd = os.open(
                    name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=dir_fd,
                )
            except FileExistsError:
                return d / name  # the same bytes (trusted_copy verifies)
            try:
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view) :]
            finally:
                os.close(fd)
        finally:
            os.close(dir_fd)
    except OSError as exc:
        log.warning("could not keep a copy of a trusted .git/config: %s", exc)
        return None
    return d / name


def trusted_copy(config: Config, sha256: str) -> bytes | None:
    """The saved copy of the .git/config whose hash is `sha256`, or None when
    there is none or it no longer matches its name. Blocking."""
    if not _HEX64.fullmatch(sha256):
        return None
    try:
        data = _config_bytes_at(trusted_copy_dir(config) / f"{sha256}.config")
    except OSError:
        return None
    # M4S final fix D: the canonical hash names the copy.
    try:
        if data is None or canonical_sha256(data) != sha256:
            return None
    except WorktreeError:
        return None
    # end M4S final fix D
    return data


def _config_bytes_at(path: Path) -> bytes | None:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_GIT_CONFIG_BYTES:
            return None
        return os.read(fd, MAX_GIT_CONFIG_BYTES + 1)
    finally:
        os.close(fd)


def _judge(core: "Core", repo: RepoConfig, state: ConfigState) -> str | None:
    """The hash every later git call must still see, or GitConfigRefused.
    None: no .git/config and nothing recorded (not a repository: fakes, and
    every git call fails anyway). Event loop only."""
    row = guard_row(core, repo.alias)
    if state.unusable is not None:
        raise _refused(repo, state, "unusable")
    if state.data is None:
        if row is None:
            return None
        when = f" ({row.recorded_by}, {row.recorded_at})"
        raise _refused(repo, state, "missing", when)
    if row is None:
        raise _refused(repo, state, "unrecorded")
    if row.sha256 != state.sha256:
        raise _refused(repo, state, "changed")
    if state.extra is not None:
        raise _refused(repo, state, state.extra[0])
    return state.sha256


async def guard_git_config(
    core: "Core",
    repo: RepoConfig,
    config: Config,
    *,
    warn_only: bool | None = None,  # fullaccess: None = repo_full_access
) -> str | None:
    """M4S spec §8, on the event loop, before Core's git touches the repo
    after a run could have written it (a worktree add, the freeze step, the
    files panel) and before an agent CLI starts or reopens in it. Laptop
    only: a server returns None at once (chattr +i is its control).

    Returns the confirmed sha256, which a thread's `git worktree add` gets as
    `git_config=` (check_git_config). A repo without a row is recorded
    (`upgrade`: registered before M4S, or added to repos.yaml by hand) and
    passes. Raises GitConfigRefused (a WorktreeError) with the reason and
    the fix `switchboard repo trust-git-config <alias>`.

    fullaccess: `warn_only` (default: the repo is full access) records
    `repo.git_config_warned` and one attention notice per (alias, sha256)
    instead, and returns the file's current hash (every later git call must
    still see that); `unusable` and `missing` still raise."""
    if not guard_applies(config):
        return None
    state = await asyncio.to_thread(read_config_state, repo)
    if (
        state.data is not None
        and state.sha256 is not None
        and guard_row(core, repo.alias) is None
        and record_git_config(
            core, repo.alias, state.sha256, "upgrade", only_if_missing=True
        )
    ):
        await asyncio.to_thread(save_trusted_copy, config, state.data)
    # fullaccess: on a full-access repo the gate warns and the work goes on;
    # what git itself cannot use (unusable, missing) still refuses
    if warn_only is None:
        warn_only = repo_full_access(config, repo.alias)
    try:
        return _judge(core, repo, state)
    except GitConfigRefused as exc:
        if not warn_only or exc.kind in STILL_REFUSED or state.sha256 is None:
            raise
        # t_20436f1534d6: a changed file that looks like a leaked git pin
        leaked = state.leaked if exc.kind == "changed" else ()
        warn_git_config(core, repo, exc.kind, state.sha256, leaked)
        # end t_20436f1534d6
        return state.sha256
    # end fullaccess


def git_config_refusal(
    core: "Core", repo: RepoConfig, config: Config
) -> GitConfigRefused | None:
    """What the guard would refuse now, without recording anything (doctor:
    `kind` unrecorded is a repo the daemon will record at its next start).
    None on a server, or when the guard would pass. Blocking; reads
    SQLite, so call it where the caller's Core lives."""
    if not guard_applies(config):
        return None
    try:
        _judge(core, repo, read_config_state(repo))
    except GitConfigRefused as exc:
        return exc
    return None


def git_config_problem(core: "Core", repo: RepoConfig, config: Config) -> str | None:
    """`git_config_refusal` as text (with the fix), or None."""
    refusal = git_config_refusal(core, repo, config)
    return None if refusal is None else str(refusal)


def check_git_config(repo: RepoConfig, expected: str | None) -> None:
    """In the thread, right before a daemon `git worktree add` (and before
    the prune before it): `<repo>/.git/config` must still hash to the
    `expected` sha256 the event loop confirmed (`guard_git_config`). None:
    nothing to check (a server, or a caller with no guard: the daemon's own
    callers always pass it; a test pins that). Never touches SQLite."""
    if expected is None:
        return
    git_dir = repo.path.absolute() / ".git"
    state = ConfigState(git_dir / "config", None)
    try:
        data = _config_bytes(git_dir)
    except WorktreeError as exc:
        state = ConfigState(state.path, None, unusable=str(exc))
        raise _refused(repo, state, "unusable") from exc
    if data is None:
        raise _refused(repo, state, "missing")
    # M4S final fix D: the canonical hash; a file git cannot parse is
    # unusable.
    try:
        now = canonical_sha256(data)
    except WorktreeError as exc:
        state = ConfigState(state.path, None, unusable=str(exc))
        raise _refused(repo, state, "unusable") from exc
    if now != expected:
        raise _refused(repo, state, "changed")
    # end M4S final fix D


def record_missing_guards(core: "Core", config: Config) -> list[str]:
    """At daemon start (app.build), laptop mode: record a guard (`upgrade`)
    for every configured repo that has none, and keep a copy for the diff.
    Exactly once per repo: an existing row is never touched. A repo whose
    .git/config cannot be used is logged and skipped (the guard refuses it
    at use); one without a .git/config is not a repository. Returns the
    aliases recorded. Blocking, before the event loop runs."""
    if not guard_applies(config):
        return []
    done: list[str] = []
    for repo in config.repos:
        if guard_row(core, repo.alias) is not None:
            continue
        try:
            data = _config_bytes(repo.path.absolute() / ".git")
        except WorktreeError as exc:
            log.warning("no .git/config guard recorded for %s: %s", repo.alias, exc)
            continue
        if data is None:
            continue
        # M4S final fix D: the canonical hash.
        try:
            sha = canonical_sha256(data)
        except WorktreeError as exc:
            log.warning("no .git/config guard recorded for %s: %s", repo.alias, exc)
            continue
        # end M4S final fix D
        if record_git_config(core, repo.alias, sha, "upgrade", only_if_missing=True):
            save_trusted_copy(config, data)
            done.append(repo.alias)
    return done


async def record_added_repo(core: "Core", repo: RepoConfig, config: Config) -> None:
    """`repo add` (CLI and API): the fresh clone's .git/config is the
    guard's first record (`repo_add`), laptop mode. Never fails the add
    (the repo is registered already): a problem is logged and the guard
    records at first use instead."""
    if not guard_applies(config):
        return
    try:
        data = await asyncio.to_thread(_config_bytes, repo.path.absolute() / ".git")
        if data is None:
            return
        # M4S final fix D: the canonical hash.
        sha = await asyncio.to_thread(canonical_sha256, data)
        record_git_config(core, repo.alias, sha, "repo_add")
        # end M4S final fix D
        await asyncio.to_thread(save_trusted_copy, config, data)
    except Exception:
        log.exception("could not record the .git/config guard of %s", repo.alias)


# end M4S Task 13


# fullaccess: the gate warns on a full-access repo.
GIT_CONFIG_WARNED = "repo.git_config_warned"
STILL_REFUSED = ("unusable", "missing")  # git itself cannot use the file
WARNED_TEXT = (
    "{alias}: the repository's .git/config {what}; ask the orchestrator to "
    "review and trust it. Full access: Switchboard's work went on."
)
_WHAT = {
    "changed": "changed since trusted",
    "unrecorded": "is not recorded yet",
    "includes": "includes other files the guard cannot hash",
    "worktree_config": "enables extensions.worktreeConfig",
}
_NOTICE_POSTERS: "weakref.WeakKeyDictionary[Core, Callable[[str], None]]" = (
    weakref.WeakKeyDictionary()
)


def bind_notice_poster(core: "Core", poster: Callable[[str], None] | None) -> None:
    """How the daemon sends a recorded notice row (Telegram); None: web only."""
    if poster is None:
        _NOTICE_POSTERS.pop(core, None)
    else:
        _NOTICE_POSTERS[core] = poster


def warn_git_config(
    core: "Core",
    repo: RepoConfig,
    kind: str,
    sha: str,
    leaked: tuple[str, ...] = (),  # t_20436f1534d6: ConfigState.leaked
) -> bool:
    """`repo.git_config_warned` {alias, kind, sha256} and one notice, once per
    (alias, the file's canonical `sha`): the guard runs before every git
    call, so a repeat is not news. True when this call recorded it. Event
    loop only (SQLite). t_20436f1534d6: with `leaked` key names the event
    adds {cause: "leaked_git_pin", keys} and the notice LEAKED_PIN_HINT."""
    from switchboard import attention_store
    from switchboard.attention import Event

    key = f"git_config_warned:{repo.alias}:{sha}"
    if attention_store.item_for_key(core, key) is not None:
        return False
    text = WARNED_TEXT.format(alias=repo.alias, what=_WHAT.get(kind, kind))
    # t_20436f1534d6
    cause: dict[str, object] = {}
    if leaked:
        cause = {"cause": "leaked_git_pin", "keys": list(leaked)}
        hint = LEAKED_PIN_HINT.format(keys=", ".join(leaked), trust=_trust(repo))
        text = f"{text} {hint}"
    # end t_20436f1534d6
    with core.tx():
        if attention_store.item_for_key(core, key) is not None:
            return False
        core._event(
            GUARD_SUBJECT, repo.alias, GIT_CONFIG_WARNED,
            alias=repo.alias, kind=kind, sha256=sha, **cause,
        )  # fmt: skip
        notice = core._record_message_tx("core_to_user", "web", text, kind="notice")
        attention_store.record_tx(
            core, Event(GIT_CONFIG_WARNED, key, None, core.clock()), message_id=notice
        )
    log.warning("%s (%s)", text, kind)
    if (poster := _NOTICE_POSTERS.get(core)) is not None:
        try:
            poster(notice)
        except Exception:
            log.exception("could not post the .git/config warning of %s", repo.alias)
    return True


# The review the operator (`switchboard repo trust-git-config`) and the
# orchestrator (`trust_git_config`) read before trusting a changed file.
@dataclass(frozen=True)
class Review:
    """`git_config_review`'s answer. `problem`: nothing can be trusted (the
    reason, with "(nothing was recorded)"); `up_to_date`: the file is what
    was recorded (`message` says so); else `lines` is what the operator is
    shown (a header, then the diff or the whole file), `notes` M4's remote
    refusals that trusting does not lift, `sha256` what a trust records."""

    alias: str
    sha256: str | None = None
    lines: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    problem: str | None = None
    up_to_date: bool = False
    message: str = ""
    data: bytes | None = None


def git_config_review(config: Config, core: "Core", alias: str) -> Review:
    """What the repo's .git/config is now against what Core recorded. Reads
    only; KeyError for an unknown alias. Blocking (file IO, git parses)."""
    import difflib

    repo = next((r for r in config.repos if r.alias == alias), None)
    if repo is None:
        raise KeyError(alias)
    state = read_config_state(repo)
    if state.unusable is not None:
        return Review(
            alias,
            problem=f"{state.unusable}; fix: put back a plain .git/config file, "
            "then run this again (nothing was recorded)",
        )
    if state.data is None or state.sha256 is None:
        return Review(
            alias,
            problem=f"{state.path} does not exist: nothing to trust (nothing was "
            "recorded)",
        )
    if state.extra is not None:
        refusal = _refusal(repo, state, state.extra[0])
        return Review(alias, problem=f"{refusal} (nothing was recorded)")
    row = guard_row(core, alias)
    if row is not None and row.sha256 == state.sha256:
        return Review(
            alias,
            sha256=state.sha256,
            up_to_date=True,
            message=f"{state.path} matches what Switchboard recorded "
            f"({row.recorded_by}, {row.recorded_at}): nothing to do",
        )
    now = state.data.decode(errors="replace")
    old = trusted_copy(config, row.sha256) if row is not None else None
    lines: list[str] = []
    if row is None:
        lines += [f"no .git/config is recorded for {alias} yet; {state.path} now:", now]
    elif old is None:
        lines += [
            f"{state.path} changed since Switchboard recorded it "
            f"({row.recorded_by}, {row.recorded_at}); no saved copy matches the "
            "recorded hash, so here is the whole file now:",
            now,
        ]
    else:
        diff = difflib.unified_diff(
            old.decode(errors="replace").splitlines(keepends=True),
            now.splitlines(keepends=True),
            fromfile=f"trusted ({row.recorded_by}, {row.recorded_at})",
            tofile="now",
        )
        lines += [
            f"{state.path} changed since Switchboard recorded it "
            f"({row.recorded_by}, {row.recorded_at}):",
            "".join(line if line.endswith("\n") else line + "\n" for line in diff),
        ]
    # M4's remote-config refusals (M4 final security review M7) stay: a
    # trusted file is not a whitelist for keys that steer fetch and push.
    from switchboard.workflow import gitops

    notes: list[str] = []
    if problem := gitops.remote_config_problem(repo):
        notes.append(
            "note: trusting it does not lift this; fetch and push still refuse: "
            + problem
        )
    return Review(
        alias,
        sha256=state.sha256,
        lines=tuple(lines),
        notes=tuple(notes),
        data=state.data,
    )


def trust_reviewed(
    config: Config, core: "Core", alias: str, sha256: str, by: str
) -> str | None:
    """Record the repo's .git/config as trusted (`by`) only if it still
    hashes to the reviewed `sha256` and nothing the hash cannot cover came
    in; the refusal text otherwise (nothing recorded). Blocking file IO, and
    SQLite: call it where Core lives (the event loop)."""
    repo = next((r for r in config.repos if r.alias == alias), None)
    if repo is None:
        return f"unknown repo: {alias}"
    again = read_config_state(repo)
    if again.sha256 != sha256 or again.unusable or again.extra or again.data is None:
        return (
            f"{again.path} changed since that review (or is not usable now): "
            "nothing was recorded; review it again"
        )
    record_git_config(core, alias, sha256, by)
    save_trusted_copy(config, again.data)
    return None


# end fullaccess


# M4S final fix D (review Important 7): the guard is re-checked right before
# each daemon git call that reads config, not only before a worktree add.
# `guarded(repo, sha)` (the hash guard_git_config confirmed on the event
# loop) holds for the code inside it, threads started with asyncio.to_thread
# included (they copy the context); `daemon_git`, which every daemon git
# call goes through, re-hashes .git/config for a call into that repository.
# What remains: the window between that re-hash and git's own read of the
# file when the process starts (milliseconds); a writer racing in that window
# still wins sometimes. Servers keep .git/config immutable instead.
_GUARDED: contextvars.ContextVar[tuple[tuple[str, RepoConfig, str], ...]] = (
    contextvars.ContextVar("switchboard_git_config_guard", default=())
)


@contextlib.contextmanager
def guarded(repo: RepoConfig, expected: str | None) -> Iterator[None]:
    """Every daemon git call into `repo` inside this block re-checks that
    .git/config still has the `expected` hash (GitConfigRefused otherwise).
    None (a server, or no guard): nothing to check."""
    if expected is None:
        yield
        return
    with guard_scope():
        hold(repo, expected)
        yield


@contextlib.contextmanager
def guard_scope() -> Iterator[None]:
    """A scope for `hold`: guards held inside it end with it."""
    token = _GUARDED.set(_GUARDED.get())
    try:
        yield
    finally:
        _GUARDED.reset(token)


def hold(repo: RepoConfig, expected: str | None) -> contextvars.Token[Any] | None:
    """From here to the end of the enclosing `guard_scope`, or until
    `unhold(token)` (in this task's context, threads from asyncio.to_thread
    included), daemon git calls into `repo` re-check .git/config against
    `expected`. None: nothing to check (returns None)."""
    if expected is None:
        return None
    key = str(repo.path.absolute() / ".git")
    return _GUARDED.set((*_GUARDED.get(), (key, repo, expected)))


def unhold(token: contextvars.Token[Any] | None) -> None:
    """End a `hold` (None: nothing was held)."""
    if token is not None:
        _GUARDED.reset(token)


def recheck_guard(env: Mapping[str, str]) -> None:
    """daemon_git's re-check: the call's GIT_COMMON_DIR against every guard
    in force (the repository it pins; a call without one has no guard)."""
    held = _GUARDED.get()
    if not held:
        return
    common = env.get("GIT_COMMON_DIR")
    for key, repo, expected in held:
        if common == key:
            check_git_config(repo, expected)


# Where a build run's commits write in the repository's .git (a linked
# worktree): objects, refs, logs and the task's admin dir. Never .git itself
# (config, hooks/, info/attributes, packed-refs).
GIT_WRITE_DIRS = ("objects", "refs", "logs")


def build_writable_roots(git_dir: Path | None, worktree: Path) -> list[str]:
    """Codex's writable roots for a build run in `worktree`. With a real
    repository and a linked worktree: the worktree, then GIT_WRITE_DIRS and
    the admin dir that exist. The main checkout itself (only tests and live
    checks run there: its index and HEAD live in .git itself) or a
    `git_dir` that is no repository (fakes) keep the old pair."""
    if git_dir is None:
        return [str(worktree)]
    old = [str(worktree), str(git_dir)]
    if not (git_dir / "objects").is_dir():
        return old
    admin = _admin_for(git_dir, worktree)
    if admin is None:
        return old
    dirs = [git_dir / name for name in GIT_WRITE_DIRS] + [admin]
    return [str(worktree)] + [str(d) for d in dirs if d.is_dir()]


# end M4S final fix D


SWITCHBOARD_DIR = ".switchboard"  # per-worktree scratch (M3b artifacts, tmp)
EXCLUDE_LINE = f"/{SWITCHBOARD_DIR}/"


def private_tmp(worktree: Path, git_dir: Path | None) -> Path:
    """`<worktree>/.switchboard/tmp`, created if needed: a run's own TMPDIR.

    It sits inside the run's writable roots, so the sandbox can keep the shared
    /tmp and $TMPDIR read-only. `.switchboard/` goes into the repo's
    `info/exclude` (shared by all its worktrees) so it never shows as a change.
    The worktree and `.git/info` are worker-writable: a planted symlink is
    refused (OSError) instead of followed by the daemon.
    """
    base = worktree / SWITCHBOARD_DIR
    tmp = base / "tmp"
    for path in (base, tmp):
        with contextlib.suppress(FileExistsError):  # a file: reported below
            path.mkdir(exist_ok=True)
        if path.is_symlink() or not path.is_dir():
            raise OSError(f"{path} is not a plain directory; refusing to use it")
    if git_dir is not None and git_dir.is_dir():
        _ensure_excluded(git_dir / "info", EXCLUDE_LINE)
    return tmp


def _ensure_excluded(info: Path, line: str) -> None:
    info.mkdir(exist_ok=True)
    try:
        dir_fd = os.open(info, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise OSError(f"{info}: not a plain directory ({exc.strerror})") from exc
    try:
        try:
            fd = os.open(
                "exclude",
                os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
                0o664,
                dir_fd=dir_fd,
            )
        except OSError as exc:
            raise OSError(f"{info}/exclude: refusing it ({exc.strerror})") from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise OSError(f"{info}/exclude is not a plain file; refusing it")
            chunks = []
            while chunk := os.read(fd, 65536):
                chunks.append(chunk)
            data = b"".join(chunks)
            if line.encode() in data.splitlines():
                return
            prefix = b"\n" if data and not data.endswith(b"\n") else b""
            os.write(fd, prefix + line.encode() + b"\n")
        finally:
            os.close(fd)
    finally:
        os.close(dir_fd)


# Pair Task 23
def is_dirty(repo: RepoConfig, worktree: Path) -> bool | None:
    """Whether the worktree has uncommitted changes to tracked files, read like
    `changed_files` reads them: through the admin dir pin and the same timeout,
    never the worktree's own `.git` file (the worker writes it). None when the
    admin dir is missing or git fails. Blocking: call it with asyncio.to_thread
    (it touches no database)."""
    admin = repo.path.absolute() / ".git" / "worktrees" / worktree.name
    if not worktree.is_dir() or not admin.is_dir():
        return None
    try:
        out = _run_git(
            repo.path,
            ["status", "--porcelain", "--untracked-files=no"],
            admin_dir=admin,
            work_tree=worktree,
            timeout=GIT_TIMEOUT_SECONDS,
        )
    except (WorktreeError, OSError):
        return None
    return bool(out)


# end Pair Task 23
