"""The wiki on disk: its own git repository under the state dir (079 D1, D5,
D6). Prompts read only the committed HEAD; `commit` runs the gate and either
commits exactly the bytes it validated, or rolls the tree back to HEAD,
keeping the rejected change as a commit under `refs/wiki/rejected/<utc ts>`
(never lost).

Ways it could fail, written before the code:
1. a reader sees the working tree (an unvalidated edit reaches a prompt);
2. a rollback deletes the operator's change instead of setting it aside;
3. two commits interleave (the lock);
4. the operator's git config or hooks run inside the wiki (hooks and
   fsmonitor off, no global or system config or attributes, a fixed
   identity, GIT_* variables dropped);
5. a missing dir, no repository or no commit raises instead of reading as
   an empty wiki;
6. an edit made between the gate and the commit is committed unchecked
   (only the validated bytes are staged);
7. the gate raising, or the rejection ref failing, leaves the appended log
   entry behind (restored in a finally).
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from switchboard.wiki import refs
from switchboard.wiki.pages import INDEX, LOG
from switchboard.wiki.validate import Verdict, validate

IDENTITY: Final = (
    "-c",
    "user.name=switchboard",
    "-c",
    "user.email=switchboard@localhost",
)
# 079 fix round 1 (I2): like evals/mirror.py and core/worktrees.py, nothing in
# the wiki's own .git/config (or the operator's) runs as the daemon's user.
GIT_FLAGS: Final = (
    *("-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false"),
    *("-c", f"core.attributesFile={os.devnull}", "-c", "core.commitGraph=false"),
    *("-c", "submodule.recurse=false", "-c", "log.showSignature=false"),
    *("-c", "commit.gpgsign=false", "-c", f"gpg.program={os.devnull}"),
    *IDENTITY,
)
REJECTED: Final = "refs/wiki/rejected/"
MESSAGE_MAX: Final = 120
INDEX_SEED: Final = "# Wiki index\n\nEvery page, one link each.\n"
LOG_SEED: Final = "# Wiki log\n"


class WikiError(ValueError):
    """The wiki cannot do what was asked (the text says why)."""


def wiki_dir(state_dir: Path) -> Path:
    """`<state dir>/pr-review/data/wiki`, beside 077's operator references."""
    return state_dir / "pr-review" / "data" / "wiki"


def _env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    env["GIT_ATTR_NOSYSTEM"] = "1"  # worktrees.ATTR_ENV
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git(
    root: Path,
    *args: str,
    stdin: bytes | None = None,
    env: dict[str, str] | None = None,
) -> bytes:
    done = subprocess.run(
        ["git", *GIT_FLAGS, "-C", str(root), *args],
        input=stdin,
        capture_output=True,
        env={**_env(), **(env or {})},
        timeout=60,
        check=False,
    )
    if done.returncode != 0:
        why = done.stderr.decode(errors="replace").strip().splitlines()
        raise WikiError(f"git {args[0]} failed: {why[-1] if why else done.returncode}")
    return done.stdout


def is_repo(root: Path) -> bool:
    return (root / ".git").is_dir()


def head_sha(root: Path) -> str | None:
    if not is_repo(root):
        return None
    try:
        return (
            _git(root, "rev-parse", "--verify", "-q", "HEAD").decode().strip() or None
        )
    except WikiError:
        return None


def read_head(root: Path) -> dict[str, str]:
    """Every committed file at HEAD (path -> text); {} with no repository or
    no commit. Raises WikiError only when git itself fails mid-read."""
    if head_sha(root) is None:
        return {}
    listing = _git(root, "ls-tree", "-r", "-z", "HEAD").split(b"\0")
    blobs: list[tuple[str, str]] = []
    for entry in listing:
        if not entry:
            continue
        meta, _, path = entry.partition(b"\t")
        parts = meta.split()
        if len(parts) == 3 and parts[1] == b"blob":
            blobs.append((parts[2].decode(), path.decode(errors="replace")))
    if not blobs:
        return {}
    out = _git(
        root, "cat-file", "--batch", stdin="".join(f"{s}\n" for s, _ in blobs).encode()
    )
    files: dict[str, str] = {}
    pos = 0
    for _, path in blobs:
        nl = out.index(b"\n", pos)
        size = int(out[pos:nl].split()[2])
        files[path] = out[nl + 1 : nl + 1 + size].decode(errors="replace")
        pos = nl + 1 + size + 1
    return files


def init(root: Path, today: str | None = None) -> str:
    """Create the repository with a seed index and log; refuses an existing one."""
    if is_repo(root):
        raise WikiError(f"{root} is already a wiki")
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise WikiError(f"{root} is not empty")
    _git(root, "init", "-q", "-b", "main")
    (root / INDEX).write_text(INDEX_SEED)
    (root / LOG).write_text(f"{LOG_SEED}\n{_entry(today, 'edit', 'start the wiki')}")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "wiki: start")
    return head_sha(root) or ""


def _entry(today: str | None, op: str, message: str) -> str:
    day = today or datetime.now(UTC).date().isoformat()
    return f"## [{day}] {op} | {message}\n"


def _message(message: str) -> str:
    flat = " ".join(message.split())
    if (
        not flat
        or len(flat) > MESSAGE_MAX
        or re.search(r"[\x00-\x1f\x7f]", message.strip())
    ):
        raise WikiError(
            f"the message must be one line of 1 to {MESSAGE_MAX} characters"
        )
    return flat


