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

import re
import shlex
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
# fix round 2: the floor constrains publishes only. A line the guard cannot
# read is the floor's when it holds one of these (substring on purpose:
# `mergePullRequest` counts) or policy.publishes reads a publish in it.
_PUBLISH_WORDS = re.compile(r"push|send-pack|merge|mutation|hub|sync|api|graphql|refs/")
BODY_FILE = (
    "Write the text to a file with the Write tool and pass it with --body-file"
    " (for a commit: git commit -F)."
)
_GH_PUBLISH = frozenset({"create", "ready", "merge", "edit", "comment", "review"})
# fix round 3: a visible attempt to switch the pre-push hook off, on a line
# that runs git (native/push_hook.py is the wall; the reader its first line)
_GIT_WORD = re.compile(r"(?<![\w.-])git(?![\w-])")
_HOOK_OFF = re.compile(r"hookspath|GIT_CONFIG", re.IGNORECASE)
# fix round 4: the repo's .git/config is shared with every task (and pinned
# by the laptop config guard): a native session may read anything and write
# only what the guard ignores (fix 4b); every other write is the operator's
CONFIG = "native floor: this changes the repo's shared git config; ask the operator"
# fix 4b: exactly what the laptop config guard leaves out of its hash
# (core/worktrees.canonical_entries), for a branch that is not the default
_CONFIG_OWN = (".remote", ".merge")
_CONFIG_SCOPES = frozenset(
    {"--global", "--system", "--file", "-f", "--blob", "--worktree"}
)
_CONFIG_VALUED = frozenset(
    {"--file", "-f", "--blob", "--type", "-t", "--default", "--comment", "--value",
     "--url"}
)  # fmt: skip
_CONFIG_READS = frozenset(
    {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--get-color",
     "--get-colorbool", "-l", "--list"}
)  # fmt: skip
_CONFIG_WRITES = frozenset(
    {"--add", "--unset", "--unset-all", "--replace-all", "-e", "--edit"}
)
_CONFIG_SECTION = frozenset({"--rename-section", "--remove-section"})
_REMOTE_WRITES = frozenset(
    {"add", "set-url", "rename", "remove", "rm", "set-head", "set-branches"}
)
_UNREADABLE_CONFIG = re.compile(
    r"(?<![\w.-])config(?![\w-])|(?<![\w.-])remote\s+(?:add|set-url|rename|remove"
    r"|rm|set-head|set-branches)(?![\w-])"
)


def _git_sub(words: list[str]) -> tuple[str, list[str]]:
    """(the git subcommand, its arguments) of a `git ...` part."""
    i = 1
    while i < len(words) and words[i].startswith("-"):
        i += 2 if words[i] in ("-C", "-c", "--git-dir", "--work-tree") else 1
    return (words[i], words[i + 1 :]) if i < len(words) else ("", [])


def _guard_ignored(key: str, default_branch: str) -> bool:
    """`branch.<b>.remote` / `branch.<b>.merge` for `b` not the default."""
    low = key.lower()
    if not low.startswith("branch.") or not low.endswith(_CONFIG_OWN):
        return False
    name = key[len("branch.") : key.rfind(".")]
    return bool(name) and name != default_branch


def _config_write_refused(args: list[str], default_branch: str) -> bool:
    """`git config <args>` writes a key the config guard counts (anything
    but `_guard_ignored`), or writes another scope's file (--global, ...)."""
    flags: list[str] = []
    pos: list[str] = []
    i = 0
    while i < len(args):
        t = args[i]
        name = t.split("=", 1)[0]
        if t.startswith("-") and t != "-":
            flags.append(name)
            i += 2 if (name in _CONFIG_VALUED and "=" not in t) else 1
            continue
        pos.append(t)
        i += 1
    if pos[:1] in (["get"], ["list"]) or any(f in _CONFIG_READS for f in flags):
        return False
    if pos[:1] in (["rename-section"], ["remove-section"], ["edit"]) or any(
        f in _CONFIG_SECTION for f in flags
    ):
        return True
    if pos[:1] in (["set"], ["unset"]):
        write, key = True, (pos[1] if len(pos) > 1 else "")
    else:
        write = any(f in _CONFIG_WRITES for f in flags) or len(pos) >= 2
        key = pos[0] if pos else ""
    if not write:
        return False
    if any(f in _CONFIG_SCOPES for f in flags):
        return True
    return not _guard_ignored(key, default_branch)


