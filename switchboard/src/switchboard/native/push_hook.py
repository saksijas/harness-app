"""The native push floor where git runs it (091 Task 3 fix round 3; spec
2026-11-25-091 §5.4): a `pre-push` hook Switchboard installs for a native
task's worktree.

A command reader cannot know what a line will have done by the time git
pushes (a branch switch, a commit, an alias, a spelling it cannot read), so
the push rules are checked here, on what git is about to send: one
`<local ref> <local sha> <remote ref> <remote sha>` line per ref on stdin,
the remote's name and URL as arguments. The command reader (native/floor.py)
stays the first line, with clearer refusals for plain mistakes; merges are
its alone.

`install` writes the hooks directory `<state dir>/native/hooks/<task id>/`:
its `pre-push` runs this module (the daemon's interpreter, isolated mode,
so nothing in the worktree is imported) and, only when it lets the push go,
the repo's own `pre-push`; each other client hook the repo has is a
pass-through to the repo's own. The session's git uses the directory
through the runtime's GIT_CONFIG_* pin (`pin_hooks`).

Out of reach, as for any check the session's own process could undo: a
session that removes the override by a spelling the command reader cannot
see (a script that edits its environment, a program that runs git with its
own config). Branch protection on the default branch is the wall behind.
"""

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

from switchboard.native.floor import DEFAULT, FORCE, SECRET, UNREADABLE

ZERO = "0" * 40
NOT_ORIGIN = "native floor: this push goes to {url}, not to the repo's origin"
NOT_A_BRANCH = "native floor: only branches are pushed ({ref})"
NOT_SCANNED = "native floor: the push could not be scanned ({why})"
INSTALLED = "native.push_hook_installed"
# git's client-side hooks; the repo's own (when executable) keep running
CLIENT_HOOKS = (
    "applypatch-msg", "pre-applypatch", "post-applypatch", "pre-commit",
    "pre-merge-commit", "prepare-commit-msg", "commit-msg", "post-commit",
    "pre-rebase", "post-checkout", "post-merge", "pre-push", "post-rewrite",
    "pre-auto-gc", "reference-transaction", "push-to-checkout",
    "sendemail-validate", "post-index-change",
)  # fmt: skip
_GIT_LOCATION = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")


def _git(repo: Path, *args: str) -> tuple[int, str]:
    """git at `repo`, never steered by a location variable a hook inherits."""
    env = {k: v for k, v in os.environ.items() if k not in _GIT_LOCATION}
    try:
        got = subprocess.run(
            ["git", "-C", str(repo), *args],
            env=env, capture_output=True, text=True, timeout=60,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError) as exc:
        return 128, str(exc)
    return got.returncode, got.stdout.strip()


def _norm(url: str) -> str:
    return url.strip().rstrip("/").removesuffix(".git").rstrip("/")


BASE_REF = "refs/switchboard/native-base"
_SHA = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")


def remote_base(repo: Path, url: str, default_branch: str) -> tuple[str | None, str]:
    """Fix round 5: (the remote default branch's tip, or None; why not),
    asked of the remote itself (`git ls-remote`), never a local ref the
    session can move (Pair's `_pair_base` precedent). A tip not present
    here is fetched into Switchboard's private BASE_REF. Blocking."""
    code, out = _git(repo, "ls-remote", url, f"refs/heads/{default_branch}")
    sha = out.split()[0] if code == 0 and out.split() else ""
    if not _SHA.match(sha):
        return None, f"the remote's {default_branch} cannot be read"
    if _git(repo, "cat-file", "-e", f"{sha}^{{commit}}")[0] != 0:
        code, _ = _git(
            repo, "fetch", "-q", "--no-tags", url,
            f"+refs/heads/{default_branch}:{BASE_REF}",
        )  # fmt: skip
        if code != 0 or _git(repo, "cat-file", "-e", f"{sha}^{{commit}}")[0] != 0:
            return None, f"the remote's {default_branch} cannot be fetched"
    return sha, ""


def _scan(
    repo: Path,
    local: str,
    remote: str,
    default_branch: str,
    ignore: tuple[str, ...],
    url: str = "",
) -> str | None:
    """The refusal for what pushing `local` sends, or None."""
    from switchboard.config import ExfilScanConfig, RepoConfig
    from switchboard.workflow import exfil_scan

    if _git(repo, "cat-file", "-e", f"{local}^{{commit}}")[0] != 0:
        return NOT_SCANNED.format(why=f"{local[:12]} is not a commit here")
    if remote != ZERO:
        base = remote
    else:  # fix round 5: the base is the remote's, never a local ref
        tip, why = remote_base(repo, url, default_branch)
        if tip is None:
            return NOT_SCANNED.format(why=why)
        code, base = _git(repo, "merge-base", tip, local)
        if code != 0:
            return NOT_SCANNED.format(
                why=f"no common history with the remote's {default_branch}"
            )
    if base == local:
        return None
    code, common = _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if code != 0:
        return NOT_SCANNED.format(why="the repository cannot be read")
    try:
        cfg = RepoConfig(
            alias="native", path=Path(common).parent, default_branch=default_branch,
            exfil_scan=ExfilScanConfig(ignore_paths=list(ignore)),
        )  # fmt: skip
        found = exfil_scan.scan_candidate(cfg, base, local)
    except Exception as exc:  # fail closed
        return NOT_SCANNED.format(why=f"{type(exc).__name__}: {exc}"[:300])
    blocking = [
        exfil_scan.display(f)
        for f in found.findings
        if f.kind in exfil_scan.SECRET_KINDS or f.kind == "unscanned"
    ]
    return SECRET.format(finding="; ".join(blocking[:3])) if blocking else None


