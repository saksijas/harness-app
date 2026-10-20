"""What a permission request needs, in Core's own words (approval cards).

`classify(tool, input, cwd)` returns one kind, `LABELS[kind]` is what the
operator reads on the card: never the agent's text, never a model's. It is
deterministic and errs upward: a chained command counts as its most
dangerous part (`RANK`), and anything it cannot read for sure (an unknown
program, an expansion, a subshell, a quoting it cannot parse) is "runs a
command".

Order, least to most dangerous: read < edit < run < command < network <
outside. "read" is the only kind a grant may cover more narrowly than all
of Bash (policy.request_kinds: `bash_read`), so it is the strict one: every
part of the chain must be a known read-only program with read-only
options, no redirection that writes, no expansion, and every path inside
the worktree.
"""

import os
import re
from pathlib import Path, PurePosixPath
from typing import Any

from switchboard.runtimes import connectors as connector_rules  # Connectors T5

KINDS = ("read", "edit", "run", "command", "network", "outside")
RANK = {k: i for i, k in enumerate(KINDS)}
LABELS = {
    "read": "reads code",
    "edit": "edits files in its workspace",
    "run": "runs code (tests, builds)",
    "network": "network",
    "outside": "outside its workspace",
    "command": "runs a command",
}
# Connectors Task 5: a tool of a subscription connector (only its writes are
# ever asked). Never a command's kind, so not ranked; no grant covers it.
KINDS = (*KINDS, connector_rules.CONNECTOR_WRITE)
LABELS[connector_rules.CONNECTOR_WRITE] = connector_rules.CONNECTOR_WRITE_LABEL
# end Connectors Task 5

READ_TOOLS = frozenset({"Read", "Glob", "Grep", "LS", "NotebookRead", "TodoWrite"})
EDIT_TOOLS = frozenset({"Edit", "MultiEdit", "Write", "NotebookEdit"})
WEB_TOOLS = frozenset({"WebFetch", "WebSearch"})
SHELL_TOOLS = frozenset({"BashOutput", "KillShell", "KillBash"})
PATH_KEYS = ("file_path", "notebook_path", "path")
PROTECTED = frozenset({".git", ".claude", ".codex", ".agents"})
NULL_FILES = frozenset({"/dev/null", "/dev/stdin", "/dev/stdout", "/dev/stderr"})

# --- programs ------------------------------------------------------------------

READ_PROGRAMS = frozenset(
    {
        *("cat", "head", "tail", "wc", "ls", "grep", "egrep", "fgrep", "rg"),
        *("find", "fd", "tree", "file", "stat", "sort", "uniq", "cut", "nl"),
        *("diff", "cmp", "du", "basename", "dirname", "realpath", "readlink"),
        *("pwd", "echo", "printf", "true", "false", "which", "type", "jq"),
        *("column", "cd", "test", "[", "date", "whoami", "tr", "comm", "bat"),
        *("md5sum", "sha256sum", "shasum", "od", "hexdump", "strings"),
    }
)
EDIT_PROGRAMS = frozenset(
    {
        *("rm", "rmdir", "mv", "cp", "mkdir", "touch", "chmod", "ln", "tee"),
        *("truncate", "patch", "unlink", "install", "chown", "mktemp"),
    }
)
RUN_PROGRAMS = frozenset(
    {
        *("python", "python3", "pytest", "py.test", "node", "deno", "bun"),
        *("make", "cmake", "ninja", "ruff", "mypy", "pyright", "tsc", "eslint"),
        *("prettier", "black", "isort", "vitest", "jest", "playwright", "tox"),
        *("nox", "java", "javac", "gradle", "mvn", "dotnet", "swift", "rustc"),
        *("gcc", "clang", "cc", "go", "cargo", "npm", "pnpm", "yarn", "uv"),
        *("pip", "pip3", "poetry", "pipenv", "bash", "sh", "zsh", "ruby"),
        *("perl", "php", "sleep", "uvx", "hatch", "pre-commit", "coverage"),
    }
)
NETWORK_PROGRAMS = frozenset(
    {
        *("curl", "wget", "ssh", "scp", "sftp", "rsync", "nc", "ncat"),
        *("telnet", "ftp", "gh", "brew", "apt", "apt-get", "dig", "nslookup"),
        *("ping", "host", "http", "https", "npx", "pipx", "aws", "gcloud"),
        *("kubectl", "az", "socat"),
    }
)
OUTSIDE_PROGRAMS = frozenset(
    {
        *("sudo", "su", "doas", "open", "osascript", "launchctl", "systemctl"),
        *("docker", "podman", "kill", "pkill", "killall", "crontab", "chroot"),
        *("defaults", "security", "xdg-open", "mount", "umount", "shutdown"),
    }
)
UNSURE_PROGRAMS = frozenset(
    {"eval", "exec", "source", ".", "xargs", "awk", "gawk", "sed", "perl -e"}
)
# Wrappers whose rest is the command that runs; the wrapper itself runs it.
WRAPPERS = frozenset({"env", "timeout", "nice", "nohup", "time", "command", "stdbuf"})
SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "fish"})