def _shared_config_write(
    segments: list[list[str]] | None, command: str, default_branch: str
) -> bool:
    """A git part of the line writes the repo's shared config (or a remote);
    a line that cannot be read counts when it names one."""
    from switchboard.runtimes.approval_kind import unwrap

    if segments is None:
        return bool(_GIT_WORD.search(command) and _UNREADABLE_CONFIG.search(command))
    for seg in segments:
        run = unwrap(seg)
        words = _rtk(run[0]) if run else []
        if not words or pair_guard.program(words[0]) != "git":
            continue
        sub, args = _git_sub(words)
        if sub == "config" and _config_write_refused(args, default_branch):
            return True
        rest = [a for a in args if not a.startswith("-")]
        if sub == "remote" and rest[:1] and rest[0] in _REMOTE_WRITES:
            return True
    return False


_SETS_ENV = frozenset({"export", "declare", "typeset", "readonly", "unset"})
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


def _rtk(words: list[str]) -> list[str]:
    if words[:1] == ["rtk"]:
        return words[2:] if words[1:2] == ["proxy"] else words[1:]
    return words


def _plain_get(args: list[str]) -> bool:
    """`gh api <args>` is a plain GET read: no method but GET, no field or
    input, not graphql, no merge path."""
    allowed = dict.fromkeys(pair_guard.API_VALUED, pair_guard.VALUED) | dict.fromkeys(
        pair_guard.API_BOOL, pair_guard.BOOL
    )
    parsed = pair_guard.parse_options(args, allowed)
    if isinstance(parsed, str):
        return False
    pos, opts = parsed
    if len(pos) != 1:
        return False
    path = pos[0].lstrip("/").split("?", 1)[0].rstrip("/")
    if path == "graphql" or path.endswith(("/merge", "/merges")):
        return False
    for name, value in opts:
        if name in ("-X", "--method") and (value or "").upper() != "GET":
            return False
        if name in pair_guard.API_FIELDS or name == "--input":
            return False
    return True


def _is_alias(cwd: Path, sub: str) -> bool:
    """`git <sub>` is a git alias at `cwd` (one written in an earlier call
    too). Where git cannot even read the config, it cannot run the alias."""
    code, _ = _git(cwd, "config", "--get", f"alias.{sub}")
    return code == 0


def _role(words: list[str], hidden: bool, cwd: Path) -> str:
    """One part of a readable line: `publish` (the floor reads it), `context`
    (a cd the guard follows) or `other` (not the floor's). `hidden`: the raw
    line holds a publishing word, so a part that may hide one counts."""
    if not words:
        return "other"
    name = pair_guard.program(words[0])
    if name in ("cd", "pushd", "popd"):
        return "context"
    if name == "hub":
        return "publish"
    if name == "git":
        i = 1
        while i < len(words) and words[i].startswith("-"):
            i += 2 if words[i] in ("-C", "-c", "--git-dir", "--work-tree") else 1
        sub = words[i] if i < len(words) else ""
        if sub in ("push", "send-pack"):
            return "publish"
        if sub and sub not in pair_guard.GIT_SUBCOMMANDS:  # an alias may push
            return "publish" if hidden or _is_alias(cwd, sub) else "other"
        return "other"
    if name == "gh":
        args = words[1:]
        while args[:1] in (["-R"], ["--repo"]):
            args = args[2:]
        if args[:1] == ["pr"] and args[1:2] and args[1] in _GH_PUBLISH:
            return "publish"
        if args[:2] in (["repo", "sync"], ["issue", "comment"]):  # fix round 3
            return "publish"
        if args[:1] == ["api"]:
            return "other" if _plain_get(args[1:]) else "publish"
        return "other"
    if not hidden:
        return "other"
    if name in ("alias", "function"):
        return "publish"
    if name in _SETS_ENV and any(
        w.startswith(("GIT_", "GH_", "GITHUB_")) for w in words[1:]
    ):
        return "publish"
    if name in pair_guard.INTERPRETERS or (
        name not in pair_guard.TEXT_PROGRAMS and pair_guard.names_git(words[1:])
    ):
        return "publish"
    return "other"


