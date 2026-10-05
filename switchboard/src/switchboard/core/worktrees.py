import contextlib
import logging
import os
import re  # M4 Task 4
import signal
import stat
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from switchboard.config import RepoConfig
from switchboard.runtimes.env import is_scrubbed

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
)


GIT_TIMEOUT_SECONDS = 10.0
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
    try:
        code, out, err = _run_bounded(
            ["git", *config_args, *_SAFE, "-C", str(work_tree or repo), *args],
            env,
            timeout,
        )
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
    argv: list[str], env: Mapping[str, str], timeout: float | None
) -> tuple[int, str, str]:
    """(returncode, stdout, stderr) of argv in its own session.

    Blocking (up to `timeout` plus the kill grace): call it from a thread or
    a sync path, never on the event loop. On timeout (or any interruption) the
    whole process group is killed and subprocess.TimeoutExpired propagates."""
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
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
        out, err = proc.communicate(timeout=timeout)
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
    return env, pin_problem(git_dir, worktree) is None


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


def build_git_env(git_dir: Path | None, worktree: Path) -> dict[str, str]:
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
    env = {
        "GIT_DIR": str(_admin_for(git_dir, worktree) or git_dir),
        "GIT_COMMON_DIR": str(git_dir),
        "GIT_WORK_TREE": str(worktree),
    }
    env.update(_config_env(BUILD_GIT_CONFIG))
    return env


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
    base = _git(repo.path, "merge-base", repo.default_branch, branch, timeout=t)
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
        diff = _git(repo.path, "diff", *_DIFF, base, branch, "--", timeout=t)
        files = _numstat(diff)
    kept = files[:MAX_CHANGED_FILES]
    return ChangedFiles(base=base[:12], files=kept, total=len(files))


def ensure_worktree(repo: RepoConfig, root: Path, task_id: str) -> tuple[Path, str]:
    branch = f"sb/{task_id}"
    path = root / repo.alias / task_id
    if path.exists():
        exclude_artifacts(repo)
        return path, branch
    path.parent.mkdir(parents=True, exist_ok=True)
    # Drop registrations whose directory was deleted out from under git.
    _git(repo.path, "worktree", "prune")
    if _git(repo.path, "branch", "--list", branch):
        _git(repo.path, "worktree", "add", str(path), branch)
    else:
        # --no-track: never record upstream tracking in .git/config (immutable
        # on the host), even if default_branch names a remote-tracking ref.
        _git(
            repo.path,
            *("worktree", "add", "--no-track", "-b", branch),
            *(str(path), repo.default_branch),
        )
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
    _git(repo.path, "worktree", "remove", "--force", str(path))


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


def ensure_worktree_at(
    repo: RepoConfig, root: Path, task_id: str, start_sha: str
) -> tuple[Path, str]:
    """The task worktree on branch sb/<task_id>, which a delivery starts at the
    freshly fetched `start_sha` (spec §3.2), not the local default branch. An
    existing path or branch is reused as is (recovery). Blocking."""
    if not _HEX40.fullmatch(start_sha):
        raise ValueError(f"start_sha must be 40 hex characters, got {start_sha!r}")
    if not _TASK_ID.fullmatch(task_id) or ".." in task_id:
        raise ValueError(f"unsafe task id for a branch name: {task_id!r}")
    branch = f"sb/{task_id}"
    path = root / repo.alias / task_id
    if path.exists():
        exclude_artifacts(repo)
        return path, branch
    path.parent.mkdir(parents=True, exist_ok=True)
    _quiet(repo, "worktree", "prune")  # M4 final security review (M11)
    # A reused branch holds worker commits: check them out without the daemon
    # user's global/system config (I1). --no-track: nothing into .git/config.
    if _quiet(repo, "branch", "--list", branch):
        args = ["worktree", "add", str(path), branch]
    else:
        args = ["worktree", "add", "--no-track", "-b", branch, str(path), start_sha]
    _run_git(
        repo.path, args, extra_env=NO_GLOBAL_GIT_CONFIG, timeout=GIT_TIMEOUT_SECONDS * 6
    )
    exclude_artifacts(repo)
    return path, branch


def add_detached(repo: RepoConfig, path: Path, sha: str) -> Path:
    """A checkout of `sha` with no branch (plan, check and review workspaces).
    A path that exists is refused: a workspace is never reused for another
    SHA. Blocking."""
    if not _HEX40.fullmatch(sha):
        raise ValueError(f"sha must be 40 hex characters, got {sha!r}")
    if os.path.lexists(path):
        raise WorktreeError(f"{path} already exists")
    path.parent.mkdir(parents=True, exist_ok=True)
    _quiet(repo, "worktree", "prune")  # M4 final security review (M11)
    _run_git(
        repo.path,
        ["worktree", "add", "--detach", str(path), sha],
        extra_env=NO_GLOBAL_GIT_CONFIG,
        timeout=GIT_TIMEOUT_SECONDS * 6,
    )
    exclude_artifacts(repo)
    return path


# end M4 Task 4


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
