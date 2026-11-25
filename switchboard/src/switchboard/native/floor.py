"""The thin floor of a native session's own publishes (091 Task 3; spec
2026-11-25-091 §5.4): no force push, no push to the repo's default branch,
no merge, and (RunManager.native_push_scan) no secret in a push.

`check` is a pure function of the line, the cwd's current branch (read only
for a push that names no destination) and `default_branch`. It reads the
line as a shell would split it: on `&&`, `||`, `;`, `|` and newlines outside
quotes, each segment `shlex.split`, leading `VAR=value` words and a leading
`rtk proxy` or `command` dropped. What it cannot read and still publishes
(`policy.publishes`) is refused: the session is told to write it plainly.
"""

import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

FORCE = "native floor: no force push"
DEFAULT = "native floor: no push to the default branch ({branch})"
MERGE = "native floor: merging is the operator's"
UNREADABLE = (
    "native floor: this publish line cannot be read; write it as plain git push"
    " or gh commands"
)
SECRET = "native floor: the push carries what looks like a secret: {finding}"


@dataclass(frozen=True)
class Verdict:
    verdict: Literal["allow", "deny", "not_publish"]
    reason: str = ""


_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# a redirection word: `2>&1`, `>out`, `>>log`, `<in`, `&>x`; a bare operator
# (`>`, `2>`) takes the next word as its target
_REDIRECT = re.compile(r"^(?:\d*(?:>>?|<|>&|<&)|&>>?)(.*)$")
# git's global options that take a value as the next word
_GIT_VALUED = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace"})
# `git push` options that take a value as the next word
_PUSH_VALUED = frozenset({"-o", "--push-option", "--repo", "--receive-pack", "--exec"})
_FORCE_LONG = ("--force", "--mirror", "--delete")
_PR_VERBS = frozenset({"create", "ready", "edit", "comment", "review", "merge"})
# `gh api` options that take a value as the next word
_API_VALUED = frozenset(
    {"-X", "--method", "-H", "--header", "-f", "--raw-field", "-F", "--field",
     "--input", "-q", "--jq", "-t", "--template", "--hostname", "--cache",
     "-p", "--preview"}
)  # fmt: skip


def split_segments(command: str) -> list[str]:
    """`command` cut on `&&`, `||`, `;`, `|` and newlines outside quotes
    (a backslash escapes the next character outside single quotes)."""
    out: list[str] = []
    cur: list[str] = []
    quote: str | None = None
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if quote == "'":
            cur.append(ch)
            if ch == "'":
                quote = None
        elif ch == "\\" and i + 1 < n:
            cur.append(command[i : i + 2])
            i += 1
        elif quote == '"':
            cur.append(ch)
            if ch == '"':
                quote = None
        elif ch in "'\"":
            quote = ch
            cur.append(ch)
        elif command.startswith(("&&", "||"), i):
            out.append("".join(cur))
            cur = []
            i += 1
        elif ch in ";|\n" and not (ch == "|" and cur and cur[-1] == ">"):
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    out.append("".join(cur))
    return [s for s in (x.strip() for x in out) if s]


def _words(segment: str) -> list[str] | None:
    """The segment's words without leading assignments, `rtk proxy` /
    `command`, or redirections; None when it cannot be split."""
    try:
        words = shlex.split(segment)
    except ValueError:
        return None
    while words and _ASSIGN.match(words[0]):
        words = words[1:]
    while words:
        if words[:2] == ["rtk", "proxy"]:
            words = words[2:]
        elif words[0] == "command":
            words = words[1:]
        else:
            break
    kept: list[str] = []
    skip = False
    for w in words:
        if skip:
            skip = False
            continue
        m = _REDIRECT.match(w)
        if m:
            skip = m.group(1) == ""
            continue
        kept.append(w)
    return kept


def _git_sub(words: list[str]) -> tuple[str, list[str], str | None]:
    """(git subcommand, its arguments, the `-C` directory or None)."""
    i, cdir = 1, None
    while i < len(words) and words[i].startswith("-"):
        if words[i] in _GIT_VALUED:
            if words[i] == "-C" and i + 1 < len(words):
                cdir = words[i + 1]
            i += 2
            continue
        i += 1
    if i >= len(words):
        return "", [], cdir
    return words[i], words[i + 1 :], cdir


def _is_git(word: str) -> bool:
    return word == "git" or word.endswith("/git")


def _is_gh(word: str) -> bool:
    return word == "gh" or word.endswith("/gh")


