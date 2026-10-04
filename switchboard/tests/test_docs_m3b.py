"""The M3b docs say what an operator must do and what changed underneath.

Failure modes: an operator following the READMEs installs the stock
superpowers plugin (rejected: hooks/), never learns that repo MCP servers
are off, believes `switchboard codex-trust` is required on every account
(Codex writes trust itself on a build run), or misses that Claude workers now
get Claude Code's system prompt and that agent commits skip repo hooks.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT.parent / "docs" / "superpowers"


def test_readmes_document_what_an_operator_must_do() -> None:
    readme = (ROOT / "README.md").read_text()
    deploy = (ROOT / "deploy" / "README.md").read_text()
    for needle in (
        "Personas",
        "mode",
        ".switchboard/",
        "roles:",
        "allow_mcp",
        "plugin_dir",
        "enabledPlugins",
        "switchboard repo setup",
        "switchboard persona list",
        "switchboard codex-trust",
        "--mode",
        "--persona",
        "claude_code",
        "--strict-mcp-config",
        "skill_mcp_dependency_install",
        "Skill",
    ):
        assert needle in readme, needle
    for needle in (
        "plugin_dir",
        "hooks/",
        "trust_level",
        "switchboard codex-trust",
        "--exclude hooks",
        "/srv/switchboard/plugins",
        "workspace-write",
        "/srv/switchboard/repos",
        "include.path",
        "worktreeConfig",
        "readOnly",
    ):
        assert needle in deploy, needle


def test_the_config_example_names_the_m3b_keys() -> None:
    repos = (ROOT / "config.example" / "repos.yaml").read_text()
    settings = (ROOT / "config.example" / "switchboard.yaml").read_text()
    assert "roles:" in repos and "allow_mcp" in repos
    assert "switchboard repo setup" in repos
    assert "plugin_dir" in settings and "deploy/README.md" in settings


def test_the_execution_record_and_index_exist() -> None:
    record = DOCS / "plans" / "2026-10-02-switchboard-m3b-personas-execution.md"
    text = record.read_text()
    for needle in ("superseded", "system prompt", "Deviations", "Open items"):
        assert needle in text, needle
    index = (DOCS / "plans" / "README.md").read_text()
    assert record.name in index
    roadmap = (DOCS / "specs" / "2026-10-01-switchboard-roadmap.md").read_text()
    assert "As built (M3b)" in roadmap
