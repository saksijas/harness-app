import os
from pathlib import Path
from typing import Any

READ_TOOLS = {"Read", "Glob", "Grep", "LS", "TodoWrite"}
EDIT_TOOLS = {"Edit", "MultiEdit", "Write", "NotebookEdit"}
PATH_KEYS = ("file_path", "notebook_path", "path")
PATTERN_TOOLS = {"Glob", "Grep"}
PROTECTED_DIRS = {".claude", ".git"}  # compared casefolded (APFS)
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
