"""The operator-owned Claude plugin directory (Settings.plugin_dir).

Plugins are loaded with --plugin-dir, so their hooks would run outside
can_use_tool and their MCP/LSP servers would start unasked: neither is
allowed, and nothing inside a plugin may point outside it. A plugin's
directory name must equal its manifest name, so a persona's
`plugins: ["superpowers"]` and a skill `superpowers:writing-plans` mean the
same plugin. This module only reads the filesystem; callers scan before they
open a DB write transaction and pass the result in.

Component files can declare hooks and MCP servers in their YAML frontmatter
too, so every Markdown file in the plugin has its frontmatter parsed (size
capped, safe_load) and a `hooks` / `mcpServers` key rejects the plugin. That
is wider than skills/**/SKILL.md, commands/**/*.md and agents/**/*.md on
purpose: a symlinked component directory points at files elsewhere in the
plugin, and those are checked where they really live. Nothing here raises on
an unreadable file or directory: what cannot be read cannot be checked, so it
is a problem and the plugin is unusable.
"""

import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path

import yaml

from switchboard.core.personas import PLUGIN_RE

MAX_ENTRIES = 5000
MAX_MANIFEST_BYTES = 1024 * 1024
MAX_FRONTMATTER_BYTES = 64 * 1024
FORBIDDEN_MANIFEST_KEYS = ("hooks", "mcpServers", "lspServers")
FORBIDDEN_FRONTMATTER_KEYS = ("hooks", "mcpServers")
# Files a plugin may not ship at its root (casefolded: macOS volumes are
# usually case-insensitive, so Hooks/ loads as hooks/).
FORBIDDEN_ROOT_ENTRIES = {
    "hooks": "hooks/",
    ".mcp.json": ".mcp.json",
    "settings.json": "settings.json",
}


@dataclass(frozen=True)
class PluginInfo:
    name: str
    path: Path
    problems: tuple[str, ...]

    @property
    def usable(self) -> bool:
        return not self.problems


def _forbidden_keys(data: dict, forbidden: tuple[str, ...]) -> list[str]:
    """Keys of `data` that match a forbidden key, casefolded, as written."""
    folded = {k.casefold() for k in forbidden}
    return [k for k in data if isinstance(k, str) and k.casefold() in folded]


def _manifest_problems(path: Path) -> list[str]:
    manifest = path / ".claude-plugin" / "plugin.json"
    try:
        st = manifest.stat()
    except FileNotFoundError:
        return ["missing .claude-plugin/plugin.json"]
    except OSError as exc:
        return [f"cannot read plugin.json: {exc.strerror or exc}"]
    if not stat.S_ISREG(st.st_mode):
        return ["missing .claude-plugin/plugin.json (not a regular file)"]
    if st.st_size > MAX_MANIFEST_BYTES:
        return [f"plugin.json is larger than 1 MB ({st.st_size} bytes)"]
    try:
        raw = manifest.read_bytes()
    except OSError as exc:
        return [f"cannot read plugin.json: {exc.strerror or exc}"]
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("not an object")
    except RecursionError:
        return ["plugin.json is not valid JSON: nested too deeply"]
    except ValueError as exc:
        return [f"plugin.json is not valid JSON: {exc}"]
    problems = []
    if data.get("name") != path.name:
        problems.append(
            f"plugin.json name {data.get('name')!r} must equal "
            f"the directory name {path.name!r}"
        )
    problems += [
        f"plugin.json defines {k} (not allowed)"
        for k in _forbidden_keys(data, FORBIDDEN_MANIFEST_KEYS)
    ]
    return problems


def _frontmatter_problems(full: Path, rel: Path) -> list[str]:
    """A Markdown file's YAML frontmatter may not declare hooks or MCP
    servers. Reads at most MAX_FRONTMATTER_BYTES; never follows a symlink
    (the walk checks the target where it lives) and never opens a FIFO."""
    try:
        if not stat.S_ISREG(full.lstat().st_mode):
            return []
        with full.open("rb") as fh:
            head = fh.read(MAX_FRONTMATTER_BYTES + 1)
    except OSError as exc:
        return [f"unreadable: {rel} ({exc.strerror or exc})"]
    text = head.decode("utf-8", errors="replace").removeprefix("\ufeff")
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip() != "---":
        return []
    end = next((i for i, ln in enumerate(lines[1:], 1) if ln.rstrip() == "---"), None)
    if end is None:
        if len(head) > MAX_FRONTMATTER_BYTES:
            return [f"{rel}: frontmatter is larger than 64 KB"]
        return [f"{rel}: frontmatter is not closed"]
    try:
        data = yaml.safe_load("".join(lines[1:end]))
    # Untrusted text: a bad date is a ValueError, deep nesting a
    # RecursionError; any of them means the plugin cannot be checked.
    except (yaml.YAMLError, ValueError, TypeError, RecursionError):
        return [f"{rel}: frontmatter is not valid YAML"]
    if data is None:
        return []
    if not isinstance(data, dict):
        return [f"{rel}: frontmatter is not a mapping"]
    return [
        f"{rel}: frontmatter defines {k} (not allowed; hooks/mcpServers)"
        for k in _forbidden_keys(data, FORBIDDEN_FRONTMATTER_KEYS)
    ]


def _walk_problems(path: Path) -> list[str]:
    """Escaping or broken symlinks, unreadable directories, and forbidden
    frontmatter in any *.md file."""
    problems: list[str] = []
    root, seen = path.resolve(), 0

    def unreadable(exc: OSError) -> None:
        where = Path(exc.filename) if exc.filename else path
        try:
            rel = where.relative_to(path)
        except ValueError:
            rel = where
        problems.append(f"unreadable: {rel}")

    # os.walk does not follow directory symlinks: they appear in `dirs` and
    # are checked here, so a link to /etc is reported, not walked.
    for base, dirs, files in os.walk(path, onerror=unreadable):
        for entry in (*dirs, *files):
            seen += 1
            full = Path(base) / entry
            rel = full.relative_to(path)
            if not full.is_symlink():
                if entry in files and entry.casefold().endswith(".md"):
                    problems += _frontmatter_problems(full, rel)
                continue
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
    try:
        root_entries = os.listdir(path)
    except OSError:
        root_entries = []  # reported by the walk as "unreadable: ."
    for entry in root_entries:
        label = FORBIDDEN_ROOT_ENTRIES.get(entry.casefold())
        if label:
            problems.append(f"contains {label} (not allowed)")
    problems += _walk_problems(path)
    return problems


def scan_plugins(plugin_dir: Path | None) -> list[PluginInfo]:
    """Every plugin directory in plugin_dir, sorted by name, with its problems.
    [] when plugin_dir is unset, missing, not a directory or unreadable (no
    plugin can be loaded from it, and a persona naming one then fails
    validation as an unknown plugin). A plugin directory that is a symlink is
    reported at its resolved path, so the later --plugin-dir load uses the
    target that was scanned; its name stays the link's name."""
    if plugin_dir is None:
        return []
    try:
        entries = sorted(plugin_dir.iterdir())
    except OSError:
        return []
    out = []
    for p in entries:
        if p.name.startswith(".") or not p.is_dir():
            continue
        try:
            path = p.resolve(strict=True) if p.is_symlink() else p
        except (OSError, RuntimeError):
            continue  # a dangling link is not a directory; is_dir said so
        out.append(PluginInfo(p.name, path, tuple(plugin_problems(p))))
    return out


def usable_plugins(plugin_dir: Path | None) -> dict[str, Path]:
    return {i.name: i.path for i in scan_plugins(plugin_dir) if i.usable}