def verdicts(
    lines: list[str],
    *,
    remote_url: str,
    origin_url: str,
    default_branch: str,
    repo: Path,
    scan_ignore: tuple[str, ...] = (),
) -> list[str]:
    """The refusals for a push (git's pre-push lines); empty: let it go."""
    if not default_branch:
        return [UNREADABLE]
    if not origin_url or _norm(remote_url) != _norm(origin_url):
        return [NOT_ORIGIN.format(url=remote_url)]
    out: list[str] = []
    for line in lines:
        parts = line.split()
        if not parts:
            continue
        if len(parts) != 4:
            out.append(UNREADABLE)
            continue
        _local_ref, local, remote_ref, remote = parts
        if not remote_ref.startswith("refs/heads/"):
            out.append(NOT_A_BRANCH.format(ref=remote_ref))
        elif remote_ref == f"refs/heads/{default_branch}":
            out.append(DEFAULT.format(branch=default_branch))
        elif local == ZERO:
            out.append(FORCE)  # a delete
        elif (
            remote != ZERO
            and _git(repo, "merge-base", "--is-ancestor", remote, local)[0]
        ):
            out.append(FORCE)  # not a fast-forward (or the remote's tip is unknown)
        elif reason := _scan(
            repo, local, remote, default_branch, scan_ignore, remote_url
        ):
            out.append(reason)
    return out


def main(argv: list[str]) -> int:
    """`python -m switchboard.native.push_hook <remote name> <remote url>`."""
    remote_url = argv[1] if len(argv) > 1 else (argv[0] if argv else "")
    try:
        ignore = tuple(json.loads(os.environ.get("SB_NATIVE_SCAN_IGNORE") or "[]"))
    except ValueError:
        ignore = ()
    lines = sys.stdin.read().splitlines()
    refusals = verdicts(
        lines,
        remote_url=remote_url,
        origin_url=os.environ.get("SB_NATIVE_ORIGIN_URL", ""),
        default_branch=os.environ.get("SB_NATIVE_DEFAULT_BRANCH", ""),
        repo=Path(os.environ.get("SB_NATIVE_REPO") or "."),
        scan_ignore=ignore,
    )
    for reason in dict.fromkeys(refusals):
        print(reason, file=sys.stderr)
    if refusals:
        return 1
    # 091 final fix C2: what the floor let go, for PR ownership (prs.record)
    if path := os.environ.get("SB_NATIVE_PUSHED"):
        try:
            record_pushed(Path(path), lines)
        except OSError as exc:
            print(
                f"native floor: the push could not be recorded ({exc})", file=sys.stderr
            )
            return 1
    return 0
    # end 091 final fix C2


# 091 final fix C2
PUSHED = "pushed"


def record_pushed(path: Path, lines: list[str]) -> None:
    """Append `<remote ref> <local sha>` for each allowed pre-push line to
    `path` (created 0600). Blocking."""
    out = []
    for line in lines:
        parts = line.split()
        if len(parts) == 4 and parts[1] != ZERO:
            out.append(f"{parts[2]} {parts[1]}\n")
    if not out:
        return
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, "".join(out).encode())
    finally:
        os.close(fd)


def pushed(hooks: Path) -> set[tuple[str, str]]:
    """Every (remote ref, sha) the hook in `hooks` let go; empty when the
    file is missing or unreadable."""
    try:
        text = (hooks / PUSHED).read_text()
    except OSError:
        return set()
    return {
        (parts[0], parts[1])
        for parts in (line.split() for line in text.splitlines())
        if len(parts) == 2
    }


def hooks_dir(state_dir: Path, task_id: str) -> Path:
    """The task's hooks directory (`install`)."""
    return state_dir / "native" / "hooks" / task_id


# end 091 final fix C2


# --- installing it ---------------------------------------------------------------


def own_hooks_dir(worktree: Path, ours: Path | None = None) -> Path:
    """The hooks directory git would use at `worktree` without Switchboard's
    override: its `core.hooksPath`, else `git rev-parse --git-path hooks`."""
    code, value = _git(worktree, "config", "--get", "core.hooksPath")
    if code == 0 and value and value != os.devnull:
        path = Path(value).expanduser()
        path = path if path.is_absolute() else worktree / path
        if ours is None or path.resolve() != ours.resolve():
            return path
    code, value = _git(
        worktree, "rev-parse", "--path-format=absolute", "--git-path", "hooks"
    )
    if code != 0:
        raise RuntimeError(f"git cannot name the hooks directory of {worktree}")
    return Path(value)