def _changed(root: Path) -> list[str]:
    raw = _git(
        root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames"
    )
    return sorted(
        {e[3:].decode(errors="replace") for e in raw.split(b"\0") if len(e) > 3}
    )


def _working(root: Path) -> dict[str, str]:
    raw = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    files: dict[str, str] = {}
    for rel in sorted({p.decode(errors="replace") for p in raw.split(b"\0") if p}):
        path = root / rel
        if path.is_file() and not path.is_symlink():
            files[rel] = path.read_bytes().decode(errors="replace")
    return files


@contextlib.contextmanager
def _locked(root: Path) -> Iterator[None]:
    with open(root / ".git" / "switchboard-wiki.lock", "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


@dataclass(frozen=True)
class Result:
    ok: bool
    verdict: Verdict | None
    changed: tuple[str, ...]
    sha: str | None = None  # the new commit
    rejected: str | None = None  # the rejected change's commit (sha)
    rejected_ref: str | None = None  # refs/wiki/rejected/<utc ts>
    note: str = ""


def _gather(
    root: Path, entry: str
) -> tuple[list[str], dict[str, str], dict[str, str | None]]:
    head = read_head(root)
    changed = _changed(root)
    files = _working(root)
    files[LOG] = files.get(LOG, "").rstrip("\n") + "\n\n" + entry
    if LOG not in changed:
        changed.append(LOG)
    # a symlink is never a wiki file: named so that scope (check 1) refuses it
    changed = [
        f"{rel} (a symlink)" if (root / rel).is_symlink() else rel for rel in changed
    ]
    before = {rel: head.get(rel) for rel in changed}
    return sorted(changed), files, before


def check(root: Path, message: str = "check", today: str | None = None) -> Result:
    """The gate over the working tree, as `commit` would run it; writes nothing."""
    if head_sha(root) is None:
        raise WikiError(f"no wiki at {root}: run `switchboard wiki init`")
    if not _changed(root):
        return Result(True, None, (), note="nothing to check")
    changed, files, before = _gather(root, _entry(today, "edit", _message(message)))
    verdict = validate(files=files, changed=changed, before=before)
    return Result(verdict.ok, verdict, tuple(changed))


def _stage(root: Path, files: dict[str, str], changed: list[str]) -> None:
    """Stage exactly the validated text of each changed path (a deletion when
    it is gone), never what is on disk now (I1)."""
    lines = []
    for rel in changed:
        if rel in files:
            sha = _git(root, "hash-object", "-w", "--stdin", stdin=files[rel].encode())
            lines.append(f"100644 {sha.decode().strip()}\t{rel}\n")
        else:
            lines.append(f"0 {'0' * 40}\t{rel}\n")
    _git(root, "update-index", "--index-info", stdin="".join(lines).encode())


def _set_aside(root: Path, message: str) -> tuple[str, str]:
    """The working tree (untracked files too) as a commit on HEAD, kept under
    refs/wiki/rejected/<utc ts>; (sha, ref). `git stash create` would drop
    untracked files, so the tree is written from a scratch index."""
    scratch = root / ".git" / "switchboard-rejected.index"
    env = {"GIT_INDEX_FILE": str(scratch)}
    try:
        _git(root, "read-tree", "HEAD", env=env)
        _git(root, "add", "-A", env=env)
        tree = _git(root, "write-tree", env=env).decode().strip()
    finally:
        scratch.unlink(missing_ok=True)
    sha = (
        _git(root, "commit-tree", tree, "-p", "HEAD", stdin=message.encode())
        .decode()
        .strip()
    )
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    for n in range(100):
        ref = f"{REJECTED}{stamp}" + (f"-{n}" if n else "")
        try:  # an empty old value: the ref must not exist yet
            _git(root, "update-ref", ref, sha, "")
        except WikiError:
            continue
        return sha, ref
    raise WikiError("could not name a rejected-change ref")


def commit(root: Path, message: str, today: str | None = None) -> Result:
    """Append the log entry, run the gate, then commit the validated bytes or
    set the change aside under refs/wiki/rejected/."""
    if head_sha(root) is None:
        raise WikiError(f"no wiki at {root}: run `switchboard wiki init`")
    flat = _message(message)
    log_path = root / LOG
    with _locked(root):
        if not _changed(root):
            return Result(True, None, (), note="nothing to commit")
        entry = _entry(today, "edit", flat)
        changed, files, before = _gather(root, entry)
        original = log_path.read_bytes() if log_path.is_file() else None
        log_path.write_text(files[LOG])
        committed = staged = False
        try:
            verdict = validate(files=files, changed=changed, before=before)
            if verdict.ok:
                staged = True
                _stage(root, files, changed)
                _git(root, "commit", "-q", "-m", f"wiki: {flat}")
                committed = True
                return Result(True, verdict, tuple(changed), sha=head_sha(root))
        finally:
            if not committed:  # M5: the tree as it was before the call
                if original is None:
                    log_path.unlink(missing_ok=True)
                else:
                    log_path.write_bytes(original)
                if staged:
                    with contextlib.suppress(WikiError):
                        _git(root, "reset", "-q")
        reason = " ".join(verdict.reason.split())[:300]
        sha, ref = _set_aside(root, refs.redact(f"wiki rejected: {flat} ({reason})"))
        _git(root, "reset", "-q", "--hard", "HEAD")
        _git(root, "clean", "-q", "-f", "-d")
        return Result(False, verdict, tuple(changed), rejected=sha, rejected_ref=ref)
