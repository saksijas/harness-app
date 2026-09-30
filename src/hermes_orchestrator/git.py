"""Argv-safe local Git evidence for merge ancestry and tree proofs."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

_SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")

#: INFRA-610: the sibling name a reclaim renames a checkout to BEFORE any
#: file is deleted (``<parent>/.hermes-reclaim.<name>.<epoch>.<hex12>``).
#: The rename is one ``rename(2)`` inside the checkout's own parent
#: directory -- the same filesystem by construction -- so the checkout
#: leaves its identity path atomically: a process killed mid-delete
#: leaves a tombstone :func:`sweep_reclaim_tombstones` finishes, never a
#: half tree at the original path. ``<epoch>`` is the rename time in
#: whole seconds, carried IN the name so a tombstone's age is fixed by
#: the same ``rename(2)`` that creates it (a directory's mtime survives a
#: same-parent rename, and a separate ``utime`` would leave a window in
#: which a fresh tombstone reads old). Only this module creates the name,
#: and only for a checkout its caller already proved removable.
RECLAIM_TOMBSTONE_PREFIX = ".hermes-reclaim."
#: INFRA-610 correction 8364c2c5 B: the name a tombstone is given when
#: its removal must be UNDONE (the registration survived prune, or prune
#: failed) but the rename back to the identity path failed. It holds a
#: checkout git may still register, so it must never be swept: the name
#: deliberately does not match :func:`is_reclaim_tombstone`, and the
#: removal's :class:`GitError` names it for the operator to restore.
RESTORE_TOMBSTONE_PREFIX = ".hermes-restore."

#: INFRA-610 (correction 8364c2c5 F): folder names test runners write
#: fresh output into on every run (Vitest browser traces, Playwright
#: results and reports). Only a folder of one of these names that git
#: IGNORES is ever pruned, and only once nothing in it is newer than the
#: caller's cutoff.
TEST_ARTIFACT_DIR_NAMES: frozenset[str] = frozenset(
    {"__traces__", "test-results", "playwright-report", "blob-report"}
)
_TOMBSTONE_PATTERN = re.compile(
    r"^\.hermes-reclaim\..+\.(?P<epoch>[0-9]{1,12})\.[0-9a-f]{12}$"
)
#: The age below which no sweep touches a tombstone (INFRA-610 critique
#: 3): while the removal that created it is alive it may still rename it
#: BACK (a registration that survived prune). Equal to the default
#: cleanup-claim TTL -- past it the claim itself is resumable.
RECLAIM_TOMBSTONE_MIN_AGE_SECONDS = 900.0
#: Wall-clock budget for deleting ONE tombstone inline (INFRA-610
#: critique 6); what is left past it is the next sweep's.
RECLAIM_DELETE_BUDGET_SECONDS = 60.0


def is_reclaim_tombstone(name: str) -> bool:
    """Whether a directory entry name is a reclaim tombstone (INFRA-610)."""

    return _TOMBSTONE_PATTERN.match(name) is not None


def tombstone_created_at(name: str) -> float | None:
    """The epoch second a tombstone's name records, ``None`` when ``name``
    is not a tombstone."""

    match = _TOMBSTONE_PATTERN.match(name)
    return None if match is None else float(match.group("epoch"))


def move_aside(path: Path) -> Path:
    """Atomically rename ``path`` to a fresh sibling tombstone and return
    it (INFRA-610). Raises :class:`OSError` with ``path`` untouched when
    the rename fails (``FileNotFoundError`` when a concurrent reclaim
    already moved it)."""

    tombstone = path.parent / (
        f"{RECLAIM_TOMBSTONE_PREFIX}{path.name}.{int(time.time())}."
        f"{uuid.uuid4().hex[:12]}"
    )
    os.rename(path, tombstone)
    return tombstone


def _writable_retry(directory: str, operation: Callable[[], None]) -> None:
    """Run ``operation``; on :class:`PermissionError` make ``directory``
    user-writable and searchable and run it once more -- what
    ``shutil.rmtree``'s documented ``onexc`` handlers do for a read-only
    directory (a tree checked out with a mode-0555 directory). Raises
    what the retry raises."""

    try:
        operation()
    except PermissionError:
        mode = os.lstat(directory).st_mode
        os.chmod(directory, stat.S_IMODE(mode) | stat.S_IWUSR | stat.S_IXUSR)
        operation()


def _delete_tree(tombstone: Path, budget_seconds: float | None) -> str | None:
    """Delete ``tombstone`` bottom-up without following any symlink (a
    symlink is unlinked, never descended). ``None`` once nothing is left
    at ``tombstone`` (a concurrent sweep deleting parts of it first
    included); ``"budget"`` when ``budget_seconds`` ran out first; else
    the first failure as ``<ExceptionName>:<errno>``. A read-only
    directory is made writable and retried (:func:`_writable_retry`); an
    unlistable one is made listable, reported, and finished next time."""

    deadline = None if budget_seconds is None else time.monotonic() + budget_seconds
    failed: list[OSError] = []

    def note(error: OSError) -> None:
        if isinstance(error, FileNotFoundError):
            return
        failed.append(error)
        if isinstance(error, PermissionError) and error.filename:
            with suppress(OSError):
                mode = os.lstat(error.filename).st_mode
                if stat.S_ISDIR(mode):
                    os.chmod(error.filename, stat.S_IMODE(mode) | stat.S_IRWXU)

    for root, directories, files in os.walk(tombstone, topdown=False, onerror=note):
        for name in files:
            if deadline is not None and time.monotonic() > deadline:
                return "budget"
            target = os.path.join(root, name)
            try:
                _writable_retry(root, lambda target=target: os.unlink(target))
            except OSError as error:
                note(error)
        for name in directories:
            child = os.path.join(root, name)
            remove = os.unlink if os.path.islink(child) else os.rmdir
            try:
                _writable_retry(root, lambda child=child, remove=remove: remove(child))
            except OSError as error:
                note(error)
    try:
        _writable_retry(str(tombstone.parent), lambda: os.rmdir(tombstone))
    except OSError as error:
        note(error)
    if not os.path.lexists(tombstone):
        return None
    first = failed[0] if failed else None
    return (
        "incomplete"
        if first is None
        else f"{type(first).__name__}:{first.errno}"
    )


def delete_tombstone(
    tombstone: Path, *, budget_seconds: float | None = RECLAIM_DELETE_BUDGET_SECONDS
) -> bool:
    """Delete one tombstone tree (INFRA-610, :func:`_delete_tree`).
    ``True`` once it is gone; ``False`` when something could not be
    deleted or ``budget_seconds`` ran out (critique 6: a huge tree never
    stalls one tick for minutes), which leaves the rest for
    :func:`sweep_reclaim_tombstones`. Callers pass only a directory they
    renamed aside themselves (:func:`move_aside`) or one the sweep saw as
    a real directory."""

    return _delete_tree(tombstone, budget_seconds) is None


@dataclass(frozen=True, slots=True)
class TombstoneSweep:
    """One :func:`sweep_reclaim_tombstones` call: the tombstones it
    deleted and the ones it could not, each with the failure
    (``<ExceptionName>:<errno>``)."""

    removed: tuple[str, ...] = ()
    failed: tuple[tuple[str, str], ...] = ()


def sweep_reclaim_tombstones(
    directories: Iterable[Path],
    *,
    min_age_seconds: float = RECLAIM_TOMBSTONE_MIN_AGE_SECONDS,
    limit: int = 1,
    now: float | None = None,
) -> TombstoneSweep:
    """Finish reclaim tombstones directly inside ``directories``
    (INFRA-610 crash recovery). An entry is deleted only when its name
    matches :func:`is_reclaim_tombstone`, it is a real directory (never a
    symlink: ``lstat``), and the rename its name records is at least
    ``min_age_seconds`` old -- a younger one may belong to a removal
    still running, which can rename it back (critique 3).

    Oldest first, until ``limit`` are deleted. A tombstone that FAILS
    (something in it cannot be deleted) is reported in
    :attr:`TombstoneSweep.failed` and the sweep moves on to the next
    one, so one undeletable tombstone never starves the rest. A delete
    that runs out of :data:`RECLAIM_DELETE_BUDGET_SECONDS` ends the call
    (the budget is the call's bound; the rest wait). A directory that
    does not exist or cannot be listed contributes nothing. Safe to run
    concurrently: a tombstone another sweep is deleting is simply
    reported gone by whichever finishes."""

    moment = time.time() if now is None else now
    due: list[tuple[float, str]] = []
    for directory in dict.fromkeys(Path(item) for item in directories):
        try:
            with os.scandir(directory) as entries:
                children = list(entries)
        except OSError:
            continue
        for entry in children:
            created = tombstone_created_at(entry.name)
            if created is None or moment - created < min_age_seconds:
                continue
            try:
                mode = entry.stat(follow_symlinks=False).st_mode
            except OSError:
                continue
            if stat.S_ISDIR(mode):
                due.append((created, entry.path))
    removed: list[str] = []
    failed: list[tuple[str, str]] = []
    for _created, path in sorted(due):
        if len(removed) >= limit:
            break
        outcome = _delete_tree(Path(path), RECLAIM_DELETE_BUDGET_SECONDS)
        if outcome is None:
            removed.append(path)
        elif outcome == "budget":
            break
        else:
            failed.append((path, outcome))
    return TombstoneSweep(removed=tuple(removed), failed=tuple(failed))


def path_listed(path: str, listing: Iterable[str]) -> bool:
    """INFRA-610 critique 5: whether ``git worktree list`` output names
    ``path``. git records a checkout by its realpath, while a lease may
    name it through a symlink (``/tmp`` versus ``/private/tmp``, an
    aliased worktree root), so paths are compared both literally and by
    realpath -- a plain string test read a present checkout as gone."""

    target = os.path.realpath(path)
    return any(
        item == path or os.path.realpath(item) == target for item in listing
    )

# Conservative allowlist for remotes, branches, and qualified refs: no
# option-like leading dash, no whitespace or control bytes, no ".." ranges.
_REF_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")

# Unified-diff hunk header: ``@@ -old_start[,old_len] +new_start[,new_len] @@``
# optionally followed by a section heading git appends after the closing
# ``@@``. A missing count defaults to 1 (unified-diff convention).
_HUNK_HEADER = re.compile(
    r"^@@ -(?P<old_start>\d+)(?:,(?P<old_len>\d+))?"
    r" \+(?P<new_start>\d+)(?:,(?P<new_len>\d+))? @@"
)
# INFRA-428 slice D: any ``scheme://userinfo@host`` in a git stream.
# Git echoes the remote URL back in a failing push/fetch, and a remote
# configured with an embedded token would otherwise put that token into
# an exception message and from there into a log. Paths are kept
# verbatim -- they are the whole point of the improved refusal -- but
# URL userinfo never is.
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]+@")

_DIFF_GIT_HEADER = re.compile(r"^diff --git a/(?P<a>.*) b/(?P<b>.*)$")
_CHECKING_PATCH = re.compile(r"^Checking patch (?P<path>.+)\.\.\.$")
_HUNK_SUCCEEDED = re.compile(
    r"^Hunk #(?P<num>\d+) succeeded at \d+"
    r"(?: \(offset (?P<offset>-?\d+) lines?\))?\.$"
)


class GitError(RuntimeError):
    """Raised when local Git evidence cannot be produced deterministically."""


class GitMergeConflict(GitError):
    """One ``git merge --no-ff`` that could not produce a merge commit.

    INFRA-445 slice B: the ONE failure of
    :meth:`WorktreeGit.merge_no_ff` a caller must be able to tell apart
    from every other git failure, because it is the only one that is a
    statement about the CONTENT rather than about the environment -- the
    member does not compose with the head it was asked to compose with,
    and the answer is a correction to that member, never a retry. The
    worktree is left with no merge in progress (``git merge --abort``
    runs before this is raised), so the caller's cleanup is the ordinary
    ``git worktree remove``.
    """


class GitPushRefused(GitError):
    """One leased push that did not update the remote ref.

    INFRA-445 slice B: raised by :meth:`WorktreeGit.push_with_lease` for
    every nonzero ``git push`` exit -- a lost ``--force-with-lease``
    compare-and-set above all, but equally a transport or authentication
    failure. It is deliberately ONE type: the remote ref was not moved,
    which is the only fact a caller may act on, and the recovery for all
    of them is identical (re-read the remote and reconcile). Never raised
    for a push that succeeded.
    """


class AmbiguousHunkError(GitError):
    """A reviewed hunk's preimage is ambiguous or relocated on the parent.

    Raised only by :meth:`GitVerifier._verify_hunk_positions` for the one
    narrow class of failure where a reviewed hunk's exact preimage occurs
    zero, several, or a mismatched number of times relative to its mapped
    target position on the merge's first parent (INFRA-198: a duplicated
    block elsewhere in the file makes the positional proof inconclusive).
    Every other patch-reconstruction failure -- a changed target, a
    missing preimage, applied fuzz, or an unexplained offset -- still
    raises the base :class:`GitError` and must always fail closed; only
    this narrower subclass is ever eligible for the exact-PR-binding
    fallback in :meth:`hermes_orchestrator.merge.IntegrationMerge._prove`.
    """


class WorktreeBranchHeld(GitError):
    """A worktree could not be created because its branch is checked out
    somewhere else, and that somewhere else is NAMED.

    INFRA-428 slice D. Git refuses ``git worktree add <path> <branch>``
    when ``<branch>`` is already checked out in another registered
    worktree; the harness used to surface that as a bare ``git worktree
    failed with exit code 128``, so neither an agent nor the operator
    could tell an already-held branch from a full disk, and the holding
    checkout had to be hunted down by hand.

    The holding path on this exception is read back out of ``git
    worktree list --porcelain`` -- the registry itself -- rather than
    scraped from git's English ``is already checked out at '...'``
    prose, so it survives locale and wording changes; git's own text is
    still carried in the message as the evidence for the diagnosis.

    Raised ONLY when the registry actually names a holder other than the
    requested path. Every other ``worktree add`` failure keeps raising
    the plain :class:`GitError` with its own stderr, so an unrelated
    failure is never mislabelled as a held branch.
    """

    def __init__(self, message: str, *, branch: str, holder: Path) -> None:
        super().__init__(message)
        #: The branch that could not be checked out again.
        self.branch = branch
        #: The registered worktree that currently holds it.
        self.holder = holder


@dataclass(frozen=True, slots=True)
class GitResult:
    """One completed git invocation."""

    returncode: int
    stdout: str
    stderr: str


#: How much of git's own output a failure message carries. The same
#: bound ``push_with_lease`` has always used.
_FAILURE_DETAIL_LIMIT = 400


def failure_detail(result: GitResult, *, limit: int = _FAILURE_DETAIL_LIMIT) -> str:
    """git's OWN account of a failure, as one bounded, redacted line.

    INFRA-428 slice D. Before this, :meth:`WorktreeGit._run` raised
    ``f"git {args[1]} failed with exit code {rc}"`` and dropped
    ``result.stderr`` on the floor, so every failure of every worktree
    operation read identically -- the observed cost being two
    ``target-issue`` refusals that said only ``git worktree failed with
    exit code 128`` while git itself had named both the cause and the
    holding checkout.

    ``stderr`` is preferred and ``stdout`` used only when stderr is
    empty (``git worktree add`` writes its ``fatal:`` to stderr; a few
    porcelains report on stdout). Newlines are collapsed so the detail
    stays one log line, and URL userinfo is redacted because ``_run``
    also carries ``git push``/``git fetch``, whose failures echo the
    remote URL.
    """

    for stream in (result.stderr, result.stdout):
        detail = _URL_USERINFO.sub(r"\1<redacted>@", " ".join(stream.split()))
        if detail:
            return detail[:limit]
    return ""


class GitRunner(Protocol):
    """Execution boundary: one argv vector, one repository, no shell."""

    def run(
        self,
        args: tuple[str, ...],
        cwd: Path,
        *,
        input: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> GitResult: ...


class SubprocessGitRunner:
    """Run git as an argv vector with a bounded runtime and no shell."""

    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        timeout: float = 60.0,
    ) -> None:
        self._env = dict(env) if env is not None else None
        self._timeout = timeout

    def run(
        self,
        args: tuple[str, ...],
        cwd: Path,
        *,
        input: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> GitResult:
        call_env = self._env
        if env is not None:
            call_env = {**(self._env or {}), **env}
        try:
            completed = subprocess.run(
                args,
                cwd=cwd,
                env=call_env,
                capture_output=True,
                text=True,
                timeout=self._timeout,
                check=False,
                input=input,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise GitError(f"git invocation failed: {type(error).__name__}") from error
        return GitResult(completed.returncode, completed.stdout, completed.stderr)


@dataclass(frozen=True, slots=True)
class _ReviewedHunk:
    """One ``@@`` hunk of the reviewed patch, in base-file coordinates."""

    old_start: int
    old_len: int
    preimage: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _ReviewedFile:
    """One text file's hunks from the reviewed patch (never binary/dev-null)."""

    path: str
    hunks: tuple[_ReviewedHunk, ...]