def _write(path: Path, text: str) -> None:
    if not path.exists() or path.read_text() != text:
        path.write_text(text)
    path.chmod(0o755)


def install(
    state_dir: Path,
    task_id: str,
    worktree: Path,
    *,
    default_branch: str,
    origin_url: str,
    scan_ignore: tuple[str, ...],
) -> Path:
    """`<state dir>/native/hooks/<task id>/`, written (idempotent): the
    floor's `pre-push`, then a pass-through for each executable hook the
    repo has. Blocking; raises when git cannot name the repo's hooks."""
    hooks = state_dir / "native" / "hooks" / task_id
    hooks.mkdir(parents=True, exist_ok=True)
    own = own_hooks_dir(worktree, hooks)
    for name in CLIENT_HOOKS:
        if name == "pre-push":
            continue
        target, shim = own / name, hooks / name
        if target.is_file() and os.access(target, os.X_OK):
            _write(shim, f'#!/bin/sh\nexec {shlex.quote(str(target))} "$@"\n')
        elif shim.exists():
            shim.unlink()
    q = shlex.quote
    env = " ".join(
        f"{k}={q(v)}"
        for k, v in (
            ("SB_NATIVE_DEFAULT_BRANCH", default_branch),
            ("SB_NATIVE_ORIGIN_URL", origin_url),
            ("SB_NATIVE_REPO", str(worktree)),
            ("SB_NATIVE_SCAN_IGNORE", json.dumps(list(scan_ignore))),
            ("SB_NATIVE_PUSHED", str(hooks / "pushed")),  # 091 final fix C2
        )
    )
    theirs = q(str(own / "pre-push"))
    _write(
        hooks / "pre-push",
        "#!/bin/sh\n"
        "# Switchboard's native push floor (091); rewritten at every launch.\n"
        'tmp=$(mktemp "${TMPDIR:-/tmp}/sb-pre-push.XXXXXX") || exit 1\n'
        "trap 'rm -f \"$tmp\"' EXIT\n"
        'cat > "$tmp" || exit 1\n'
        f"{env} {q(sys.executable)} -I -m switchboard.native.push_hook"
        ' "$@" < "$tmp" || exit 1\n'
        f'if [ -x {theirs} ]; then {theirs} "$@" < "$tmp"; exit $?; fi\n'
        "exit 0\n",
    )
    return hooks


def installed(hooks: Path) -> list[str]:
    """The hook names a hooks directory holds."""
    return sorted(p.name for p in hooks.iterdir() if p.is_file())


def pin_hooks(env: dict[str, str], hooks: Path) -> dict[str, str]:
    """`env` with git's `core.hooksPath` set to `hooks` through the
    GIT_CONFIG_* pairs (replacing the build pin's `/dev/null`)."""
    out = dict(env)
    n = int(out.get("GIT_CONFIG_COUNT") or 0)
    for i in range(n):
        if out.get(f"GIT_CONFIG_KEY_{i}", "").lower() == "core.hookspath":
            out[f"GIT_CONFIG_VALUE_{i}"] = str(hooks)
            return out
    out.update(
        {
            "GIT_CONFIG_COUNT": str(n + 1),
            f"GIT_CONFIG_KEY_{n}": "core.hooksPath",
            f"GIT_CONFIG_VALUE_{n}": str(hooks),
        }
    )
    return out


def fetch(worktree: Path, branch: str) -> str | None:
    """`git fetch origin <branch>` at `worktree`: None, or why it failed."""
    env = {k: v for k, v in os.environ.items() if k not in _GIT_LOCATION}
    try:
        got = subprocess.run(
            ["git", "-C", str(worktree), "fetch", "-q", "origin", branch],
            env=env, capture_output=True, text=True, timeout=60,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)
    if got.returncode == 0:
        return None
    return got.stderr.strip() or f"git fetch exited {got.returncode}"


def operator_credentials(env: dict[str, str]) -> dict[str, str]:
    """Fix round 4: `env` without the build pin's empty `credential.helper`
    pair (which clears every helper git collected), so a native session's
    git uses the operator's own helpers, as his terminal does; every other
    GIT_CONFIG_* pair is kept, in order."""
    n = int(env.get("GIT_CONFIG_COUNT") or 0)
    pairs = [
        (env.get(f"GIT_CONFIG_KEY_{i}", ""), env.get(f"GIT_CONFIG_VALUE_{i}", ""))
        for i in range(n)
    ]
    kept = [
        (k, v) for k, v in pairs if not (k.lower() == "credential.helper" and v == "")
    ]
    out = {
        k: v
        for k, v in env.items()
        if not k.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }
    out.pop("GIT_CONFIG_COUNT", None)
    if n or kept:
        out["GIT_CONFIG_COUNT"] = str(len(kept))
        for i, (k, v) in enumerate(kept):
            out[f"GIT_CONFIG_KEY_{i}"] = k
            out[f"GIT_CONFIG_VALUE_{i}"] = v
    return out


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
