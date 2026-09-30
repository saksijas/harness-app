from pathlib import Path
from typing import Any

READ_TOOLS = {"Read", "Glob", "Grep", "LS", "TodoWrite"}
EDIT_TOOLS = {"Edit", "MultiEdit", "Write", "NotebookEdit"}
PATH_KEYS = ("file_path", "notebook_path", "path")
SHELL_META = set(";&|`$<>\n\\")


def _inside(cwd: Path, raw: str) -> bool:
    target = (
        (cwd / raw).resolve() if not Path(raw).is_absolute() else Path(raw).resolve()
    )
    return target.is_relative_to(cwd.resolve())


def is_auto_allowed(
    tool_name: str, tool_input: dict[str, Any], cwd: Path, commands: tuple[str, ...]
) -> bool:
    if tool_name in READ_TOOLS | EDIT_TOOLS:
        paths = [tool_input[k] for k in PATH_KEYS if isinstance(tool_input.get(k), str)]
        return all(_inside(cwd, p) for p in paths)
    if tool_name == "Bash":
        command = str(tool_input.get("command", "")).strip()
        if any(ch in SHELL_META for ch in command):
            return False
        return any(command == c or command.startswith(c + " ") for c in commands)
    return False
