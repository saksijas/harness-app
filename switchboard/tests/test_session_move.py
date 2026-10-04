"""Copying one Claude session between two account config dirs (M3c Task 7).

The copy runs directly in laptop mode and through
`claude-worker --sb-session-copy` in server mode; every scenario below runs
against both, through the one public entry point (`move_claude_session`).

Failure modes pinned here:
1. The original is changed or removed (bytes, mtime) by the copy.
2. A file the target account already has under that session id is
   overwritten; or it is a different transcript and the run would resume a
   stale history (A -> B -> A): that is `SessionConflict`, never a switch to
   the wrong history.
3. A hostile session id (`../../x`, `a/b`, 200 chars, empty) reaches the
   filesystem or the worker.
4. Anything besides `projects/<p>/<id>.jsonl` and its `<id>/` sibling is
   copied: credentials (`.credentials.json`, `.claude.json`), other sessions.
5. A symlink is followed: a symlinked project dir or transcript in the old
   account (reads outside it), a symlink inside the sibling dir, a symlinked
   `projects` in the target (writes outside it).
6. A copy that fails half way leaves a session file in the target that
   `--resume` would load; the error says what failed without echoing paths
   or worker stderr.
7. A missing transcript is an error the caller cannot tell apart from a
   broken copy (it must be `SessionNotFound`, so the run can restart with
   the task restated instead).
8. Server mode: the worker argv is not exactly `--sb-session-copy FROM TO
   ID`, the env carries more than the allowlist, a timeout or an unknown exit
   is read as success.
"""

import os
import stat
from pathlib import Path

import pytest

from switchboard.config import AccountConfig, Config, Settings
from switchboard.core.account_health import CmdResult, run_cmd
from switchboard.core.session_move import (
    SessionConflict,
    SessionMoveError,
    SessionNotFound,
    handoff_prompt,
    move_claude_session,
)

SID = "0b0f8c5e-6d0a-4a54-9d3a-4f9d2b0c1e11"
DEPLOY = Path(__file__).parent.parent / "deploy"
PROJECT = "-tmp-wt-t1"


def cfg(tmp_path: Path, *, server: bool) -> Config:
    extra = (
        {"worker_user": "sbworker", "worker_cli": DEPLOY / "claude-worker"}
        if server
        else {}
    )
    return Config(
        settings=Settings(
            db_path=tmp_path / "d",
            worktree_root=tmp_path / "w",
            tailscale_login="m@e.c",
            **extra,
        ),
        accounts=[],
        repos=[],
    )


def acct(path: Path) -> AccountConfig:
    return AccountConfig(alias=path.name, provider="claude", config_dir=path)


class Mover:
    """move_claude_session in laptop or server mode over accounts/a, accounts/b."""

    def __init__(self, tmp_path: Path, mode: str) -> None:
        self.root = tmp_path / "accounts"
        self.a, self.b = self.root / "a", self.root / "b"
        self.a.mkdir(parents=True)
        self.b.mkdir()
        self.mode = mode
        self.config = cfg(tmp_path, server=mode == "worker")

    async def _runner(self, argv, env, timeout):
        # The accounts root is fixed on the host (sudo strips the variable);
        # tests point the wrapper at theirs.
        return await run_cmd(argv, {**env, "SB_ACCOUNTS_ROOT": str(self.root)}, timeout)

    async def move(
        self, sid: str = SID, src: Path | None = None, dst: Path | None = None
    ):
        return await move_claude_session(
            self.config, acct(src or self.a), acct(dst or self.b), sid, self._runner
        )


@pytest.fixture(params=["laptop", "worker"])
def mover(request, tmp_path: Path) -> Mover:
    return Mover(tmp_path, request.param)


def seed(account: Path, sid: str = SID, body: str = "line1\n") -> Path:
    f = account / "projects" / PROJECT / f"{sid}.jsonl"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(body)
    sub = f.parent / sid / "subagents"
    sub.mkdir(parents=True)
    (f.parent / sid / "tool-results.txt").write_text("r")
    (sub / "agent-1.jsonl").write_text("s")
    return f


def tree(root: Path) -> dict[str, tuple[bytes, int]]:
    """Every regular file under root: (content, mtime_ns)."""
    out = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and not p.is_symlink():
            out[str(p.relative_to(root))] = (p.read_bytes(), p.stat().st_mtime_ns)
    return out