# Sub-commands: for these programs the second word decides.
NETWORK_SUBCOMMANDS = {
    "git": {"fetch", "pull", "push", "clone", "ls-remote", "submodule", "remote"},
    "npm": {"install", "i", "ci", "add", "update", "upgrade", "publish", "exec"},
    "pnpm": {"install", "i", "add", "update", "dlx", "publish"},
    "yarn": {"install", "add", "upgrade", "dlx", "publish"},
    "pip": {"install", "download"},
    "pip3": {"install", "download"},
    "uv": {"add", "sync", "lock", "pip", "tool", "publish"},
    "poetry": {"install", "add", "update", "lock", "publish"},
    "cargo": {"install", "fetch", "add", "update", "publish"},
    "go": {"get", "install", "mod"},
}
GIT_READ = frozenset(
    {
        *("status", "diff", "log", "show", "blame", "ls-files", "ls-tree"),
        *("rev-parse", "describe", "shortlog", "merge-base", "cat-file"),
        *("rev-list", "name-rev", "for-each-ref", "show-ref", "reflog"),
        *("whatchanged", "count-objects", "grep", "branch", "tag", "stash"),
        *("worktree", "config"),
    }
)
GIT_EDIT = frozenset(
    {
        *("add", "commit", "checkout", "switch", "restore", "reset", "rm"),
        *("mv", "merge", "rebase", "cherry-pick", "revert", "apply", "am"),
        *("init", "clean", "gc", "prune", "notes", "mergetool", "bisect"),
    }
)
GIT_OPTIONS_WITH_VALUE = frozenset({"-C", "--git-dir", "--work-tree"})
GIT_PLAIN_OPTIONS = frozenset({"--no-pager", "-P", "--no-optional-locks"})
# Options that turn a read program into something else.
WRITE_OPTIONS = {
    "sort": ("-o", "--output"),
    "tree": ("-o",),
    "file": ("-C", "--compile"),
    "*": ("--output",),
}
RUN_OPTIONS = {
    "find": ("-exec", "-execdir", "-ok", "-okdir"),
    "fd": ("-x", "--exec", "-X", "--exec-batch"),
    "rg": ("--pre", "--pre-glob", "-z", "--search-zip"),
    "git": ("--ext-diff", "--textconv", "-O", "--open-files-in-pager"),
}
DELETE_OPTIONS = {
    "find": ("-delete", "-fprint", "-fprint0", "-fprintf", "-fls"),
}
_SED_READ = re.compile(r"^(?:\d+|\$)?(?:,(?:\d+|\$))?p$|^/[^/]*/p$")
_URL = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_GLOB = set("*?[")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def worst(*kinds: str) -> str:
    return max(kinds, key=lambda k: RANK[k]) if kinds else "read"


