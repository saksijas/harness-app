import os
import re
import shlex
import stat
import string
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from switchboard.runtimes.tool_profiles import WEB_TOOLS  # M4S Task 5

# M4 Task 13a: spelled out here (runtimes/worker_tools.TOOL_ID, checked by
# tests/test_routine.py) so the policy never imports the Claude SDK.
WORKER_TOOL_ID = "mcp__switchboard_worker__ask_orchestrator"
# end M4 Task 13a
READ_TOOLS = {"Read", "Glob", "Grep", "LS", "TodoWrite"}
EDIT_TOOLS = {"Edit", "MultiEdit", "Write", "NotebookEdit"}
PATH_KEYS = ("file_path", "notebook_path", "path")
PATTERN_TOOLS = {"Glob", "Grep"}
PROTECTED_DIRS = {".claude", ".git", ".codex", ".agents"}  # compared casefolded (APFS)
PATTERN_KEYS = ("pattern", "glob")
SHELL_META = set(";&|`$<>\n\\")


def is_path_inside(cwd: Path, raw: str) -> bool:
    """True if raw stays in the worktree and avoids .claude/ and .git."""
    if raw.startswith("~"):  # the CLI tools expand ~ to the home directory
        return False
    root = cwd.resolve()
    joined = Path(raw) if Path(raw).is_absolute() else cwd / raw
    target = joined.resolve()
    if not target.is_relative_to(root):
        return False
    # Check both the resolved path and the lexical one, so a symlink named
    # something else cannot hide a protected directory (and vice versa).
    lexical = Path(os.path.normpath(joined))
    for candidate, base in ((target, root), (lexical, cwd)):
        if candidate.is_relative_to(base) and (
            PROTECTED_DIRS & {x.casefold() for x in candidate.relative_to(base).parts}
        ):
            return False
    return True


def is_pattern_ok(value: Any) -> bool:
    """Glob/Grep patterns are not normalised: anything path-like that could leave
    the worktree or touch a protected dir is rejected outright."""
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    if value.startswith("~") or Path(value).is_absolute() or ".." in value:
        return False
    return not PROTECTED_DIRS & {part.casefold() for part in value.split("/")}


def is_auto_allowed(
    tool_name: str, tool_input: dict[str, Any], cwd: Path, commands: tuple[str, ...]
) -> bool:
    if tool_name in READ_TOOLS | EDIT_TOOLS:
        paths = [tool_input[k] for k in PATH_KEYS if isinstance(tool_input.get(k), str)]
        if tool_name in EDIT_TOOLS and not paths:
            return False  # fail closed: nothing to contain
        if any(
            k in tool_input and not isinstance(tool_input[k], str) for k in PATH_KEYS
        ):
            return False  # fail closed on malformed path values
        if tool_name in PATTERN_TOOLS and not all(
            is_pattern_ok(tool_input.get(k)) for k in PATTERN_KEYS
        ):
            return False
        try:
            return all(is_path_inside(cwd, p) for p in paths)
        except (OSError, ValueError):  # e.g. a NUL byte: ask the operator
            return False
    if tool_name == "Bash":
        command = str(tool_input.get("command", "")).strip()
        if "~" in command or any(ch in SHELL_META for ch in command):
            return False
        return any(command == c or command.startswith(c + " ") for c in commands)
    return False


# --- role capabilities (M3b) ----------------------------------------------
#
# `build` is exactly the M2 policy above. `read_only` (plan/review roles) may
# write only under <worktree>/.switchboard/ (the artifacts dir, which also
# holds the run's private tmp); every other edit is denied (not asked: it is
# not the operator's to grant from a phone), and Bash is auto-allowed only for
# a short list of commands that cannot write. Anything else is asked.

ARTIFACTS_DIR = ".switchboard"
SKILL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")


@dataclass(frozen=True)
class _Options:
    """The options one read-only command may take; any other token starting
    with `-` (an unknown option, a bundle with one unknown letter, an
    abbreviated long option) makes the command not auto-allowed."""

    flags: str = ""  # single letters without a value, bundlable (`-la`)
    long: frozenset[str] = frozenset()  # exact long options without a value
    numeric: frozenset[str] = frozenset()  # `-n 5`, `-n5`, `--lines=5`
    words: frozenset[str] = frozenset()  # a plain word value: `-t py`
    dash_number: bool = False  # `-5` (head, tail, git log)


def _opts(
    flags: str = "",
    *names: str,
    numeric: frozenset[str] = frozenset(),
    words: frozenset[str] = frozenset(),
    dash_number: bool = False,
) -> _Options:
    return _Options(flags, frozenset(names), numeric, words, dash_number)


