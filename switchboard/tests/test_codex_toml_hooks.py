"""Codex hooks declared in `.codex/config.toml` are reported (M3b final
security review S2; decision 13: reported, never stripped).

codex-cli 0.159.3 loads project hooks (`HookSource: project`) from the
`hooks` table of the project's config.toml as well as from
`.codex/hooks.json`, in the same shape: event -> [ConfiguredHookMatcherGroup
{matcher, hooks: [{type: "command", command, ...}]}].

Failure modes pinned here:
1. Hooks in config.toml are not reported at all (the operator never sees a
   program the Codex worker will run).
2. A missing hook binary there is not a warning, as it is for hooks.json.
3. Odd shapes (a non-list event, a non-table group, a non-command handler,
   `managedDir`-style scalar keys) raise or are reported as commands.
4. An oversized or invalid config.toml raises instead of being a problem,
   or the count is not capped.
5. The hooks are stripped or the run is refused (decision 13 says report).
"""

from switchboard.config import RepoConfig
from switchboard.core.agent_setup import (
    MAX_FILE,
    MAX_HOOKS,
    describe_setup,
    detect_setup,
)

TOML = """
model = "x"

[hooks]
managedDir = "/nowhere"

[[hooks.PreToolUse]]
matcher = "shell"

[[hooks.PreToolUse.hooks]]
type = "command"
command = "/nowhere/audit --strict"
async = false

[[hooks.PreToolUse.hooks]]
type = "prompt"

[[hooks.Stop]]

[[hooks.Stop.hooks]]
type = "command"
command = "true"
async = false

[mcp_servers.docs]
command = "docs-mcp"
"""


def write(root, text: str) -> None:
    (root / ".codex").mkdir(parents=True, exist_ok=True)
    (root / ".codex" / "config.toml").write_text(text)


def test_config_toml_hooks_are_reported(tmp_path) -> None:
    write(tmp_path, TOML)
    setup = detect_setup(tmp_path)
    hooks = [h for h in setup.hooks if h.source == ".codex/config.toml"]
    assert [(h.event, h.matcher, h.command) for h in hooks] == [
        ("PreToolUse", "shell", "/nowhere/audit --strict"),
        ("Stop", None, "true"),
    ]
    assert hooks[0].exists is False and hooks[1].exists is True
    assert setup.mcp_codex == ("docs",)  # the rest of the file still parsed
    assert setup.problems == ()
    line = describe_setup(RepoConfig(alias="app", path=tmp_path), setup)
    assert "hooks 2" in line and "/nowhere/audit" in line  # missing binary warned


def test_both_codex_hook_files_are_reported(tmp_path) -> None:
    write(tmp_path, TOML)
    (tmp_path / ".codex" / "hooks.json").write_text(
        '{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "ls"}]}]}}'
    )
    sources = sorted(h.source for h in detect_setup(tmp_path).hooks)
    assert sources == [".codex/config.toml", ".codex/config.toml", ".codex/hooks.json"]


def test_odd_shapes_never_raise(tmp_path) -> None:
    for text in (
        "hooks = 3",
        "hooks = []",
        "[hooks]\nPreToolUse = 'x'",
        "[hooks]\nPreToolUse = [1, 'a']",
        "[[hooks.Stop]]\nhooks = 'x'",
        "[[hooks.Stop]]\n[[hooks.Stop.hooks]]\ntype = 'command'\ncommand = 3",
    ):
        write(tmp_path, text)
        setup = detect_setup(tmp_path)
        assert setup.hooks == (), text
        assert not any("detection failed" in p for p in setup.problems), text


def test_hooks_are_capped_and_bad_files_are_problems(tmp_path) -> None:
    many = "".join(
        f"[[hooks.Stop]]\n[[hooks.Stop.hooks]]\ntype = 'command'\ncommand = 'c{i}'\n"
        for i in range(MAX_HOOKS + 5)
    )
    write(tmp_path, many)
    assert len(detect_setup(tmp_path).hooks) == MAX_HOOKS
    write(tmp_path, "[hooks\n")
    assert "not valid TOML" in " ".join(detect_setup(tmp_path).problems)
    write(tmp_path, "# " + "x" * MAX_FILE + "\n" + TOML)
    setup = detect_setup(tmp_path)
    assert setup.hooks == () and "larger than" in " ".join(setup.problems)