# --- the lexer -----------------------------------------------------------------


class _Unsure(Exception):
    """Something the classifier will not guess about: "runs a command"."""


class _Word:
    __slots__ = ("braced", "glob", "quoted", "text")

    def __init__(self) -> None:
        self.text = ""
        self.glob = False  # an unquoted glob character
        self.quoted = False
        self.braced = False  # an unquoted `{`


_CONTROL_OPS = ("&&", "||", ";;", "|&", ";", "|", "&", "\n")
_REDIR_OP = re.compile(r"&>>|&>|>>|>\||>&|<&|<>|<<<|<<|>|<")


def _lex(command: str) -> list[tuple[str, Any]]:
    """Tokens: ("word", _Word), ("op", "&&"...), ("redir", ">>"...).
    Raises _Unsure on any expansion, subshell, here-document, brace
    expansion or unclosed quote."""
    out: list[tuple[str, Any]] = []
    i, n = 0, len(command)
    word: _Word | None = None

    def end_word() -> None:
        nonlocal word
        if word is not None:
            if "{" in word.text and word.text != "{}" and word.braced:
                raise _Unsure("brace expansion")
            out.append(("word", word))
            word = None

    while i < n:
        ch = command[i]
        if ch in " \t":
            end_word()
            i += 1
            continue
        if ch == "#" and word is None:
            while i < n and command[i] != "\n":  # a comment
                i += 1
            continue
        if ch in "<>" or command.startswith("&>", i):
            if word is not None and word.text.isdigit() and not word.quoted:
                word = None  # the fd number of `2>`
            else:
                end_word()
            m = _REDIR_OP.match(command, i)
            assert m is not None
            op = m.group(0)
            if op in ("<<", "<<<") or command.startswith("(", m.end()):
                raise _Unsure("here-document or process substitution")
            out.append(("redir", op))
            i = m.end()
            continue
        op = next((o for o in _CONTROL_OPS if command.startswith(o, i)), None)
        if op is not None:
            end_word()
            out.append(("op", op))
            i += len(op)
            continue
        if ch in "`$()":
            raise _Unsure("expansion or subshell")
        if word is None:
            word = _Word()
        if ch == "'":
            j = command.find("'", i + 1)
            if j == -1:
                raise _Unsure("unclosed quote")
            word.text += command[i + 1 : j]
            word.quoted = True
            i = j + 1
            continue
        if ch == '"':
            j = i + 1
            buf = ""
            while j < n and command[j] != '"':
                if command[j] in "$`":
                    raise _Unsure("expansion in double quotes")
                if command[j] == "\\" and j + 1 < n:
                    j += 1
                buf += command[j]
                j += 1
            if j >= n:
                raise _Unsure("unclosed quote")
            word.text += buf
            word.quoted = True
            i = j + 1
            continue
        if ch == "\\":
            if i + 1 >= n:
                raise _Unsure("trailing backslash")
            word.text += command[i + 1]
            i += 2
            continue
        if ch in _GLOB:
            word.glob = True
        if ch == "{":
            word.braced = True
        word.text += ch
        i += 1
    end_word()
    return out


def _segments(tokens: list[tuple[str, Any]]) -> list[list[tuple[str, Any]]]:
    segs: list[list[tuple[str, Any]]] = [[]]
    for kind, value in tokens:
        if kind == "op":
            segs.append([])
        else:
            segs[-1].append((kind, value))
    return [s for s in segs if s]


# --- paths -----------------------------------------------------------------------


