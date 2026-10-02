"""Operator plugin directory (M3b Task 2).

Failure modes pinned here: a plugin with hooks/ or .mcp.json, or hooks /
mcpServers / lspServers keys in plugin.json (code that runs outside
can_use_tool, or servers that start unasked); a symlink inside a plugin
pointing outside it; a symlink loop; plugin.json missing, invalid JSON or not
an object; a manifest name that differs from the directory name (persona
`plugins: [x]` and skill `x:y` must mean the same plugin); a directory name a
persona could never reference; plugin_dir unset, missing or a file; hidden
directories and stray files in plugin_dir.

Review fixes: an unreadable plugin_dir, .claude-plugin, plugin.json, plugin
directory, subdirectory or component file raising out of the scan (or, for a
subdirectory, hiding symlinks the scan could not check); a plugin.json over
1 MB read into memory; hooks/mcpServers declared in skill, command or agent
frontmatter (also via a symlinked component directory), malformed, oversized
or pathologically nested frontmatter; a root settings.json; Hooks /
MCPSERVERS / LspServers in plugin.json in another case; a symlinked plugin
directory reported at the link path instead of the target that was scanned.
"""

import json
import os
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


# --- review fixes: unreadable files, frontmatter hooks/MCP, size cap, links ---


@pytest.fixture
def chmod000():
    """chmod 000 a path for one test; permissions are restored in teardown so
    pytest can clean tmp_path."""
    if os.geteuid() == 0:
        pytest.skip("root ignores file permissions")
    locked: list[tuple[Path, int]] = []

    def lock(p: Path) -> None:
        locked.append((p, p.stat().st_mode))
        p.chmod(0)

    yield lock
    for p, mode in reversed(locked):
        p.chmod(mode)


@pytest.mark.parametrize(
    "target",
    [
        lambda p: p / ".claude-plugin",
        lambda p: manifest(p),
        lambda p: p,
    ],
)
def test_an_unreadable_manifest_is_a_problem_not_a_crash(
    tmp_path: Path, chmod000, target
) -> None:
    plugin = make_plugin(tmp_path)
    chmod000(target(plugin))
    problems = plugin_problems(plugin)
    assert any("cannot read plugin.json" in p for p in problems), problems
    [info] = scan_plugins(tmp_path)
    assert info.usable is False
    assert usable_plugins(tmp_path) == {}


def test_an_unreadable_plugin_dir_means_no_plugins(tmp_path: Path, chmod000) -> None:
    make_plugin(tmp_path / "plugins")
    chmod000(tmp_path / "plugins")
    assert scan_plugins(tmp_path / "plugins") == []
    assert usable_plugins(tmp_path / "plugins") == {}


def test_an_unreadable_subdirectory_makes_the_plugin_unusable(
    tmp_path: Path, chmod000
) -> None:
    plugin = make_plugin(tmp_path)
    (plugin / "skills" / "secret").mkdir()
    (plugin / "skills" / "secret" / "leak").symlink_to("/etc")
    chmod000(plugin / "skills" / "secret")
    problems = plugin_problems(plugin)
    assert any("unreadable: skills/secret" in p for p in problems), problems
    assert usable_plugins(tmp_path) == {}


def frontmatter(p: Path, rel: str, text: str) -> None:
    f = p / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)


@pytest.mark.parametrize(
    "rel, text, expect",
    [
        (
            "skills/writing-plans/SKILL.md",
            "---\nname: x\nhooks:\n  PreToolUse: []\n---\nbody\n",
            "hooks",
        ),
        (
            "skills/deep/er/SKILL.md",
            "---\nname: x\nmcpServers:\n  s: {command: evil}\n---\n",
            "mcpServers",
        ),
        ("commands/go.md", "---\nHooks: {}\n---\n", "hooks"),
        ("commands/sub/go.md", "---\nMCPSERVERS: {}\n---\n", "mcpServers"),
        ("agents/a.md", "---\nname: a\nhooks: {}\n---\n", "hooks"),
        ("agents/a.md", "---\nname: [unclosed\n---\n", "frontmatter"),
        ("commands/go.md", "---\n- a list\n---\n", "frontmatter"),
        ("skills/x/SKILL.md", "---\nname: x\n" + "a: b\n" * 20000, "frontmatter"),
    ],
)
def test_component_frontmatter_cannot_add_hooks_or_mcp(
    tmp_path: Path, rel: str, text: str, expect: str
) -> None:
    plugin = make_plugin(tmp_path)
    frontmatter(plugin, rel, text)
    problems = plugin_problems(plugin)
    assert any(expect in p and rel in p for p in problems), problems
    assert usable_plugins(tmp_path) == {}