async def test_copy_keeps_the_original_and_copies_the_sibling_directory(mover):
    src = seed(mover.a)
    (mover.a / ".credentials.json").write_text("token")
    (mover.a / ".claude.json").write_text('{"oauthAccount": {}}')
    other = (
        mover.a / "projects" / PROJECT / "11111111-2222-3333-4444-555555555555.jsonl"
    )
    other.write_text("another session")
    before = tree(mover.a)
    await mover.move()
    dest = mover.b / "projects" / PROJECT / f"{SID}.jsonl"
    assert dest.read_text() == "line1\n" and src.read_text() == "line1\n"
    assert (dest.parent / SID / "tool-results.txt").read_text() == "r"
    assert (dest.parent / SID / "subagents" / "agent-1.jsonl").read_text() == "s"
    assert tree(mover.a) == before  # the old account is untouched
    # Only the session: no credentials, no other transcript, no temp files.
    assert sorted(str(p.relative_to(mover.b)) for p in mover.b.rglob("*")) == [
        "projects",
        f"projects/{PROJECT}",
        f"projects/{PROJECT}/{SID}",
        f"projects/{PROJECT}/{SID}.jsonl",
        f"projects/{PROJECT}/{SID}/subagents",
        f"projects/{PROJECT}/{SID}/subagents/agent-1.jsonl",
        f"projects/{PROJECT}/{SID}/tool-results.txt",
    ]
    assert stat.S_IMODE(dest.stat().st_mode) & 0o077 == 0


async def test_the_same_copy_already_in_the_target_is_reused(mover):
    seed(mover.a)
    await mover.move()
    dest = mover.b / "projects" / PROJECT / f"{SID}.jsonl"
    stamp = dest.stat().st_mtime_ns
    await mover.move()  # A -> B twice (or B -> A -> B with no new turn)
    assert dest.read_text() == "line1\n" and dest.stat().st_mtime_ns == stamp


async def test_a_different_copy_in_the_target_is_a_conflict_and_kept(mover):
    seed(mover.a)
    theirs = mover.b / "projects" / PROJECT / f"{SID}.jsonl"
    theirs.parent.mkdir(parents=True)
    theirs.write_text("an older history\n")
    with pytest.raises(SessionConflict):
        await mover.move()
    assert theirs.read_text() == "an older history\n"


async def test_missing_session_is_not_found(mover):
    with pytest.raises(SessionNotFound, match="not found"):
        await mover.move()
    seed(mover.a, sid="11111111-2222-3333-4444-555555555555")
    with pytest.raises(SessionNotFound):
        await mover.move()
    assert not (mover.b / "projects").exists()


@pytest.mark.parametrize(
    "bad",
    ["../../x", "a/b", "x" * 200, "", "..", "id with space", f"{SID}\n", f"../{SID}"],
)
async def test_hostile_session_ids_are_rejected_first(tmp_path, bad):
    calls = []

    async def runner(argv, env, timeout):
        calls.append(argv)
        return CmdResult(0, "", "")

    for server in (False, True):
        config = cfg(tmp_path, server=server)
        # Neither dir exists: an id check after any filesystem access would
        # fail with "not found" instead.
        a, b = acct(tmp_path / "nope-a"), acct(tmp_path / "nope-b")
        with pytest.raises(SessionMoveError, match="session id") as caught:
            await move_claude_session(config, a, b, bad, runner)
        assert not isinstance(caught.value, SessionNotFound)
    assert calls == []


async def test_symlinks_in_the_old_account_are_not_followed(mover, tmp_path):
    outside = tmp_path / "outside"
    (outside / "proj").mkdir(parents=True)
    (outside / "proj" / f"{SID}.jsonl").write_text("secret")
    (mover.a / "projects").mkdir()
    (mover.a / "projects" / "linked").symlink_to(outside / "proj")
    with pytest.raises(SessionNotFound):
        await mover.move()
    # A symlinked transcript is not a transcript.
    (mover.a / "projects" / PROJECT).mkdir()
    (mover.a / "projects" / PROJECT / f"{SID}.jsonl").symlink_to(
        outside / "proj" / f"{SID}.jsonl"
    )
    with pytest.raises(SessionNotFound):
        await mover.move()
    assert all(b"secret" not in content for content, _ in tree(mover.b).values())


