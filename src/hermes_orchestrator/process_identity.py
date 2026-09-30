"""Recognizing a real ``claude`` root process among process-table noise.

INFRA-261 Requirement 4: liveness detection must identify the real
Claude root when cmux/login wrappers also contain the launch command,
and wrapper text must never create an ambiguous two-process result. A
naive substring match against ``ps`` output (the whole command line as
one string) is wrapper-prone: a ``zsh -lc "claude --resume <session>
..."`` login/cmux pty wrapper embeds the entire launch text inside its
own single quoted argument, so a substring recognizer sees both the
wrapper line and the real ``claude`` process as matches and reports an
ambiguous two-process result -- which every caller here treats as
"cannot tell, assume alive".

The fix is argv-boundary matching (:func:`names_seat_session`, moved
here byte-identical from ``channel_hub``): the wrapper's argv is
``["zsh", "-lc", "claude --resume <session> ..."]`` -- the launch text
is packed into ONE token, not the ``claude``-executable-plus-flags
shape the recognizer requires -- so it never matches at all. What
argv-boundary matching does not by itself resolve is a *resident*
``claude`` shim that is a genuine ancestor of the real root (the shim
re-execs or is kept alive as a supervisor): both processes then
legitimately match the strict recognizer. :func:`scan_claude_roots`
resolves that case by collapsing lineage -- when one matching
candidate is a live ancestor of another, only the deepest (most
specific, closest to the terminal) survives -- leaving genuine
ambiguity (two matching candidates with no ancestor relationship
between them) as the only case :func:`live_claude_root` still raises
on.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

import psutil

from hermes_orchestrator.deploy.launchd import BOOTSTRAP_PATH

#: The code-owned managed executable search path (the one definition,
#: shared with ``channel_restore``; INFRA-299/ac5f859): the
#: bootstrap PATH the runtime is launched with, never the live
#: process's own (possibly hostile) ``PATH``.
MANAGED_SEARCH_PATH = BOOTSTRAP_PATH.replace("$HOME", os.environ.get("HOME", ""))

#: Resolves a bare executable name (always ``"claude"`` here) to its
#: absolute path over the code-owned search path, or ``None`` when it
#: cannot be found there -- the same shape ``shutil.which`` returns.
WhichResolver = Callable[[str], str | None]


def default_claude_which(name: str) -> str | None:
    return shutil.which(name, path=MANAGED_SEARCH_PATH)


def resolve_executable_token(token: str, *, which: WhichResolver) -> str | None:
    """Resolve one argv token to an absolute executable path, exactly
    the rule the managed-launch executable anchor uses (INFRA-299,
    commit ac5f859): a bare ``claude`` token resolves through the
    code-owned search path; an absolute ``.../claude`` path is used as
    given. A relative path, or any token not named ``claude``, never
    resolves -- so an interpreter running a same-named script in
    argv[1] (``/usr/bin/python3 /tmp/claude ...``) can never pass this
    by way of argv[0] alone, and argv[1] is never consulted at all.
    """

    if token == "claude":
        return which(token)
    path = Path(token)
    if path.is_absolute() and path.name == "claude":
        return token
    return None


def claude_tokens_same_executable(
    first: str, second: str, *, which: WhichResolver
) -> bool:
    """Whether two argv[0] tokens both resolve (per
    :func:`resolve_executable_token`) to the same real file."""

    left = resolve_executable_token(first, which=which)
    right = resolve_executable_token(second, which=which)
    if left is None or right is None:
        return False
    try:
        return Path(left).resolve(strict=False) == Path(right).resolve(strict=False)
    except OSError:
        return False


# How many parent hops :func:`read_process_lineage` walks from the
# peer. See ``channel_hub.seat_process_proof`` for why eight hops
# stays generous without walking the whole init chain -- ownership
# there is decided from the direct parent alone; everything deeper is
# diagnostic context only.
_LINEAGE_DEPTH = 8

_SESSION_SELECTOR_FLAGS = ("--resume", "--session-id")

#: Codex seats (``codex_seat``): Codex accepts no session id at launch,
#: so a managed Codex seat names its HARNESS seat session through its
#: per-seat profile instead -- ``codex -p harness-<seat uuid>`` -- and
#: that profile token is the selector the same argv-boundary rule reads.
_CODEX_PROFILE_FLAGS = ("-p", "--profile")
_CODEX_SEAT_PROFILE_PREFIX = "harness-"

Lineage = tuple[tuple[str, ...], ...]
LineageReader = Callable[[int], Lineage | None]


def read_process_lineage(pid: int) -> Lineage | None:
    """Live argv of ``pid`` and of each of its ancestors, nearest first.

    ``None`` when the peer itself cannot be observed at all (already
    gone, or not visible to this user): that is "cannot tell", which the
    caller journals and falls back on -- never "proven foreign". A chain
    that ends early (an unreadable ancestor) is still returned as far as
    it was read; whether that is enough evidence is the caller's call.
    """

    chain: list[tuple[str, ...]] = []
    try:
        process: psutil.Process | None = psutil.Process(pid)
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return None
    for _ in range(_LINEAGE_DEPTH):
        if process is None or process.pid <= 1:
            break
        try:
            argv = tuple(str(token) for token in (process.cmdline() or ()))
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            break
        chain.append(argv)
        try:
            process = process.parent()
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            break
    return tuple(chain) if chain else None


def names_seat_session(argv: tuple[str, ...], session_id: str) -> bool:
    """Is ``argv`` a ``claude`` launch that names exactly this session?

    Mirrors ``cmux_surfaces.live_claude_argv``'s recognizer (a ``claude``
    executable in the first two tokens plus ``--resume``/``--session-id``)
    but insists the session UUID is the token immediately consumed by
    that selector flag, so a session id merely present elsewhere in a
    command line (an echoed prompt path, a settings blob) never counts.

    This is also the argv-boundary property that keeps a shell wrapper
    from matching at all: a wrapper's argv packs the whole launch text
    into one token (``["zsh", "-lc", "claude --resume <id> ..."]``)
    rather than presenting ``claude``/the selector flag/the session id
    as separate argv entries, so neither the executable check nor the
    selector-flag check can succeed against it.
    """

    return session_id in _selected_sessions(argv)


def _selected_sessions(argv: tuple[str, ...]) -> tuple[str, ...]:
    """Every token a session-selector flag consumes in a ``claude``
    launch line, in argv order; ``()`` when this argv is not one.

    INFRA-430 correction ec769a6c: the ONE recognizer both
    :func:`names_seat_session` and :func:`seat_session_named` rest on,
    so the two questions ("does this argv name session S?" and "whose
    seat is this argv?") cannot drift apart. Neither the executable
    check nor the argv-boundary property described above changes: this
    is the same rule, factored out once, and the two callers differ
    only in what they then ask of the selected tokens.
    """

    if len(argv) < 3:
        return ()
    if any("claude" in Path(token).name.lower() for token in argv[:2]):
        return tuple(
            argv[index + 1]
            for index in range(len(argv) - 1)
            if argv[index] in _SESSION_SELECTOR_FLAGS
        )
    # A Codex seat: the executable's own name is exactly ``codex`` (never
    # a substring match -- ``codex`` is too common a fragment) and the
    # session is what follows the ``harness-`` profile prefix.
    if any(Path(token).name.lower() == "codex" for token in argv[:2]):
        return tuple(
            argv[index + 1][len(_CODEX_SEAT_PROFILE_PREFIX) :]
            for index in range(len(argv) - 1)
            if argv[index] in _CODEX_PROFILE_FLAGS
            and argv[index + 1].startswith(_CODEX_SEAT_PROFILE_PREFIX)
        )
    return ()


#: A session id as both this module and ``seat-identity.ts`` (UUID_RE)
#: recognise it after a selector flag.
_SESSION_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def seat_session_named(argv: tuple[str, ...]) -> str | None:
    """The session a ``claude`` launch line names, or ``None``.

    INFRA-430: literally the same recognizer as
    :func:`names_seat_session` -- both ask :func:`_selected_sessions`
    (correction ec769a6c removed the duplicate copy here) -- asked
    the other way round -- "whose seat IS this process?" -- so the hub
    can tell a lead that the sidecar it hosts presented another seat's
    identity. A non-claude argv, no selector flag, or a selector
    followed by anything that is not a session uuid (``--resume
    latest``, ``--resume --model x``) names nobody -- the identical rule
    and the identical lowercasing as the TypeScript twin
    ``seat-identity.ts:hostSessionFromCommand``, which this must agree
    with token for token.
    """

    for token in _selected_sessions(argv):
        if _SESSION_UUID_RE.match(token):
            return token.lower()
    return None


@dataclass(frozen=True)
class ProcessCandidate:
    """One live process, as scanned for :func:`scan_claude_roots`."""

    pid: int
    ppid: int
    argv: tuple[str, ...]
    #: The process creation timestamp completes the stable OS identity with
    #: ``pid``.  A recycled pid must never inherit workspace authority.
    create_time: float | None = None
    #: INFRA-297: the process's current working directory when readable
    #: (``psutil.Process.cwd``); ``None`` when it is not. Used to prove a
    #: resumed seat against its DURABLE lead cwd, never to guess one.
    cwd: str | None = None
    #: INFRA-319 (Sol correction C11): the process's ACTUAL OS executable
    #: (``psutil.Process.exe``) when readable; ``None`` when it is not.
    #: ``argv[0]`` is whatever the process was started with -- a
    #: same-basename substitution changes nothing there -- so seat
    #: workspace authority is proven against this observation instead,
    #: canonically compared with the anchored executable. ``None`` is
    #: honest "cannot tell", which every authority comparison treats as
    #: a refusal, never as a match.
    executable: str | None = None
    #: INFRA-432 (correction 4f3c7412): the UNRESOLVED interpreter path a
    #: python process was launched through, when the OS still remembers
    #: it -- ``__PYVENV_LAUNCHER__`` (set by CPython's macOS framework
    #: re-exec) or ``VIRTUAL_ENV``. On a macOS framework build BOTH
    #: ``exe()`` and ``argv[0]`` report the re-exec'd framework binary,
    #: so a process running ``<checkout>/.venv/bin/python`` leaves no
    #: other trace of the checkout; this is the one field that still
    #: names it. ``None`` is honest "cannot tell", never a match.
    venv_launcher: str | None = None


class ClaudeRootAmbiguous(Exception):
    """Two or more UNRELATED live ``claude`` roots name this session.

    Raised only when the remaining candidates, after lineage
    collapsing, have no ancestor relationship between them -- a
    resident shim whose only descendant is the real root never raises
    this (that case collapses to the descendant instead).
    """

    def __init__(
        self, session_id: str, candidates: tuple[ProcessCandidate, ...]
    ) -> None:
        self.session_id = session_id
        self.candidates = candidates
        super().__init__(
            f"ambiguous live claude root for session {session_id!r}: "
            f"{len(candidates)} unrelated candidates "
            f"(pids={tuple(candidate.pid for candidate in candidates)})"
        )


ProcessSource = Callable[[], Iterable[ProcessCandidate]]

#: The environment variables that still name the UNRESOLVED interpreter a
#: python process was started through. ``__PYVENV_LAUNCHER__`` is set by
#: CPython itself when a macOS framework build re-execs into
#: ``Python.app/Contents/MacOS/Python``; ``VIRTUAL_ENV`` is set by an
#: activated venv. First one present wins.
_VENV_LAUNCHER_KEYS = ("__PYVENV_LAUNCHER__", "VIRTUAL_ENV")


def _looks_like_python(argv: tuple[str, ...], executable: str | None) -> bool:
    """Whether this process is worth one environment read.

    The environment is read for python-looking processes ONLY, which is
    what keeps the added cost off the scan: on this host 10 of 715 live
    processes qualify (measured: <1 ms added to a 35 ms scan; reading
    every process's environment instead costs 14 ms).
    """

    for value in (executable, argv[0] if argv else None):
        if value and os.path.basename(value).lower().startswith("python"):
            return True
    return False


def _venv_launcher(process: psutil.Process) -> str | None:
    """``__PYVENV_LAUNCHER__``/``VIRTUAL_ENV`` for ``process``, or ``None``.

    Only the ONE launcher path is kept: the rest of the environment is a
    secret-bearing mapping that has no business living in a scanned
    record.
    """

    try:
        environ = process.environ()
    except (
        psutil.NoSuchProcess,
        psutil.AccessDenied,
        psutil.ZombieProcess,
        OSError,
        NotImplementedError,
    ):
        return None
    for key in _VENV_LAUNCHER_KEYS:
        value = environ.get(key)
        if value:
            return str(value)
    return None


def _default_processes() -> Iterable[ProcessCandidate]:
    for process in psutil.process_iter(["pid", "ppid", "cmdline", "create_time"]):
        try:
            info = process.info
            pid = int(info["pid"])
            ppid_raw = info.get("ppid")
            ppid = int(ppid_raw) if ppid_raw is not None else 0
            argv = tuple(str(token) for token in (info.get("cmdline") or ()))
        except (
            psutil.NoSuchProcess,
            psutil.AccessDenied,
            psutil.ZombieProcess,
            TypeError,
            ValueError,
        ):
            continue
        cwd: str | None
        try:
            cwd = str(process.cwd())
        except (
            psutil.NoSuchProcess,
            psutil.AccessDenied,
            psutil.ZombieProcess,
            OSError,
        ):
            cwd = None
        executable: str | None
        try:
            executable = str(process.exe())
        except (
            psutil.NoSuchProcess,
            psutil.AccessDenied,
            psutil.ZombieProcess,
            OSError,
        ):
            executable = None
        create_time_raw = info.get("create_time")
        create_time = (
            float(create_time_raw)
            if isinstance(create_time_raw, (int, float))
            else None
        )
        yield ProcessCandidate(
            pid=pid,
            ppid=ppid,
            argv=argv,
            create_time=create_time,
            cwd=cwd,
            executable=executable,
            venv_launcher=(
                _venv_launcher(process)
                if _looks_like_python(argv, executable)
                else None
            ),
        )


def lstart_text(create_time: float) -> str:
    """``create_time`` exactly as ``ps -o lstart=`` prints it on this
    host (local time, ``Tue Sep 22 10:03:11 2026``), so a reader can
    compare the two by eye."""

    return time.strftime("%a %b %e %H:%M:%S %Y", time.localtime(create_time))


def guarded_kill(targets: Sequence[tuple[int, float, str]]) -> str:
    """A ``kill`` line that cannot land on the wrong process (INFRA-465,
    the shape INFRA-475 adopted): each ``(pid, create_time, command)``
    is named by pid, start time and command, and the ``kill`` is to be
    run only while ``ps`` still shows that same start time and command
    -- a pid recycled since the listing fails that check."""

    pids = [str(pid) for pid, _, _ in targets]
    named = "; ".join(
        f"pid {pid} started {lstart_text(started)}, `{command}`"
        for pid, started, command in targets
    )
    return (
        f"`kill {' '.join(pids)}`, run only if "
        f"`ps -o lstart=,command= -p {','.join(pids)}` still shows that "
        f"start time and command for each ({named})"
    )


def default_processes() -> Iterable[ProcessCandidate]:
    """Public name for the live ``psutil`` process scan (INFRA-263): the
    production ``ProcessSource`` a caller injects for tests."""

    return _default_processes()


def scan_claude_roots(
    session_id: str,
    *,
    processes: ProcessSource | None = None,
) -> tuple[ProcessCandidate, ...]:
    """The live ``claude`` process(es) that could be this session's root.

    ``processes`` (injectable for tests; defaults to a live
    ``psutil.process_iter`` scan) supplies every observable process as
    a :class:`ProcessCandidate`. A candidate survives the first pass
    only when its OWN argv satisfies :func:`names_seat_session` --
    argv-boundary matching, so a wrapper whose argv packs the launch
    text into one token never survives even though its rendered
    command line contains it.

    What can still survive more than once is a genuine ``claude``
    ancestor of the real root (a resident shim, a supervisor that
    re-execs). Lineage is walked over the FULL scanned process table
    (not just the surviving candidates) so an intermediate hop that
    does not itself name the session -- an unrelated shell or launcher
    sitting between the shim and the root -- does not break the
    collapse: any surviving candidate that is a live ancestor of
    another surviving candidate is dropped, keeping only the deepest
    (most specific) root in each chain. What remains after that
    collapse is returned as-is; two or more remaining candidates with
    no ancestor relationship between them is genuine ambiguity, left
    for :func:`live_claude_root` to raise on.
    """

    source = processes or _default_processes
    all_candidates = tuple(source())
    ppid_by_pid = {candidate.pid: candidate.ppid for candidate in all_candidates}
    named = tuple(
        candidate
        for candidate in all_candidates
        if names_seat_session(candidate.argv, session_id)
    )
    if len(named) <= 1:
        return named

    def _ancestor_pids(pid: int) -> Iterable[int]:
        seen: set[int] = set()
        current = ppid_by_pid.get(pid)
        while current is not None and current not in seen and current != 0:
            seen.add(current)
            yield current
            current = ppid_by_pid.get(current)

    ancestor_pids: set[int] = set()
    for candidate in named:
        ancestor_pids.update(_ancestor_pids(candidate.pid))

    return tuple(candidate for candidate in named if candidate.pid not in ancestor_pids)


def live_claude_root(
    session_id: str,
    *,
    processes: ProcessSource | None = None,
) -> ProcessCandidate | None:
    """The single live ``claude`` root for ``session_id``, or ``None``.

    Raises :class:`ClaudeRootAmbiguous` when :func:`scan_claude_roots`
    leaves two or more UNRELATED candidates after lineage collapsing --
    the only remaining case that genuinely cannot be told apart.
    """

    roots = scan_claude_roots(session_id, processes=processes)
    if not roots:
        return None
    if len(roots) == 1:
        return roots[0]
    raise ClaudeRootAmbiguous(session_id, roots)


def enclosing_claude(
    candidate: ProcessCandidate,
    table: Iterable[ProcessCandidate],
    *,
    session_id: str,
) -> ProcessCandidate | None:
    """The nearest ``claude`` ancestor of ``candidate`` that is NOT the
    same session's own resident shim, or ``None`` (INFRA-475 security
    critique B1).

    A ``claude`` running under another ``claude`` is that claude's
    child or tool call (``claude -p --resume <id>`` from a Bash tool, a
    headless summary), never a seat: a seat's parent is its surface's
    shell. An ancestor that itself names ``session_id`` is the lineage
    :func:`scan_claude_roots` already collapses (a shim of the same
    seat), so it does not count. Lineage is walked over ``table``, the
    full process table; a missing hop ends the walk.
    """

    by_pid = {item.pid: item for item in table}
    seen: set[int] = set()
    current = by_pid.get(candidate.pid, candidate).ppid
    while current and current not in seen:
        seen.add(current)
        ancestor = by_pid.get(current)
        if ancestor is None:
            return None
        if any(
            Path(token).name.lower() == "claude" for token in ancestor.argv[:2]
        ) and not names_seat_session(ancestor.argv, session_id):
            return ancestor
        current = ancestor.ppid
    return None


def live_claude_root_argv(session_id: str) -> list[str]:
    """The live ``claude`` root's argv for ``session_id``, or ``[]``.

    Both "no root" and "ambiguous roots" return an empty argv -- the
    caller (a trust gate) then fails closed on the template comparison
    rather than guessing. An ambiguity is logged to stderr with pids
    only (never argv, which may carry sensitive prompt text).
    """

    try:
        root = live_claude_root(session_id)
    except ClaudeRootAmbiguous as error:
        pids = tuple(candidate.pid for candidate in error.candidates)
        print(
            "process_identity: ambiguous live claude root for session "
            f"{session_id!r}; unrelated candidate pids={pids}",
            file=sys.stderr,
        )
        return []
    if root is None:
        return []
    return list(root.argv)


def surface_owned_pids(
    surfaces: Iterable[object], *, surface_uuid: str
) -> frozenset[int]:
    """The pids cmux attributes to exactly ``surface_uuid`` (INFRA-319,
    Sol correction C09/C10 round 3).

    ``surfaces`` is the typed per-surface listing ``CmuxControlPort.
    workspace_processes`` returns for the surface's workspace: cmux's
    own process accounting for the pty it created or respawned. This
    is positive, launch-owned evidence -- the surface the managed launch
    (or the restore's respawn) targeted is the parent of exactly these
    processes -- as opposed to a host-wide argv scan, which any process
    that merely names the session satisfies. Other surfaces' processes
    and nodes without a usable pid are never included.
    """

    owned: set[int] = set()
    wanted = surface_uuid.lower()
    for surface in surfaces:
        if str(getattr(surface, "surface_uuid", "")).lower() != wanted:
            continue
        for pid in getattr(surface, "process_ids", ()) or ():
            if isinstance(pid, int) and pid > 0:
                owned.add(int(pid))
    return frozenset(owned)


def surface_owns_process(candidate: object, owned: frozenset[int]) -> bool:
    """Whether ``candidate`` (a :class:`ProcessCandidate`-shaped root) is
    causally one of ``owned`` -- the surface's own attributed process or
    a direct child of one (the claude root under the surface's shell).
    An empty ``owned`` set proves nothing and never owns anything.
    """

    if not owned:
        return False
    pid = getattr(candidate, "pid", None)
    ppid = getattr(candidate, "ppid", None)
    if isinstance(pid, int) and pid in owned:
        return True
    return isinstance(ppid, int) and ppid in owned