@dataclass(frozen=True, slots=True)
class _Edit:
    """One base-to-parent ``@@`` hunk, stripped to its position/size facts."""

    old_start: int
    old_len: int
    new_len: int


def _split_lines_no_phantom(text: str) -> list[str]:
    """Split file content on ``\\n`` without inventing a trailing empty line.

    A file ending with a newline splits into one trailing empty string that
    is not a real line and must be dropped; a file with no trailing newline
    keeps its genuine last, incomplete, line.
    """

    if text == "":
        return []
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]
    return lines


def _parse_reviewed_patch(patch: str) -> tuple[_ReviewedFile, ...]:
    """Parse a ``--full-index --binary --no-renames`` patch into hunks.

    Files whose body is ``GIT binary patch``/``Binary files ... differ`` or
    that touch ``/dev/null`` (added or deleted) carry no positional hunks --
    they are omitted entirely, since name-status equality and the final
    tree comparison already cover them. Any structural inconsistency
    (a hunk before a file header, an unparseable ``@@`` header, or a
    preimage whose collected line count does not match the header's
    declared old length) fails closed.
    """

    lines = patch.split("\n")
    total = len(lines)
    files: list[_ReviewedFile] = []

    current_path: str | None = None
    current_hunks: list[_ReviewedHunk] = []
    skip_positional = False

    def flush() -> None:
        nonlocal current_path, current_hunks, skip_positional
        if current_path is not None and not skip_positional:
            files.append(_ReviewedFile(path=current_path, hunks=tuple(current_hunks)))
        current_path = None
        current_hunks = []
        skip_positional = False

    index = 0
    while index < total:
        line = lines[index]
        if line.startswith("diff --git a/"):
            flush()
            header = _DIFF_GIT_HEADER.match(line)
            if header is None or header.group("a") != header.group("b"):
                raise GitError("malformed reviewed patch")
            current_path = header.group("a")
            index += 1
            continue
        if line.startswith("--- /dev/null") or line.startswith("+++ /dev/null"):
            skip_positional = True
            index += 1
            continue
        if line.startswith("GIT binary patch") or line.startswith("Binary files "):
            skip_positional = True
            index += 1
            continue
        if line.startswith("@@ "):
            if current_path is None:
                raise GitError("malformed reviewed patch")
            header_match = _HUNK_HEADER.match(line)
            if header_match is None:
                raise GitError("malformed reviewed patch")
            old_start = int(header_match.group("old_start"))
            old_len_text = header_match.group("old_len")
            old_len = int(old_len_text) if old_len_text is not None else 1
            index += 1
            preimage: list[str] = []
            while index < total:
                body_line = lines[index]
                if body_line.startswith("@@ ") or body_line.startswith(
                    "diff --git a/"
                ):
                    break
                if not body_line.startswith("\\") and (
                    body_line.startswith(" ") or body_line.startswith("-")
                ):
                    preimage.append(body_line[1:])
                index += 1
            if not skip_positional:
                if len(preimage) != old_len:
                    raise GitError("malformed reviewed patch")
                current_hunks.append(
                    _ReviewedHunk(
                        old_start=old_start, old_len=old_len, preimage=tuple(preimage)
                    )
                )
            continue
        index += 1
    flush()
    return tuple(files)


def _parse_edit_hunks(diff_text: str) -> tuple[_Edit, ...]:
    """Parse a ``-U0`` diff's hunk headers into base-to-parent edits."""

    edits: list[_Edit] = []
    for line in diff_text.split("\n"):
        if not line.startswith("@@ "):
            continue
        match = _HUNK_HEADER.match(line)
        if match is None:
            raise GitError("malformed base-to-parent diff")
        old_start = int(match.group("old_start"))
        old_len_text = match.group("old_len")
        new_len_text = match.group("new_len")
        old_len = int(old_len_text) if old_len_text is not None else 1
        new_len = int(new_len_text) if new_len_text is not None else 1
        edits.append(_Edit(old_start=old_start, old_len=old_len, new_len=new_len))
    return tuple(edits)


def _edit_intersects_range(edit: _Edit, range_start: int, range_end: int) -> bool:
    """Whether ``edit`` touches the base preimage range ``[start, end]``.

    A pure insertion (``old_len == 0``) occupies no base lines; it counts
    as intersecting only when it lands strictly inside the range (not at
    or below its final line).
    """

    if edit.old_len == 0:
        return range_start <= edit.old_start < range_end
    edit_end = edit.old_start + edit.old_len - 1
    return not (edit_end < range_start or edit.old_start > range_end)