_N = frozenset
_DIFF_LONG = (
    *("--stat", "--shortstat", "--numstat", "--name-only", "--name-status"),
    *("--no-color", "--no-ext-diff", "--no-textconv", "--summary"),
)
# Per command (M3b review C1/M1/M2): an ALLOWED list, never a banned one. Not
# here on purpose: `git grep` (`-O` runs a pager, `rg` covers it), `rg --pre`,
# `--hostname-bin`, `-z` (run programs), `rg -L` / `grep -R` (follow symlinks
# out of the worktree), `--ignore-file` / `-f` (read files by path), `file -C`
# (writes a compiled magic file), `tail -f`, `--output`, `--ext-diff`,
# `--textconv`, `--no-index`.
_ALLOWED_OPTIONS: dict[str, _Options] = {
    "git status": _opts("sb", "--short", "--branch", "--long", "--porcelain"),
    "git diff": _opts(
        "w",
        *_DIFF_LONG,
        *("--cached", "--staged", "--ignore-all-space"),
        numeric=_N({"-U", "--unified"}),
    ),
    "git log": _opts(
        "p",
        *_DIFF_LONG,
        *("--oneline", "--graph", "--decorate", "--all", "--patch"),
        *("--no-merges", "--first-parent", "--reverse", "--follow"),
        numeric=_N({"-n", "--max-count", "--skip"}),
        dash_number=True,
    ),
    "git show": _opts("s", *_DIFF_LONG, "--oneline", "--no-patch"),
    "git blame": _opts("ws", numeric=_N({"-L"})),
    "git ls-files": _opts(
        "cdmostz",
        *("--cached", "--deleted", "--modified", "--others", "--stage"),
        "--exclude-standard",
    ),
    "git rev-parse": _opts(
        "",
        *("--show-toplevel", "--abbrev-ref", "--short", "--verify", "--git-dir"),
        *("--is-inside-work-tree", "--show-prefix", "--show-cdup"),
        "--symbolic-full-name",
    ),
    "git merge-base": _opts("", "--is-ancestor", "--all"),
    "ls": _opts("1aAdFGhilpRrSt"),
    "pwd": _opts("LP"),
    "cat": _opts("AbeEnstTuv"),
    "head": _opts(numeric=_N({"-n", "-c", "--lines", "--bytes"}), dash_number=True),
    "tail": _opts(numeric=_N({"-n", "-c", "--lines", "--bytes"}), dash_number=True),
    "wc": _opts("cLlmw", "--lines", "--words", "--bytes", "--chars"),
    "rg": _opts(
        "cFHilNnosSvwx",
        *("--line-number", "--no-line-number", "--ignore-case", "--smart-case"),
        *("--case-sensitive", "--word-regexp", "--files-with-matches"),
        *("--files-without-match", "--count", "--invert-match"),
        *("--fixed-strings", "--no-heading", "--heading", "--with-filename"),
        *("--no-filename", "--only-matching", "--files", "--column"),
        numeric=_N(
            {"-A", "-B", "-C", "-m", "--after-context", "--before-context"}
            | {"--context", "--max-count", "--max-depth"}
        ),
        words=_N({"-t", "-T", "--type", "--type-not"}),
    ),
    # No `-r`/`-R`/`--recursive` (M3b re-review A3): recursion walks hidden
    # dirs (.git, .claude, ...); `rg`, which skips them, is the recursive one.
    "grep": _opts(
        "cEFHhIilnoqsvwx",
        *("--line-number", "--ignore-case", "--count", "--files-with-matches"),
        *("--invert-match", "--word-regexp", "--fixed-strings"),
        *("--extended-regexp", "--only-matching"),
        numeric=_N(
            {"-A", "-B", "-C", "-m", "--after-context", "--before-context"}
            | {"--context", "--max-count"}
        ),
    ),
    "file": _opts("bhi", "--brief", "--mime", "--mime-type"),
    "stat": _opts(),
}
READONLY_BASH = tuple(_ALLOWED_OPTIONS)
_NUMBER = re.compile(r"^[0-9]+(,\+?[0-9]+)?$")  # `5`, `10,20` / `10,+5` (blame -L)
_WORD = re.compile(r"^[A-Za-z0-9_+][A-Za-z0-9_+-]*$")
# Options that write a file or run a program (`rg --pre`, `git grep -O`,
# `file -C` compiles a magic file next to its input). Kept as a second line
# behind _ALLOWED_OPTIONS, which already lists none of them.
_BAD_OPTIONS = ("--output", "--pre", "--exec", "-O", "--open-files-in-pager")
_BAD_OPTIONS_FOR = {"file": ("-C", "--compile")}
_GLOB = set("*?[{")  # unquoted, these can expand to `..` (`cat .*/x`)
# Outside quotes, only these (zsh: `=(cmd)`, `(e:'cmd':)` qualifiers, `#`, `^`
# globbing all need a character not listed). Inside quotes anything printable
# but what can still expand or end up in a subshell/qualifier.
_PLAIN = set(string.ascii_letters + string.digits + "._/:@%+,=- ")
_UNSAFE_QUOTED = set("$`()!\\")
DENY_WEB = "web tools are off for Switchboard workers (M4S)"  # M4S Task 5
DENY_EDIT = (
    "this is a read-only role: it may only write files under "
    f"{ARTIFACTS_DIR}/ in the worktree"
)