class _Where:
    """Lexical paths against the worktree (or a stand-in root when unknown).
    `cd` moves the base for the rest of the chain."""

    def __init__(self, cwd: Path | None) -> None:
        self.root = PurePosixPath(os.path.normpath(str(cwd))) if cwd else None
        self.virtual = PurePosixPath("/__worktree__")
        self.base = self.root or self.virtual

    def resolve(self, raw: str) -> PurePosixPath | None:
        """The lexical target, or None when it leaves the worktree."""
        if raw.startswith("~"):
            return None
        if raw in NULL_FILES:
            return PurePosixPath(raw)
        p = PurePosixPath(raw)
        if p.is_absolute() and self.root is None:
            return None
        target = PurePosixPath(os.path.normpath(str(self.base / p)))
        top = self.root or self.virtual
        if target != top and not target.is_relative_to(top):
            return None
        if self.root is not None:
            # a symlink inside the worktree that points out of it is outside
            try:
                real = Path(os.path.realpath(target))
                if not real.is_relative_to(os.path.realpath(self.root)):
                    return None
            except (OSError, ValueError):
                return None
        return target

    def inside(self, raw: str) -> bool:
        return self.resolve(raw) is not None

    def protected(self, raw: str) -> bool:
        target = self.resolve(raw)
        if target is None or str(target) in NULL_FILES:
            return False
        top = self.root or self.virtual
        parts = target.relative_to(top).parts if target != top else ()
        return bool(PROTECTED & {x.casefold() for x in parts})


def _option_value(token: str) -> str | None:
    """The path-like value inside an option token (`--file=/x`, `-f/x`)."""
    if token.startswith("--") and "=" in token:
        return token.split("=", 1)[1]
    if token.startswith("-") and not token.startswith("--") and len(token) > 2:
        rest = token[2:]
        if rest.startswith(("/", "~", "..")):
            return rest
    return None


# --- one segment ---------------------------------------------------------------


def _program(word: str) -> str:
    return PurePosixPath(word).name if "/" in word else word


def _segment(seg: list[tuple[str, Any]], where: _Where) -> str:
    words: list[_Word] = []
    kinds: list[str] = []
    expect_target: str | None = None
    for kind, value in seg:
        if kind == "redir":
            expect_target = value
            continue
        if expect_target is not None:
            target = value.text
            if expect_target in (">&", "<&") and (target.isdigit() or target == "-"):
                pass
            elif expect_target.startswith("<"):
                kinds.append("read" if where.inside(target) else "outside")
            elif target in NULL_FILES:
                pass
            elif not where.inside(target) or where.protected(target):
                kinds.append("outside")
            else:
                kinds.append("edit")
            expect_target = None
            continue
        words.append(value)
    if expect_target is not None:
        raise _Unsure("a redirection without a target")
    if not words:
        return worst(*kinds) if kinds else "command"
    return worst(_command(words, where), *kinds)