async def test_symlinks_inside_the_sibling_dir_are_skipped(mover, tmp_path):
    src = seed(mover.a)
    (tmp_path / "secret.txt").write_text("secret")
    (src.parent / SID / "leak").symlink_to(tmp_path / "secret.txt")
    await mover.move()
    copied = mover.b / "projects" / PROJECT / SID
    assert (copied / "tool-results.txt").exists()
    assert not (copied / "leak").exists() and not (copied / "leak").is_symlink()


async def test_a_symlinked_projects_dir_in_the_target_is_refused(mover, tmp_path):
    seed(mover.a)
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (mover.b / "projects").symlink_to(outside)
    with pytest.raises(SessionMoveError) as caught:
        await mover.move()
    assert not isinstance(caught.value, (SessionNotFound, SessionConflict))
    assert list(outside.iterdir()) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
async def test_a_copy_that_fails_half_way_leaves_no_session_file(mover):
    src = seed(mover.a)
    before = tree(mover.a)
    target = mover.b / "projects" / PROJECT
    (target / SID).mkdir(parents=True)
    (target / SID).chmod(0o500)  # the sibling dir cannot be written
    try:
        with pytest.raises(SessionMoveError) as caught:
            await mover.move()
    finally:
        (target / SID).chmod(0o700)
    assert not isinstance(caught.value, (SessionNotFound, SessionConflict))
    assert str(mover.root) not in str(caught.value)  # no path echo
    # The transcript is written last: no file for --resume to pick up.
    assert not (target / f"{SID}.jsonl").exists()
    assert tree(mover.a) == before and src.read_text() == "line1\n"


async def test_the_two_accounts_must_differ(mover):
    seed(mover.a)
    with pytest.raises(SessionMoveError):
        await mover.move(dst=mover.a)


async def test_server_mode_argv_env_and_exit_codes(tmp_path, monkeypatch):
    monkeypatch.setenv("SWITCHBOARD_TELEGRAM_TOKEN", "t0ken")
    seen = []
    result = CmdResult(0, "", "")

    async def runner(argv, env, timeout):
        seen.append((list(argv), dict(env), timeout))
        return result

    config = cfg(tmp_path, server=True)
    a, b = acct(tmp_path / "a"), acct(tmp_path / "b")
    await move_claude_session(config, a, b, SID, runner)
    argv, env, timeout = seen[0]
    assert argv == [
        str(DEPLOY / "claude-worker"),
        "--sb-session-copy",
        str(a.config_dir),
        str(b.config_dir),
        SID,
    ]
    assert env["CLAUDE_CONFIG_DIR"] == str(b.config_dir)
    assert not [k for k in env if k.startswith("SWITCHBOARD_")]
    assert timeout == config.settings.probe_timeout_seconds
    for res, exc in [
        (CmdResult(3, "", "/srv/x not found"), SessionNotFound),
        (CmdResult(4, "", ""), SessionConflict),
        (CmdResult(1, "", "Traceback /srv/switchboard/accounts/a"), SessionMoveError),
        (CmdResult(64, "", "claude-worker: bad directory"), SessionMoveError),
        (CmdResult(124, "", "", timed_out=True), SessionMoveError),
    ]:
        result = res
        with pytest.raises(exc) as caught:
            await move_claude_session(config, a, b, SID, runner)
        assert "/" not in str(caught.value)  # constant messages, no stderr
    assert "timed out" in str(caught.value)


def test_handoff_prompt_names_both_accounts_and_the_reason():
    text = handoff_prompt(
        "Add changelog", "wrote the header", "codex-a", "codex-b", "rate_limit"
    )
    assert "codex-a" in text and "codex-b" in text and "rate_limit" in text
    assert "wrote the header" in text and "git status" in text
    assert "wrote" not in handoff_prompt("T", None, "a", "b", "auth")


def test_the_worker_carries_the_same_copy_program():
    # One implementation: the laptop copy and the server wrapper must not
    # drift apart (a fix to one would silently miss the other).
    from switchboard.core.session_move import COPY_PROGRAM

    script = (DEPLOY / "claude-worker").read_text()
    block = script.split('if [[ "${1:-}" == --sb-session-copy ]]; then', 1)[1]
    program = block.split("exec /usr/bin/python3 -I -c '", 1)[1].split("' ", 1)[0]
    assert program == COPY_PROGRAM
    assert "'" not in COPY_PROGRAM