@dataclass(frozen=True)
class Decision:
    kind: Literal["allow", "ask", "deny"]
    reason: str = ""


def is_path_in_artifacts(cwd: Path, raw: Any) -> bool:
    """True only for a path strictly inside <cwd>/.switchboard, after resolving
    symlinks, when .switchboard itself is not a symlink, and not inside a
    protected dir under it. Never raises."""
    if not isinstance(raw, str) or not raw or raw.startswith("~"):
        return False
    try:
        root = cwd.resolve()
        artifacts = root / ARTIFACTS_DIR
        # Absent is fine (the Write tool creates it); a symlink or a file is not.
        if artifacts.is_symlink() or (artifacts.exists() and not artifacts.is_dir()):
            return False
        joined = Path(raw) if Path(raw).is_absolute() else cwd / raw
        target = joined.resolve()  # follows .switchboard/up -> ..
    except (OSError, ValueError, RuntimeError):
        return False
    if target == artifacts or not target.is_relative_to(artifacts):
        return False
    parts = target.relative_to(artifacts).parts
    if PROTECTED_DIRS & {x.casefold() for x in parts}:
        return False
    # An existing target must be a plain file with one link: writing through a
    # hard link planted by a build run (`.switchboard/plan.md` sharing the
    # inode of `src/x.py`) would change source; a symlink, dir or FIFO is
    # never an artifact either. Both the path as given and the resolved one.
    for path in (joined, target):
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return False
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            return False
    return True


def _has_unquoted_glob(command: str) -> bool:
    quote = ""
    for ch in command:  # backslashes never get here (SHELL_META)
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch in _GLOB:
            return True
    return False


def _is_plain_shell(command: str) -> bool:
    """No character any shell (zsh included) could expand or run: see _PLAIN."""
    quote = ""
    for ch in command:
        if quote:
            if ch == quote:
                quote = ""
            elif ch in _UNSAFE_QUOTED or not (ch.isascii() and ch.isprintable()):
                return False
        elif ch in "'\"":
            quote = ch
        elif ch not in _PLAIN:
            return False
    return not quote


def _value_ok(name: str, value: str, opts: _Options) -> bool:
    if name in opts.numeric:
        return _NUMBER.fullmatch(value) is not None
    return _WORD.fullmatch(value) is not None


def _positionals(args: list[str], opts: _Options) -> list[str] | None:
    """The non-option arguments, or None if any option is not allowed."""
    out: list[str] = []
    valued = opts.numeric | opts.words
    i, end = 0, False
    while i < len(args):
        token = args[i]
        i += 1
        if end or token == "-" or not token.startswith("-"):
            out.append(token)
        elif token == "--":
            end = True
        elif token.startswith("--"):
            name, eq, value = token.partition("=")
            if not eq and name in opts.long:
                continue
            if name not in valued:
                return None
            if not eq:
                if i >= len(args):
                    return None
                value, i = args[i], i + 1
            if not _value_ok(name, value, opts):
                return None
        elif opts.dash_number and token[1:].isdigit():
            continue
        else:
            body = token[1:]
            for j, letter in enumerate(body):
                if letter in opts.flags:
                    continue
                name = "-" + letter
                if name not in valued:
                    return None
                value = body[j + 1 :]
                if not value:
                    if i >= len(args):
                        return None
                    value, i = args[i], i + 1
                if not _value_ok(name, value, opts):
                    return None
                break
    return out


