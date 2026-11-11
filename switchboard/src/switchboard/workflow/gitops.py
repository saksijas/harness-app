"""Core's git for M4: every call pinned (worktrees._run_git / _git_raw below)
and every remote named by URL with an explicit refspec (nothing written to
.git/config, which is immutable on servers). Blocking: call from
asyncio.to_thread.

Remote calls (ls-remote, fetch, push) go through `github.run_git_authed`, so
the GitHub credential helper comes from command-line `-c`; a remote, pushurl
or credential helper in .git/config is never used because the URL is named.
M4 security review (T4 I): the daemon user's global config never applies to
them. Their global config is Switchboard's own `<state_dir>/git/
remote.gitconfig` (`remote_auth`; created empty, 0600; a `url.insteadOf` there
is how the E2E bare "GitHub" remote is reached), or /dev/null for a plain
GitHubAuth, and command-line `-c` turns off followTags and every submodule
recursion. Every local read of a worker-written commit runs with
NO_GLOBAL_GIT_CONFIG (plan review I1); every daemon git call ignores replace
refs and grafts (worktrees._pinned_env)."""

import asyncio  # M4S final fix E
import contextlib
import hashlib  # M4S Task 20
import os
import posixpath
import re
import signal  # M4S Task 20
import stat
import subprocess
import threading  # M4S Task 20
from collections.abc import Iterator, Mapping  # M4S Task 20: Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import BinaryIO, Literal  # M4S Task 20: BinaryIO

from switchboard.config import SLUG_RE, Config, RepoConfig  # M4S final fix E: Config
from switchboard.core import worktrees
from switchboard.core.github import (
    REMOTE_GIT_TIMEOUT_SECONDS,
    GitHubAuth,
    run_git_authed,
)
from switchboard.core.worktrees import (
    _DIFF,
    GIT_TIMEOUT_SECONDS,
    NO_GLOBAL_GIT_CONFIG,
    FileChange,
    WorktreeError,
    _numstat,
    _run_git,
)

HEX40 = re.compile(r"^[0-9a-f]{40}$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")
T = GIT_TIMEOUT_SECONDS
MAX_DIRTY_PATHS = 200


def _branch(name: str) -> str:
    if (
        not BRANCH_RE.fullmatch(name)
        or ".." in name
        or "//" in name
        or name.startswith(("-", "/", "."))
        or name.endswith(("/", ".", ".lock"))
    ):
        raise ValueError(f"unsafe branch name {name!r}")
    return name


def _sha(value: str) -> str:
    if not HEX40.fullmatch(value):
        raise ValueError(f"not a 40-hex SHA: {value!r}")
    return value


def remote_url(slug: str) -> str:
    if not SLUG_RE.fullmatch(slug) or slug.split("/")[1] in (".", ".."):
        raise ValueError(f"not a GitHub slug: {slug!r}")
    return f"https://github.com/{slug}.git"


# --- remote calls (M4 security review, T4 I) ---------------------------------

# Beats any config file, ours included: a tag or a submodule never travels.
REMOTE_SAFE_CONFIG = (
    *("-c", "push.followTags=false"),
    *("-c", "push.recurseSubmodules=no"),
    *("-c", "submodule.recurse=false"),
    *("-c", "fetch.recurseSubmodules=false"),
)


@dataclass(frozen=True)
class RemoteAuth(GitHubAuth):
    """GitHubAuth whose git calls read `remote_config` as their only global
    config (never the daemon user's ~/.gitconfig) and carry REMOTE_SAFE_CONFIG.
    gh itself ignores both."""

    remote_config: Path = Path(os.devnull)

    def env(self, base: Mapping[str, str] | None = None) -> dict[str, str]:
        env = super().env(base)
        env["GIT_CONFIG_GLOBAL"] = str(self.remote_config)
        return env

    def git_args(self) -> list[str]:
        return [*super().git_args(), *REMOTE_SAFE_CONFIG]


