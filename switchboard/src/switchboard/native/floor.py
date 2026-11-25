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
`default_branch`. Fix round 3: the push rules are enforced where git runs
them, by the pre-push hook (native/push_hook.py); this reader is the first
line: clear refusals for plain mistakes, merges, the repo's shared config,
and the visible ways to switch the hook off.

What the floor guarantees (fix round 5, the controller's ruling), exactly:
the hook stops plain and lexically-obscured pushes to the default branch,
force pushes, deletes and unscanned commits while it runs. A session that
executes code designed to evade it (a script file, an interpreter's own
code, a spelling no reader closes, e.g. an obfuscated `gh pr merge`) can
push or merge. Branch protection on the default branch (required reviews,
no force push, no deletion) is the wall, and the native lane is not safe to
switch on for a repo without it.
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
# 091 final fix I5: word-bounded where a plain read-only line says them:
# `merge` not in `merge-base`, `api` only as gh's subcommand (or GitHub's API
# host), `hub` only as a program word, `sync` only in `gh repo sync`
_PUBLISH_WORDS = re.compile(
    r"push|send-pack|merge(?!-base)|mutation|graphql|refs/"
    r"|(?<![\w.-])gh(?:\s+(?:-R|--repo)(?:=|\s+)\S+)?\s+[\"']?api(?![\w-])"
    r"|api\.github\.com"
    r"|(?:^|[;&|(\n`]|\$\()\s*(?:[\w./~-]*/)?hub(?=\s|$|[;&|)])"
    r"|(?<![\w-])repo\s+sync(?![\w-])",
    re.MULTILINE,
)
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
# 091 final fix I5: on a line the lexer cannot read, `git … config` and `git
# … remote <write>` adjacency, or a `config <section.key> <value>` write
_UNREADABLE_CONFIG = re.compile(
    r"(?<![\w.-])git(?:\s+(?:-[Cc]\s+\S+|--(?:git-dir|work-tree|namespace"
    r"|config-env)(?:=|\s+)\S+|-\S+))*\s+[\"']?(?:config(?![\w-])|remote\s+"
    r"(?:add|set-url|rename|remove|rm|set-head|set-branches)(?![\w-]))"
    r"|(?<![\w./-])config\s+(?:-\S+\s+)*[A-Za-z][\w-]*\.[^\s=]+\s+[^\s|;&>]"
)
# 091 final fix I5: gh's own `{owner}` / `{repo}` / `{branch}` placeholders
# (no comma: no brace expansion in bash or zsh), read as plain words
_GH_PLACEHOLDER = re.compile(r"\{(owner|repo|branch)\}")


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


def _config_read(args: list[str]) -> bool:
    """`git config <args>` only reads."""
    flags = [a.split("=", 1)[0] for a in args if a.startswith("-") and a != "-"]
    pos = [a for a in args if not a.startswith("-")]
    if pos[:1] in (["get"], ["list"]) or any(f in _CONFIG_READS for f in flags):
        return True
    return (
        len(pos) <= 1
        and not any(f in _CONFIG_WRITES or f in _CONFIG_SECTION for f in flags)
        and pos[:1] not in (["set"], ["unset"], ["edit"])
    )


# 091 final fix C1
_ENV_VALUED_CHARS = "uCPS"  # BSD and GNU env: the rest of the cluster is a value


def _env_option_drops(t: str, nxt: str) -> tuple[bool, int]:
    """(an `env` option that drops the hook's pin: `-i`, `-`,
    `--ignore-environment`, a short cluster with `i`, or an unset of a
    GIT_* variable; how many words it takes)."""
    if t == "-" or (
        t.startswith("--ignore-e")
        and "--ignore-environment".startswith(t.split("=", 1)[0])
    ):
        return True, 1
    if t in ("-u", "--unset"):
        return nxt.startswith("GIT_"), 2
    if t.startswith("--unset="):
        return t.split("=", 1)[1].startswith("GIT_"), 1
    if t in ("-C", "--chdir", "-P", "-S"):
        return False, 2
    if t.startswith("-") and not t.startswith("--"):
        for k, c in enumerate(t[1:], start=2):
            if c == "i":
                return True, 1
            if c in _ENV_VALUED_CHARS:
                value = t[k:] or nxt
                taken = 1 if t[k:] else 2
                return (c == "u" and value.startswith("GIT_")), taken
    return False, 1


def _unsets_git(seg: list[str]) -> bool:
    """The part's leading command (after assignments and wrappers, on its
    quote-removed words) drops the hook's pin: `unset GIT_*`, `env -u
    GIT_*`, `env -i` / `env -` / `env --ignore-environment` (C1), or
    `exec -c`. A word later in the part (`echo unset GIT_DIR`) is an
    argument, not a command (I5)."""
    from switchboard.runtimes.approval_kind import (
        _ASSIGNMENT,
        PAIR_WRAPPERS,
        WRAPPER_VALUED,
    )

    rest = list(seg)
    while True:
        while rest and _ASSIGNMENT.match(rest[0]):
            rest.pop(0)
        if not rest:
            return False
        name = pair_guard.program(rest.pop(0))
        if name == "unset":
            return any(a.startswith("GIT_") for a in rest)
        if name not in PAIR_WRAPPERS:
            return False
        valued = WRAPPER_VALUED.get(name, frozenset())
        while rest:
            t = rest[0]
            if t == "--":
                rest.pop(0)
                break
            if name == "env":
                if t.startswith("-"):
                    nxt = rest[1] if len(rest) > 1 else ""
                    drops, taken = _env_option_drops(t, nxt)
                    if drops:
                        return True
                    del rest[:taken]
                    continue
                if _ASSIGNMENT.match(t):
                    rest.pop(0)
                    continue
                break
            if (
                name == "exec"
                and t.startswith("-")
                and not t.startswith("--")
                and "c" in t[1:].split("a", 1)[0]
            ):
                return True
            if t in valued:
                del rest[:2]
                continue
            if t.startswith("-") and t != "-":
                rest.pop(0)
                continue
            break
        if name == "timeout" and rest:
            rest.pop(0)  # the duration
        if name == "nice" and rest and rest[0].lstrip("+-").isdigit():
            rest.pop(0)


_ENV_DROP_TEXT = re.compile(
    r"(?<![\w.-])env(?:\s+(?:-\S*|[A-Za-z_]\w*=\S*))*?\s+"
    r"(?:-|--ignore-e\S*|-(?!-)[A-Za-z0-9]*i\S*)(?=\s|$)"
    r"|(?<![\w.-])exec\s+-(?!-)[A-Za-z]*c"
)
# end 091 final fix C1


def _hook_off(segments: list[list[str]] | None, command: str) -> bool:
    """Fix rounds 3, 5: a visible way to switch the pre-push hook off, read
    on the lexed, quote-removed words: `--no-verify` on a push, a hooks
    path on a git part (a config read excepted), a GIT_CONFIG* variable set
    on a line with a git part, or any GIT_* variable unset. A line the lexer
    cannot read is judged on its text."""
    from switchboard.runtimes.approval_kind import unwrap

    if segments is None:
        return bool(
            _GIT_WORD.search(command)
            and (_HOOK_OFF.search(command) or _ENV_DROP_TEXT.search(command))
        )  # 091 final fix C1: or the environment dropped
    runs = [unwrap(seg) for seg in segments]
    has_git = any(
        r and _rtk(r[0])[:1] and pair_guard.program(_rtk(r[0])[0]) == "git"
        for r in runs
    )
    for seg, run in zip(segments, runs, strict=True):
        if _unsets_git(seg):
            return True
        if has_git and any(
            w.upper().startswith("GIT_CONFIG") and "=" in w for w in seg
        ):
            return True
        if (
            has_git
            and seg
            and pair_guard.program(seg[0]) in _SETS_ENV
            and any(w.upper().startswith("GIT_CONFIG") for w in seg[1:])
        ):
            return True
        words = _rtk(run[0]) if run else []
        if not words or pair_guard.program(words[0]) != "git":
            continue
        sub, args = _git_sub(words)
        if sub == "push" and any(
            a.startswith("--no-veri") and "--no-verify".startswith(a) for a in args
        ):
            return True
        # 091 final fix I5: a hooks path only in a `-c` / `--config-env` value
        # or a `git config` key, not in a commit message or a grep pattern
        if any("hookspath" in v.lower() for v in _config_values(words)):
            return True
        if (
            sub == "config"
            and not _config_read(args)
            and any("hookspath" in a.lower() for a in args)
        ):
            return True
    return False


# 091 final fix I5
def _config_values(words: list[str]) -> list[str]:
    """The `-c` / `--config-env` values among a git part's global options."""
    out: list[str] = []
    i = 1
    while i < len(words) and words[i].startswith("-"):
        w = words[i]
        if w in ("-c", "--config-env"):
            if i + 1 < len(words):
                out.append(words[i + 1])
            i += 2
            continue
        if w.startswith("--config-env="):
            out.append(w.split("=", 1)[1])
        elif w.startswith("-c") and len(w) > 2:
            out.append(w[2:])
        i += 2 if w in ("-C", "--git-dir", "--work-tree") else 1
    return out


# end 091 final fix I5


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
            # fix round 5: an unknown subcommand with -c / --config-env may be
            # an alias defined right there (the guard refuses it)
            inline = any(
                w in ("-c", "--config-env") or w.startswith(("--config-env=", "-c"))
                for w in words[1:i]
            )
            return "publish" if hidden or inline or _is_alias(cwd, sub) else "other"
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
    command = _GH_PLACEHOLDER.sub(r"\1", command)  # 091 final fix I5
    # fix round 4: the repo's shared config is the operator's
    from switchboard.runtimes.approval_kind import split_commands

    if _shared_config_write(
        split_commands(pair_guard.heredoc_messages(command)[0]),
        command,
        default_branch,
    ):
        return Verdict("deny", CONFIG)
    # fix rounds 3, 5: the hook switched off in plain sight (lexed words)
    if _hook_off(split_commands(pair_guard.heredoc_messages(command)[0]), command):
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


# 091 final fix C2
_CREATE_FLAGS = {
    "checkout": ("-b", "-B", "--orphan"),
    "switch": ("-c", "-C", "--create", "--force-create", "--orphan"),
    "worktree": ("-b", "-B"),
}


def created_branches(command: str) -> set[str]:
    """The branch names a readable line's git parts create (`checkout -b`,
    `switch -c`, `worktree add -b`, `branch <name>`): a push source among
    them may not resolve before the line runs, and the pre-push hook scans
    it when it does."""
    from switchboard.runtimes.approval_kind import split_commands, unwrap

    segments = split_commands(pair_guard.heredoc_messages(command)[0]) or []
    out: set[str] = set()
    for seg in segments:
        run = unwrap(seg)
        words = _rtk(run[0]) if run else []
        if not words or pair_guard.program(words[0]) != "git":
            continue
        sub, args = _git_sub(words)
        if sub == "branch":
            out.update(a for a in args if not a.startswith("-"))
            continue
        flags = _CREATE_FLAGS.get(sub, ())
        for i, a in enumerate(args):
            name, eq, value = a.partition("=")
            if name in flags:
                if eq:
                    out.add(value)
                elif i + 1 < len(args):
                    out.add(args[i + 1])
    return out


# end 091 final fix C2
