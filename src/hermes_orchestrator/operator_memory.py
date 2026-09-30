"""INFRA-618 slice 1 (INFRA-630): the operator's standing memory, one
capped file per role, composed into every seat and child prompt.

Storage. One markdown file per role in the harness config repository --
``config/memory/<role>.md`` -- with an optional per-project file,
``config/memory/<project_key>/<role>.md``, that replaces it for that
project's seats. The directory sits beside ``config/review-checklists/``
(INFRA-541) under ``Settings.repo_root``, the same root the checklist
pointer is resolved from, so no new configuration key exists for it.

Format. A file carries the four fixed sections :data:`MEMORY_SECTIONS`,
each exactly once and in that order, and at most :data:`MEMORY_CAP_CHARS`
characters. Anything before ``## Rules`` (a title line) is allowed.

Write (:func:`write_memory`). The cap and the sections are checked
BEFORE anything is touched, and so is whether the config root can take a
commit at all: not a git work tree, a detached HEAD, a merge, rebase,
cherry-pick or revert in progress, or no git identity are each refused
with a typed :class:`OperatorMemoryRefused` and zero writes. An accepted
write replaces the file atomically and commits exactly that one path
(``git commit --only``), so nothing else staged in the config repository
is swept into the commit. A git failure after the file was replaced (a
held ``index.lock``, a failing hook) restores the previous bytes and
unstages the path, then refuses (``memory_commit_failed``): zero writes.
Replaying the same text over a committed file writes nothing; replaying
it after a process crash between the file write and the commit (the one
case the restore cannot run) finds the path dirty and commits it -- the
replay IS the recovery.

Placement caveat. The commit lands on whatever branch the config root
has checked out; :class:`MemoryWrite` reports it. On this host the live
config root is a worktree of the code repository sitting on a feature
branch, so a memory commit rides that branch rather than a dedicated
memory history. Where memory commits durably belong is an open operator
decision; until it is made, check ``branch`` in the result.

Injection (:func:`memory_block`). ``SeatPackageBinder._resolve_snapshot``
appends the block, under :data:`MEMORY_HEADER`, as the LAST part of a
seat's resolved instructions, so it rides the package content hash: a
memory edit is a new package. Who picks it up, and when:

* the running implementer lead adopts the new package at its next
  managed child brief (the ``subagent-gate`` continuation), and the
  gate appends the memory block to that brief -- even when the lead
  already pasted the review contract in, since the two are checked
  separately;
* every other seat (merger, orchestrator, a lead with no child brief
  since the edit) carries it from its next generation's launch
  document (``instructions.md``).

The file is re-validated on read: a missing, empty, unreadable,
over-cap or malformed file composes nothing and never errors (the last
three are reported once on stderr).

Filling the Inbox (INFRA-631), distilling (INFRA-632) and the dashboard
panel (INFRA-633) are later slices; they write through
:func:`write_memory`.
"""

from __future__ import annotations

import contextlib
import sys
from dataclasses import dataclass
from pathlib import Path

from hermes_orchestrator.agent_definitions import _write_atomic
from hermes_orchestrator.git import (
    GitError,
    GitRunner,
    SubprocessGitRunner,
    failure_detail,
)

#: Where the memory files live, relative to ``Settings.repo_root``.
MEMORY_ROOT = "config/memory"

#: The per-file cap, in characters, enforced on every write.
MEMORY_CAP_CHARS = 6000

#: The fixed sections, each required exactly once and in this order.
MEMORY_SECTIONS: tuple[str, ...] = ("## Rules", "## Facts", "## Patterns", "## Inbox")

#: The line the composed block starts with. Also the idempotence marker:
#: instructions that already carry it are never given a second block.
MEMORY_HEADER = "Operator memory: standing rules; follow them."

#: The seat-package roles a memory file can exist for.
MEMORY_ROLES: tuple[str, ...] = ("implementer", "merger", "orchestrator")

#: Refusal codes (registered in ``refusals``).
MEMORY_OVER_CAP = "memory_over_cap"
MEMORY_SECTIONS_INVALID = "memory_sections_invalid"
MEMORY_REPO_UNAVAILABLE = "memory_repo_unavailable"
MEMORY_COMMIT_FAILED = "memory_commit_failed"

