import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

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
READONLY_BASH = (
    *("git status", "git diff", "git log", "git show", "git blame"),
    *("git ls-files", "git rev-parse", "git merge-base", "git grep"),
    *("ls", "pwd", "cat", "head", "tail", "wc", "rg", "grep", "file", "stat"),
)
# Options that write a file or run a program (`rg --pre`, `git grep -O`,
# `file -C` compiles a magic file next to its input).
_BAD_OPTIONS = ("--output", "--pre", "--exec", "-O", "--open-files-in-pager")
_BAD_OPTIONS_FOR = {"file": ("-C", "--compile")}
_GLOB = set("*?[{")  # unquoted, these can expand to `..` (`cat .*/x`)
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
    return not PROTECTED_DIRS & {x.casefold() for x in parts}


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


def _readonly_bash(command: str, cwd: Path) -> bool:
    if "~" in command or any(ch in SHELL_META for ch in command):
        return False
    if _has_unquoted_glob(command):
        return False
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    if not tokens:
        return False
    name = " ".join(tokens[:2]) if tokens[0] == "git" else tokens[0]
    if name not in READONLY_BASH:
        return False
    bad = _BAD_OPTIONS + _BAD_OPTIONS_FOR.get(tokens[0], ())
    for token in tokens[1 if tokens[0] != "git" else 2 :]:
        if token.startswith("-"):
            # An option may carry a path (`--file=/etc/x`, `-f/etc/x`): no
            # paths in options at all, so none can leave the worktree.
            if token.startswith(bad) or "/" in token or ".." in token:
                return False
            continue
        try:
            if not is_path_inside(cwd, token):
                return False
        except (OSError, ValueError, RuntimeError):
            return False
    return True


def decide(
    tool_name: str,
    tool_input: dict[str, Any],
    cwd: Path,
    commands: tuple[str, ...],
    capability: str = "build",
) -> Decision:
    """allow / ask / deny for one tool call under a role capability.

    Any capability other than `build` is treated as `read_only` (fail closed).
    """
    if tool_name == "AskUserQuestion":
        return Decision("allow")  # routed to the operator by the runtime itself
    if tool_name == "Skill":
        skill = tool_input.get("skill") if isinstance(tool_input, dict) else None
        ok = isinstance(skill, str) and SKILL_NAME.fullmatch(skill) is not None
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
        if isinstance(command, str) and _readonly_bash(command.strip(), cwd):
            return Decision("allow")
        return Decision("ask", "a read-only role asked to run a command that may write")
    if tool_name in READ_TOOLS and is_auto_allowed(tool_name, tool_input, cwd, ()):
        return Decision("allow")
    return Decision("ask")
