"""Move one agent session to another account (M3c Task 7, never automatic).

Only the operator's "retry on another account" answer calls this
(`RunManager._retry_other_account`).

Claude keeps a session in its account's config dir:
`<CLAUDE_CONFIG_DIR>/projects/<project>/<session_id>.jsonl` plus an optional
`<session_id>/` directory beside it (tool results, subagents). Moving a run
copies exactly those to the same relative path under the new account's dir,
so `--resume <session_id>` there sees the same history. One copy program
(`COPY_PROGRAM`) does it in both modes, in its own process: laptop mode runs
it with the daemon's interpreter, server mode through
`worker_cli --sb-session-copy FROM TO ID` (deploy/claude-worker, which carries
the same program and pins its arguments first), since the daemon user cannot
read sbworker's dirs. Either way the daemon never reads a transcript.

The copy never overwrites, never deletes, never follows a symlink, never
touches anything else in either dir (credentials included), and writes the
transcript last, so a copy that fails half way leaves nothing for `--resume`
to load. A target that already holds a different file under that session id
(an earlier move the other way) is a conflict, not a stale resume.

Codex has no such move: `thread/resume` takes a `threadId` only (codex-cli
0.159.3 `ThreadResumeParams`; `path` and `history` are not in the stable
schema) and a thread lives in the CODEX_HOME that created it. A Codex run
gets a fresh thread and `handoff_prompt`.
"""

import re
import sys
from collections.abc import Awaitable, Callable

from switchboard.config import AccountConfig, Config
from switchboard.core.account_health import AccountProber, CmdResult, Runner, run_cmd
from switchboard.core.models import Run

# A Claude session id is a UUID; anything else is refused before any
# filesystem access or process.
SESSION_ID = re.compile(
    r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
)
NOT_FOUND = 3
CONFLICT = 4

# How the run manager moves a run's session: returns the mode,
# "session_copy" (the history came along) or "handoff" (a fresh session).
MoveSession = Callable[[Run, AccountConfig, AccountConfig], Awaitable[str]]


class SessionMoveError(Exception):
    """The session could not be moved; the run must not switch. Messages are
    constant (no path, no worker stderr): they reach a failure question."""


class SessionNotFound(SessionMoveError):
    """The old account has no transcript for the session (the run failed
    before its first turn was written): restart with the task restated."""


class SessionConflict(SessionMoveError):
    """The new account already holds a different transcript under this
    session id; it is kept, so the history cannot come along."""


def check_session_id(session_id: str) -> None:
    if not SESSION_ID.fullmatch(session_id):
        raise SessionMoveError("invalid session id")