def _command(words: list[_Word], where: _Where) -> str:
    """The kind of one simple command (its words, redirections removed)."""
    floor = "read"
    while words and _ASSIGNMENT.match(words[0].text):
        floor = worst(floor, "run")  # an env var can change what anything does
        words = words[1:]
    if not words:
        return floor
    name = _program(words[0].text)
    args = words[1:]
    if words[0].glob or not name:
        raise _Unsure("a program name with a glob")
    texts = [w.text for w in args]
    url = any(_URL.match(t) for t in texts)
    # paths: every argument and option value
    path_kind = "read"
    for w in args:
        t = w.text
        value = _option_value(t) if t.startswith("-") else t
        if value is None or value == "":
            continue
        if w.glob and any(
            part.startswith(".") and _GLOB & set(part) for part in value.split("/")
        ):
            raise _Unsure("a glob that can match ..")
        if not where.inside(value):
            path_kind = "outside"
    base = floor
    if url:
        base = worst(base, "network")
    if name in WRAPPERS:
        rest = list(args)
        while rest and (rest[0].text.startswith("-") or _ASSIGNMENT.match(rest[0].text)
                        or rest[0].text.replace(".", "").isdigit()):  # fmt: skip
            rest = rest[1:]
        inner = _command(rest, where) if rest else "read"
        return worst(base, path_kind, inner, "run" if name != "time" else "read")
    if name in OUTSIDE_PROGRAMS:
        return "outside"
    if name in NETWORK_PROGRAMS:
        return worst(base, path_kind, "network")
    if name in SHELLS and (not args or args[0].text.startswith("-")):
        raise _Unsure("a shell given a command string")
    if name == "git":
        return worst(base, path_kind, _git(args, where))
    if name in ("sed",):
        return worst(base, path_kind, _sed(texts))
    if name in UNSURE_PROGRAMS:
        raise _Unsure(name)
    sub = texts[0] if texts else ""
    if name in NETWORK_SUBCOMMANDS and sub in NETWORK_SUBCOMMANDS[name]:
        return worst(base, path_kind, "network")
    if (
        name in RUN_PROGRAMS
        or words[0].text.startswith(("./", "../"))
        or ("/" in words[0].text and name not in READ_PROGRAMS | EDIT_PROGRAMS)
    ):
        return worst(base, path_kind, "run")
    if name in EDIT_PROGRAMS:
        if path_kind == "outside" or any(where.protected(t) for t in texts):
            return "outside"
        return worst(base, "edit")
    if name in READ_PROGRAMS:
        own = "read"
        for t in texts:
            if t.startswith(RUN_OPTIONS.get(name, ())):
                own = worst(own, "run")
            if t.startswith(WRITE_OPTIONS.get(name, ()) + WRITE_OPTIONS["*"]):
                own = worst(own, "edit")
            if t in DELETE_OPTIONS.get(name, ()):
                own = worst(own, "edit")
        if name == "uniq" and sum(1 for t in texts if not t.startswith("-")) > 1:
            own = worst(own, "edit")  # `uniq in out` writes out
        if name == "cd" and texts:
            target = where.resolve(texts[-1])
            if target is not None:
                where.base = target
        return worst(base, path_kind, own)
    raise _Unsure(f"unknown program {name!r}")


def _sed(texts: list[str]) -> str:
    if any(t.startswith(("-i", "--in-place")) for t in texts):
        return "edit"
    scripts = [t for t in texts if not t.startswith("-")]
    if "-n" in texts and scripts and _SED_READ.match(scripts[0]):
        return "read"
    raise _Unsure("a sed script")


def _git(args: list[_Word], where: _Where) -> str:
    texts = [w.text for w in args]
    i = 0
    while i < len(texts) and texts[i].startswith("-"):
        t = texts[i]
        if t in GIT_OPTIONS_WITH_VALUE:
            i += 2
            continue
        if t.split("=", 1)[0] in GIT_OPTIONS_WITH_VALUE or t in GIT_PLAIN_OPTIONS:
            i += 1
            continue
        raise _Unsure(f"git option {t}")  # `-c core.pager=...` runs a program
    if i >= len(texts):
        return "read"
    sub, rest = texts[i], texts[i + 1 :]
    if sub in NETWORK_SUBCOMMANDS["git"]:
        if sub == "remote" and (not rest or rest[0] in ("-v", "--verbose")):
            return "read"
        return "network"
    if sub in GIT_EDIT:
        return "edit"
    if sub not in GIT_READ:
        raise _Unsure(f"git {sub}")
    own = "read"
    for t in rest:
        if t.startswith(RUN_OPTIONS["git"]):
            own = worst(own, "run")
        if t.startswith(WRITE_OPTIONS["*"]):
            own = worst(own, "edit")
    positional = [t for t in rest if not t.startswith("-")]
    if sub == "branch" and (positional or any(
        t in ("-d", "-D", "-m", "-M", "-c", "-C", "-f", "-u") or
        t.startswith(("--delete", "--move", "--copy", "--force", "--set-upstream"))
        for t in rest
    )):  # fmt: skip
        own = worst(own, "edit")
    if sub == "tag" and positional and "-l" not in rest and "--list" not in rest:
        own = worst(own, "edit")
    if sub == "stash" and positional and positional[0] not in ("list", "show"):
        own = worst(own, "edit")
    if sub == "worktree" and positional[:1] != ["list"]:
        own = worst(own, "edit")
    if sub == "config" and not any(
        t in ("--get", "--list", "-l", "--get-all", "--get-regexp") for t in rest
    ):
        own = worst(own, "edit")
    return own


