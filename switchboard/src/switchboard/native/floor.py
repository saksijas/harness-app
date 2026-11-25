"""The thin floor of a native session's own publishes (091 Task 3; spec
2026-11-25-091 §5.4): no force push, no push to the repo's default branch,
no merge, and (RunManager.native_push_scan) no secret in a push.

Fix round 1: the line is read by the Pair author's guard
(`runtimes/pair_guard.check_command`, Core's own lexer and its allowlists)
in its native mode (`PairContext.native`): anything it cannot read is
refused, never guessed. The guard returns each push it read; the floor then
reads, for a push that names no destination (`HEAD`, or no refspec at all),
the current branch, and for a push with no refspec the push config
(`remote.*.push`, `remote.*.mirror`, `push.default`), so a config written in
an earlier call cannot shape it.

`check` is a function of the line, the cwd's branch and push config, and
`default_branch`. What no command reader can see (a script file, an
interpreter's own code, a program the session wrote) is out of reach here,
as it is for the Pair guard; branch protection on the default branch is the
wall behind the floor.
"""

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from switchboard.runtimes import pair_guard
from switchboard.runtimes.pair_context import NativeRules, PairContext

FORCE = "native floor: no force push"
DEFAULT = (
    pair_guard.NATIVE_DEFAULT
)  # "native floor: no push to the default branch ({branch})"
MERGE = pair_guard.NATIVE_MERGE  # "native floor: merging is the operator's"
UNREADABLE = (
    "native floor: this publish line cannot be read; write it as plain git push"
    " or gh commands"
)
SECRET = "native floor: the push carries what looks like a secret: {finding}"
NAME_THE_BRANCH = (
    "native floor: a push without a refspec is refused here ({why}); name the"
    " branch: git push origin <branch>"
)
_PREFIX = "native floor: "
_PUSH_DEFAULTS = ("", "simple", "current")


@dataclass(frozen=True)
class NativePush:
    """One allowed push: where it runs, what it sends (HEAD or a branch,
    as the guard read them) and the branches it updates."""

    cwd: Path
    sources: tuple[str, ...]
    branches: tuple[str, ...]


@dataclass(frozen=True)
class Verdict:
    verdict: Literal["allow", "deny", "not_publish"]
    reason: str = ""
    pushes: tuple[NativePush, ...] = ()


def _git(cwd: Path, *args: str) -> tuple[int, str]:
    try:
        got = subprocess.run(
            ["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError):
        return 1, ""
    return got.returncode, got.stdout.strip()


def current_branch(cwd: Path) -> str:
    """The checked-out branch at `cwd` ("" when detached or unreadable)."""
    code, out = _git(cwd, "branch", "--show-current")
    return out if code == 0 else ""


def _push_config_problem(cwd: Path) -> str | None:
    """Why a push with no refspec at `cwd` would not just push the current
    branch to its own name, or None."""
    code, out = _git(cwd, "config", "--get-regexp", r"^remote\..*\.(push|mirror)$")
    if code not in (0, 1):
        return "the push config cannot be read"
    if out:
        return f"push config is set: {out.splitlines()[0].split()[0]}"
    code, out = _git(cwd, "config", "--get", "push.default")
    if code not in (0, 1):
        return "the push config cannot be read"
    if out.lower() not in _PUSH_DEFAULTS:
        return f"push.default is {out}"
    return None


def _reason(guard_reason: str) -> str:
    if guard_reason.startswith(_PREFIX):
        return guard_reason
    text = guard_reason.removeprefix("Pair guard: ")
    return _PREFIX + text.replace("Pair agents", "this session")


def check(command: str, cwd: Path, *, default_branch: str) -> Verdict:
    """The floor's verdict on a native session's Bash line: `deny` with the
    rule, `allow` (it publishes, plainly and within the floor; `pushes` are
    the pushes it holds), or `not_publish` (the policy goes on as it would
    have). An unknown `default_branch` refuses every publish."""
    from switchboard.runtimes.policy import publishes

    if not isinstance(command, str):
        return Verdict("not_publish")
    if not default_branch:
        return (
            Verdict("deny", UNREADABLE)
            if publishes(command, cwd)
            else (Verdict("not_publish"))
        )
    ctx = PairContext(
        "", "", default_branch, None, cwd, (), native=NativeRules(default_branch)
    )
    got = pair_guard.check_command(command, ctx)
    if got.verdict == "deny":
        return Verdict("deny", _reason(got.reason))
    if got.verdict == "allow" and (got.push or got.publishes):
        pushes: list[NativePush] = []
        for p in got.pushes:
            branches: list[str] = []
            for dst in p.dests:
                if dst != "HEAD":
                    branches.append(dst)
                    continue
                branch = current_branch(p.cwd)
                if not branch:
                    return Verdict(
                        "deny", NAME_THE_BRANCH.format(why="HEAD is not on a branch")
                    )
                if branch == default_branch:
                    return Verdict("deny", DEFAULT.format(branch=default_branch))
                branches.append(branch)
            if p.bare and (why := _push_config_problem(p.cwd)):
                return Verdict("deny", NAME_THE_BRANCH.format(why=why))
            pushes.append(NativePush(p.cwd, p.sources, tuple(branches)))
        return Verdict("allow", pushes=tuple(pushes))
    if publishes(command, cwd):
        return Verdict("deny", UNREADABLE)
    return Verdict("not_publish")