# Kept byte-identical to the program in deploy/claude-worker
# (tests/test_session_move.py pins it). Python 3.9+ (the host's
# /usr/bin/python3), no single quotes (it sits in a single-quoted bash
# string). argv: FROM TO ID. Exit 0 copied (or the same copy is already
# there), 3 not found, 4 a different copy in the target, 64 bad arguments,
# 1 anything else.
COPY_PROGRAM = r"""import os, re, stat, sys


def fail(code, msg):
    sys.stderr.write("session copy: " + msg + "\n")
    raise SystemExit(code)


def is_dir(path):
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode)
    except OSError:
        return False


def is_file(path):
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def ensure_dir(path):
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    if not is_dir(path):
        fail(1, "unsafe target directory")


def copy_file(src, dst):
    if os.path.lexists(dst):
        return
    tmp = os.path.join(os.path.dirname(dst), "." + os.path.basename(dst) + ".sb-copy")
    fi = os.open(src, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fo = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            while True:
                chunk = os.read(fi, 1 << 20)
                if not chunk:
                    break
                view = memoryview(chunk)
                while view:
                    view = view[os.write(fo, view):]
            os.fsync(fo)
            size = os.fstat(fo).st_size
        finally:
            os.close(fo)
        if size != os.fstat(fi).st_size:
            fail(1, "the copy has the wrong size")
    finally:
        os.close(fi)
    os.link(tmp, dst)
    os.unlink(tmp)


def main(src_root, dst_root, sid):
    uuid = "[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}"
    if not re.fullmatch(uuid, sid):
        fail(64, "bad session id")
    src_root, dst_root = os.path.realpath(src_root), os.path.realpath(dst_root)
    if not is_dir(src_root) or not is_dir(dst_root):
        fail(64, "bad account directory")
    if src_root == dst_root:
        fail(64, "the two accounts are the same directory")
    name = sid + ".jsonl"
    projects = os.path.join(src_root, "projects")
    found = []
    if is_dir(projects):
        for project in sorted(os.listdir(projects)):
            here = os.path.join(projects, project)
            if is_dir(here) and is_file(os.path.join(here, name)):
                found.append(project)
    if not found:
        fail(3, "session not found")
    dst_projects = os.path.join(dst_root, "projects")
    for project in found:
        dst = os.path.join(dst_projects, project, name)
        if os.path.lexists(dst):
            size = os.lstat(os.path.join(projects, project, name)).st_size
            if not is_file(dst) or os.lstat(dst).st_size != size:
                fail(4, "the target account has a different copy of this session")
    ensure_dir(dst_projects)
    for project in found:
        src_dir = os.path.join(projects, project)
        dst_dir = os.path.join(dst_projects, project)
        ensure_dir(dst_dir)
        side = os.path.join(src_dir, sid)
        if is_dir(side):
            for top, dirs, files in os.walk(side):
                rel = os.path.relpath(top, side)
                out = os.path.normpath(os.path.join(dst_dir, sid, rel))
                ensure_dir(out)
                dirs[:] = [d for d in dirs if is_dir(os.path.join(top, d))]
                for f in files:
                    if is_file(os.path.join(top, f)):
                        copy_file(os.path.join(top, f), os.path.join(out, f))
        copy_file(os.path.join(src_dir, name), os.path.join(dst_dir, name))
        dst = os.path.join(dst_dir, name)
        size = os.lstat(os.path.join(src_dir, name)).st_size
        if not is_file(dst) or os.lstat(dst).st_size != size:
            fail(1, "the copied session has the wrong size")


if len(sys.argv) != 4:
    fail(64, "three arguments: FROM TO ID")
try:
    main(sys.argv[1], sys.argv[2], sys.argv[3])
except OSError:
    fail(1, "copying the session failed")
"""


def _raise_for(res: CmdResult) -> None:
    if res.timed_out:
        raise SessionMoveError("copying the session timed out")
    if res.code == NOT_FOUND:
        raise SessionNotFound("session not found in the old account")
    if res.code == CONFLICT:
        raise SessionConflict("the new account already has a different copy")
    if res.code != 0:
        raise SessionMoveError(f"copying the session failed (exit {res.code})")


async def move_claude_session(
    config: Config,
    from_acct: AccountConfig,
    to_acct: AccountConfig,
    session_id: str,
    runner: Runner = run_cmd,
) -> None:
    """Copy one session's transcript from `from_acct` to `to_acct`, killed
    after probe_timeout_seconds. Raises SessionNotFound, SessionConflict or
    SessionMoveError; returns only when the target holds a copy of the
    source's size."""
    check_session_id(session_id)
    s = config.settings
    if s.worker_user and s.worker_cli is not None:
        argv = [
            str(s.worker_cli),
            "--sb-session-copy",
            str(from_acct.config_dir),
            str(to_acct.config_dir),
            session_id,
        ]
        # The allowlisted env of every worker call, with the target as its
        # CLAUDE_CONFIG_DIR (the wrapper may check it on every call).
        env = AccountProber(config).claude_env(to_acct.config_dir)
    else:
        argv = [
            sys.executable,
            "-I",
            "-c",
            COPY_PROGRAM,
            str(from_acct.config_dir),
            str(to_acct.config_dir),
            session_id,
        ]
        env = {}
    _raise_for(await runner(argv, env, s.probe_timeout_seconds))


def handoff_prompt(
    task_title: str, summary: str | None, old: str, new: str, reason: str
) -> str:
    last = f"Your last reported progress: {summary}\n\n" if summary else ""
    return (
        f'You are continuing the task "{task_title}" on a different account '
        f"({new}) because {old} stopped with {reason}. You start with no memory "
        f"of the earlier work. {last}"
        "Run `git status` and `git log` in the worktree to see what exists, "
        "then continue."
    )
