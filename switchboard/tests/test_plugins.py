"""Operator plugin directory (M3b Task 2).

Failure modes pinned here: a plugin with hooks/ or .mcp.json, or hooks /
mcpServers / lspServers keys in plugin.json (code that runs outside
can_use_tool, or servers that start unasked); a symlink inside a plugin
pointing outside it; a symlink loop; plugin.json missing, invalid JSON or not
an object; a manifest name that differs from the directory name (persona
`plugins: [x]` and skill `x:y` must mean the same plugin); a directory name a
persona could never reference; plugin_dir unset, missing or a file; hidden
directories and stray files in plugin_dir.
"""

import json
from pathlib import Path

import pytest

from switchboard.core.plugins import plugin_problems, scan_plugins, usable_plugins


def make_plugin(root: Path, name: str = "superpowers", **manifest) -> Path:
    path = root / name
    (path / ".claude-plugin").mkdir(parents=True)
    (path / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": name, "version": "1", **manifest})
    )
    (path / "skills" / "writing-plans").mkdir(parents=True)
    (path / "skills" / "writing-plans" / "SKILL.md").write_text(
        "---\nname: writing-plans\n---\n"
    )
    return path


def manifest(p: Path) -> Path:
    return p / ".claude-plugin" / "plugin.json"


def test_a_clean_plugin_is_usable(tmp_path: Path) -> None:
    make_plugin(tmp_path)
    assert usable_plugins(tmp_path) == {"superpowers": tmp_path / "superpowers"}
    [info] = scan_plugins(tmp_path)
    assert (info.name, info.problems, info.usable) == ("superpowers", (), True)


def test_no_directory_means_no_plugins(tmp_path: Path) -> None:
    assert scan_plugins(None) == []
    assert scan_plugins(tmp_path / "missing") == []
    (tmp_path / "file").write_text("x")
    assert scan_plugins(tmp_path / "file") == []
    assert usable_plugins(None) == {}


def test_hidden_dirs_and_stray_files_are_not_plugins(tmp_path: Path) -> None:
    make_plugin(tmp_path, "b-plugin")
    make_plugin(tmp_path, "a-plugin")
    (tmp_path / ".cache").mkdir()
    (tmp_path / "README.md").write_text("x")
    assert [i.name for i in scan_plugins(tmp_path)] == ["a-plugin", "b-plugin"]


def test_an_inside_symlink_is_fine(tmp_path: Path) -> None:
    plugin = make_plugin(tmp_path)
    (plugin / "skills" / "alias").symlink_to(plugin / "skills" / "writing-plans")
    assert plugin_problems(plugin) == []


@pytest.mark.parametrize(
    "break_it, expect",
    [
        (lambda p: (p / "hooks").mkdir(), "hooks/"),
        (lambda p: (p / ".mcp.json").write_text("{}"), ".mcp.json"),
        (
            lambda p: manifest(p).write_text('{"name":"superpowers","hooks":{}}'),
            "hooks",
        ),
        (
            lambda p: manifest(p).write_text('{"name":"superpowers","mcpServers":{}}'),
            "mcpServers",
        ),
        (
            lambda p: manifest(p).write_text('{"name":"superpowers","lspServers":{}}'),
            "lspServers",
        ),
        (lambda p: manifest(p).write_text("{nope"), "plugin.json"),
        (lambda p: manifest(p).write_text("[1]"), "plugin.json"),
        (lambda p: manifest(p).write_text('{"name":"other"}'), "name"),
        (lambda p: manifest(p).unlink(), "plugin.json"),
        (lambda p: (p / "skills" / "leak").symlink_to("/etc"), "symlink"),
        (lambda p: (p / "skills" / "up").symlink_to("../.."), "symlink"),
        (lambda p: (p / "loop").symlink_to(p / "loop"), "symlink"),
    ],
)
def test_plugins_that_could_run_code_or_escape_are_rejected(
    tmp_path: Path, break_it, expect: str
) -> None:
    plugin = make_plugin(tmp_path)
    break_it(plugin)
    problems = plugin_problems(plugin)
    assert any(expect in p for p in problems), problems
    assert "superpowers" not in usable_plugins(tmp_path)
    assert scan_plugins(tmp_path)[0].usable is False


def test_a_directory_name_no_persona_can_reference_is_rejected(
    tmp_path: Path,
) -> None:
    make_plugin(tmp_path, "Super.Powers")
    [info] = scan_plugins(tmp_path)
    assert any("directory name" in p for p in info.problems), info.problems
    assert usable_plugins(tmp_path) == {}