def _readonly_bash(command: str, cwd: Path, *, allow_git: bool = True) -> bool:
    if "~" in command or any(ch in SHELL_META for ch in command):
        return False
    if _has_unquoted_glob(command) or not _is_plain_shell(command):
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    if not tokens or any(t.startswith("=") for t in tokens):
        return False  # zsh `=cmd` expands to a path, `=(cmd)` runs cmd
    if tokens[0] == "git" and not allow_git:
        return False
    name = " ".join(tokens[:2]) if tokens[0] == "git" else tokens[0]
    if name not in READONLY_BASH:
        return False
    args = tokens[1 if tokens[0] != "git" else 2 :]
    bad = _BAD_OPTIONS + _BAD_OPTIONS_FOR.get(tokens[0], ())
    for token in args:
        # An option may carry a path (`--file=/etc/x`, `-f/etc/x`): no paths
        # in options at all, so none can leave the worktree.
        if (
            token.startswith("-")
            and token != "--"
            and (token.startswith(bad) or "/" in token or ".." in token)
        ):
            return False
    positionals = _positionals(args, _ALLOWED_OPTIONS[name])
    if positionals is None:
        return False
    for token in positionals:
        try:
            if not is_path_inside(cwd, token):
                return False
        except (OSError, ValueError, RuntimeError):
            return False
    return True


# M4R final fix S-A
ASK_SKILL_CHANGED = (
    "the build worktree's skills, agents or commands differ from the"
    " delivery's base, and a skill can register hooks that run outside these"
    " checks"
)


def _skills_changed(cwd: Path) -> bool:
    """hook_guard.dirs_differ, compared live with the base the guard read
    for this worktree; per worktree, not per skill, because the CLI resolves
    a Skill name by a command's name, its frontmatter name or an alias, so
    any changed file can answer to an unchanged skill's name. A cwd the
    guard never read (plan and review checkouts) keeps the old rule."""
    from switchboard.core import hook_guard  # core imports runtimes

    return hook_guard.dirs_differ(cwd) is True


# end M4R final fix S-A


def decide(
    tool_name: str,
    tool_input: dict[str, Any],
    cwd: Path,
    commands: tuple[str, ...],
    capability: str = "build",
    *,
    allow_git: bool = True,
    worker_tool: bool = False,  # M4 Task 13a
) -> Decision:
    """allow / ask / deny for one tool call under a role capability.

    Any capability other than `build` is treated as `read_only` (fail closed).
    `allow_git=False` (read-only only): the runtime could not pin git to the
    repo's real config (see core.worktrees.readonly_git_env), so no `git`
    command is auto-allowed. `worker_tool=True`: the run was given
    Switchboard's own `ask_orchestrator` server (RunSpec.routine_tool).
    """
    if tool_name == "AskUserQuestion":
        return Decision("allow")  # routed to the operator by the runtime itself
    # M4S Task 5: the web tools are off for every role (spec §4), before any
    # rule that could allow or ask: never the operator's per-call choice.
    if tool_name in WEB_TOOLS:
        return Decision("deny", DENY_WEB)
    # end M4S Task 5
    # M4 Task 13a: the worker tool only raises a routine question (spec
    # §10.2); both capabilities, so asking never needs a permission. Only
    # when Switchboard passed the server itself: a repo MCP server (allow_mcp)
    # could use the same name, and its tool is never auto-allowed.
    if tool_name == WORKER_TOOL_ID and worker_tool:
        return Decision("allow")
    # end M4 Task 13a
    if tool_name == "Skill":
        skill = tool_input.get("skill") if isinstance(tool_input, dict) else None
        ok = isinstance(skill, str) and SKILL_NAME.fullmatch(skill) is not None
        # M4R final fix S-A: a skill can register hooks the CLI runs itself
        # (never through decide). Ask while anything under the worktree's
        # .claude/{skills,agents,commands} differs from the delivery's base.
        if ok and _skills_changed(cwd):
            return Decision("ask", ASK_SKILL_CHANGED)
        # end M4R final fix S-A
        return Decision("allow") if ok else Decision("ask")
    if not isinstance(tool_input, dict):
        tool_input = {}
    if capability == "build":
        ok = is_auto_allowed(tool_name, tool_input, cwd, commands)
        return Decision("allow") if ok else Decision("ask")
    if tool_name in EDIT_TOOLS:
        paths = [tool_input[k] for k in PATH_KEYS if k in tool_input]
        if paths and all(is_path_in_artifacts(cwd, p) for p in paths):
            return Decision("allow")
        return Decision("deny", DENY_EDIT)  # not the operator's to grant
    if tool_name == "Bash":
        command = tool_input.get("command")
        if isinstance(command, str) and _readonly_bash(
            command.strip(), cwd, allow_git=allow_git
        ):
            return Decision("allow")
        return Decision("ask", "a read-only role asked to run a command that may write")
    if tool_name in READ_TOOLS and is_auto_allowed(tool_name, tool_input, cwd, ()):
        return Decision("allow")
    return Decision("ask")