def _edit_is_above_range(edit: _Edit, range_start: int) -> bool:
    """Whether ``edit`` lies entirely before the range's first line.

    A pure insertion at line ``l`` is conceptually anchored at ``l + 0.5``
    (it inserts strictly after line ``l``), so it counts as above iff
    ``l < range_start``.
    """

    if edit.old_len == 0:
        return edit.old_start < range_start
    edit_end = edit.old_start + edit.old_len - 1
    return edit_end < range_start


def _parse_apply_offsets(stderr: str) -> dict[tuple[str, int], int]:
    """Parse ``git apply --verbose`` stderr into per-hunk applied offsets.

    Keyed by ``(path, 1-based hunk number within that file)``; a hunk
    that applied with no reported offset is not present here and is
    treated by the caller as offset 0.
    """

    offsets: dict[tuple[str, int], int] = {}
    current_path: str | None = None
    for raw_line in stderr.split("\n"):
        line = raw_line.strip()
        checking = _CHECKING_PATCH.match(line)
        if checking is not None:
            current_path = checking.group("path")
            continue
        succeeded = _HUNK_SUCCEEDED.match(line)
        if succeeded is not None and current_path is not None:
            offset_text = succeeded.group("offset")
            offset = int(offset_text) if offset_text is not None else 0
            offsets[(current_path, int(succeeded.group("num")))] = offset
    return offsets


class GitVerifier:
    """Prove merge reachability and reviewed-tree identity from a local clone."""

    def __init__(self, *, runner: GitRunner | None = None) -> None:
        self._runner = runner if runner is not None else SubprocessGitRunner()

    def fetch(self, repo_path: Path, remote: str, branch: str) -> None:
        """Fetch one branch from one named remote; any failure fails closed."""

        _require_ref(remote, "remote")
        _require_ref(branch, "branch")
        result = self._runner.run(("git", "fetch", "--", remote, branch), repo_path)
        if result.returncode != 0:
            raise GitError(f"git fetch failed with exit code {result.returncode}")

    def remote_head(self, repo_path: Path, remote: str, branch: str) -> str | None:
        """Typed remote-ref query: the authoritative alternative to fetch.

        INFRA-217, Sol correction 43152bf8: production inferred branch
        absence from ``git fetch -- origin <branch>``'s failure, but a
        genuinely deleted remote branch makes that same command exit 128
        with ``fatal: couldn't find remote ref`` -- indistinguishable at
        the process boundary from a network, authentication, or transport
        failure. The local-``head_of`` fallback that replaced it made the
        opposite mistake: every :class:`GitError` from local resolution
        was read as authoritative absence, even though :class:`GitError`
        is also raised for missing refs, corrupt repositories, and
        invalid output alike.

        ``git ls-remote --heads <remote> <branch>`` is one typed remote
        query with exactly three distinguishable outcomes, kept distinct
        here rather than collapsed:

        - exit 0, empty stdout: the remote was reached and its ref
          namespace is authoritative -- the branch genuinely does not
          exist. Returns ``None``. This is the deleted-branch case.
        - exit 0, exactly one well-formed ``<sha>\\trefs/heads/<branch>``
          line: the ref exists. Returns its SHA.
        - anything else -- a nonzero exit (network, auth, unknown remote,
          invocation failure) or a zero exit whose stdout does not parse
          as exactly that one expected line (malformed/unexpected
          output) -- is NEVER read as absence. Raises :class:`GitError`.
        """

        _require_ref(remote, "remote")
        _require_ref(branch, "branch")
        result = self._runner.run(
            ("git", "ls-remote", "--heads", remote, branch), repo_path
        )
        if result.returncode != 0:
            raise GitError(
                f"git ls-remote failed with exit code {result.returncode}"
            )
        stdout = result.stdout.strip("\n")
        if stdout == "":
            return None
        lines = [line for line in stdout.split("\n") if line]
        if len(lines) != 1:
            raise GitError(
                "git ls-remote returned an unexpected number of matching refs"
            )
        parts = lines[0].split("\t")
        if len(parts) != 2:
            raise GitError("git ls-remote returned malformed output")
        sha, ref = parts
        if _SHA_PATTERN.match(sha) is None:
            raise GitError("git ls-remote returned an invalid commit identity")
        if ref != f"refs/heads/{branch}":
            raise GitError("git ls-remote returned an unexpected ref")
        return sha

    def is_ancestor(self, repo_path: Path, commit: str, ref: str) -> bool:
        """Return whether ``commit`` is reachable from ``ref``.

        Only the documented exit codes 0 and 1 are decisions; anything else
        (unknown commit, corrupt repository) fails closed.
        """

        _require_sha(commit)
        _require_ref(ref, "ref")
        result = self._runner.run(
            ("git", "merge-base", "--is-ancestor", commit, ref), repo_path
        )
        if result.returncode == 0:
            return True
        if result.returncode == 1:
            return False
        raise GitError(
            f"git merge-base --is-ancestor failed with exit code {result.returncode}"
        )

    def head_of(self, repo_path: Path, ref: str) -> str:
        """Return the commit SHA that ``ref`` currently resolves to."""

        result = self._runner.run(
            ("git", "rev-parse", "--verify", f"{ref}^{{commit}}"), repo_path
        )
        if result.returncode != 0:
            raise GitError(
                f"git rev-parse failed with exit code {result.returncode}"
            )
        sha = result.stdout.strip()
        if _SHA_PATTERN.match(sha) is None:
            raise GitError("git rev-parse returned an invalid commit identity")
        return sha

    def tree_of(self, repo_path: Path, commit: str) -> str:
        """Return the tree object identity recorded by one exact commit."""

        _require_sha(commit)
        result = self._runner.run(
            ("git", "rev-parse", "--verify", f"{commit}^{{tree}}"), repo_path
        )
        if result.returncode != 0:
            raise GitError(
                f"git rev-parse failed with exit code {result.returncode}"
            )
        tree = result.stdout.strip()
        if _SHA_PATTERN.match(tree) is None:
            raise GitError("git rev-parse returned an invalid tree identity")
        return tree

    def first_parent(self, repo_path: Path, commit: str) -> str:
        """Return the first-parent commit identity of one exact commit."""

        _require_sha(commit)
        result = self._runner.run(
            ("git", "rev-parse", "--verify", f"{commit}^1"), repo_path
        )
        if result.returncode != 0:
            raise GitError(
                f"git rev-parse failed with exit code {result.returncode}"
            )
        parent = result.stdout.strip()
        if _SHA_PATTERN.match(parent) is None:
            raise GitError("git rev-parse returned an invalid parent identity")
        return parent

    def changed_paths(self, repo_path: Path, base: str, head: str) -> tuple[str, ...]:
        """Return the sorted, renameless status/path lines between two commits."""

        _require_sha(base)
        _require_sha(head)
        result = self._runner.run(
            ("git", "diff", "--name-status", "--no-renames", base, head), repo_path
        )
        if result.returncode != 0:
            raise GitError(
                f"git diff --name-status failed with exit code {result.returncode}"
            )
        lines = [line for line in result.stdout.splitlines() if line]
        return tuple(sorted(lines))

    def apply_to_tree(self, repo_path: Path, base: str, head: str, parent: str) -> str:
        """Prove patch equivalence by isolated Git application, not a digest.

        Generates the reviewed patch with ``git diff --full-index --binary
        --no-renames --no-textconv --no-ext-diff <base> <head>`` (an empty
        diff is never proof and fails closed). Before ever touching a
        throwaway index, an exact positional/preimage proof runs per
        reviewed hunk: ``git apply`` relocates a hunk to wherever its full
        context matches, so a context that drifted on the advanced parent
        while an identical block remains elsewhere could otherwise land the
        reviewed hunk on the wrong target. Each hunk's base preimage range
        is checked against the base-to-parent edits (``git diff -U0``): any
        edit intersecting that range means the reviewed target itself
        changed on the parent and fails closed; the net line shift of edits
        strictly above the range gives the hunk's expected mapped position,
        and the exact preimage (context plus removed lines) must occur in
        the parent file exactly once, exactly at that mapped position --
        zero, several, or a mismatched occurrence all fail closed as
        ambiguous or relocated. Only then does the isolated application
        proceed: inside a fresh temporary index that is never the user's
        worktree or real index, ``parent`` is read as the starting tree,
        the exact patch is applied with ``git apply --cached --binary
        --whitespace=nowarn --verbose`` (any rejected hunk, conflict, fuzz,
        or an applied offset that differs from the computed shift fails
        closed; no ``--3way``, no ``--reject``, no ``-C``), and the
        resulting tree is written. The caller compares the returned tree id
        to the merge commit's own tree: equal trees, reached only after
        every reviewed hunk is proven to land at its mapped position, are
        the proof that the reviewed delta, applied exactly as reviewed,
        reproduces what actually landed. Because ``--no-textconv --no-ext-
        diff`` are always passed, a repository-configured lossy diff driver
        can never hide a real content difference from this proof.
        """

        _require_sha(base)
        _require_sha(head)
        _require_sha(parent)
        diff_result = self._runner.run(
            (
                "git",
                "diff",
                "--full-index",
                "--binary",
                "--no-renames",
                "--no-textconv",
                "--no-ext-diff",
                # Sol correction 2b0e51aa: never inherit diff.context — a
                # repository configured with diff.context=0 would emit
                # contextless insertions (empty preimage) that no
                # positional proof can anchor. A fixed nonzero context is
                # part of the proof's own contract.
                "--unified=3",
                base,
                head,
            ),
            repo_path,
        )
        if diff_result.returncode != 0:
            raise GitError(
                "git diff --full-index --binary failed with exit code "
                f"{diff_result.returncode}"
            )
        patch = diff_result.stdout
        if not patch:
            raise GitError("empty delta")

        reviewed_files = _parse_reviewed_patch(patch)
        expected_shifts = self._verify_hunk_positions(
            repo_path, base, parent, reviewed_files
        )

        tmpdir = tempfile.mkdtemp()
        try:
            tmp_index = str(Path(tmpdir) / "index")
            env = {"GIT_INDEX_FILE": tmp_index}
            read_tree_result = self._runner.run(
                ("git", "read-tree", parent), repo_path, env=env
            )
            if read_tree_result.returncode != 0:
                raise GitError(
                    "git read-tree failed with exit code "
                    f"{read_tree_result.returncode}"
                )
            apply_result = self._runner.run(
                (
                    "git",
                    "apply",
                    "--cached",
                    "--binary",
                    "--whitespace=nowarn",
                    "--verbose",
                ),
                repo_path,
                input=patch,
                env=env,
            )
            if apply_result.returncode != 0:
                raise GitError(
                    "git apply failed with exit code "
                    f"{apply_result.returncode}"
                )
            if "fuzz" in apply_result.stderr.lower():
                raise GitError("reviewed hunk applied with fuzz")
            applied_offsets = _parse_apply_offsets(apply_result.stderr)
            for (path, hunk_number), shift in expected_shifts.items():
                offset = applied_offsets.get((path, hunk_number), 0)
                if offset != shift:
                    raise GitError(
                        "reviewed hunk applied at an unexpected offset: "
                        f"{path} hunk #{hunk_number}"
                    )
            write_tree_result = self._runner.run(
                ("git", "write-tree"), repo_path, env=env
            )
            if write_tree_result.returncode != 0:
                raise GitError(
                    "git write-tree failed with exit code "
                    f"{write_tree_result.returncode}"
                )
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

        tree = write_tree_result.stdout.strip()
        if _SHA_PATTERN.match(tree) is None:
            raise GitError("git write-tree returned an invalid tree identity")
        return tree

    def _verify_hunk_positions(
        self,
        repo_path: Path,
        base: str,
        parent: str,
        reviewed_files: tuple[_ReviewedFile, ...],
    ) -> dict[tuple[str, int], int]:
        """Prove every reviewed hunk lands at its mapped target on ``parent``.

        Returns each hunk's expected applied-offset shift (keyed by path
        and 1-based hunk number within that file) for the caller to cross-
        check against ``git apply --verbose``'s own reported offsets.
        """

        expected_shifts: dict[tuple[str, int], int] = {}
        for reviewed_file in reviewed_files:
            if not reviewed_file.hunks:
                continue
            edit_result = self._runner.run(
                (
                    "git",
                    "diff",
                    "-U0",
                    "--no-renames",
                    "--no-textconv",
                    "--no-ext-diff",
                    base,
                    parent,
                    "--",
                    reviewed_file.path,
                ),
                repo_path,
            )
            if edit_result.returncode != 0:
                raise GitError(
                    "git diff -U0 failed with exit code "
                    f"{edit_result.returncode} for {reviewed_file.path}"
                )
            edits = _parse_edit_hunks(edit_result.stdout)

            mapped_positions: dict[int, int] = {}
            for hunk_number, hunk in enumerate(reviewed_file.hunks, start=1):
                if not hunk.preimage:
                    # A text-file hunk against an existing file with no
                    # preimage cannot be anchored to a target or an
                    # offset (added/deleted files never reach here, and
                    # --unified=3 rules out configured contextless
                    # diffs), so it can never participate in the proof.
                    raise GitError(
                        "reviewed hunk has no positional preimage: "
                        f"{reviewed_file.path} hunk #{hunk_number}"
                    )
                range_start = hunk.old_start
                range_end = hunk.old_start + hunk.old_len - 1
                for edit in edits:
                    if _edit_intersects_range(edit, range_start, range_end):
                        raise GitError(
                            "reviewed hunk target changed on the merge "
                            f"parent: {reviewed_file.path} hunk #{hunk_number}"
                        )
                shift = sum(
                    edit.new_len - edit.old_len
                    for edit in edits
                    if _edit_is_above_range(edit, range_start)
                )
                mapped_positions[hunk_number] = hunk.old_start + shift
                expected_shifts[(reviewed_file.path, hunk_number)] = shift

            if not mapped_positions:
                continue
            show_result = self._runner.run(
                ("git", "show", f"{parent}:{reviewed_file.path}"), repo_path
            )
            if show_result.returncode != 0:
                raise GitError(
                    "git show failed to read "
                    f"{reviewed_file.path} at the merge parent"
                )
            parent_lines = _split_lines_no_phantom(show_result.stdout)
            for hunk_number, hunk in enumerate(reviewed_file.hunks, start=1):
                if hunk_number not in mapped_positions:
                    continue
                preimage = hunk.preimage
                width = len(preimage)
                occurrences = [
                    position + 1
                    for position in range(len(parent_lines) - width + 1)
                    if tuple(parent_lines[position : position + width]) == preimage
                ]
                mapped = mapped_positions[hunk_number]
                if len(occurrences) != 1 or occurrences[0] != mapped:
                    raise AmbiguousHunkError(
                        "reviewed hunk is ambiguous or relocated on the "
                        f"merge parent: {reviewed_file.path} hunk "
                        f"#{hunk_number} (occurrences={len(occurrences)}, "
                        f"expected line {mapped})"
                    )
        return expected_shifts