#: The git-dir markers of an operation in progress; a commit made during
#: one would land inside the operator's unfinished merge or rebase.
_IN_PROGRESS_MARKERS: tuple[tuple[str, str], ...] = (
    ("MERGE_HEAD", "a merge"),
    ("CHERRY_PICK_HEAD", "a cherry-pick"),
    ("REVERT_HEAD", "a revert"),
    ("REBASE_HEAD", "a rebase"),
    ("rebase-merge", "a rebase"),
    ("rebase-apply", "a rebase"),
)


class OperatorMemoryRefused(ValueError):
    """A memory write refused before anything was written."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class MemoryWrite:
    """What one :func:`write_memory` call did.

    ``written`` is whether the file changed on disk; ``commit`` is the
    new commit's sha, or ``None`` when the path was already committed
    with exactly this text (a replay); ``branch`` is the branch the
    config root has checked out, which is where ``commit`` landed (see
    the placement caveat in the module doc).
    """

    path: str
    chars: int
    written: bool
    commit: str | None
    branch: str

    def as_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "chars": self.chars,
            "cap": MEMORY_CAP_CHARS,
            "written": self.written,
            "commit": self.commit,
            "branch": self.branch,
        }


def memory_path(repo_root: Path, role: str, project_key: str | None = None) -> Path:
    """The file a write for ``role`` (and ``project_key``) targets."""

    root = repo_root / MEMORY_ROOT
    if project_key:
        return root / project_key / f"{role}.md"
    return root / f"{role}.md"


def resolve_memory_path(repo_root: Path, role: str, project_key: str) -> Path | None:
    """The file a seat of ``role`` in ``project_key`` reads: the
    project's own file when it exists, else the role-wide one, else
    ``None``."""

    for candidate in (
        memory_path(repo_root, role, project_key or None),
        memory_path(repo_root, role),
    ):
        if candidate.is_file():
            return candidate
    return None


def template() -> str:
    """An empty memory file: the four fixed sections."""

    return "\n\n".join(MEMORY_SECTIONS) + "\n"


def validate(text: str) -> None:
    """Refuse ``text`` unless it is within the cap and carries the four
    fixed sections exactly once each, in order."""

    if len(text) > MEMORY_CAP_CHARS:
        raise OperatorMemoryRefused(
            MEMORY_OVER_CAP,
            f"memory text is {len(text)} characters; the cap is "
            f"{MEMORY_CAP_CHARS}; nothing was written",
        )
    headings = [
        line.rstrip() for line in text.splitlines() if line.rstrip() in MEMORY_SECTIONS
    ]
    if tuple(headings) != MEMORY_SECTIONS:
        raise OperatorMemoryRefused(
            MEMORY_SECTIONS_INVALID,
            "memory text must carry the sections "
            f"{', '.join(MEMORY_SECTIONS)} exactly once each, in that "
            f"order (found: {', '.join(headings) or 'none'}); nothing was "
            "written",
        )


_WARNED: set[str] = set()


def _warn_once(path: Path, message: str) -> None:
    key = f"{path}\0{message}"
    if key in _WARNED:
        return
    _WARNED.add(key)
    print(f"operator memory {str(path)!r} {message}", file=sys.stderr)


def memory_block(repo_root: Path, role: str, project_key: str) -> str | None:
    """The composed prompt block for one seat, or ``None`` when there is
    no memory to carry: no file, an empty file, or one that is
    unreadable, over the cap or missing its sections -- those last three
    reported once on stderr, never raised (composition is never the
    reason a seat fails to come up). A hand-edited file is held to the
    same :func:`validate` as a write, so it is never injected in full."""

    path = resolve_memory_path(repo_root, role, project_key)
    if path is None:
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        _warn_once(
            path,
            f"could not be read ({type(error).__name__}: {error}); "
            "composing no memory block",
        )
        return None
    body = text.strip()
    if not body:
        return None
    try:
        validate(text)
    except OperatorMemoryRefused as error:
        _warn_once(
            path,
            f"is not injectable ({error.code}); composing no memory block "
            "until `memory write` replaces it",
        )
        return None
    return f"{MEMORY_HEADER}\n\n{body}"


def _git(runner: GitRunner, cwd: Path, *args: str) -> str:
    result = runner.run(("git", *args), cwd)
    if result.returncode != 0:
        raise GitError(f"git {args[0]} failed: {failure_detail(result)}")
    return result.stdout


def _refuse_uncommittable(git: GitRunner, repo_root: Path) -> str:
    """Refuse, before anything is written, a config root that cannot
    take the commit now; answer the checked-out branch otherwise."""

    probe = git.run(("git", "rev-parse", "--show-toplevel"), repo_root)
    if probe.returncode != 0:
        raise OperatorMemoryRefused(
            MEMORY_REPO_UNAVAILABLE,
            f"the config root {str(repo_root)!r} is not a git work tree, so "
            "a memory write cannot be committed; nothing was written",
        )
    head = git.run(("git", "symbolic-ref", "--quiet", "--short", "HEAD"), repo_root)
    branch = head.stdout.strip()
    if head.returncode != 0 or not branch:
        raise OperatorMemoryRefused(
            MEMORY_REPO_UNAVAILABLE,
            f"the config root {str(repo_root)!r} is on a detached HEAD, so a "
            "memory commit would belong to no branch; nothing was written",
        )
    for marker, operation in _IN_PROGRESS_MARKERS:
        located = git.run(("git", "rev-parse", "--git-path", marker), repo_root)
        if located.returncode != 0:
            continue
        if (repo_root / located.stdout.strip()).exists():
            raise OperatorMemoryRefused(
                MEMORY_REPO_UNAVAILABLE,
                f"the config root {str(repo_root)!r} has {operation} in "
                "progress; a memory commit would land inside it; nothing "
                "was written",
            )
    for ident in ("GIT_AUTHOR_IDENT", "GIT_COMMITTER_IDENT"):
        if git.run(("git", "var", ident), repo_root).returncode != 0:
            raise OperatorMemoryRefused(
                MEMORY_REPO_UNAVAILABLE,
                f"the config root {str(repo_root)!r} has no usable git "
                f"identity ({ident}), so a memory commit would fail; "
                "nothing was written",
            )
    return branch


def write_memory(
    repo_root: Path,
    role: str,
    text: str,
    *,
    project_key: str | None = None,
    runner: GitRunner | None = None,
) -> MemoryWrite:
    """Validate, write and commit one memory file (see the module doc)."""

    validate(text)
    git = runner or SubprocessGitRunner()
    path = memory_path(repo_root, role, project_key)
    branch = _refuse_uncommittable(git, repo_root)
    relative = str(path.relative_to(repo_root))
    content = text.encode("utf-8")
    try:
        previous = path.read_bytes()
    except FileNotFoundError:
        previous = None
    written = previous != content
    staged = False
    created = [
        parent
        for parent in (path.parent, path.parent.parent)
        if parent != repo_root and not parent.exists()
    ]
    try:
        if written:
            path.parent.mkdir(parents=True, exist_ok=True)
            _write_atomic(path, content)
        if not _git(git, repo_root, "status", "--porcelain", "--", relative).strip():
            return MemoryWrite(str(path), len(text), written, None, branch)
        _git(git, repo_root, "add", "--", relative)
        staged = True
        scope = f"{project_key}/{role}" if project_key else role
        _git(
            git,
            repo_root,
            "commit",
            "--only",
            "-m",
            f"operator memory: update {scope}",
            "--",
            relative,
        )
        commit = _git(git, repo_root, "rev-parse", "HEAD").strip()
    except GitError as error:
        restored = "the file was left as it was"
        if written:
            if staged:
                # Best effort: put the index entry back to HEAD's.
                git.run(("git", "reset", "-q", "--", relative), repo_root)
            if previous is None:
                path.unlink(missing_ok=True)
                for parent in created:  # innermost first
                    with contextlib.suppress(OSError):
                        parent.rmdir()
            else:
                _write_atomic(path, previous)
            restored = "the previous file content was restored"
        raise OperatorMemoryRefused(
            MEMORY_COMMIT_FAILED,
            f"the memory commit failed ({error}); {restored}, so nothing "
            "was written",
        ) from error
    return MemoryWrite(str(path), len(text), written, commit, branch)
