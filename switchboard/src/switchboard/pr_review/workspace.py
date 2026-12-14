"""A disposable, pinned view of one PR head.

One blobless bare mirror per repository under the state directory, and a
throwaway worktree per review, detached at the exact head sha the review is
attached to -- the code reviewed and the commit the review is posted on can
never drift apart. Fetches authenticate through ``gh``'s own git credential
helper, so no token is ever put in an argument or an environment variable.

Before any model session starts, instruction files from the PR head
(``CLAUDE.md``, ``AGENTS.md``, ``.claude/``, ``.codex/`` ...) are deleted from
the worktree: a PR must not be able to instruct its own reviewer. The target
repository's trusted guidance is read at the merge base instead.
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from switchboard.pr_review.github import PullRequest
from switchboard.pr_review.triage import bucket_of

#: Names removed from the PR head before a session (case-insensitive).
HEAD_INSTRUCTION_NAMES: Final = frozenset(
    {
        "claude.md",
        "claude.local.md",
        "agents.md",
        "agents.override.md",
        ".claude",
        ".agents",
        ".codex",
        ".mcp.json",
        ".cursorrules",
    }
)
#: The record written beside a review tree before it is created: who owns it,
#: why, and what ends it. An interrupted run leaves it behind.
META_FILE: Final = "meta.json"
GIT_TIMEOUT_SECONDS: Final = 15 * 60
MAX_DIFF_BYTES: Final = 20 * 1024 * 1024


def github_remote(owner: str, repo: str) -> str:
    return f"https://github.com/{owner}/{repo}.git"


#: Where mirrors clone from. Tests point it at a local bare repository.
REMOTE_URL: Callable[[str, str], str] = github_remote


class WorkspaceError(Exception):
    pass


class DiffTooLarge(WorkspaceError):
    pass


@dataclass(frozen=True)
class Checkout:
    #: Working tree at the PR head commit.
    dir: Path
    #: The run's scratch root. Model sessions never read it as a whole.
    scratch_dir: Path
    #: What a model may read besides the tree: the diff, the merge-base
    #: guidance, the requester's context files and an empty ``home``.
    inputs_dir: Path
    #: The bare mirror the tree's ``.git`` points at (read-only for git).
    git_dir: Path
    diff_path: Path
    diff_stat: str
    numstat: str
    commit_log: str
    merge_base: str
    head_sha: str
    guidance_files: tuple[Path, ...]
    removed_instruction_files: tuple[str, ...]


@dataclass(frozen=True)
class PriorDelta:
    """What changed in a PR since an earlier reviewed head of it.

    A PR file is *changed* when its own change differs between the two
    reviews: its blob at the merge base or at the head is not the one the
    earlier review saw, or it is in only one of the two PR diffs. That is
    the PR's change, not the branch history, so it holds across a merge of
    the base branch or a rebase (a file the base branch also touched is
    counted as changed: a review may look at too much, never too little).
    """

    prior_head: str
    prior_merge_base: str
    #: Reviewed (not skipped) PR files whose change differs, sorted.
    changed_files: tuple[str, ...]
    #: Skipped files (lockfiles, generated) whose change differs.
    changed_skipped: tuple[str, ...]
    #: PR files exactly as the earlier review saw them.
    unchanged_files: tuple[str, ...]
    #: ``git diff <prior head> <head>`` over the changed files, or ``None``
    #: when nothing reviewed changed or the diff is too large to write.
    diff_path: Path | None
    #: The earlier head is an ancestor of this one (no rebase).
    linear: bool
    #: The merge base moved (the base branch was merged in, or a rebase).
    base_moved: bool


_GIT_ENV: Final = {
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_LFS_SKIP_SMUDGE": "1",
    "GIT_CONFIG_NOSYSTEM": "1",
}
_CREDENTIAL: Final = (
    "-c",
    "credential.helper=",
    "-c",
    "credential.helper=!gh auth git-credential",
    "-c",
    "core.hooksPath=/dev/null",
)


def _git(
    args: Sequence[str], *, cwd: Path | None = None, limit: int | None = None
) -> str:
    env = {**os.environ, **_GIT_ENV}
    completed = subprocess.run(
        ["git", *_CREDENTIAL, *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        timeout=GIT_TIMEOUT_SECONDS,
        check=False,
    )
    if completed.returncode != 0:
        tail = completed.stderr.decode("utf-8", "replace").strip().splitlines()[-3:]
        raise WorkspaceError(f"git {args[0]} failed: {' '.join(tail)[:400]}")
    if limit is not None and len(completed.stdout) > limit:
        raise DiffTooLarge(f"git {args[0]} output exceeds {limit} bytes")
    return completed.stdout.decode("utf-8", "replace")


@contextmanager
def _mirror_lock(mirror: Path) -> Iterator[None]:
    mirror.parent.mkdir(parents=True, exist_ok=True)
    with open(mirror.parent / f".{mirror.name}.lock", "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def record_meta(scratch_dir: Path, tree: Path, lifecycle: Mapping[str, Any]) -> Path:
    """Write ``meta.json`` in ``scratch_dir`` for ``tree`` (its exact path plus
    the lifecycle fields), atomically: a reader sees the whole record or none."""

    record = {"path": os.fspath(tree), **dict(lifecycle)}
    target = scratch_dir / META_FILE
    temporary = target.with_name(f".{META_FILE}.tmp")
    temporary.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
    os.replace(temporary, target)
    return target


def remove_head_instructions(root: Path) -> tuple[str, ...]:
    """Delete instruction files anywhere in the tree; never follow a
    symlink. Returns the removed paths, relative to ``root``."""

    removed: list[str] = []
    for current, directories, files in os.walk(root, topdown=True, followlinks=False):
        here = Path(current)
        if here == root and ".git" in directories:
            directories.remove(".git")
        for name in list(directories):
            if name.lower() in HEAD_INSTRUCTION_NAMES:
                target = here / name
                removed.append(target.relative_to(root).as_posix())
                if target.is_symlink():
                    target.unlink()
                else:
                    shutil.rmtree(target)
                directories.remove(name)
        for name in files:
            if name.lower() in HEAD_INSTRUCTION_NAMES:
                target = here / name
                removed.append(target.relative_to(root).as_posix())
                target.unlink()
    return tuple(sorted(removed))


def guidance_commit(tree: Path, merge_base: str, guidance_ref: str | None) -> str:
    """The commit guidance files are read at: the merge base, or for a
    replay the named ref (``--guidance-ref``), resolved in the review tree."""

    if not guidance_ref:
        return merge_base
    try:
        return _git(
            ["rev-parse", "--verify", f"{guidance_ref}^{{commit}}"], cwd=tree
        ).strip()
    except WorkspaceError as error:
        raise WorkspaceError(f"guidance ref {guidance_ref!r}: {error}") from None


class Workspaces:
    def __init__(self, root: Path) -> None:
        #: ``<state dir>/pr-review``.
        self.root = root

    def mirror_path(self, owner: str, repo: str) -> Path:
        return self.root / "mirrors" / owner.lower() / f"{repo.lower()}.git"

    def _ensure_mirror(self, pr: PullRequest) -> Path:
        mirror = self.mirror_path(pr.ref.owner, pr.ref.repo)
        with _mirror_lock(mirror):
            if not (mirror / "HEAD").exists():
                partial = mirror.with_name(mirror.name + f".partial-{os.getpid()}")
                shutil.rmtree(partial, ignore_errors=True)
                try:
                    _git(
                        [
                            "clone",
                            "--bare",
                            "--filter=blob:none",
                            "--no-tags",
                            REMOTE_URL(pr.ref.owner, pr.ref.repo),
                            str(partial),
                        ]
                    )
                    partial.rename(mirror)
                except BaseException:
                    shutil.rmtree(partial, ignore_errors=True)
                    raise
            base = f"refs/pr-review/{pr.ref.number}"
            _git(
                [
                    "fetch",
                    "--no-tags",
                    "--force",
                    "origin",
                    f"+{pr.head_sha}:{base}/head",
                    f"+{pr.base_sha}:{base}/base",
                ],
                cwd=mirror,
            )
        return mirror

    def checkout(
        self,
        pr: PullRequest,
        scratch_dir: Path,
        guidance_paths: Sequence[str] = (),
        *,
        lifecycle: Mapping[str, Any],
        guidance_ref: str | None = None,
    ) -> Checkout:
        """``guidance_paths``: the repository's configured guidance
        (``rules.<repo>.guidance_paths``), copied from the merge base.

        ``lifecycle`` (who owns the tree, why, and what ends it) is recorded
        with the tree's exact path in ``scratch_dir/meta.json`` before
        ``git worktree add`` creates it; :meth:`dispose` removes both, and an
        interrupted run leaves the record beside the tree."""

        mirror = self._ensure_mirror(pr)
        scratch_dir.mkdir(parents=True, exist_ok=True)
        inputs = scratch_dir / "inputs"
        (inputs / "home").mkdir(parents=True, exist_ok=True)
        tree = scratch_dir / "tree"
        record_meta(scratch_dir, tree, lifecycle)
        with _mirror_lock(mirror):
            _git(["worktree", "add", "--detach", str(tree), pr.head_sha], cwd=mirror)
        merge_base = _git(["merge-base", pr.base_sha, pr.head_sha], cwd=tree).strip()
        diff = _git(
            [
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--find-renames",
                "-U5",
                merge_base,
                pr.head_sha,
            ],
            cwd=tree,
            limit=MAX_DIFF_BYTES,
        )
        if not diff.strip():
            raise WorkspaceError(
                f"the diff between merge base {merge_base[:7]} and head "
                f"{pr.head_sha[:7]} is empty"
            )
        diff_path = inputs / "pr.diff"
        diff_path.write_text(diff, encoding="utf-8")
        stat = _git(
            ["diff", "--stat=120", "--no-color", merge_base, pr.head_sha], cwd=tree
        )
        numstat = _git(
            ["diff", "--numstat", "--find-renames", merge_base, pr.head_sha], cwd=tree
        )
        log = _git(
            [
                "log",
                "--no-color",
                "--format=%h %s",
                "-n",
                "50",
                f"{merge_base}..{pr.head_sha}",
            ],
            cwd=tree,
        )
        # A replay may read guidance at another ref (``--guidance-ref``), so a
        # rule change in the repository's own docs can be tried on a PR
        # merged before it. Live reviews always read the merge base.
        guidance_at = guidance_commit(tree, merge_base, guidance_ref)
        guidance = self._materialize_guidance(
            tree, inputs, guidance_at, tuple(guidance_paths)
        )
        removed = remove_head_instructions(tree)
        return Checkout(
            dir=tree,
            scratch_dir=scratch_dir,
            inputs_dir=inputs,
            git_dir=mirror,
            diff_path=diff_path,
            diff_stat=stat.strip(),
            numstat=numstat,
            commit_log=log.strip(),
            merge_base=merge_base,
            head_sha=pr.head_sha,
            guidance_files=guidance,
            removed_instruction_files=removed,
        )

    @staticmethod
    def _materialize_guidance(
        tree: Path, inputs: Path, merge_base: str, paths: tuple[str, ...]
    ) -> tuple[Path, ...]:
        if not paths:
            return ()
        listing = _git(
            ["ls-tree", "-r", "-z", "--name-only", merge_base, "--", *paths], cwd=tree
        )
        out: list[Path] = []
        for relative in listing.split("\0"):
            if not relative.endswith(".md"):
                continue
            content = _git(["show", f"{merge_base}:{relative}"], cwd=tree)
            destination = inputs / "guidance" / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_text(content, encoding="utf-8")
            out.append(destination)
        return tuple(out)

    def prior_delta(
        self, pr: PullRequest, checkout: Checkout, prior_head: str, prior_base: str
    ) -> PriorDelta | None:
        """The PR's change since the review of ``prior_head`` (whose merge
        base was ``prior_base``). ``None`` when the earlier head can no
        longer be read (it is gone from the remote): a full review then."""

        mirror = self.mirror_path(pr.ref.owner, pr.ref.repo)
        with _mirror_lock(mirror):
            for sha in (prior_head, prior_base):
                if not _has_commit(mirror, sha):
                    try:
                        _git(
                            [
                                "fetch",
                                "--no-tags",
                                "--force",
                                "origin",
                                f"+{sha}:refs/pr-review/{pr.ref.number}/prior",
                            ],
                            cwd=mirror,
                        )
                    except WorkspaceError:
                        return None
                    if not _has_commit(mirror, sha):
                        return None
        tree = checkout.dir
        before = _blobs(tree, prior_base, prior_head)
        after = _blobs(tree, checkout.merge_base, checkout.head_sha)
        changed: list[str] = []
        skipped: list[str] = []
        unchanged: list[str] = []
        for path in sorted(set(before) | set(after)):
            if before.get(path) == after.get(path):
                unchanged.append(path)
            elif bucket_of(path) == "skip":
                skipped.append(path)
            else:
                changed.append(path)
        linear = (
            subprocess.run(
                ["git", "merge-base", "--is-ancestor", prior_head, checkout.head_sha],
                cwd=tree,
                capture_output=True,
                check=False,
            ).returncode
            == 0
        )
        diff_path: Path | None = None
        if changed:
            try:
                diff = _git(
                    [
                        "--literal-pathspecs",
                        "diff",
                        "--no-color",
                        "--no-ext-diff",
                        "-U5",
                        prior_head,
                        checkout.head_sha,
                        "--",
                        *changed,
                    ],
                    cwd=tree,
                    limit=MAX_DIFF_BYTES,
                )
            except DiffTooLarge:
                diff = ""
            if diff.strip():
                diff_path = checkout.inputs_dir / "since-last-review.diff"
                diff_path.write_text(diff, encoding="utf-8")
        return PriorDelta(
            prior_head=prior_head,
            prior_merge_base=prior_base,
            changed_files=tuple(changed),
            changed_skipped=tuple(skipped),
            unchanged_files=tuple(unchanged),
            diff_path=diff_path,
            linear=linear,
            base_moved=prior_base != checkout.merge_base,
        )

    def dispose(self, pr: PullRequest, scratch_dir: Path) -> None:
        mirror = self.mirror_path(pr.ref.owner, pr.ref.repo)
        tree = scratch_dir / "tree"
        if mirror.exists():
            with _mirror_lock(mirror):
                subprocess.run(
                    ["git", "worktree", "remove", "--force", str(tree)],
                    cwd=mirror,
                    capture_output=True,
                    check=False,
                )
                subprocess.run(
                    ["git", "worktree", "prune"],
                    cwd=mirror,
                    capture_output=True,
                    check=False,
                )
        shutil.rmtree(scratch_dir, ignore_errors=True)


def _has_commit(git_dir: Path, sha: str) -> bool:
    return (
        subprocess.run(
            ["git", "cat-file", "-e", f"{sha}^{{commit}}"],
            cwd=git_dir,
            capture_output=True,
            check=False,
        ).returncode
        == 0
    )


def _blobs(tree: Path, base: str, head: str) -> dict[str, tuple[str, str]]:
    """Each file the PR ``base..head`` changes -> its (base, head) blob ids
    (``""`` where the file does not exist)."""

    names = _git(
        ["diff", "--name-only", "-z", "--no-renames", base, head], cwd=tree
    ).split("\0")
    paths = {name for name in names if name}
    if not paths:
        return {}

    def listing(commit: str) -> dict[str, str]:
        out: dict[str, str] = {}
        for entry in _git(["ls-tree", "-r", "-z", commit], cwd=tree).split("\0"):
            meta, _, path = entry.partition("\t")
            if path in paths:
                out[path] = meta.split()[2]
        return out

    at_base, at_head = listing(base), listing(head)
    return {path: (at_base.get(path, ""), at_head.get(path, "")) for path in paths}


def is_reachable_from(tree: Path, head_sha: str) -> Callable[[str], bool]:
    """A fix claim counts only for a commit reachable from the reviewed head.
    Unknown or ambiguous objects are unreachable; any other git failure
    propagates (the closure audit is then unavailable)."""

    def check(sha: str) -> bool:
        resolved = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"],
            cwd=tree,
            capture_output=True,
            text=True,
            check=False,
        )
        full = resolved.stdout.strip()
        if resolved.returncode != 0 or len(full) != 40:
            return False
        ancestor = subprocess.run(
            ["git", "merge-base", "--is-ancestor", full, head_sha],
            cwd=tree,
            capture_output=True,
            text=True,
            check=False,
        )
        if ancestor.returncode in (0, 1):
            return ancestor.returncode == 0
        raise WorkspaceError(
            f"git merge-base --is-ancestor failed ({ancestor.returncode}): "
            f"{ancestor.stderr.strip()[:200]}"
        )

    return check