# --- public ----------------------------------------------------------------------


def classify_command(command: Any, cwd: Path | None = None) -> str:
    """One Bash command line's kind: the most dangerous of its parts."""
    if not isinstance(command, str) or not command.strip():
        return "command"
    if _CONTROL.search(command.replace("\t", " ")):
        return "command"
    where = _Where(cwd)
    try:
        segments = _segments(_lex(command))
        if not segments:
            return "command"
        kinds = []
        for seg in segments:
            kinds.append(_segment(seg, where))
    except _Unsure:
        # Unsure, but a known danger seen before the unsure part still counts.
        return worst("command", *_safe_prefix_kinds(command, cwd))
    return worst(*kinds)


def _safe_prefix_kinds(command: str, cwd: Path | None) -> list[str]:
    """The kinds of the chain's parts that parse on their own (split on the
    plain separators), so `curl x && $(y)` stays "network" and an outside
    path next to an expansion stays "outside"."""
    out: list[str] = []
    for part in re.split(r"&&|\|\||;|\||\n", command):
        try:
            segs = _segments(_lex(part))
            out += [_segment(s, _Where(cwd)) for s in segs]
        except Exception:
            out.append(_rough(part, cwd))
    return [k for k in out if RANK[k] > RANK["command"]]


def _rough(part: str, cwd: Path | None) -> str:
    """A part that does not parse, read word by word: it can only raise the
    kind (a network program, a path that leaves), never lower it."""
    words = part.replace("'", " ").replace('"', " ").split()
    where = _Where(cwd)
    kind = "command"
    if words and _program(words[0]) in NETWORK_PROGRAMS | OUTSIDE_PROGRAMS:
        kind = "network" if _program(words[0]) in NETWORK_PROGRAMS else "outside"
    if any(_URL.match(w) for w in words):
        kind = worst(kind, "network")
    for w in words[1:]:
        if (
            w.startswith(("/", "~", ".."))
            and w not in NULL_FILES
            and not where.inside(w)
        ):
            kind = "outside"
    return kind


def classify(tool: Any, tool_input: Any, cwd: Path | None = None) -> str:
    """The kind of one permission request: Core's classifier, deterministic,
    from the tool and its input only."""
    if not isinstance(tool, str) or not tool or not isinstance(tool_input, dict):
        return "command"
    if connector_rules.is_connector_tool(tool):  # Connectors Task 5
        return connector_rules.CONNECTOR_WRITE
    where = _Where(cwd)
    if tool == "Bash":
        return classify_command(tool_input.get("command"), cwd)
    if tool in SHELL_TOOLS:
        return "run"
    if tool in WEB_TOOLS:
        return "network"
    if tool in EDIT_TOOLS:
        paths = [tool_input.get(k) for k in PATH_KEYS if k in tool_input]
        if not paths or not all(isinstance(p, str) and p for p in paths):
            return "command"
        if any(not where.inside(p) or where.protected(p) for p in paths):
            return "outside"
        return "edit"
    if tool in READ_TOOLS:
        paths = [tool_input.get(k) for k in PATH_KEYS if k in tool_input]
        if tool == "Glob" and "pattern" in tool_input:
            paths.append(tool_input.get("pattern"))
        if "glob" in tool_input:
            paths.append(tool_input.get("glob"))
        for p in paths:
            if p is None:
                continue
            if not isinstance(p, str) or not where.inside(p):
                return "outside"
        return "read"
    return "command"


# Pair Task 7
# The words of each part of a chain, for the Pair author's push and gh
# guards (runtimes/pair_guard.py). The same lexer as `classify_command`, so
# there is one reading of a Bash command line, not two.

