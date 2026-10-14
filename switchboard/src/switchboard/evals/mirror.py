"""The eval remote: a bare mirror holding only `start_sha` and its ancestors,
and a clone of it that the eval instance registers as the repo (P3 Task 3;
008 draft §2 Option B, swap 1).

Layout under an eval instance's state dir (`EvalInstance` relies on it):

- `mirrors/eval/<alias>.git`: the bare mirror. Its only ref is
  `refs/heads/<default branch>` at `start_sha`; no tags, no FETCH_HEAD, no
  reflog (core.logAllRefUpdates=false). Built by fetching `<sha>:refs/heads/
  <branch>` from the live repo, so upload-pack sends only what `start_sha`
  reaches: the solution commits never enter its object store.
- `repos/<alias>`: the clone the engine works in (`--no-hardlinks`, so a
  worker that rewrites an object file cannot change the mirror). Its
  `origin` is removed: remote calls name `https://github.com/eval/<alias>`
  explicitly, and the instance's `<state>/git/remote.gitconfig` maps
  `https://github.com/` onto `mirrors/` with `url.insteadOf`.

Ways this could leak the solution, written down before the code:
1. a local clone of the live repo would share (or copy) its whole object
   store: the mirror is fetched by SHA, never cloned;
2. tags or other refs riding along (`--tags`, `+refs/*`): `--no-tags` and
   one explicit refspec; the result is checked to hold exactly one ref;
3. a reflog or FETCH_HEAD naming another commit: neither is written, and
   the check refuses a mirror with `logs/`;
4. hardlinked objects shared between the clone and the mirror;
5. the git call reading the operator's global config (an insteadOf there
   could point the fetch at another repo): no global or system config.
"""

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from switchboard.config import RepoConfig, ValidationConfig
from switchboard.workflow import gitops

OWNER = "eval"  # the slug owner every eval repo gets: eval/<alias>
GIT_TIMEOUT = 300.0
_SAFE = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")


class MirrorError(Exception):
    """A mirror or clone could not be made, or is not what it must be."""