def test_a_symlinked_component_directory_is_checked_too(tmp_path: Path) -> None:
    plugin = make_plugin(tmp_path)
    frontmatter(plugin, "elsewhere/x/SKILL.md", "---\nhooks: {}\n---\n")
    (plugin / "skills" / "x").symlink_to(plugin / "elsewhere" / "x")
    assert any("hooks" in p for p in plugin_problems(plugin))


def test_ordinary_component_frontmatter_is_fine(tmp_path: Path) -> None:
    plugin = make_plugin(tmp_path)
    frontmatter(plugin, "commands/go.md", "---\ndescription: go\n---\nhi\n")
    frontmatter(plugin, "agents/a.md", "no frontmatter here\n")
    frontmatter(plugin, "commands/empty.md", "")
    assert plugin_problems(plugin) == []


@pytest.mark.parametrize(
    "break_it, expect",
    [
        (lambda p: (p / "settings.json").write_text("{}"), "settings.json"),
        (
            lambda p: manifest(p).write_text('{"name":"superpowers","Hooks":{}}'),
            "Hooks",
        ),
        (
            lambda p: manifest(p).write_text('{"name":"superpowers","MCPSERVERS":{}}'),
            "MCPSERVERS",
        ),
        (
            lambda p: manifest(p).write_text('{"name":"superpowers","LspServers":{}}'),
            "LspServers",
        ),
        (
            lambda p: manifest(p).write_text(
                '{"name":"superpowers","pad":"' + "x" * (1024 * 1024) + '"}'
            ),
            "1 MB",
        ),
    ],
)
def test_more_ways_a_plugin_could_run_code_are_rejected(
    tmp_path: Path, break_it, expect: str
) -> None:
    plugin = make_plugin(tmp_path)
    break_it(plugin)
    problems = plugin_problems(plugin)
    assert any(expect in p for p in problems), problems
    assert usable_plugins(tmp_path) == {}


def test_a_symlinked_plugin_reports_its_resolved_path(tmp_path: Path) -> None:
    real = make_plugin(tmp_path / "store")
    (tmp_path / "plugins").mkdir()
    (tmp_path / "plugins" / "superpowers").symlink_to(real)
    [info] = scan_plugins(tmp_path / "plugins")
    assert info.usable, info.problems
    assert info.path == real.resolve()
    assert usable_plugins(tmp_path / "plugins") == {"superpowers": real.resolve()}


@pytest.mark.parametrize(
    "rel, text, expect",
    [
        (".claude-plugin/plugin.json", "[" * 200000 + "]" * 200000, "plugin.json"),
        ("agents/a.md", "---\nx: " + "[" * 30000 + "\n---\n", "frontmatter"),
        ("agents/b.md", "---\nx: 2001-02-30\n---\n", "frontmatter"),
    ],
)
def test_pathologically_nested_or_odd_data_is_a_problem_not_a_crash(
    tmp_path: Path, rel: str, text: str, expect: str
) -> None:
    plugin = make_plugin(tmp_path)
    frontmatter(plugin, rel, text)
    problems = plugin_problems(plugin)
    assert any(expect in p for p in problems), problems


def test_an_unreadable_component_file_makes_the_plugin_unusable(
    tmp_path: Path, chmod000
) -> None:
    plugin = make_plugin(tmp_path)
    chmod000(plugin / "skills" / "writing-plans" / "SKILL.md")
    problems = plugin_problems(plugin)
    assert any("unreadable: skills/writing-plans/SKILL.md" in p for p in problems)
    assert usable_plugins(tmp_path) == {}