@dataclass(frozen=True, slots=True)
class WorktreeStatus:
    """Tracked and untracked pending changes inside one worktree."""

    modified: tuple[str, ...]
    untracked: tuple[str, ...]

    @property
    def clean(self) -> bool:
        return not self.modified and not self.untracked


@dataclass(frozen=True, slots=True)
class WorktreeDirt:
    """Pending changes in one worktree, split by whether git can recreate them.

    INFRA-585. ``deleted`` are tracked paths missing from the working
    tree or the index (``D`` in either porcelain column and nothing
    else). ``regenerable_untracked`` are untracked regular files whose
    bytes are identical to the blob HEAD records at the same path -- the
    exact shape an interrupted ``git worktree add`` leaves when checkout
    wrote files but not the index. ``unregenerable`` is everything else:
    modifications, additions, renames, copies, type changes, conflicts,
    and any untracked file HEAD cannot reproduce byte for byte.
    """

    deleted: tuple[str, ...]
    regenerable_untracked: tuple[str, ...]
    unregenerable: tuple[str, ...]

    @property
    def clean(self) -> bool:
        return not (self.deleted or self.regenerable_untracked or self.unregenerable)

    @property
    def regenerable(self) -> bool:
        """Every pending change is one git would recreate from HEAD."""

        return not self.unregenerable


#: How many paths one ``git hash-object`` argv carries.
_HASH_OBJECT_CHUNK = 200


def _newest_mtime(root: Path, *, stop_at: float) -> float:
    """The newest ``lstat`` modification time of ``root`` and everything
    under it, symlinks never followed -- or the first one at or after
    ``stop_at``, where the walk stops (a fresh folder is never walked
    whole)."""

    newest = root.lstat().st_mtime
    if newest >= stop_at:
        return newest
    for directory, dirnames, filenames in os.walk(root):
        for name in (*dirnames, *filenames):
            with suppress(FileNotFoundError):
                newest = max(newest, os.lstat(os.path.join(directory, name)).st_mtime)
            if newest >= stop_at:
                return newest
    return newest


def _holds_git_repository(root: Path) -> bool:
    """Whether a ``.git`` entry (a nested repository's directory or a
    linked worktree's file) exists anywhere under ``root``, symlinks
    never followed. Its uncommitted work is not the parent checkout's to
    judge (correction 8364c2c5 F critique 1)."""

    for _directory, dirnames, filenames in os.walk(root):
        if ".git" in dirnames or ".git" in filenames:
            return True
    return False


class ArtifactPruneError(GitError):
    """One test-output folder could not be fully deleted within
    :data:`RECLAIM_DELETE_BUDGET_SECONDS`
    (:meth:`WorktreeGit.prune_aged_ignored_artifacts`). ``pruned`` holds
    the folders that pass had already deleted, so the caller's audit
    never loses them."""

    def __init__(self, message: str, *, pruned: tuple[Path, ...]) -> None:
        super().__init__(message)
        self.pruned = pruned


