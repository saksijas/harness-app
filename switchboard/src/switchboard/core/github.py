"""GitHub access for Core only: gh runs as the daemon user with a pinned
GH_CONFIG_DIR, and git reaches the token only through `gh auth git-credential`.

How the credential reaches git, and only git: Core's git calls that talk to
GitHub run `git <git_args()> ...` with `env()`. `git_args()` first sets
`credential.helper=` (empty), which clears every helper git collected from the
system, global and repo config (a planted or inherited helper would otherwise
answer `get` or be told the token on `store`), then sets a helper scoped to
`https://github.com` only, so no other host ever sees the token. Remotes are
https, never ssh. GH_CONFIG_DIR is set per command, never in the daemon's own
environment, so no child inherits it.

Calls inside an existing repo go through `run_git_authed`, i.e.
`worktrees._run_git` with its M3b pin (GIT_DIR, GIT_COMMON_DIR,
GIT_CONFIG_NOSYSTEM, core.hooksPath=/dev/null, the planted-commondir refusal).
Repo-less calls (clone) use `git_argv`, which carries the same `-c` hardening.

Workers never see it: runtimes/env.py scrubs every GH_* / GITHUB_* name (Claude
CLI env blanked, Codex env an allowlist), the gh config dir is in the Claude
sandbox denyRead (workers and orchestrator), and in server mode the dir is 0700
and owned by the daemon user, so sbworker and sbcodex cannot open it (doctor
probes both). Known gap: Codex has no read-deny list, so in laptop mode a Codex
worker (same OS user) can read the gh dir; doctor reports it.
"""

import asyncio
import contextlib
import json
import os
import re
import shlex
import signal
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from switchboard.config import Config
from switchboard.core.worktrees import _SAFE, _run_git

GH_HOST = "github.com"
REMOTE_GIT_TIMEOUT_SECONDS = 120.0
# Names that would override the pinned config dir if a child inherited them.
TOKEN_ENVS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
)
GH_BASE_ENVS = ("PATH", "HOME", "LANG", "TMPDIR")


class GitHubError(Exception):
    pass


# Same shape as account_health.CmdResult / Runner / run_cmd (M3c Task 2), so
# that runner plugs in here; kept local so this module does not depend on it.
@dataclass(frozen=True)
class CmdResult:
    code: int
    out: str
    err: str
    timed_out: bool = False
    # 081: stdout was longer than run_cmd keeps (OUT_MAX_CHARS); `out` is its start
    out_truncated: bool = False
    # end 081


Runner = Callable[[Sequence[str], Mapping[str, str], float], Awaitable[CmdResult]]


# P2b Task 8
SUDO = "/usr/bin/sudo"