def current_branch(cwd: Path) -> str:
    """The checked-out branch at `cwd` ("" when detached or unreadable)."""
    try:
        got = subprocess.run(
            ["git", "-C", str(cwd), "branch", "--show-current"],
            capture_output=True, text=True, timeout=10,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return ""
    return got.stdout.strip() if got.returncode == 0 else ""


def _branch_name(ref: str) -> str:
    return ref.removeprefix("refs/heads/")


def _push_verdict(args: list[str], cwd: Path, default_branch: str) -> Verdict:
    positional: list[str] = []
    i = 0
    while i < len(args):
        a = args[i]
        if a in _PUSH_VALUED:
            i += 2
            continue
        if a == "--":
            positional.extend(args[i + 1 :])
            break
        if a.startswith("--"):
            if a.startswith(_FORCE_LONG):
                return Verdict("deny", FORCE)
            if a in ("--all", "--branches"):
                return Verdict("deny", DEFAULT.format(branch=default_branch))
        elif a.startswith("-") and len(a) > 1:
            if "f" in a[1:] or "d" in a[1:]:
                return Verdict("deny", FORCE)
        else:
            positional.append(a)
        i += 1
    refspecs = positional[1:]
    current: str | None = None

    def branch() -> str:
        nonlocal current
        if current is None:
            current = current_branch(cwd)
        return current

    for spec in refspecs:
        if spec.startswith(("+", ":")):
            return Verdict("deny", FORCE)
    for spec in refspecs:
        dst = spec.split(":", 1)[1] if ":" in spec else spec
        if dst in ("HEAD", "@"):
            dst = branch()
        if _branch_name(dst) == default_branch:
            return Verdict("deny", DEFAULT.format(branch=default_branch))
    if not refspecs and branch() == default_branch:
        return Verdict("deny", DEFAULT.format(branch=default_branch))
    return Verdict("allow")


def _api_path(args: list[str]) -> str:
    i = 0
    while i < len(args):
        a = args[i]
        if a in _API_VALUED:
            i += 2
            continue
        if not a.startswith("-"):
            return a.split("?", 1)[0].rstrip("/")
        i += 1
    return ""


def _segment(words: list[str], cwd: Path, default_branch: str) -> Verdict | None:
    """The floor's verdict on one segment it recognises, or None."""
    if not words:
        return None
    if _is_git(words[0]):
        sub, args, cdir = _git_sub(words)
        if sub != "push":
            return None
        if any("$" in w or "`" in w for w in words):
            return Verdict("deny", UNREADABLE)
        where = cwd / cdir if cdir else cwd
        return _push_verdict(args, where, default_branch)
    if _is_gh(words[0]) and len(words) >= 2:
        pr_verb = words[1] == "pr" and len(words) >= 3 and words[2] in _PR_VERBS
        if not pr_verb and words[1] != "api":
            return None
        if any("$" in w or "`" in w for w in words):
            return Verdict("deny", UNREADABLE)
        if pr_verb:
            return Verdict("deny", MERGE) if words[2] == "merge" else Verdict("allow")
        path = _api_path(words[2:])
        if path.endswith(("/merge", "/merges")):
            return Verdict("deny", MERGE)
        return None  # any other gh api line: policy.publishes decides
    return None


def check(command: str, cwd: Path, *, default_branch: str) -> Verdict:
    """The floor's verdict on a native session's Bash line: `deny` with the
    rule, `allow` (it publishes, plainly and within the floor), or
    `not_publish` (the policy goes on as it would have)."""
    from switchboard.runtimes.policy import publishes

    if not isinstance(command, str):
        return Verdict("not_publish")
    recognised = False
    for seg in split_segments(command):
        words = _words(seg)
        got = None if words is None else _segment(words, cwd, default_branch)
        if got is None:
            # a segment the floor cannot read that still publishes
            if publishes(seg, cwd):
                return Verdict("deny", UNREADABLE)
            continue
        if got.verdict == "deny":
            return got
        recognised = True
    if recognised:
        return Verdict("allow")
    if publishes(command, cwd):
        return Verdict("deny", UNREADABLE)
    return Verdict("not_publish")


def pushes(command: str) -> bool:
    """`command` has a plain `git push` segment."""
    return bool(push_sources(command))


def push_sources(command: str) -> list[str]:
    """What each plain `git push` segment of `command` would send: the
    source of each refspec (`+` and the destination dropped), else `HEAD`.
    Empty when the line has no plain push."""
    out: list[str] = []
    if not isinstance(command, str):
        return out
    for seg in split_segments(command):
        words = _words(seg)
        if not words or not _is_git(words[0]):
            continue
        sub, args, _ = _git_sub(words)
        if sub != "push":
            continue
        positional: list[str] = []
        i = 0
        while i < len(args):
            if args[i] in _PUSH_VALUED:
                i += 2
                continue
            if not args[i].startswith("-"):
                positional.append(args[i])
            i += 1
        srcs = [s.lstrip("+").split(":", 1)[0] for s in positional[1:]]
        srcs = [s for s in srcs if s] or ["HEAD"]
        out.extend(srcs)
    return list(dict.fromkeys(out))