def _refused(reason: str, command: str) -> Verdict:
    """A deny; a line with a here-document says how to pass the text."""
    if "<<" in command and not reason.endswith(BODY_FILE):
        reason = f"{reason.rstrip('.')}. {BODY_FILE}"
    return Verdict("deny", reason)


def _publish_line(command: str, ctx: PairContext) -> tuple[str | None, Verdict | None]:
    """(the line the guard should read: only its publishing parts and the
    cd parts around them, or None when nothing in it publishes; or a
    verdict already)."""
    from switchboard.runtimes.approval_kind import split_commands, unwrap
    from switchboard.runtimes.policy import publishes

    hidden = bool(_PUBLISH_WORDS.search(command))
    text, holes, _ = pair_guard.heredoc_messages(command)
    segments = split_commands(text)
    if segments is None:  # unreadable: the floor's only when it may publish
        if hidden or publishes(command, ctx.cwd):
            got = pair_guard.check_command(command, ctx)
            reason = _reason(got.reason) if got.verdict == "deny" else UNREADABLE
            return None, _refused(reason, command)
        return None, Verdict("not_publish")
    runs = [unwrap(seg) for seg in segments]
    # fix round 3: `--no-verify` skips the pre-push hook
    for run in runs:
        words = _rtk(run[0]) if run else []
        if words[:1] == ["git"] and "push" in words and "--no-verify" in words:
            return None, Verdict("deny", UNREADABLE)
    roles = [
        "publish"
        if run is None and hidden
        else _role(_rtk(run[0]) if run else [], hidden, ctx.cwd)
        for run in runs
    ]
    if "publish" not in roles:
        return None, Verdict("not_publish")
    if holes:  # the guard's own message check, on the whole line
        placed = sum(
            pair_guard.holes_placed(_rtk(run[0]) if run else []) for run in runs
        )
        if placed != holes or placed != sum(
            seg.count(pair_guard.HOLE) for seg in segments
        ):
            got = pair_guard.check_command(command, ctx)
            reason = _reason(got.reason) if got.verdict == "deny" else UNREADABLE
            return None, _refused(reason, command)
    kept = [
        shlex.join(seg)
        for seg, role in zip(segments, roles, strict=True)
        if role != "other"
    ]
    return " && ".join(kept), None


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
    # fix round 4: the repo's shared config is the operator's
    from switchboard.runtimes.approval_kind import split_commands

    if _shared_config_write(
        split_commands(pair_guard.heredoc_messages(command)[0]),
        command,
        default_branch,
    ):
        return Verdict("deny", CONFIG)
    # fix round 3: the hook switched off in plain sight
    if _GIT_WORD.search(command) and _HOOK_OFF.search(command):
        return Verdict("deny", UNREADABLE)
    # fix round 2: the guard reads only the parts that publish
    line, decided = _publish_line(command, ctx)
    if decided is not None:
        return decided
    assert line is not None
    got = pair_guard.check_command(line, ctx)
    if got.verdict == "deny":
        return _refused(_reason(got.reason), command)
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
    return Verdict("not_publish")