def daemon_hop(runner: "Runner", daemon_user: str) -> "Runner":
    """`runner` through `sudo -n -u <daemon_user> -- env -u <token names>
    KEY=VAL... <argv>` (server mode: gh runs as the daemon user, whose gh
    config dir it is; doctor's `github auth` check does the same). The env
    travels as `env` arguments because sudo resets it; token names are
    unset."""
    unset = [a for name in TOKEN_ENVS for a in ("-u", name)]

    async def hopped(
        argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> CmdResult:
        # P2b Final: gh gets its config dir and PATH, nothing else.
        kv = [
            f"{k}={v}"
            for k, v in env.items()
            if k == "GH_CONFIG_DIR" and k not in TOKEN_ENVS
        ]
        return await runner(
            [SUDO, "-n", "-u", daemon_user, "--", "env", *unset, *kv, *argv],
            {"PATH": env.get("PATH", "/usr/bin:/bin")},
            timeout,
        )

    return hopped


# end P2b Task 8


async def run_cmd(
    argv: Sequence[str], env: Mapping[str, str], timeout: float
) -> CmdResult:
    """Run argv in its own process group from "/"; killed on timeout. Never raises."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            env=dict(env),
            cwd="/",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        return CmdResult(127, "", str(exc))
    try:
        # 081: read at most OUT_MAX_BYTES / ERR_MAX_BYTES; the rest is drained
        # and dropped, so a huge output (a CI log) never sits in memory whole
        (out, over), (err, _) = await asyncio.wait_for(_capped_output(proc), timeout)
        # end 081
    # M3c Task 9: a cancelled caller (an interrupted `repo add`) must not
    # leave git cloning into a directory that is being moved aside.
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        raise
    # end M3c Task 9
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), 5)
        return CmdResult(124, "", "", timed_out=True)
    text = out.decode(errors="replace")
    return CmdResult(
        proc.returncode or 0,
        text[:OUT_MAX_CHARS],
        err.decode(errors="replace")[:2000],
        out_truncated=over or len(text) > OUT_MAX_CHARS,
    )


# 081: run_cmd's output caps (stdout is decoded and cut to OUT_MAX_CHARS)
OUT_MAX_CHARS = 2_000_000
OUT_MAX_BYTES = 8_388_608
ERR_MAX_BYTES = 65_536
_CHUNK = 65_536


async def _read_capped(
    stream: asyncio.StreamReader | None, cap: int
) -> tuple[bytes, bool]:
    """At most `cap` bytes of `stream` (read to its end); whether more came."""
    buf = bytearray()
    over = False
    if stream is None:
        return b"", False
    while chunk := await stream.read(_CHUNK):
        room = cap - len(buf)
        if len(chunk) > room:
            over = True
        if room > 0:
            buf += chunk[:room]
    return bytes(buf), over


async def _capped_output(
    proc: asyncio.subprocess.Process,
) -> tuple[tuple[bytes, bool], tuple[bytes, bool]]:
    got = await asyncio.gather(
        _read_capped(proc.stdout, OUT_MAX_BYTES),
        _read_capped(proc.stderr, ERR_MAX_BYTES),
    )
    await proc.wait()
    return got[0], got[1]


# end 081


@dataclass(frozen=True)
class GitHubAuth:
    gh: str
    config_dir: Path

    def env(self, base: Mapping[str, str] | None = None) -> dict[str, str]:
        """`base` plus the pinned gh config and no prompts; token names dropped
        (the pinned config dir is the only credential)."""
        env = {k: v for k, v in (base or {}).items() if k not in TOKEN_ENVS}
        env.update(
            GH_CONFIG_DIR=str(self.config_dir),
            GH_PROMPT_DISABLED="1",
            GH_NO_UPDATE_NOTIFIER="1",
            NO_COLOR="1",
            GIT_TERMINAL_PROMPT="0",
            # M3c security review: when the helper has no answer, git asks
            # GIT_ASKPASS, then core.askPass, then SSH_ASKPASS. An empty
            # GIT_ASKPASS ends that search (git_args blanks core.askPass too).
            GIT_ASKPASS="",
            SSH_ASKPASS="",
            # A system-wide config is never needed for a GitHub call.
            GIT_CONFIG_NOSYSTEM="1",
        )
        return env

    def git_args(self) -> list[str]:
        helper = f"!{shlex.quote(self.gh)} auth git-credential"
        return [
            "-c",
            "credential.helper=",
            "-c",
            f"credential.https://{GH_HOST}.helper={helper}",
            "-c",
            "core.askPass=",
        ]

    def git_argv(self, args: Sequence[str]) -> list[str]:
        """A repo-less git command (clone): credential args, then the daemon's
        hooks/fsmonitor hardening (same order as worktrees._run_git)."""
        return ["git", *self.git_args(), *_SAFE, *args]


def github_auth(config: Config) -> GitHubAuth | None:
    """None when gh_config_dir is unset: GitHub features are off and nothing
    guesses ~/.config/gh."""
    s = config.settings
    if s.gh_config_dir is None:
        return None
    return GitHubAuth(str(s.gh_cli or "gh"), s.gh_config_dir)


# rulesets plan fix: GitHub's answer to `repos/<slug>/rules/branches/<b>` for
# a private repo on the free plan, which cannot have rulesets. Only its plan
# message counts: other 403s (a token without access) carry the same
# documentation URL.
PLAN_403_RE = re.compile(
    r"upgrade to github pro|make this repository public", re.IGNORECASE
)


def rules_plan_unavailable(code: int, out: str, err: str) -> bool:
    """True when a failed gh rulesets read is GitHub's plan 403 (no rulesets on
    this plan), from gh's stdout (the JSON body) or its stderr line. Only a
    bool leaves here: stderr can carry token fragments."""
    if code == 0:
        return False
    try:
        body = json.loads(out)
    except ValueError:
        body = None
    if (
        isinstance(body, dict)
        and str(body.get("status")) == "403"
        and PLAN_403_RE.search(str(body.get("message") or ""))
    ):
        return True
    return "(HTTP 403)" in err and PLAN_403_RE.search(err) is not None


# end rulesets plan fix


async def gh_json(
    auth: GitHubAuth,
    args: Sequence[str],
    timeout: float = 30.0,
    runner: Runner = run_cmd,
) -> Any:
    base = {k: os.environ[k] for k in GH_BASE_ENVS if k in os.environ}
    res = await runner([auth.gh, *args], auth.env(base), timeout)
    if res.timed_out:
        raise GitHubError(f"gh {args[0]} timed out after {timeout:g}s")
    if res.code != 0:
        # stderr is deliberately not echoed: it can carry token fragments and
        # reaches API clients.
        raise GitHubError(f"gh {' '.join(args[:2])} failed (exit {res.code})")
    try:
        return json.loads(res.out)
    except ValueError as exc:
        raise GitHubError("gh returned something that is not JSON") from exc


def run_git_authed(
    auth: GitHubAuth,
    repo: Path,
    args: list[str],
    *,
    timeout: float = REMOTE_GIT_TIMEOUT_SECONDS,
) -> str:
    """git in an existing repo with the GitHub helper (fetch, push: M4), still
    pinned to the repo's real .git like every other daemon git call. The
    daemon's own GH_* / GITHUB_* names are dropped from the inherited
    environment (_run_git does so whenever extra_env is set). Blocking, never
    on the event loop; raises worktrees.WorktreeError."""
    return _run_git(
        repo,
        args,
        timeout=timeout,
        config_args=auth.git_args(),
        extra_env=auth.env(),
    )