def remote_gitconfig(state_dir: Path) -> Path:
    """`<state_dir>/git/remote.gitconfig`, created empty (0600) in a 0700 dir
    if missing, never truncated. A symlink at either level is refused."""
    git_dir = state_dir / "git"
    state_dir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(FileExistsError):
        os.mkdir(git_dir, 0o700)
    dir_fd = os.open(git_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(
            "remote.gitconfig",
            os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW,
            0o600,
            dir_fd=dir_fd,
        )
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(f"{git_dir}/remote.gitconfig is not a regular file")
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    finally:
        os.close(dir_fd)
    return git_dir / "remote.gitconfig"


def remote_auth(auth: GitHubAuth, state_dir: Path) -> RemoteAuth:
    """The auth every delivery remote call should get (Tasks 11-15, 18):
    `auth` reading `<state_dir>/git/remote.gitconfig`. Blocking."""
    return RemoteAuth(auth.gh, auth.config_dir, remote_gitconfig(state_dir))


# M4 final security review (M7): keys in the repo's own .git/config that
# steer a remote call (where it goes, through what, with which credential,
# or more config from elsewhere). A worker that can write .git/config (a
# laptop Codex run: accepted risk, deploy/README.md) could plant them.
REMOTE_STEERING_PREFIXES = ("url.", "http.", "credential.", "include.", "includeif.")


def remote_config_problem(repo: RepoConfig) -> str | None:
    """Why remote calls refuse this repo (with the fix), or None: its
    .git/config (read as a file, includes not followed) has a key under
    REMOTE_STEERING_PREFIXES, or cannot be read (fail closed). Blocking."""
    config = repo.path.absolute() / ".git" / "config"
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    try:
        proc = subprocess.run(
            ["git", *worktrees._SAFE, "config", "--file", str(config),
             "--no-includes", "--name-only", "--list"],
            capture_output=True,
            text=True,
            errors="replace",
            env=env,
            cwd=repo.path,
            timeout=T,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"{config} cannot be read ({exc}); fix: check the repository"
    if proc.returncode != 0:
        return (
            f"{config} cannot be read ({proc.stderr.strip()[:200]}); fix: check "
            "the repository"
        )
    keys = sorted(
        {
            k
            for k in proc.stdout.split()
            if k.casefold().startswith(REMOTE_STEERING_PREFIXES)
        }
    )
    if not keys:
        return None
    return (
        f"{config} sets {', '.join(keys[:10])}, which would steer Switchboard's "
        "fetch and push (where they go, a proxy, a credential helper, or more "
        "config from elsewhere); a worker may have planted them. fix: review "
        "and remove them (`git config --file .git/config --unset ...`); put "
        "what you need in <state dir>/git/remote.gitconfig instead"
    )


def _remote(auth: GitHubAuth, repo: RepoConfig, args: list[str]) -> str:
    """A remote call: a plain GitHubAuth gets /dev/null as global config.
    Refused (WorktreeError) when the repo's config steers it (M7)."""
    if problem := remote_config_problem(repo):
        raise WorktreeError(f"refusing git {args[0]}: {problem}")
    if not isinstance(auth, RemoteAuth):
        auth = RemoteAuth(auth.gh, auth.config_dir)
    return run_git_authed(auth, repo.path, args, timeout=REMOTE_GIT_TIMEOUT_SECONDS)


# end M4 security review (T4 I)


def _read(repo: RepoConfig, *args: str) -> str:
    """A pinned local read (stripped output) with no global/system config."""
    return _run_git(repo.path, list(args), extra_env=NO_GLOBAL_GIT_CONFIG, timeout=T)


def _git_raw(
    repo: RepoConfig,
    args: list[str],
    *,
    admin_dir: Path | None = None,
    work_tree: Path | None = None,
    timeout: float = T,
    input: str | None = None,  # 065 scan skips what GitHub holds: --stdin
) -> tuple[int, str, str]:
    """(code, stdout, stderr), unstripped, for calls where a non-zero exit is
    data or leading whitespace matters. Same pin, _SAFE flags and planted-
    commondir refusals as _run_git, plus no global/system config (I1)."""
    git_dir = repo.path.absolute() / ".git"
    worktrees.refuse_planted(git_dir, admin_dir)
    env = {
        **os.environ,
        **NO_GLOBAL_GIT_CONFIG,
        **worktrees._pinned_env(git_dir, admin_dir, work_tree),
    }
    # M4S Task 20: submodules, attributes and merge drivers (daemon_git).
    argv, env = worktrees.daemon_git(
        (), args, env, cwd=work_tree or repo.path, work_tree=work_tree
    )
    # end M4S Task 20
    try:
        if input is not None:  # 065: rev-list --stdin
            return worktrees._run_bounded(argv, env, timeout, input)
        return worktrees._run_bounded(argv, env, timeout)
    except subprocess.TimeoutExpired as exc:
        raise GitTimeout(f"git {args[0]} timed out after {timeout}s") from exc


class GitTimeout(WorktreeError):
    """A local git call (_git_raw) ran out of time (M4 security review)."""


def refuse_shallow(repo: RepoConfig) -> None:
    """M4 security review: a worker can plant .git/shallow (it can write .git)
    and cut history at any commit, which changes merge-base and ancestry
    answers. Switchboard never makes a shallow clone, so the file is refused
    like a planted commondir: a WorktreeError, never a freeze verdict."""
    shallow = repo.path.absolute() / ".git" / "shallow"
    if os.path.lexists(shallow):
        raise WorktreeError(
            f"{shallow} exists: Switchboard never makes shallow clones, so it "
            "was planted (or the repo is a shallow clone: run `git fetch "
            "--unshallow`); review the repo and remove it before continuing"
        )


# --- the target --------------------------------------------------------------


@dataclass(frozen=True)
class Fetched:
    target_ref: str
    target_sha: str


class TargetMismatch(WorktreeError):
    """refs/switchboard/target/<base> does not hold the SHA the remote
    reported."""


TARGET_REF_PREFIX = "refs/switchboard/target/"
SYNC_REF_PREFIX = "refs/switchboard/sync/"  # Orchestrator repo tools


def _refuse_symref(repo: RepoConfig, ref: str) -> None:
    """A worker can turn `ref` into a symbolic ref: Core's fetch would then
    move the branch it names. Refused, never followed or removed."""
    code, out, err = _git_raw(repo, ["symbolic-ref", "-q", ref])
    if code == 0:
        raise WorktreeError(
            f"{ref} is a symbolic ref to {out.strip()[:200]} (planted?): remove "
            "it (and review the repo) before continuing"
        )
    if code != 1:
        raise WorktreeError(err.strip() or f"git symbolic-ref {ref} failed")


def fetch_target(
    auth: GitHubAuth,
    repo: RepoConfig,
    slug: str,
    base_ref: str,
    # Orchestrator repo tools: sync_repo fetches into its own ref
    # (SYNC_REF_PREFIX), so a delivery's target ref never moves under it.
    ref_prefix: str = TARGET_REF_PREFIX,
    # end Orchestrator repo tools
) -> Fetched:
    """Plan review C1: the target SHA is what the remote says (ls-remote, read
    from git's stdout by the daemon), never a ref a worker can write. That exact
    commit is fetched, and the ref is checked against it afterwards.

    M4 security review: the ref is Core's own refs/switchboard/target/<base>
    (not refs/remotes/origin/<base>, which git and workers use), and it is
    refused as a symbolic ref before and after the fetch."""
    base = _branch(base_ref)
    url = remote_url(slug)
    ref = f"{ref_prefix}{base}"
    _refuse_symref(repo, ref)
    listed = _remote(auth, repo, ["ls-remote", url, f"refs/heads/{base}"])
    shas = [
        sha
        for sha, _, name in (line.partition("\t") for line in listed.splitlines())
        if name == f"refs/heads/{base}"
    ]
    if len(shas) != 1 or not HEX40.fullmatch(shas[0]):
        raise WorktreeError(f"the remote has no single refs/heads/{base}")
    target = shas[0]
    _remote(
        auth,
        repo,
        [
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            "--no-write-fetch-head",
            "--quiet",
            url,
            f"+{target}:{ref}",
        ],
    )
    _refuse_symref(repo, ref)
    got = _read(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
    if got != target:
        raise TargetMismatch(
            f"{ref} is {got[:12]} but the remote reported {target[:12]}: the ref was "
            "rewritten during the fetch; refusing to use it"
        )
    return Fetched(ref, target)


def ls_remote(auth: GitHubAuth, repo: RepoConfig, slug: str, branch: str) -> str | None:
    """The SHA of refs/heads/<branch> on the remote, or None if it has none."""
    ref = f"refs/heads/{_branch(branch)}"
    out = _remote(auth, repo, ["ls-remote", "--heads", remote_url(slug), ref])
    for line in out.splitlines():
        sha, _, name = line.partition("\t")
        if name == ref and HEX40.fullmatch(sha):
            return sha
    return None


# 065 scan skips what GitHub holds
MAX_ADVERTISED = 50_000  # advertised SHAs considered (jo-loans: PR heads)


def held_commits(auth: GitHubAuth, repo: RepoConfig, slug: str) -> tuple[str, ...]:
    """The commits GitHub says it holds (every ref `ls-remote` advertises:
    branches, tags, pull/*/head, pull/*/merge) that this repo also has as
    commit objects: the push uploads none of their history, so the pre-PR
    scan need not read it. GitHub's word only, never a local ref (a worker
    can point refs/switchboard/* or refs/remotes/* anywhere); whether each
    local object is genuine is the scan's check (`exfil_scan.
    scan_candidate(held=...)`). Fail closed and quiet: any error is () (the
    scan reads everything, as before 065) and its text is dropped, so a
    credential in a git message never leaks. Blocking."""
    try:
        listed = _remote(auth, repo, ["ls-remote", remote_url(slug)])
        shas = [
            sha
            for sha, _, _name in (line.partition("\t") for line in listed.splitlines())
            if HEX40.fullmatch(sha)
        ]
        shas = list(dict.fromkeys(shas))[:MAX_ADVERTISED]
        if not shas:
            return ()
        held: list[str] = []
        with cat_file_batch(repo, shas, T * 6, check=True) as out:
            for sha in shas:
                parts = out.readline().split()
                if parts == [sha.encode(), b"missing"]:
                    continue
                if len(parts) != 3 or parts[0] != sha.encode():
                    return ()  # git stopped: trust nothing
                if parts[1] == b"commit":
                    held.append(sha)
        return tuple(held)
    except (WorktreeError, ValueError, OSError):
        return ()


# end 065


# --- the build worktree ------------------------------------------------------


def admin_dir(repo: RepoConfig, worktree: Path) -> Path:
    return repo.path.absolute() / ".git" / "worktrees" / worktree.name


def head_branch(repo: RepoConfig, worktree: Path) -> str | None:
    """The worktree's HEAD symbolic ref (`refs/heads/...`) read through the
    pinned admin dir, or None when HEAD is detached."""
    code, out, err = _git_raw(
        repo,
        ["symbolic-ref", "-q", "HEAD"],
        admin_dir=admin_dir(repo, worktree),
        work_tree=worktree,
    )
    if code == 0:
        return out.strip()
    if code == 1:
        return None
    raise WorktreeError(err.strip() or "git symbolic-ref failed")


def dirty_paths(repo: RepoConfig, worktree: Path) -> list[str]:
    """Uncommitted and untracked paths (at most MAX_DIRTY_PATHS); .switchboard/
    is hidden by info/exclude."""
    code, out, err = _git_raw(
        repo,
        ["status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames"],
        admin_dir=admin_dir(repo, worktree),
        work_tree=worktree,
    )
    if code != 0:
        raise WorktreeError(err.strip() or "git status failed")
    # "XY <path>" per NUL-terminated record; never strip: X is often a space.
    return [rec[3:] for rec in out.split("\0") if len(rec) > 3][:MAX_DIRTY_PATHS]


class FreezeRefusal(Exception):
    """kind: dirty | detached | wrong_branch | empty | conflicts | objects
    (M4 final security review: `verify_objects`) |
    status_timeout (M4 security review: `git status` in the build worktree did
    not finish within GIT_TIMEOUT_SECONDS, e.g. a worker left millions of
    files; Task 14 reports it to the builder like `dirty`) |
    linear_refs (M4L wave-1 fixes: a Linear delivery's commit message names
    another Linear issue; raised by FreezeStep, not by measure)."""

    def __init__(self, kind: str, message: str, paths: list[str] | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.paths = paths or []


@dataclass(frozen=True)
class Measured:
    head_sha: str
    tree_sha: str
    base_sha: str
    target_sha: str
    files: list[FileChange]
    total: int
    insertions: int
    deletions: int
    agent_config_paths: list[str] = field(default_factory=list)


def measure(repo: RepoConfig, worktree: Path, branch: str, target_sha: str) -> Measured:
    """Spec §3.2 steps 2-7: Core measures the candidate itself. A pin problem
    (planted commondir) is a WorktreeError, never a FreezeRefusal."""
    branch, target_sha = _branch(branch), _sha(target_sha)
    head_ref = head_branch(repo, worktree)
    if head_ref is None:
        raise FreezeRefusal("detached", f"HEAD is detached; check out {branch}")
    if head_ref != f"refs/heads/{branch}":
        raise FreezeRefusal("wrong_branch", f"HEAD is {head_ref}; check out {branch}")
    refuse_shallow(repo)
    try:
        dirty = dirty_paths(repo, worktree)
    except GitTimeout as exc:
        raise FreezeRefusal(
            "status_timeout",
            f"git status in the worktree did not finish within {T:g}s: too many "
            "files? Delete generated files or add them to .gitignore, commit, "
            "and finish again",
        ) from exc
    if dirty:
        raise FreezeRefusal("dirty", "uncommitted or untracked files", dirty)
    # M4 final security review (I1): before anything reads the branch.
    verify_objects(repo, f"refs/heads/{branch}", "--not", target_sha)
    head = _sha(_read(repo, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}"))
    tree = _sha(_read(repo, "rev-parse", "--verify", f"{head}^{{tree}}"))
    base = _sha(_read(repo, "merge-base", head, target_sha))
    verify_objects(repo, f"{base}..{head}")  # exactly what is measured
    diff = _numstat(_read(repo, "diff", *_DIFF, base, head, "--"))
    if base == head or not diff:
        raise FreezeRefusal("empty", f"no change on {branch} since {base[:12]}")
    if base != target_sha and (paths := conflicts(repo, target_sha, head)):
        raise FreezeRefusal(
            "conflicts", f"conflicts with the target at {target_sha[:12]}", paths
        )
    return Measured(
        head_sha=head,
        tree_sha=tree,
        base_sha=base,
        target_sha=target_sha,
        files=diff[: worktrees.MAX_CHANGED_FILES],
        total=len(diff),
        insertions=sum(c.added or 0 for c in diff),
        deletions=sum(c.deleted or 0 for c in diff),
        agent_config_paths=_config_union(
            agent_config_paths([c.path for c in diff]),
            symlinks_into_agent_config(repo, base, head),
        ),
    )


# M4 final security review (I1)
def verify_objects(repo: RepoConfig, *revs: str) -> None:
    """`git rev-list --objects --verify-objects <revs>`: every commit, tree
    and blob in the range is read and its content hashed against its name.
    A builder can write .git/objects: a loose object stored under the name
    of an evil commit already on GitHub (a fork's PR) but holding a benign
    one makes every local read see the benign commit while the push of that
    name sends the evil one. A mismatch (or a missing object) is a
    FreezeRefusal("objects"): a fix-up build, never a measurement."""
    try:
        code, out, err = _git_raw(
            repo,
            ["rev-list", "--objects", "--verify-objects", *revs],
            timeout=T * 6,
        )
    except GitTimeout as exc:
        raise FreezeRefusal(
            "objects", f"git could not verify the task branch's objects: {exc}"
        ) from exc
    # M4S Task 20: git 2.54 re-hashes neither a tree (never re-read here)
    # nor a blob (a mismatch is only a stderr line, exit 0). Any stderr
    # fails, and every listed object is re-hashed against its name.
    if code != 0 or err.strip():
        detail = " ".join(err.split())[:300] or f"exit {code}"
    else:
        oids = [line.split(" ", 1)[0] for line in out.splitlines() if line]
        try:
            bad = rehash_objects(repo, list(dict.fromkeys(oids)), timeout=T * 6)
        except WorktreeError as exc:
            raise FreezeRefusal(
                "objects", f"git could not verify the task branch's objects: {exc}"
            ) from exc
        if bad is None:
            return
        detail = f"hash mismatch {bad}"
    # end M4S Task 20
    raise FreezeRefusal(
        "objects",
        f"the task branch's objects do not verify ({detail}): an object's "
        "content does not match its id, or one is missing",
    )


# M4S Task 20
def rehash_objects(repo: RepoConfig, oids: list[str], timeout: float) -> str | None:
    """The first of `oids` whose content, as git reads it, does not hash to
    its name (or that is missing or cannot be read), or None. Streamed
    (`cat_file_batch`: a large blob is never held whole). Blocking;
    WorktreeError on a timeout."""
    if not oids:
        return None
    with cat_file_batch(repo, oids, timeout) as stream:
        return _read_batch(stream, oids)


@contextlib.contextmanager
def cat_file_batch(
    repo: RepoConfig,
    names: list[str],
    timeout: float,
    check: bool = False,  # 065 scan skips what GitHub holds: --batch-check
) -> Iterator[BinaryIO]:
    """A pinned `git cat-file --batch` (repo side, no global config, the
    daemon_git hardening) fed `names` from a thread; yields its stdout. The
    process group is killed after `timeout` (then WorktreeError) or when
    the block ends. Blocking."""
    git_dir = repo.path.absolute() / ".git"
    worktrees.refuse_planted(git_dir, None)
    env = {
        **os.environ,
        **NO_GLOBAL_GIT_CONFIG,
        **worktrees._pinned_env(git_dir, None, None),
    }
    argv, env = worktrees.daemon_git(
        (),
        ["cat-file", "--batch-check" if check else "--batch"],  # 065: check
        env,
        cwd=repo.path,
        work_tree=None,
    )
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
        start_new_session=True,
    )
    timed_out = threading.Event()

    def kill() -> None:
        timed_out.set()
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)

    def feed() -> None:
        assert proc.stdin is not None
        with contextlib.suppress(BrokenPipeError, OSError):
            proc.stdin.write("".join(f"{n}\n" for n in names).encode())
        with contextlib.suppress(BrokenPipeError, OSError):
            proc.stdin.close()

    timer = threading.Timer(timeout, kill)
    writer = threading.Thread(target=feed, daemon=True)
    timer.start()
    writer.start()
    assert proc.stdout is not None
    try:
        yield proc.stdout
    finally:
        timer.cancel()
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        writer.join(5)
        proc.stdout.close()
    if timed_out.is_set():
        raise WorktreeError(f"git cat-file timed out after {timeout:g}s")


def _read_batch(out: BinaryIO, oids: list[str]) -> str | None:
    for oid in oids:
        header = out.readline().split()
        if (
            len(header) != 3
            or header[0].decode(errors="replace") != oid
            or not header[2].isdigit()
        ):
            return oid  # "<oid> missing", or git stopped
        kind, size = header[1], int(header[2])
        h = hashlib.sha1() if len(oid) == 40 else hashlib.sha256()
        h.update(b"%s %d\0" % (kind, size))
        left = size
        while left:
            chunk = out.read(min(left, 1 << 20))
            if not chunk:
                return oid
            h.update(chunk)
            left -= len(chunk)
        out.read(1)  # the LF after the content
        if h.hexdigest() != oid:
            return oid
    return None


# end M4S Task 20


# end M4 final security review (I1)


def _config_union(paths: list[str], links: list[str]) -> list[str]:
    return paths + [p for p in links if p not in paths]


def conflicts(repo: RepoConfig, a: str, b: str) -> list[str]:
    """`git merge-tree --write-tree` (git >= 2.38; doctor checks the version):
    [] when `a` and `b` merge cleanly, else the conflicted paths."""
    code, out, err = _git_raw(
        repo,
        [
            "merge-tree",
            "--write-tree",
            "--name-only",
            "--no-messages",
            _sha(a),
            _sha(b),
        ],
    )
    lines = out.splitlines()
    tree_ok = bool(lines) and HEX40.fullmatch(lines[0]) is not None
    if code == 0 and tree_ok:
        return []
    # git 2.54 also exits 1 for "not something we can merge" (a missing
    # object), with nothing on stdout: exit 1 is a conflict only with a tree id
    # and at least one path, so an error is never read as "no conflicts".
    paths = [line for line in lines[1:] if line][:MAX_DIRTY_PATHS]
    if code == 1 and tree_ok and paths:
        return paths
    raise WorktreeError(err.strip() or f"git merge-tree failed (exit {code})")


AGENT_CONFIG_DIRS = (".claude", ".codex", ".agents")
# M4 Wave 3 review A (I2): CLAUDE.local.md and AGENTS.override.md are read
# like CLAUDE.md/AGENTS.md. Compared casefolded, like the rest.
AGENT_CONFIG_FILES = (
    ".mcp.json",
    "claude.md",
    "agents.md",
    "claude.local.md",
    "agents.override.md",
)
# M4S Task 1: CI and automation that run with credentials outside Switchboard
# (spec §2, S1). Same casefold and symlink rules as the agent set; compared
# casefolded, so these are lower case.
CI_CONFIG_DIRS = (
    ".github",
    ".gitlab",
    ".circleci",
    ".buildkite",
    ".azure-pipelines",
    ".woodpecker",
    ".husky",
    ".devcontainer",
    ".vscode",
)
CI_CONFIG_FILES = (
    ".gitlab-ci.yml",
    ".travis.yml",
    "azure-pipelines.yml",
    "bitbucket-pipelines.yml",
    "jenkinsfile",
    ".drone.yml",
    ".woodpecker.yml",
    "cloudbuild.yaml",
    ".pre-commit-config.yaml",
    ".envrc",
)
GATED_DIRS = AGENT_CONFIG_DIRS + CI_CONFIG_DIRS
GATED_FILES = AGENT_CONFIG_FILES + CI_CONFIG_FILES
# end M4S Task 1
# M4S final fix D (review minor): more agent and CI config. Cursor,
# Continue and Windsurf rules and Gemini's instructions steer other agents;
# Vercel and Netlify build commands, lefthook git hooks and a root
# `action.yml` (the repository used as a GitHub Action) run code with
# credentials outside Switchboard. `.github/copilot-instructions.md` is under
# `.github` already. Compared casefolded, like the rest.
AGENT_CONFIG_DIRS_D = (".cursor", ".continue")
AGENT_CONFIG_FILES_D = ("gemini.md", ".cursorrules")
CI_CONFIG_FILES_D = (
    "vercel.json", "netlify.toml", "lefthook.yml", "lefthook.yaml",
    ".lefthook.yml", ".lefthook.yaml", "lefthook-local.yml", "lefthook-local.yaml",
)  # fmt: skip
GATED_DIRS = GATED_DIRS + AGENT_CONFIG_DIRS_D
GATED_FILES = GATED_FILES + AGENT_CONFIG_FILES_D + CI_CONFIG_FILES_D
GATED_ROOT_FILES = ("action.yml", "action.yaml")  # at the root only
GATED_PREFIXES = (".windsurf",)  # `.windsurf/`, `.windsurfrules`, any depth
# end M4S final fix D
SYMLINK_MODE = "120000"
MAX_LINK_TARGET = 4096


def _is_agent_config(path: str) -> bool:
    parts = [x.casefold() for x in PurePosixPath(path).parts]
    # M4 Wave 3 review A (I1): a path that IS one of the directories (e.g. a
    # symlink committed in its place) counts too, hence parts[-1].
    # M4S Task 1: the agent set and the CI set (GATED_*).
    # M4S final fix D: root-only files and name prefixes too.
    if len(parts) == 1 and parts[0] in GATED_ROOT_FILES:
        return True
    if any(x.startswith(GATED_PREFIXES) for x in parts):
        return True
    # end M4S final fix D
    return any(x in GATED_DIRS for x in parts) or (
        bool(parts) and parts[-1] in GATED_FILES
    )
    # end M4S Task 1


def agent_config_paths(paths: list[str]) -> list[str]:
    return [p for p in paths if _is_agent_config(p)]


def symlinks_into_agent_config(repo: RepoConfig, base: str, head: str) -> list[str]:
    """M4 Wave 3 review A (I1): paths the change makes symlinks (mode 120000
    in `git diff --raw`) whose link target, read from the blob and resolved
    against the link's directory (or taken as is when absolute), falls inside
    the agent-config set. An unreadable or oversized target counts as agent
    config (fail closed)."""
    # M4S final fix E: the hits come with their kind (_symlink_hits); this
    # list, and so what the gate catches, is unchanged.
    return [path for path, _kind in _symlink_hits(repo, base, head)]
    # end M4S final fix E


# M4S final fix E: the gated paths by kind (the product review's P3). Agents
# follow agent configuration (AGENT_KIND: settings, hooks, instructions,
# MCP); CI and automation run the CI set (CI_KIND), which no agent reads.
# The delivery gate prints the effect of each kind it holds; the stack-review
# gate is about the reviewing agent, so it leaves CI out. Which paths are
# gated is still `_is_agent_config`'s decision alone.
AGENT_KIND = "agent"
CI_KIND = "ci"
CONFIG_KINDS = (AGENT_KIND, CI_KIND)


def config_kind(path: str) -> str | None:
    """`path`'s kind by its name: AGENT_KIND when a part is in
    AGENT_CONFIG_DIRS or the last part in AGENT_CONFIG_FILES (inside a CI
    directory too: agent wins), else CI_KIND for the CI set, else None.
    Casefolded, any depth, as `_is_agent_config`."""
    parts = [x.casefold() for x in PurePosixPath(path).parts]
    if not parts:
        return None
    if any(x in AGENT_CONFIG_DIRS for x in parts) or parts[-1] in AGENT_CONFIG_FILES:
        return AGENT_KIND
    if any(x in CI_CONFIG_DIRS for x in parts) or parts[-1] in CI_CONFIG_FILES:
        return CI_KIND
    return None


def split_config_paths(
    paths: list[str], links: Mapping[str, str] | None = None
) -> tuple[list[str], list[str]]:
    """(agent, ci): gated `paths` by kind, order kept. A symlink's kind is
    `links`' (symlink_config_kinds); any other path's is its name's. A path
    that neither places counts as agent configuration (fail closed: the
    stack gate keeps it, the delivery gate prints the agent effect)."""
    links = links or {}
    agent: list[str] = []
    ci: list[str] = []
    for p in paths:
        kind = links.get(p) or config_kind(p)
        (ci if kind == CI_KIND else agent).append(p)
    return agent, ci


def symlink_config_kinds(repo: RepoConfig, base: str, head: str) -> dict[str, str]:
    """`symlinks_into_agent_config`'s paths, in its order, each with its
    kind: AGENT_KIND when the link's own path, its target or the resolved
    target is agent configuration, or the target cannot be read (fail
    closed); else CI_KIND. Blocking; raises as the diff read does."""
    return dict(_symlink_hits(repo, base, head))


def config_paths_by_kind(
    repo: RepoConfig, base: str, head: str, paths: list[str]
) -> tuple[list[str], list[str]]:
    """(agent, ci) for the change base..head: the gated paths `measure`
    reports (`paths`, the change's paths, by name, then the symlinks into
    the gated set), split by kind. One `git diff --raw`. Blocking."""
    links = symlink_config_kinds(repo, base, head)
    return split_config_paths(_config_union(agent_config_paths(paths), [*links]), links)


def gate_kinds(
    repo: RepoConfig | None, base: str, head: str, paths: list[str]
) -> list[str]:
    """The kinds among a delivery gate's `paths`, in CONFIG_KINDS order, for
    its effect lines: a symlink by its target in base..head. Without a repo,
    with a range that is not two SHAs, or when git fails, names decide (a
    link no name places counts as agent configuration). Blocking; never
    raises."""
    links: dict[str, str] = {}
    if repo is not None and HEX40.fullmatch(base) and HEX40.fullmatch(head):
        try:
            links = symlink_config_kinds(repo, base, head)
        except (WorktreeError, ValueError, OSError, subprocess.SubprocessError):
            links = {}
    agent, ci = split_config_paths(paths, links)
    return [k for k, found in ((AGENT_KIND, agent), (CI_KIND, ci)) if found]


async def gate_kinds_for(
    config: Config, alias: str, base: str, head: str, paths: list[str]
) -> list[str]:
    """`gate_kinds` for repo `alias` (names only when it is not registered),
    off the event loop."""
    try:
        repo: RepoConfig | None = config.repo(alias)
    except KeyError:
        repo = None
    return await asyncio.to_thread(gate_kinds, repo, base, head, list(paths))


def _symlink_hits(repo: RepoConfig, base: str, head: str) -> list[tuple[str, str]]:
    """(path, kind) of every symlink the change base..head makes into the
    gated set; which paths are hits is M4's rule (`_is_agent_config` on the
    path, an unreadable target, or the target or resolved target)."""
    raw = _read(
        repo, "diff", "--raw", "-z", "--no-renames", "--no-abbrev", base, head, "--"
    )
    fields = raw.split("\0")
    hits: list[tuple[str, str]] = []
    for meta, path in zip(fields[0::2], fields[1::2], strict=False):
        meta = meta.lstrip("\n")
        parts = meta.lstrip(":").split()
        if len(parts) < 4 or parts[1] != SYMLINK_MODE:
            continue
        by_path = _is_agent_config(path)
        if by_path and config_kind(path) == AGENT_KIND:
            hits.append((path, AGENT_KIND))
            continue
        # A CI-named link (e.g. `.github` itself) is gated as before; its
        # target decides whether it is agent configuration too.
        target = _link_target(repo, parts[3])
        if target is None:
            hits.append((path, AGENT_KIND))
            continue
        joined = posixpath.normpath(
            target
            if target.startswith("/")
            else posixpath.join(posixpath.dirname(path), target)
        )
        if by_path or _is_agent_config(target) or _is_agent_config(joined):
            kinds = {config_kind(path), config_kind(target), config_kind(joined)}
            ci_only = CI_KIND in kinds and AGENT_KIND not in kinds
            hits.append((path, CI_KIND if ci_only else AGENT_KIND))
    return hits


# end M4S final fix E


def _link_target(repo: RepoConfig, blob: str) -> str | None:
    try:
        blob = _sha(blob)
        if int(_read(repo, "cat-file", "-s", blob)) > MAX_LINK_TARGET:
            return None
        code, out, _err = _git_raw(repo, ["cat-file", "blob", blob])
    except (WorktreeError, ValueError):
        return None
    return out if code == 0 and out and "\0" not in out else None


# --- reading commits ---------------------------------------------------------


def show_at(repo: RepoConfig, sha: str, path: str, cap: int) -> str | None:
    """The text of `path` at `sha`, or None when it is missing, not a blob,
    over `cap` bytes (never read), binary or not valid UTF-8."""
    spec = f"{_sha(sha)}:{path}"
    try:
        if _read(repo, "cat-file", "-t", spec) != "blob":
            return None
        if int(_read(repo, "cat-file", "-s", spec)) > cap:
            return None
    except (WorktreeError, ValueError):
        return None
    code, data, _ = _git_raw(repo, ["cat-file", "blob", spec])
    # _run_bounded decodes with errors="replace": U+FFFD marks invalid UTF-8.
    if code != 0 or "\0" in data or "�" in data:
        return None
    return data


# P2 Task 9
def list_dir_at(repo: RepoConfig, sha: str, directory: str) -> list[str]:
    """The names of the entries directly in `directory` at `sha` (empty when
    the directory is missing). Raises WorktreeError when `sha` is not a commit
    of the clone."""
    commit, _, err = _git_raw(repo, ["cat-file", "-e", f"{_sha(sha)}^{{commit}}"])
    if commit != 0:
        raise WorktreeError(err.strip() or f"commit {sha[:12]} is not in the clone")
    code, out, _ = _git_raw(
        repo, ["ls-tree", "-z", "--name-only", f"{sha}:{directory.strip('/')}"]
    )
    return [n for n in out.split("\0") if n] if code == 0 else []


# end P2 Task 9


def exists_at(repo: RepoConfig, sha: str, path: str) -> bool:
    code, _, _ = _git_raw(repo, ["cat-file", "-e", f"{_sha(sha)}:{path}"])
    return code == 0


def commit_subjects(
    repo: RepoConfig, base: str, head: str, limit: int = 50
) -> list[str]:
    out = _read(
        repo,
        "log",
        "--reverse",
        "--no-merges",
        "--format=%s",
        "-n",
        str(limit * 2),
        f"{_sha(base)}..{_sha(head)}",
    )
    return [line for line in out.splitlines() if line][:limit]


# 031 Task 14: what Deliver's freeze read (the commit messages and the
# Linear issues they name) went with Deliver.


# P2b Task 5: GitHub closes an issue named after a closing word in a commit
# message that reaches the default branch (any delivery, not only issue ones).
_CLOSING = re.compile(
    r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b(?::\s*|\s*)"
    r"((?:[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100})?#[0-9]{1,7}"
    r"|gh-[0-9]{1,7}"
    r"|https?://github\.com/[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}/issues/[0-9]{1,7})"
    r"(?![0-9A-Za-z])"
)
_CLOSING_URL = re.compile(r"(?i)github\.com/([^/]+/[^/]+)/issues/([0-9]+)")


def github_closes(text: str, *, slug: str | None) -> list[str]:
    """Every issue `text` closes, as `slug#n` (a bare `#n` or `GH-n` takes
    `slug`; with no slug it stays `#n`). Sorted, unique. The delivery's own
    issue counts too (R9): only Switchboard's PR-body line may close it."""
    found: set[str] = set()
    for m in _CLOSING.finditer(text):
        ref = m.group(1)
        if (u := _CLOSING_URL.search(ref)) is not None:
            repo, number = u.group(1), u.group(2)
        elif ref.lower().startswith("gh-"):
            repo, number = slug or "", ref[3:]
        else:
            repo, _, number = ref.partition("#")
            repo = repo or slug or ""
        found.add(f"{repo}#{int(number)}")
    return sorted(found)


# end P2b Task 5


def delta_files(repo: RepoConfig, prev_sha: str, new_sha: str) -> list[str]:
    out = _read(
        repo,
        "diff",
        "--name-only",
        "-z",
        "--no-renames",
        "--no-ext-diff",
        _sha(prev_sha),
        _sha(new_sha),
        "--",
    )
    return [p for p in out.split("\0") if p]


def _is_docs(path: str) -> bool:
    p = PurePosixPath(path)
    name = p.name.casefold()
    return (
        name.endswith((".md", ".txt"))
        or (len(p.parts) > 1 and p.parts[0] == "docs")
        or name.startswith(("license", "changelog"))
    )


def classify_delta(paths: list[str]) -> Literal["semantic", "administrative", "none"]:
    """administrative: every path is documentation; none: no path at all."""
    if not paths:
        return "none"
    return "administrative" if all(_is_docs(p) for p in paths) else "semantic"


def is_ancestor(repo: RepoConfig, a: str, b: str) -> bool:
    refuse_shallow(repo)
    code, _, err = _git_raw(repo, ["merge-base", "--is-ancestor", _sha(a), _sha(b)])
    if code in (0, 1):
        return code == 0
    raise WorktreeError(err.strip() or "git merge-base --is-ancestor failed")


# Orchestrator control
def merge_base(repo: RepoConfig, a: str, b: str) -> str:
    """The best common ancestor of two commits (a delivery targeting an
    existing branch takes it as its trusted base). WorktreeError when there
    is none."""
    refuse_shallow(repo)
    code, out, err = _git_raw(repo, ["merge-base", _sha(a), _sha(b)])
    sha = out.strip()
    if code != 0 or not HEX40.fullmatch(sha):
        raise WorktreeError(err.strip()[:300] or "the commits have no merge-base")
    return sha


# end Orchestrator control


# CC4 Task 4: the paths a review's triage reads (compose/review_pipeline)
def changed_paths(repo: RepoConfig, base: str, head: str) -> list[str]:
    """The paths changed between two commits, at most MAX_CHANGED_FILES."""
    out = _read(repo, "diff", *_DIFF, _sha(base), _sha(head), "--")
    return [c.path for c in _numstat(out)][: worktrees.MAX_CHANGED_FILES]


# end CC4 Task 4


# 069 Task 2: the diff the review loop guard judges (compose/review_guard)
def diff_u0(repo: RepoConfig, base: str, head: str) -> str:
    """`git diff -U0 -M base head`: the changed lines only."""
    flags = ("-U0", "-M", "--no-color", "--no-ext-diff", "--no-textconv")
    return _read(repo, "diff", *flags, _sha(base), _sha(head), "--")


# end 069 Task 2


# --- publishing --------------------------------------------------------------


@dataclass(frozen=True)
class Pushed:
    ok: bool  # False: uncertain; reconcile with ls_remote (plan review I9)
    detail: str


def push_sha(
    auth: GitHubAuth, repo: RepoConfig, slug: str, sha: str, branch: str
) -> Pushed:
    """Push exactly `sha` to refs/heads/<branch>: no --force, no remote name,
    no upstream. Plan review I9: any non-zero exit is uncertain (a rejection, a
    lost connection after the remote updated, a timeout): the caller reconciles
    with ls_remote and never retries blindly, and never with force."""
    refspec = f"{_sha(sha)}:refs/heads/{_branch(branch)}"
    url = remote_url(slug)
    try:
        out = _remote(
            auth,
            repo,
            [
                "push",
                "--porcelain",
                "--no-verify",
                "--no-recurse-submodules",
                url,
                refspec,
            ],
        )
    except WorktreeError as exc:
        return Pushed(False, str(exc)[:500])
    return Pushed(True, out[:500])
