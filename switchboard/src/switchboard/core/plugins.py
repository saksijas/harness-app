"""The operator-owned Claude plugin directory (Settings.plugin_dir).

Plugins are loaded with --plugin-dir, so their hooks would run outside
can_use_tool and their MCP/LSP servers would start unasked: neither is
allowed, and nothing inside a plugin may point outside it. A plugin's
directory name must equal its manifest name, so a persona's
`plugins: ["superpowers"]` and a skill `superpowers:writing-plans` mean the
same plugin. This module only reads the filesystem; callers scan before they
open a DB write transaction and pass the result in.
"""

import json
import os
from dataclasses import dataclass
from pathlib import Path

from switchboard.core.personas import PLUGIN_RE

MAX_ENTRIES = 5000
FORBIDDEN_MANIFEST_KEYS = ("hooks", "mcpServers", "lspServers")


@dataclass(frozen=True)
class PluginInfo:
    name: str
    path: Path
    problems: tuple[str, ...]

    @property
    def usable(self) -> bool:
        return not self.problems


def _manifest_problems(path: Path) -> list[str]:
    manifest = path / ".claude-plugin" / "plugin.json"
    if not manifest.is_file():
        return ["missing .claude-plugin/plugin.json"]
    try:
        data = json.loads(manifest.read_text())
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except (OSError, ValueError) as exc:
        return [f"plugin.json is not valid JSON: {exc}"]
    problems = []
    if data.get("name") != path.name:
        problems.append(
            f"plugin.json name {data.get('name')!r} must equal "
            f"the directory name {path.name!r}"
        )
    problems += [
        f"plugin.json defines {k} (not allowed)"
        for k in FORBIDDEN_MANIFEST_KEYS
        if k in data
    ]
    return problems


def _escaping_symlinks(path: Path) -> list[str]:
    problems: list[str] = []
    root, seen = path.resolve(), 0
    # os.walk does not follow directory symlinks: they appear in `dirs` and
    # are checked here, so a link to /etc is reported, not walked.
    for base, dirs, files in os.walk(path):
        for entry in (*dirs, *files):
            seen += 1
            full = Path(base) / entry
            if not full.is_symlink():
                continue
            rel = full.relative_to(path)
            try:
                target = full.resolve(strict=True)
            except (OSError, RuntimeError):
                problems.append(f"symlink {rel} is broken or loops")
                continue
            if not target.is_relative_to(root):
                problems.append(f"symlink {rel} points outside the plugin")
        if seen > MAX_ENTRIES:
            problems.append(f"too many files (more than {MAX_ENTRIES})")
            break
    return problems


def plugin_problems(path: Path) -> list[str]:
    """Why `path` may not be loaded as a Claude plugin ([] = usable)."""
    problems: list[str] = []
    if not PLUGIN_RE.fullmatch(path.name):
        problems.append(
            f"directory name {path.name!r} is not a valid plugin name "
            "(lowercase letters, digits, - and _)"
        )
    problems += _manifest_problems(path)
    if (path / "hooks").exists():
        problems.append("contains hooks/ (not allowed)")
    if (path / ".mcp.json").exists():
        problems.append("contains .mcp.json (not allowed)")
    problems += _escaping_symlinks(path)
    return problems


def scan_plugins(plugin_dir: Path | None) -> list[PluginInfo]:
    """Every plugin directory in plugin_dir, sorted by name, with its problems.
    [] when plugin_dir is unset, missing or not a directory."""
    if plugin_dir is None or not plugin_dir.is_dir():
        return []
    return [
        PluginInfo(p.name, p, tuple(plugin_problems(p)))
        for p in sorted(plugin_dir.iterdir())
        if p.is_dir() and not p.name.startswith(".")
    ]


def usable_plugins(plugin_dir: Path | None) -> dict[str, Path]:
    return {i.name: i.path for i in scan_plugins(plugin_dir) if i.usable}