def _env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git(*args: str, cwd: Path | None = None) -> str:
    try:
        proc = subprocess.run(
            ["git", *_SAFE, *args],
            capture_output=True,
            text=True,
            errors="replace",
            env=_env(),
            cwd=cwd,
            timeout=GIT_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MirrorError(f"git {args[0]} failed: {exc}") from exc
    if proc.returncode != 0:
        raise MirrorError(f"git {' '.join(args[:2])} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def _refs(git_dir: Path) -> dict[str, str]:
    out = _git(
        "--git-dir", str(git_dir), "for-each-ref", "--format=%(refname) %(objectname)"
    )  # fmt: skip
    pairs = (line.split(" ", 1) for line in out.splitlines() if line)
    return {name: sha for name, sha in pairs}


def _only_ref(git_dir: Path, branch: str, sha: str) -> None:
    refs = _refs(git_dir)
    want = {f"refs/heads/{branch}": sha}
    if refs != want:
        raise MirrorError(f"{git_dir} holds {sorted(refs)}, expected only {want}")


def mirror_path(state_dir: Path, alias: str) -> Path:
    return state_dir / "mirrors" / OWNER / f"{alias}.git"


def build_mirror(
    repo: Path, start_sha: str, dest: Path, *, branch: str = "main"
) -> Path:
    """A bare repo at `dest` holding only `start_sha` and its ancestors, as
    `refs/heads/<branch>`. `repo` is read, never written."""
    sha = gitops._sha(start_sha)
    branch = gitops._branch(branch)
    # P3 Task 5: idempotent for `eval run --resume`: a mirror already at
    # `dest` is reused when it is exactly this one (else refused).
    if dest.exists():
        _only_ref(dest, branch, sha)
        if (dest / "logs").exists():
            raise MirrorError(f"{dest} has a reflog")
        return dest
    # end P3 Task 5
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Built in a temp sibling and renamed into place: a half-built mirror
    # (an interrupted fetch) never sits at `dest`.
    tmp = Path(tempfile.mkdtemp(prefix=f".{dest.name}.", dir=dest.parent))
    try:
        _git("init", "--quiet", "--bare", "-b", branch, str(tmp))
        _git("--git-dir", str(tmp), "config", "core.logAllRefUpdates", "false")
        _git(
            "--git-dir", str(tmp), "-c", "core.logAllRefUpdates=false",
            "fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
            "--no-recurse-submodules", str(repo.absolute()),
            f"+{sha}:refs/heads/{branch}",
        )  # fmt: skip
        _only_ref(tmp, branch, sha)
        if (tmp / "logs").exists():
            raise MirrorError(f"{tmp} has a reflog")
        os.rename(tmp, dest)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    return dest


def clone_for_eval(mirror: Path, dest: Path) -> Path:
    """A working clone of `mirror` at `dest` with no `origin` and no shared
    objects; its only ref is the mirror's branch. A clone already at `dest`
    is reused when it is still pristine (P3 Task 5, for `--resume`)."""
    branch = _git("--git-dir", str(mirror), "symbolic-ref", "--short", "HEAD")
    sha = _refs(mirror)[f"refs/heads/{branch}"]
    # P3 Task 5
    if dest.exists():
        _pristine_clone(dest, branch, sha)
        return dest
    # end P3 Task 5
    dest.parent.mkdir(parents=True, exist_ok=True)
    _git("clone", "--quiet", "--no-hardlinks", "--no-tags", str(mirror), str(dest))
    _git("-C", str(dest), "remote", "remove", "origin")
    _only_ref(dest / ".git", branch, sha)
    return dest


# P3 Task 5
def _pristine_clone(dest: Path, branch: str, sha: str) -> None:
    """`dest` is an eval clone nothing has used yet: only `branch` at `sha`,
    checked out and clean, no remote, no linked worktree. Else MirrorError
    (a used clone is moved aside by the runner, never reused)."""
    if not (dest / ".git").is_dir():
        raise MirrorError(f"{dest} exists and is not an eval clone")
    _only_ref(dest / ".git", branch, sha)
    problems = []
    if _git("-C", str(dest), "remote"):
        problems.append("it has a remote")
    if (dest / ".git" / "worktrees").exists():
        problems.append("it has linked worktrees")
    if _git("-C", str(dest), "rev-parse", "HEAD") != sha:
        problems.append("its HEAD moved")
    if _git("-C", str(dest), "status", "--porcelain", "--untracked-files=all"):
        problems.append("its checkout is not clean")
    if problems:
        raise MirrorError(f"{dest} is not a pristine eval clone: {', '.join(problems)}")


# end P3 Task 5


def remote_gitconfig_text(state_dir: Path) -> str:
    """The instance's remote.gitconfig: GitHub URLs reach the mirrors."""
    root = (state_dir / "mirrors").absolute()
    return f'[url "file://{root}/"]\n\tinsteadOf = https://github.com/\n'


def write_remote_gitconfig(state_dir: Path) -> Path:
    """`<state_dir>/git/remote.gitconfig` (0600 in a 0700 dir, made by
    gitops) holding only the mirror mapping."""
    path = gitops.remote_gitconfig(state_dir)
    path.write_text(remote_gitconfig_text(state_dir))
    return path


def prepare_repo(
    live: RepoConfig,
    start_sha: str,
    state_dir: Path,
    *,
    alias: str | None = None,
    validation: ValidationConfig | None = None,
) -> RepoConfig:
    """Mirror and clone `live` at `start_sha` under `state_dir`; the repo
    entry the eval instance registers (path: the clone, github: eval/<alias>,
    no Linear). `validation` replaces the live repo's when given."""
    alias = alias or live.alias
    mirror = build_mirror(
        live.path, start_sha, mirror_path(state_dir, alias), branch=live.default_branch
    )
    clone = clone_for_eval(mirror, state_dir / "repos" / alias)
    update: dict = {
        "alias": alias,
        "path": clone.absolute(),
        "github": f"{OWNER}/{alias}",
        "linear_team": None,
        "linear_project": None,
    }
    if validation is not None:
        update["validation"] = validation
    return RepoConfig.model_validate({**live.model_dump(), **update})