class WorktreeGit:
    """Argv-safe worktree evidence and mutation for checkpointed cleanup.

    Every ref and SHA is validated before it reaches an argv vector, the
    removal path is exactly ``git worktree remove`` (never ``--force``)
    followed by ``git worktree prune``, and nothing here ever deletes a
    path outside of git -- except an aged, git-ignored test-output folder
    (:meth:`prune_aged_ignored_artifacts`, INFRA-610).
    """

    def __init__(self, *, runner: GitRunner | None = None) -> None:
        self._runner = runner if runner is not None else SubprocessGitRunner()

    def _run(
        self,
        args: tuple[str, ...],
        cwd: Path,
        *,
        env: Mapping[str, str] | None = None,
    ) -> GitResult:
        result = (
            self._runner.run(args, cwd)
            if env is None
            else self._runner.run(args, cwd, env=env)
        )
        if result.returncode != 0:
            # INFRA-428 slice D: carry git's OWN account of the failure.
            # The exit code alone made every failure of every worktree
            # operation read the same; the cause was always in stderr
            # and was always discarded here.
            message = f"git {args[1]} failed with exit code {result.returncode}"
            detail = failure_detail(result)
            raise GitError(f"{message}: {detail}" if detail else message)
        return result

    def status_of(self, path: Path) -> WorktreeStatus:
        result = self._run(
            ("git", "status", "--porcelain=v2", "--branch"), path
        )
        modified: list[str] = []
        untracked: list[str] = []
        for line in result.stdout.splitlines():
            if line.startswith("? "):
                untracked.append(line[2:])
            elif line.startswith("1 "):
                modified.append(line.split(" ", 8)[8])
            elif line.startswith("2 "):
                modified.append(line.split(" ", 9)[9].split("\t", 1)[0])
            elif line.startswith("u "):
                modified.append(line.split(" ", 10)[10])
        return WorktreeStatus(modified=tuple(modified), untracked=tuple(untracked))

    def head_sha(self, path: Path) -> str:
        result = self._run(("git", "rev-parse", "--verify", "HEAD"), path)
        sha = result.stdout.strip()
        if _SHA_PATTERN.match(sha) is None:
            raise GitError("git rev-parse returned an invalid HEAD identity")
        return sha

    def verified_head_sha(self, path: Path) -> str:
        """The ACTUAL HEAD of the EXACT worktree rooted at ``path`` (INFRA-312).

        ``head_sha`` alone runs ``git rev-parse --verify HEAD`` in
        ``path`` -- but Git resolves that against whichever repository
        it discovers by walking UP from ``path``, so a plain directory
        with no ``.git`` of its own, nested inside an unrelated ancestor
        repository, silently answers with that ANCESTOR's HEAD. A
        read-only probe against a leased worktree path that had been
        replaced by such a plain nested directory therefore satisfied
        an ordinary HEAD check without being the exact leased worktree
        at all.

        This is a separate method, not a flag on ``head_sha``: ``head_sha``
        is also called from contexts that already know their path is a
        genuine worktree root (``commit()`` right after a commit in the
        same worktree, ``cells.py``/``worktrees.py`` reading a freshly
        materialized checkout) and must keep behaving exactly as before.
        Only the three leased-worktree HEAD observation seams
        (``merge_flow._worktree_head_reader``, ``merger_turns.
        _default_observe_head``, ``reviews._default_observe_head``) need
        the stronger, root-verified read, so only they call this method.

        Runs ``git rev-parse --show-toplevel`` in ``path`` and refuses
        (:class:`GitError`) unless that resolved toplevel equals
        ``path`` itself, resolved the same way (``Path.resolve()`` on
        both sides, so symlinks and relative segments never cause a
        false mismatch or a false match). Only once the exact worktree
        root is proven is the ordinary HEAD identity returned.
        """

        result = self._run(("git", "rev-parse", "--show-toplevel"), path)
        toplevel = result.stdout.strip()
        if not toplevel:
            raise GitError(
                "git rev-parse --show-toplevel returned no output"
            )
        resolved_toplevel = Path(toplevel).resolve()
        resolved_path = path.resolve()
        if resolved_toplevel != resolved_path:
            raise GitError(
                f"worktree root {resolved_toplevel} discovered from "
                f"{path} is not the exact leased path {resolved_path}"
            )
        return self.head_sha(path)

    def branch(self, path: Path) -> str | None:
        result = self._run(("git", "branch", "--show-current"), path)
        name = result.stdout.strip()
        return name if name else None

    def head_message(self, path: Path) -> str:
        result = self._run(("git", "log", "-1", "--format=%B"), path)
        return result.stdout.strip()

    def ahead(self, path: Path) -> int | None:
        """Commits ahead of the upstream, or None when none is configured."""

        result = self._runner.run(
            ("git", "rev-list", "--count", "@{upstream}..HEAD"), path
        )
        if result.returncode != 0:
            return None
        try:
            return int(result.stdout.strip())
        except ValueError as error:
            raise GitError("git rev-list returned an invalid count") from error

    def add_all(self, path: Path) -> None:
        self._run(("git", "add", "-A"), path)

    def commit(self, path: Path, message: str) -> str:
        if not message.strip() or message.startswith("-"):
            raise GitError("commit message must be non-empty and not option-like")
        self._run(("git", "commit", "-m", message), path)
        return self.head_sha(path)

    def push(self, path: Path, remote: str, branch: str) -> None:
        _require_ref(remote, "remote")
        _require_ref(branch, "branch")
        self._run(("git", "push", "--", remote, branch), path)

    def fetch(self, path: Path, remote: str, branch: str) -> None:
        _require_ref(remote, "remote")
        _require_ref(branch, "branch")
        self._run(("git", "fetch", "--", remote, branch), path)

    def fetch_remote_pruned(self, path: Path, remote: str) -> None:
        """Refresh EVERY ``refs/remotes/<remote>/*`` tracking ref at once.

        INFRA-585 correction 9c01fce3 packet 6(e), operator decision 18:
        ``git fetch --prune -- <remote> +refs/heads/*:refs/remotes/<remote>/*``.
        The explicit refspec makes the prune cover the whole tracking
        namespace regardless of the remote's configured fetch refspec, so
        a tracking ref of a branch deleted upstream (a squash merge) is
        dropped and a force-pushed one is corrected, in one network round
        trip. ``refs/remotes/<remote>/HEAD`` is a symbolic ref git keeps."""

        _require_ref(remote, "remote")
        self._run(
            (
                "git",
                "fetch",
                "--prune",
                "--",
                remote,
                f"+refs/heads/*:refs/remotes/{remote}/*",
            ),
            path,
        )

    def common_dir(self, path: Path) -> Path:
        """The repository's shared git directory for the worktree at
        ``path`` -- the one holding its ``refs/remotes`` (INFRA-585)."""

        result = self._run(
            ("git", "rev-parse", "--path-format=absolute", "--git-common-dir"), path
        )
        value = result.stdout.strip()
        if not value:
            raise GitError("git rev-parse --git-common-dir returned no output")
        return Path(value)

    def remote_contains(
        self, path: Path, sha: str, remote: str, branch: str
    ) -> bool:
        """Whether ``sha`` is reachable from the fetched remote branch tip."""

        _require_sha(sha)
        _require_ref(remote, "remote")
        _require_ref(branch, "branch")
        result = self._runner.run(
            ("git", "merge-base", "--is-ancestor", sha, f"{remote}/{branch}"),
            path,
        )
        if result.returncode == 0:
            return True
        if result.returncode == 1:
            return False
        raise GitError(
            f"git merge-base --is-ancestor failed with exit code "
            f"{result.returncode}"
        )

    def remote_refs_containing(
        self, path: Path, sha: str, remote: str
    ) -> tuple[str, ...]:
        """Every ``refs/remotes/<remote>/*`` ref from which ``sha`` is reachable.

        INFRA-585. The generalisation of :meth:`remote_contains`: that
        asks about ONE fetched branch tip, this asks about every
        remote-tracking ref the repository already holds, so a commit
        pushed to any branch -- not only the integration branch -- is
        retention evidence. The symbolic ``<remote>/HEAD`` is excluded;
        it only ever aliases another ref in the same list. Reads local
        refs only; the caller decides what, if anything, to fetch first.
        """

        _require_sha(sha)
        _require_ref(remote, "remote")
        result = self._run(
            (
                "git",
                "for-each-ref",
                "--contains",
                sha,
                "--format=%(refname)",
                f"refs/remotes/{remote}/",
            ),
            path,
        )
        head = f"refs/remotes/{remote}/HEAD"
        return tuple(
            line for line in result.stdout.splitlines() if line and line != head
        )

    def classify_dirt(self, path: Path) -> WorktreeDirt:
        """Split this worktree's pending changes into :class:`WorktreeDirt`.

        INFRA-585. Reads ``git status --porcelain=v2 -z
        --untracked-files=all`` (NUL-terminated, so no path is ever
        quoted or split on whitespace). An untracked path counts as
        regenerable only when it is a regular file (never a symlink or
        directory), HEAD records a regular blob (mode 100644 or 100755)
        at the same path, and ``git hash-object`` of the file equals
        that blob. Anything that cannot be proven is ``unregenerable``,
        so a failure to prove never makes a checkout look disposable.
        """

        try:
            status = self._run(
                (
                    "git",
                    "status",
                    "--porcelain=v2",
                    "-z",
                    "--untracked-files=all",
                    "--ignore-submodules=none",
                ),
                path,
            )
        except UnicodeDecodeError as error:
            raise GitError("git status returned undecodable paths") from error
        entries = status.stdout.split("\0")
        deleted: list[str] = []
        untracked: list[str] = []
        unregenerable: list[str] = []
        index = 0
        while index < len(entries):
            entry = entries[index]
            index += 1
            if not entry:
                continue
            kind = entry[0]
            if kind == "?":
                untracked.append(entry[2:])
            elif kind == "1":
                fields = entry.split(" ", 8)
                xy = fields[1]
                if all(code in ".D" for code in xy) and "D" in xy:
                    deleted.append(fields[8])
                else:
                    unregenerable.append(fields[8])
            elif kind == "2":
                # A rename/copy carries its original path as the next
                # NUL-separated entry; consume it with the record.
                unregenerable.append(entry.split(" ", 9)[9])
                index += 1
            elif kind == "u":
                unregenerable.append(entry.split(" ", 10)[10])
            elif kind == "!":
                continue
            else:
                unregenerable.append(entry)
        regenerable: list[str] = []
        if untracked:
            blobs = self._head_blobs(path)
            candidates: list[str] = []
            for name in untracked:
                file_path = path / name
                blob = blobs.get(name)
                if blob is None or file_path.is_symlink() or not file_path.is_file():
                    unregenerable.append(name)
                else:
                    candidates.append(name)
            for start in range(0, len(candidates), _HASH_OBJECT_CHUNK):
                chunk = candidates[start : start + _HASH_OBJECT_CHUNK]
                hashed = self._run(
                    ("git", "hash-object", "--", *chunk), path
                ).stdout.splitlines()
                if len(hashed) != len(chunk):
                    unregenerable.extend(chunk)
                    continue
                for name, digest in zip(chunk, hashed, strict=True):
                    if digest.strip() == blobs[name]:
                        regenerable.append(name)
                    else:
                        unregenerable.append(name)
        return WorktreeDirt(
            deleted=tuple(deleted),
            regenerable_untracked=tuple(regenerable),
            unregenerable=tuple(unregenerable),
        )

    def _head_blobs(self, path: Path) -> dict[str, str]:
        """Path to blob id for every regular file HEAD records."""

        try:
            result = self._run(("git", "ls-tree", "-r", "-z", "HEAD"), path)
        except UnicodeDecodeError as error:
            raise GitError("git ls-tree returned undecodable paths") from error
        blobs: dict[str, str] = {}
        for record in result.stdout.split("\0"):
            if not record or "\t" not in record:
                continue
            meta, name = record.split("\t", 1)
            parts = meta.split(" ")
            if len(parts) != 3:
                continue
            mode, kind, blob = parts
            if kind == "blob" and mode in {"100644", "100755"}:
                blobs[name] = blob
        return blobs

    def merge_no_ff(self, path: Path, sha: str, message: str) -> str:
        """Compose ``sha`` into this worktree's HEAD as a REAL merge commit.

        INFRA-445 slice B: the combined head an aggregate pull request
        publishes has always been built by the Reviewer's own hand
        (``prompts/claude-merger.md``, "push that combined head
        yourself"); this is that step as a primitive. It exists so
        ``aggregate-pr integrate`` can build the head the same way the
        prompt told a human to, and it is deliberately the SAME argv a
        Reviewer would type.

        ``--no-ff`` is not a style preference and is not optional:
        everything downstream proves membership by ANCESTRY --
        ``AggregatePrCoordinator._prove_cumulative`` and
        ``_classify_incorporation`` (``is_ancestor``) and
        ``ReviewService.settle_stacked_members`` all ask whether the
        member's own reviewed SHA is reachable from the landed combined
        head. A fast-forward would make the member's sha BE the head
        rather than an ancestor of a commit that records the
        incorporation, and a squash or a cherry-pick would leave it no
        ancestor at all, so every incorporation would classify
        ``'rewritten'`` and demand a renewed review.

        ``--no-edit`` with an explicit ``-m`` keeps the invocation
        non-interactive under any ``core.editor``. ``sha`` is a full
        lowercase commit hex, validated before it reaches the argv
        vector, so it can never be read as an option.

        A merge that cannot be completed -- a content conflict above all
        -- is ABORTED here (``git merge --abort``, best effort) and
        raises :class:`GitMergeConflict`, so the worktree this returns
        into never carries a half-finished merge and the caller's only
        cleanup is the ordinary removal. Returns the new HEAD.
        """

        _require_sha(sha)
        if not message.strip() or message.startswith("-"):
            raise GitError("merge message must be non-empty and not option-like")
        result = self._runner.run(
            ("git", "merge", "--no-ff", "--no-edit", "-m", message, sha), path
        )
        if result.returncode != 0:
            # Best effort, and deliberately unchecked: an abort that
            # itself fails must not mask the merge failure that is the
            # real answer, and the scratch worktree is removed either
            # way.
            self._runner.run(("git", "merge", "--abort"), path)
            detail = " ".join((result.stdout + " " + result.stderr).split())
            raise GitMergeConflict(
                f"git merge --no-ff {sha} failed with exit code "
                f"{result.returncode}: {detail[:400]}"
            )
        return self.head_sha(path)

    def push_with_lease(
        self,
        path: Path,
        remote: str,
        *,
        source: str,
        branch: str,
        expected_sha: str,
    ) -> None:
        """Compare-and-set one remote branch to this worktree's ``source``.

        INFRA-445 slice B. ``WorktreeGit.push`` above is a plain
        ``git push -- <remote> <branch>``: no refspec, no expected head,
        no lease. This is the leased form, copied argv-for-argv from the
        one leased push this repository already performs
        (``reviewer_fix.py``'s corrective push):
        ``git push --force-with-lease=refs/heads/<branch>:<expected_sha>
        -- <remote> <source>:refs/heads/<branch>``.

        Two differences from that call site, both required here:

        - an explicit ``<source>:refs/heads/<branch>`` refspec, because
          the combined head is built in a DETACHED scratch worktree and
          there is no local branch of that name to push by name. The
          Reviewer never checks out, and therefore never has to clean
          up, a local branch belonging to a Builder;
        - ``expected_sha`` is the aggregate designation's own tracked
          head, so the push lands only while the remote is still exactly
          the head the publication intent was prepared against. A branch
          that moved underneath loses the compare-and-set and nothing is
          written remotely.

        Any nonzero exit raises :class:`GitPushRefused`: this never
        reports a push it cannot prove happened.
        """

        _require_ref(remote, "remote")
        _require_ref(branch, "branch")
        _require_ref(source, "source ref")
        _require_sha(expected_sha)
        lease = f"refs/heads/{branch}:{expected_sha}"
        result = self._runner.run(
            (
                "git", "push", f"--force-with-lease={lease}",
                "--", remote, f"{source}:refs/heads/{branch}",
            ),
            path,
        )
        if result.returncode != 0:
            # INFRA-428 slice D: the same bounded detail as before, now
            # through the shared helper so URL userinfo is redacted here
            # too -- this is the one ``_run``-free site that already
            # echoed git's account of a PUSH failure verbatim.
            detail = failure_detail(result)
            raise GitPushRefused(
                f"git push --force-with-lease={lease} failed with exit code "
                f"{result.returncode}: {detail}"
            )

    def worktree_add_detached(self, repo_path: Path, path: Path, sha: str) -> None:
        """Materialize one bounded, detached worktree at an exact commit.

        INFRA-198 P2: the daemon's post-merge advance uses this to
        materialize a clean checkout at a merge SHA before spawning the
        activation applier. ``sha`` is a full lowercase commit hex and
        ``path`` an absolute filesystem path — both validated before
        reaching the argv vector. No ``--force``: an existing populated
        path fails the underlying git invocation rather than silently
        being overwritten.
        """

        _require_sha(sha)
        if not path.is_absolute():
            raise GitError("worktree path must be absolute")
        self._run(
            ("git", "worktree", "add", "--detach", str(path), sha), repo_path
        )

    def local_branch_exists(self, repo_path: Path, branch: str) -> bool:
        """Whether ``branch`` already exists locally in this repository.

        INFRA-214: a newly admitted issue normally has NO local feature
        branch, so a worktree add that assumes one fails. This is the
        check that decides between reusing a validated existing branch
        and creating the lane's branch from the fetched integration
        head.

        Runs the probe DIRECTLY rather than through ``_run``: absence is
        the expected answer on a first assignment, and ``rev-parse``
        reports it as exit 1, which ``_run`` cannot distinguish from a
        real git failure. Routing it through ``_run`` turned every
        first-ever issue binding into a hard error.
        """

        result = self._runner.run(
            ("git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"),
            repo_path,
        )
        return result.returncode == 0 and bool(result.stdout.strip())

    def local_branch_head(self, repo_path: Path, branch: str) -> str | None:
        """The tip sha of the local ``branch`` in this repository, or
        ``None`` when it does not exist locally.

        INFRA-592: the local counterpart to ``remote_contains``'s fetched
        ``<remote>/<branch>`` -- a lease's local branch may be the only
        surviving evidence of work when the lease itself was never
        checkpointed. Same direct-probe rationale as
        ``local_branch_exists``: absence is an expected answer, not a
        git failure.
        """

        result = self._runner.run(
            ("git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"),
            repo_path,
        )
        sha = result.stdout.strip()
        if result.returncode != 0 or not sha:
            return None
        return sha

    def remote_head(self, repo_path: Path, remote: str, branch: str) -> str | None:
        """The remote ``branch``'s tip sha, or ``None`` when the remote
        was reached and the branch provably does not exist there.

        INFRA-592: the same typed ``git ls-remote --heads`` query as
        :meth:`GitVerifier.remote_head` (one implementation, reused) --
        a failed ``fetch`` never reads as absence; a network,
        authentication or malformed-output failure raises
        :class:`GitError`.
        """

        return GitVerifier(runner=self._runner).remote_head(repo_path, remote, branch)

    def worktree_add_new_branch(
        self, repo_path: Path, path: Path, branch: str, start_point: str
    ) -> None:
        """Create ``branch`` at ``start_point`` and check it out at ``path``.

        INFRA-214: the first assignment of an issue has no branch yet.
        ``start_point`` is the project's FETCHED ``origin/<integration>``
        — never a stale local ``main``, which may lag the remote by many
        merges and would silently base the lane on an old head. No
        ``--force``: an existing populated path fails the underlying git
        call rather than being overwritten.
        """

        self._worktree_add(
            ("git", "worktree", "add", "-b", branch, str(path), start_point),
            repo_path,
            path=path,
            branch=branch,
        )

    def worktree_add_branch(
        self, repo_path: Path, path: Path, branch: str
    ) -> None:
        """Materialize one worktree checked out on an existing branch.

        INFRA-214 / reopened INFRA-219: a candidate is frozen from an
        issue lane's own checkout, and the freeze compares the lane's
        BRANCH against its durable lease. ``worktree_add_detached``
        cannot serve that: a detached checkout reports no branch, so a
        lease bound to one could never satisfy the publication guard.
        This is the same bounded invocation with a branch instead of a
        sha — no ``--force``, so an existing populated path fails the
        underlying git call rather than being silently overwritten.
        """

        self._worktree_add(
            ("git", "worktree", "add", str(path), branch),
            repo_path,
            path=path,
            branch=branch,
        )

    def worktree_remove(self, repo_path: Path, path: Path) -> None:
        """Remove one registered, CLEAN linked worktree (INFRA-610: by
        move-aside, see :meth:`_remove_by_move_aside`). Refuses, with the
        checkout untouched, exactly what ``git worktree remove`` without
        ``--force`` refuses: an unregistered path, the main working
        tree, a locked worktree, and any modified or untracked file."""

        self._remove_by_move_aside(repo_path, path, force=False)

    def remove_unlinked_checkout(self, repo_path: Path, path: Path) -> None:
        """INFRA-610 shape (a): remove a leased checkout directory whose
        ``.git`` link is already gone (an earlier removal died after
        deleting it), so no git command can run inside it. Same
        move-aside -> prune -> delete sequence as :meth:`worktree_remove`;
        refuses a locked registration and the main working tree. The
        caller owns the proof that ``.git`` is absent (its unlinked-dirt
        classification ran under the claim) and that the branch is
        retained or bundled from ``repo_path``'s refs."""

        self._remove_by_move_aside(repo_path, path, force=True, linked=False)

    def _worktree_records(self, repo_path: Path) -> list[dict[str, str]]:
        """``git worktree list --porcelain`` as one mapping per record
        (``worktree``, ``HEAD``, ``branch``, and a key per bare flag such
        as ``locked``/``prunable``/``detached``)."""

        result = self._run(("git", "worktree", "list", "--porcelain"), repo_path)
        records: list[dict[str, str]] = []
        current: dict[str, str] | None = None
        for line in result.stdout.splitlines():
            if not line.strip():
                current = None
                continue
            key, _, value = line.partition(" ")
            if key == "worktree":
                current = {"worktree": value}
                records.append(current)
            elif current is not None:
                current[key] = value
        return records

    def prune_aged_ignored_artifacts(
        self, path: Path, *, older_than: float
    ) -> tuple[Path, ...]:
        """INFRA-610 (correction 8364c2c5 F): delete each git-ignored
        test-output folder (:data:`TEST_ARTIFACT_DIR_NAMES`) in the
        checkout at ``path`` whose newest entry is older than
        ``older_than`` (epoch seconds). Returns what was deleted.

        Candidates come only from git's own listing of ignored, untracked
        paths (``--directory``: a folder holding a tracked file is never
        listed whole), so nothing tracked or merely untracked is ever
        considered. A candidate is kept when it is a symlink or not a
        directory, holds a ``.git`` anywhere inside it (a nested
        repository's work is not this checkout's to judge), or has
        anything modified at or after ``older_than``. Each deletion is
        bottom-up, never follows a symlink, and gets
        :data:`RECLAIM_DELETE_BUDGET_SECONDS`. A folder that cannot be
        fully deleted ends the pass for this checkout with
        :class:`ArtifactPruneError`, which carries the folders already
        deleted; other git failures raise :class:`GitError`.
        """

        listed = self._run(
            (
                "git",
                "ls-files",
                "-z",
                "--others",
                "--ignored",
                "--exclude-standard",
                "--directory",
            ),
            path,
        )
        pruned: list[Path] = []
        for entry in listed.stdout.split("\0"):
            relative = entry.rstrip("/")
            if not relative or Path(relative).name not in TEST_ARTIFACT_DIR_NAMES:
                continue
            candidate = path / relative
            if candidate.is_symlink() or not candidate.is_dir():
                continue
            if _newest_mtime(candidate, stop_at=older_than) >= older_than:
                continue
            if _holds_git_repository(candidate):
                continue
            failure = _delete_tree(candidate, RECLAIM_DELETE_BUDGET_SECONDS)
            if failure is not None:
                raise ArtifactPruneError(
                    f"could not delete {candidate} ({failure})",
                    pruned=tuple(pruned),
                )
            pruned.append(candidate)
        return tuple(pruned)

    def _common_git_dir(self, cwd: Path) -> str:
        return os.path.realpath(
            self._run(
                ("git", "rev-parse", "--path-format=absolute", "--git-common-dir"),
                cwd,
            ).stdout.strip()
        )

    def repair_worktree_link(self, repo_path: Path, path: Path) -> bool:
        """INFRA-610 shape (a): recreate the ``.git`` link of the
        registered linked worktree at ``path`` from ``repo_path``'s own
        record of it (``git worktree repair <path>``), and prove it.

        ``True`` only when ``path/.git`` is now a regular file, git run
        inside ``path`` resolves to ``repo_path``'s common git directory,
        and ``path`` is its own toplevel -- the checkout is an ordinary
        working tree again and every usual status/archive check applies.
        git's exit code is NOT the proof: ``git worktree repair`` writes
        the file and still exits 1 ("repair: .git file broken", git 2.53).
        A link this call wrote but could not prove is deleted again, so a
        refusal leaves the directory exactly as found. Refuses (``False``,
        nothing run) when ``path`` already has a ``.git`` entry."""

        link = path / ".git"
        if os.path.lexists(link):
            return False
        try:
            self._runner.run(("git", "worktree", "repair", str(path)), repo_path)
            proven = (
                link.is_file()
                and not link.is_symlink()
                and self._common_git_dir(path) == self._common_git_dir(repo_path)
                and os.path.realpath(
                    self._run(("git", "rev-parse", "--show-toplevel"), path)
                    .stdout.strip()
                )
                == os.path.realpath(path)
            )
        except GitError:
            proven = False
        if not proven and os.path.lexists(link) and not link.is_dir():
            with suppress(OSError):
                link.unlink()
        return proven

    def classify_unlinked_dirt(
        self, repo_path: Path, path: Path, head_sha: str
    ) -> WorktreeDirt:
        """INFRA-610 shape (a) with no registration left: what in the
        directory ``path`` (no ``.git``) differs from the commit
        ``head_sha`` of ``repo_path``, as :class:`WorktreeDirt`.

        A throwaway index (``GIT_INDEX_FILE`` in a private temporary
        directory, never inside ``path`` or the repository) is loaded
        with ``git read-tree <head_sha>`` and the tree compared against it
        with ``git status --porcelain=v2 -z --untracked-files=all``, both
        run as ``--git-dir=<common dir> --work-tree=<path>``. Only the
        WORKTREE column is read -- the index column compares the
        repository's own HEAD, which is not this checkout's. A tracked
        path missing from ``path`` is ``deleted``; every other difference
        (modification, type change, and ANY untracked file, since a path
        ``head_sha`` records is in the index) is ``unregenerable``.
        Ignored files are not reported, exactly as :meth:`classify_dirt`.
        Read-only for ``path`` and the repository."""

        if _SHA_PATTERN.match(head_sha) is None:
            raise GitError("an unlinked checkout needs a full HEAD sha")
        common = self._common_git_dir(repo_path)
        prefix = ("git", f"--git-dir={common}", f"--work-tree={path}")
        with tempfile.TemporaryDirectory(prefix="hermes-unlinked-index.") as scratch:
            env = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
            self._run((*prefix, "read-tree", head_sha), repo_path, env=env)
            try:
                status = self._run(
                    (
                        *prefix,
                        "--no-optional-locks",
                        "status",
                        "--porcelain=v2",
                        "-z",
                        "--untracked-files=all",
                        "--ignore-submodules=none",
                    ),
                    repo_path,
                    env=env,
                )
            except UnicodeDecodeError as error:
                raise GitError("git status returned undecodable paths") from error
        entries = status.stdout.split("\0")
        deleted: list[str] = []
        unregenerable: list[str] = []
        index = 0
        while index < len(entries):
            entry = entries[index]
            index += 1
            if not entry:
                continue
            kind = entry[0]
            if kind == "?":
                unregenerable.append(entry[2:])
            elif kind == "1":
                fields = entry.split(" ", 8)
                worktree_code = fields[1][1]
                if worktree_code == "D":
                    deleted.append(fields[8])
                elif worktree_code != ".":
                    unregenerable.append(fields[8])
            elif kind == "2":
                fields = entry.split(" ", 9)
                if fields[1][1] != ".":
                    unregenerable.append(fields[9])
                index += 1
            elif kind == "!":
                continue
            else:
                unregenerable.append(entry)
        return WorktreeDirt(
            deleted=tuple(deleted),
            regenerable_untracked=(),
            unregenerable=tuple(unregenerable),
        )

    def _remove_by_move_aside(
        self, repo_path: Path, path: Path, *, force: bool, linked: bool = True
    ) -> None:
        """INFRA-610: the ONE removal sequence behind every worktree
        removal this port performs -- verify, move aside, prune, delete.

        ``git worktree remove`` deletes the tree file by file in place,
        under this port's bounded subprocess timeout; a large checkout
        killed partway (or any crash) left a half tree at the original
        path -- its ``.git`` link gone (every retry then failed
        ``git_unavailable``) or thousands of files gone (a "dirty" tree
        every retry refused). This never deletes anything at the
        identity path:

        1. verify: the registration (``linked``) is present, not the main
           working tree, not locked; for ``linked``, ``path`` is proven
           its own worktree root (:meth:`_require_linked_root`) BEFORE any
           git command reads its status; and -- unless ``force`` -- the
           tree is clean, all read before any change;
        2. move aside: one atomic ``rename(2)`` to a sibling tombstone
           (:func:`move_aside`);
        3. ``git worktree prune`` drops the registration whose checkout
           is now gone, and the registration is re-read; if it survived
           (a lock taken meanwhile) or the prune failed, the tombstone is
           renamed BACK, so the refusal leaves the intact checkout; if
           that rename fails, it is renamed to a
           :data:`RESTORE_TOMBSTONE_PREFIX` name no sweep deletes and the
           error names it;
        4. delete the tombstone (:func:`delete_tombstone`, 60 s default
           budget). A failure or an exhausted budget here is not a
           refusal: the identity path is already gone and unregistered;
           :func:`sweep_reclaim_tombstones` finishes the tombstone once it
           is old enough, and journals it if it still cannot.
        """

        target = str(path)
        records = self._worktree_records(repo_path)
        record = next(
            (item for item in records if path_listed(target, (item["worktree"],))),
            None,
        )
        if records and record is records[0]:
            raise GitError(
                f"git worktree remove refused: {path} is the main working tree"
            )
        if linked and record is None:
            raise GitError(
                f"git worktree remove refused: {path} is not a registered worktree"
            )
        if record is not None and "locked" in record:
            raise GitError(f"git worktree remove refused: {path} is locked")
        if linked:
            # Correction 8364c2c5 B: prove ``path`` IS the registered
            # checkout before any status read or move. Without its own
            # ``.git`` file, git run inside ``path`` walks UP to whatever
            # repository encloses it, so ``status_of`` would answer
            # (clean, if that repository ignores the path) for the wrong
            # tree, and the forced path would check nothing at all.
            self._require_linked_root(path)
        if not force:
            status = self.status_of(path)
            if not status.clean:
                raise GitError(
                    f"git worktree remove refused: {path} contains modified or "
                    "untracked files"
                )
        try:
            tombstone = move_aside(path)
        except OSError as error:
            raise GitError(
                f"git worktree remove refused: could not move {path} aside "
                f"({type(error).__name__})"
            ) from error
        try:
            self.worktree_prune(repo_path)
            survived = path_listed(target, self.worktree_list(repo_path))
        except GitError:
            survived = True
        if survived:
            try:
                os.rename(tombstone, path)
            except OSError as error:
                # The checkout cannot go back to its identity path, and
                # git may still register it: take it out of the sweep's
                # name space so no later pass deletes it.
                kept = tombstone.parent / (
                    RESTORE_TOMBSTONE_PREFIX
                    + tombstone.name[len(RECLAIM_TOMBSTONE_PREFIX) :]
                )
                warning = ""
                try:
                    os.rename(tombstone, kept)
                except OSError:
                    kept = tombstone
                    warning = (
                        f"; that name is still sweepable, so after "
                        f"{int(RECLAIM_TOMBSTONE_MIN_AGE_SECONDS)} s a reclaim "
                        "sweep deletes it -- move it out of "
                        f"{tombstone.parent} by hand"
                    )
                raise GitError(
                    f"git worktree remove halted: {path} is still registered and "
                    f"could not be restored; the checkout is kept at {kept}"
                    f"{warning}"
                ) from error
            raise GitError(
                f"git worktree remove refused: {path} is still registered after prune"
            )
        delete_tombstone(tombstone)

    def _require_linked_root(self, path: Path) -> None:
        """Refuse (:class:`GitError`) unless ``path`` is the root of a
        linked worktree of its own: ``path/.git`` is a regular file (not
        a directory, not a symlink) and ``git rev-parse --show-toplevel``
        run in ``path`` resolves to ``path`` itself, compared the way
        :meth:`verified_head_sha` compares them. Read-only."""

        link = path / ".git"
        if link.is_symlink() or not link.is_file():
            raise GitError(
                f"git worktree remove refused: {path} has no .git file of its "
                "own, so git would answer for an enclosing repository"
            )
        toplevel = self._run(("git", "rev-parse", "--show-toplevel"), path)
        resolved = toplevel.stdout.strip()
        if not resolved or Path(resolved).resolve() != path.resolve():
            raise GitError(
                f"git worktree remove refused: worktree root {resolved or '?'} "
                f"discovered from {path} is not {path} itself"
            )

    def worktree_remove_force(self, repo_path: Path, path: Path) -> None:
        """Remove one registered linked worktree whatever its dirt (INFRA-386
        F3; INFRA-610: by move-aside, :meth:`_remove_by_move_aside`, no
        longer ``git worktree remove --force`` in place).

        Callers: ``WorktreeCustodian._remove_under_requested_claim`` on
        its receipt-gated path (a dirty checkout whose uncommitted and
        untracked work was archived, re-verified on disk immediately
        before this call, and re-read unchanged since the archive) and,
        INFRA-610, on its half-deleted path (a done issue's checkout
        whose only dirt is what HEAD regenerates -- deletions -- with
        HEAD retained or bundled); and the untracked sweep for
        regenerable or archived dirt. Plain :meth:`worktree_remove`
        refuses a tree with modified or untracked files.
        """

        self._remove_by_move_aside(repo_path, path, force=True)

    def worktree_move(self, repo_path: Path, old: Path, new: Path) -> None:
        """Relocate one registered worktree directory (INFRA-385).

        ``git worktree move`` is the only primitive that carries the
        checkout's git identity -- HEAD, branch, index, dirty tracked
        edits and untracked files -- to the new path and re-points the
        repository's worktree registration in one step. No ``--force``:
        a locked worktree or an occupied ``new`` fails the underlying
        git call rather than being overridden. Both paths are absolute.
        """

        if not old.is_absolute() or not new.is_absolute():
            raise GitError("worktree paths must be absolute")
        self._run(
            ("git", "worktree", "move", "--", str(old), str(new)), repo_path
        )

    def git_dir(self, path: Path) -> Path:
        """The absolute git directory of the worktree at ``path`` (for a
        linked worktree, ``<repo>/.git/worktrees/<name>``), where
        ``index.lock`` marks an in-progress git operation."""

        result = self._run(("git", "rev-parse", "--absolute-git-dir"), path)
        value = result.stdout.strip()
        if not value:
            raise GitError("git rev-parse --absolute-git-dir returned no output")
        return Path(value)

    def worktree_prune(self, repo_path: Path) -> None:
        self._run(("git", "worktree", "prune"), repo_path)

    def worktree_list(self, repo_path: Path) -> tuple[str, ...]:
        result = self._run(("git", "worktree", "list", "--porcelain"), repo_path)
        return tuple(
            line.removeprefix("worktree ")
            for line in result.stdout.splitlines()
            if line.startswith("worktree ")
        )

    def worktree_holder_of(self, repo_path: Path, branch: str) -> Path | None:
        """The registered worktree currently checked out on ``branch``.

        INFRA-428 slice D. ``git worktree list --porcelain`` emits one
        blank-line-separated record per registered worktree, whose
        ``worktree <path>`` line is followed by either ``branch
        refs/heads/<name>``, ``detached``, or ``bare``. This reads the
        registry -- the same source ``git worktree add`` itself refuses
        against -- instead of parsing the holding path out of git's
        English ``is already checked out at '...'`` sentence.

        ``None`` when nothing holds the branch, and ALSO ``None`` on any
        failure of the probe itself. This runs only on an error path, to
        add detail to a refusal that is being raised anyway: a probe
        that cannot answer must never replace or mask the original
        failure, so it answers "I don't know" and the caller raises the
        plain :class:`GitError` it already had.
        """

        try:
            result = self._run(
                ("git", "worktree", "list", "--porcelain"), repo_path
            )
        except Exception:
            return None
        wanted = f"refs/heads/{branch}"
        current: str | None = None
        for line in result.stdout.splitlines():
            if line.startswith("worktree "):
                current = line.removeprefix("worktree ").strip()
            elif line.strip() == "":
                current = None
            elif (
                line.startswith("branch ")
                and current is not None
                and line.removeprefix("branch ").strip() == wanted
            ):
                return Path(current)
        return None

    def _worktree_add(
        self,
        argv: tuple[str, ...],
        repo_path: Path,
        *,
        path: Path,
        branch: str,
    ) -> None:
        """Run one ``git worktree add``, naming the holder if it refused.

        INFRA-428 slice D. The failure is re-raised as
        :class:`WorktreeBranchHeld` -- carrying git's own stderr AND the
        holding path -- only when the
        registry names a holder for ``branch`` that is not the requested
        ``path``. Anything else propagates as the plain
        :class:`GitError` ``_run`` already raised, with its own stderr,
        so a full disk or a bad start point is never reported as a held
        branch.

        The ``already_occupied`` guard is the other half of not
        mislabelling, and was found by probing the real messages: an add
        onto a path that ALREADY EXISTS fails with git's ``'<path>'
        already exists`` no matter what the branch is doing, and the
        branch will commonly be held somewhere (``main`` is held by the
        primary checkout). Attributing that failure to the holder would
        name a worktree that is not the obstacle. The occupancy is
        sampled BEFORE the call, so a path git itself created on the way
        to failing is not mistaken for a pre-existing one.

        INFRA-490 correction e93e66e1: this layer names the holder ONLY.
        Which command clears it depends on who owns the holder -- a
        leased issue lane must never be removed by hand -- and git
        cannot know that, so the route is chosen in exactly one place,
        :func:`hermes_orchestrator.worktrees.holder_disposition_hint`,
        by every caller that surfaces this refusal.
        """

        already_occupied = path.exists()
        try:
            self._run(argv, repo_path)
        except GitError as error:
            if already_occupied:
                raise
            holder = self.worktree_holder_of(repo_path, branch)
            if holder is None or _same_path(holder, path):
                raise
            raise WorktreeBranchHeld(
                f"branch {branch!r} is already checked out in the worktree "
                f"at {holder}, so it cannot also be checked out at {path}. "
                f"git reported: {error}",
                branch=branch,
                holder=holder,
            ) from error

    # -- INFRA-445 slice A: the Reviewer-owned integration branch --------
    #
    # Appended at the END of the class deliberately: slice B adds its own
    # combined-head primitives (``merge_no_ff``/``push_with_lease``) in
    # the same place, so the two land as an append rather than an
    # interleave.

    def commit_empty(self, path: Path, message: str) -> str:
        """Record one EMPTY commit on this worktree's HEAD, and return it.

        INFRA-445 slice A: ``aggregate-pr open`` seeds the Reviewer-owned
        ``integration/<project>-<designation_revision>`` branch with
        exactly one commit whose tree is byte-identical to the
        integration branch's. GitHub refuses a pull request with no
        commits, and the seed is also what makes member #1 symmetric with
        every other member -- no member is ever the founder, so the
        "review the branch before the pull request exists" chicken-and-egg
        never arises (diagnosis section 9.1 item 2).

        ``--allow-empty`` is the whole difference from :meth:`commit`; the
        same message validation applies, and the returned identity is
        read back from the worktree rather than parsed out of git's own
        commit output.
        """

        if not message.strip() or message.startswith("-"):
            raise GitError("commit message must be non-empty and not option-like")
        self._run(("git", "commit", "--allow-empty", "-m", message), path)
        return self.head_sha(path)

    def push_new_branch(
        self, path: Path, remote: str, sha: str, branch: str
    ) -> None:
        """Publish ``sha`` as ``remote``'s ``branch``, creating it.

        INFRA-445 slice A. The refspec form -- ``git push -- <remote>
        <sha>:refs/heads/<branch>`` -- is what lets ``aggregate-pr open``
        create the owned branch from a DETACHED scratch worktree, so it
        leaves no local branch behind: a crash anywhere in ``open`` has
        no local residue to clean up and a replay re-derives everything
        from the one durable fact, the remote ref.

        INFRA-484: leased on ABSENCE --
        ``--force-with-lease=refs/heads/<branch>:`` with an EMPTY expected
        value, which git sends to the server as "this ref must not exist"
        and the server checks atomically with the update. The caller's
        ``ls-remote`` probe alone cannot close the window after it: a ref
        created between the probe and this push at an ANCESTOR of ``sha``
        used to fast-forward silently, so the caller believed it had
        created a branch it had not. Now ANY existing ref -- an ancestor,
        a different seed, the very same commit -- rejects the push and
        leaves the remote ref exactly as it was. The lease never forces:
        it only ever narrows what a plain push would accept. Moving an
        already-published integration branch is a different operation
        with a different fence (slice B's ``push_with_lease``), never this
        one.
        """

        _require_sha(sha)
        _require_ref(remote, "remote")
        _require_ref(branch, "branch")
        self._run(
            (
                "git", "push", f"--force-with-lease=refs/heads/{branch}:",
                "--", remote, f"{sha}:refs/heads/{branch}",
            ),
            path,
        )

    def merge_base(self, path: Path, ref_a: str, ref_b: str) -> str | None:
        """Return the nearest common ancestor of two refs, or ``None``.

        INFRA-386 S1b: shared by the recovery archive (sizing a bundle
        down to only the commits it does not already retain) and by
        retention evidence (``A`` is an ancestor of, or equal to, ``B``
        iff ``merge_base(A, B) == A``). Runs the probe DIRECTLY rather
        than through ``_run``: two refs with no common history is a
        real, expected outcome that ``git merge-base`` reports as exit
        code 1, which ``_run`` cannot distinguish from a genuine
        failure.
        """

        _require_ref(ref_a, "ref_a")
        _require_ref(ref_b, "ref_b")
        result = self._runner.run(("git", "merge-base", ref_a, ref_b), path)
        if result.returncode == 1:
            return None
        if result.returncode != 0:
            raise GitError(
                f"git merge-base failed with exit code {result.returncode}"
            )
        sha = result.stdout.strip()
        if _SHA_PATTERN.match(sha) is None:
            raise GitError("git merge-base returned an invalid commit identity")
        return sha

    def bundle_create(self, path: Path, bundle_path: Path, *refs: str) -> None:
        """Write a self-verifying bundle of ``refs`` from ``path``'s worktree.

        INFRA-386 S1b: ``refs`` is passed exactly as given, one argv
        token each -- either a bare ref/SHA or a ``base..tip`` range
        assembled by the caller from already-validated components (a
        range cannot be checked by ``_require_ref``, which forbids
        ``..``). Never a shell, and never anything option-like.
        """

        if not bundle_path.is_absolute():
            raise GitError("bundle path must be absolute")
        if not refs:
            raise GitError("bundle_create requires at least one ref argument")
        for ref in refs:
            if not ref or ref.startswith("-"):
                raise GitError("bundle ref is empty or option-like")
        self._run(("git", "bundle", "create", str(bundle_path), *refs), path)

    def bundle_verify(self, path: Path, bundle_path: Path) -> None:
        """Verify a previously written bundle is well-formed and applicable."""

        if not bundle_path.is_absolute():
            raise GitError("bundle path must be absolute")
        self._run(("git", "bundle", "verify", str(bundle_path)), path)

    def diff_binary(self, path: Path) -> str:
        """Return a binary-safe diff of tracked modifications against HEAD.

        Covers staged and unstaged changes alike. Empty output means the
        tracked tree exactly matches HEAD; the caller skips writing a
        patch file in that case rather than persisting a no-op one.
        """

        result = self._run(("git", "diff", "--binary", "HEAD"), path)
        return result.stdout

    def untracked_files(self, path: Path) -> tuple[str, ...]:
        """Return untracked file paths, respecting ``.gitignore``."""

        result = self._run(
            ("git", "ls-files", "--others", "--exclude-standard"), path
        )
        return tuple(line for line in result.stdout.splitlines() if line)


def _same_path(left: Path, right: Path) -> bool:
    """Whether two worktree paths denote the same directory.

    INFRA-428 slice D. ``git worktree list`` reports the REAL path
    (``/private/tmp/...`` on macOS, where ``/tmp`` is a symlink), while
    the caller holds whatever it derived. Comparing the strings alone
    would let the "the holder IS the path you asked for" case slip
    through and produce a refusal that names the very path being
    created. ``resolve()`` can raise on an exotic filesystem, so a
    failure to resolve falls back to the plain comparison rather than
    escaping from an error path.
    """

    try:
        return left.resolve() == right.resolve()
    except OSError:
        return left == right


def _require_sha(value: str) -> None:
    if _SHA_PATTERN.match(value) is None:
        raise GitError("commit must be a full lowercase hexadecimal SHA")


def _require_ref(value: str, label: str) -> None:
    if _REF_PATTERN.match(value) is None or ".." in value:
        raise GitError(f"{label} contains unsafe characters")