# A wrapper's options that take the next word as their value.
WRAPPER_VALUED = {
    "env": frozenset({"-u", "--unset", "-C", "--chdir"}),
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "stdbuf": frozenset({"-i", "-o", "-e", "--input", "--output", "--error"}),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
    "command": frozenset(),
    "nohup": frozenset(),
    "exec": frozenset({"-a"}),
}
PAIR_WRAPPERS = WRAPPERS | {"exec"}
# Programs that run a string or their input as commands: what they run is
# not on the command line, so the line cannot be read.
_RUNS_TEXT = frozenset({"eval", "source", ".", "xargs"})


def unwrap(words: list[str]) -> tuple[list[str], list[str]] | None:
    """(the words that run, every `NAME=value` assignment seen before them)
    once leading assignments and wrappers (`env`, `timeout 5`, `nice -n 5`,
    `command`, `exec`, ...) are dropped; None when a wrapper hides what runs
    (`env -S 'cmd args'`)."""
    assigns: list[str] = []
    rest = list(words)
    while True:
        while rest and _ASSIGNMENT.match(rest[0]):
            assigns.append(rest.pop(0))
        if not rest or _program(rest[0]) not in PAIR_WRAPPERS:
            return rest, assigns
        name = _program(rest.pop(0))
        valued = WRAPPER_VALUED.get(name, frozenset())
        while rest:
            t = rest[0]
            if name == "env" and (
                t.startswith("--split-string")
                or (t.startswith("-") and not t.startswith("--") and "S" in t)
            ):
                return None  # `-S 'cmd args'`, a bundle with it (`-iS`)
            if t == "--":
                rest.pop(0)
                break
            if t in valued:
                del rest[:2]
                continue
            if t.startswith("-") and t != "-":
                rest.pop(0)
                continue
            if name == "env" and _ASSIGNMENT.match(t):
                assigns.append(rest.pop(0))
                continue
            break
        if name == "timeout" and rest:
            rest.pop(0)  # the duration
        if name == "nice" and rest and rest[0].lstrip("+-").isdigit():
            rest.pop(0)


def split_commands(command: Any) -> list[list[str]] | None:
    """The words of each part of a command line (`&&`, `||`, `;`, `|`, `&`
    and newlines split it), redirections and their targets dropped,
    wrappers and `cd` parts kept. None when the line cannot be read for
    sure: an expansion (`$x`, `` `x` ``, `$(x)`), a subshell, a
    here-document, an unclosed quote, a control character, a program word
    that a shell would still expand (a glob, zsh's `=cmd`), a shell given a
    command string or its input (`sh -c '...'`, `| sh`), or a program that
    runs text (`eval`, `source`, `xargs`)."""
    if not isinstance(command, str) or _CONTROL.search(command.replace("\t", " ")):
        return None
    try:
        segments = _segments(_lex(command))
    except _Unsure:
        return None
    out: list[list[str]] = []
    for seg in segments:
        words: list[_Word] = []
        skip = False
        for kind, value in seg:
            if kind == "redir":
                skip = True
                continue
            if skip:
                skip = False
                continue
            words.append(value)
        texts = [w.text for w in words]
        if any(not w.quoted and w.text.startswith("=") for w in words):
            return None  # zsh: `=git` expands to a path
        run = unwrap(texts)
        if run is None:
            return None
        program_words, _ = run
        if program_words:
            # the program word itself (where it sits after the wrappers)
            pw = words[len(words) - len(program_words)]
            if pw.glob or pw.braced or not pw.text:
                return None
            name = _program(pw.text)
            if name in _RUNS_TEXT:
                return None
            if name in SHELLS:
                args = program_words[1:]
                if (
                    not args
                    or any(
                        a.startswith("-") and not a.startswith("--") and "c" in a
                        for a in args
                    )
                    or args[0].startswith("-")
                ):
                    return None
        out.append(texts)
    return out


# end Pair Task 7
