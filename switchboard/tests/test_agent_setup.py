"""Repo-native setup detection and the per-run effective setup (M3b Task 5).

Failure modes, written before the code (Review Focus 1 and 2):
- platform shape: `enabledPlugins` turns the persona's plugin off, the repo
  ships its own role skills, `.agents/skills/x -> ../../.claude/skills/x`,
  project `.mcp.json` and `.codex/config.toml` MCP servers;
- jo-loans shape: hooks whose binary is absent on the worker host
  (`/Users/someone/.local/bin/graphify`), `$CLAUDE_PROJECT_DIR` commands,
  an unexpanded `$VAR`, `.codex/hooks.json`;
- invalid JSON / TOML, a 5 MB file, a settings file that is a symlink out of
  the repo, a skills directory that is a symlink out of the repo, a skill
  symlink to /etc, a SKILL.md that is a symlink out of the repo, skill
  directory names that are not plain names (`bad name`, `$(x)`), a root that
  does not exist: detection never raises and never reads outside the repo;
- a `roles` mapping to a skill the repo lacks, or that only Claude can see;
- the persona's plugin missing from, or unusable in, the operator plugin
  directory (stock superpowers ships hooks/): dropped with a reason, the run
  still starts;
- the setup is frozen at run start: editing the repo afterwards does not
  change a running run.
"""

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from switchboard.config import RepoConfig
from switchboard.core.agent_setup import (
    EffectiveSetup,
    codex_trust_toml,
    detect_setup,
    effective_setup,
)
from switchboard.core.personas import PersonaSnapshot
from tests import test_persona_resolution
from tests.test_plugins import make_plugin

duo = test_persona_resolution.duo  # the fixture: Claude + Codex fakes, seeded


def skill(root: Path, where: str, name: str) -> None:
    d = root / where / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: x\n---\n")


@pytest.fixture
def platform(tmp_path: Path) -> Path:
    r = tmp_path / "platform"
    (r / ".claude").mkdir(parents=True)
    (r / ".claude" / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"superpowers@claude-plugins-official": False}})
    )
    for n in ("platform-spec", "platform-implement", "platform-review"):
        skill(r, ".claude/skills", n)
    (r / ".agents" / "skills").mkdir(parents=True)
    for n in ("platform-spec", "platform-review"):
        (r / ".agents" / "skills" / n).symlink_to(f"../../.claude/skills/{n}")
    (r / "CLAUDE.md").write_text("rules")
    (r / "AGENTS.md").write_text("see CLAUDE.md")
    (r / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"linear": {}, "notion": {}}})
    )
    (r / ".codex").mkdir()
    (r / ".codex" / "config.toml").write_text(
        '[mcp_servers.linear]\nurl = "https://x"\n'
    )
    return r


def snap(role="plan", runtime="claude", capability="read_only", skills=(), plugins=()):
    return PersonaSnapshot(
        "p1", "P", role, runtime, None, None, "Persona text.",
        tuple(skills), tuple(plugins), capability, (), "plan",
    )  # fmt: skip


def repo(path: Path, **kw) -> RepoConfig:
    return RepoConfig(alias="platform", path=path, **kw)


def test_platform_shape_is_detected(platform: Path) -> None:
    s = detect_setup(platform)
    assert (s.claude_md, s.agents_md) == (True, True)
    assert s.claude_skills == ("platform-implement", "platform-review", "platform-spec")
    assert s.agents_skills == ("platform-review", "platform-spec")  # symlinks followed
    assert s.enabled_plugins == {"superpowers@claude-plugins-official": False}
    assert (s.mcp_claude, s.mcp_codex) == (("linear", "notion"), ("linear",))
    assert s.problems == ()


def test_repo_skill_replaces_the_default_plugin_and_says_why(
    platform: Path, tmp_path: Path
) -> None:
    plugins = tmp_path / "plugins"
    make_plugin(plugins)
    eff = effective_setup(
        snap(skills=["superpowers:writing-plans"], plugins=["superpowers"]),
        detect_setup(platform),
        repo(platform, roles={"plan": "platform-spec"}),
        plugins,
    )
    assert (eff.mapped_skill, eff.mapped_skill_found) == ("platform-spec", True)
    assert eff.plugin_paths == () and eff.listed_skills == ()
    assert eff.plugins_dropped == (
        ("superpowers", "disabled by the repo (enabledPlugins)"),
    )
    assert "`platform-spec`" in eff.instructions
    assert "superpowers" not in eff.instructions
    assert eff.instructions.startswith("Persona text.")
    assert "CLAUDE.md" in eff.instructions and ".switchboard/" in eff.instructions
    assert (eff.allow_mcp, eff.disable_mcp) == (False, ())  # claude: strict_mcp_config


def test_a_mapped_repo_skill_drops_an_enabled_plugin_too(
    platform: Path, tmp_path: Path
) -> None:
    (platform / ".claude" / "settings.json").write_text("{}")
    plugins = tmp_path / "plugins"
    make_plugin(plugins)
    eff = effective_setup(
        snap(skills=["superpowers:writing-plans"], plugins=["superpowers"]),
        detect_setup(platform),
        repo(platform, roles={"plan": "platform-spec"}),
        plugins,
    )
    assert eff.plugin_paths == () and eff.listed_skills == ()
    assert eff.plugins_dropped == (
        ("superpowers", "the repo ships its own plan skill 'platform-spec'"),
    )
    assert eff.warnings == ()  # a deliberate drop is not a warning


def test_without_a_mapping_the_persona_skills_and_plugin_are_the_fallback(
    tmp_path: Path,
) -> None:
    r = tmp_path / "plain"
    r.mkdir()
    plugins = tmp_path / "plugins"
    make_plugin(plugins)
    eff = effective_setup(
        snap(skills=["superpowers:writing-plans"], plugins=["superpowers"]),
        detect_setup(r),
        repo(r),
        plugins,
    )
    assert eff.plugin_paths == (str(plugins / "superpowers"),)
    assert eff.listed_skills == ("superpowers:writing-plans",)
    assert "superpowers:writing-plans" in eff.instructions
    assert eff.mapped_skill is None and eff.plugins_dropped == ()


def test_a_symlinked_plugin_loads_from_the_scanned_target(tmp_path: Path) -> None:
    r = tmp_path / "plain"
    r.mkdir()
    real = make_plugin(tmp_path / "elsewhere")
    plugins = tmp_path / "plugins"
    plugins.mkdir()
    (plugins / "superpowers").symlink_to(real)
    eff = effective_setup(
        snap(plugins=["superpowers"]), detect_setup(r), repo(r), plugins
    )
    assert eff.plugin_paths == (str(real.resolve()),)


def test_a_disabled_plugin_without_a_mapping_is_dropped(
    platform: Path, tmp_path: Path
) -> None:
    plugins = tmp_path / "plugins"
    make_plugin(plugins)
    eff = effective_setup(
        snap(skills=["superpowers:writing-plans"], plugins=["superpowers"]),
        detect_setup(platform),
        repo(platform),
        plugins,
    )
    assert eff.plugin_paths == () and eff.listed_skills == ()
    assert "enabledPlugins" in eff.plugins_dropped[0][1]


def test_missing_or_unusable_plugin_is_dropped_not_fatal(tmp_path: Path) -> None:
    r = tmp_path / "plain"
    r.mkdir()
    plugins = tmp_path / "plugins"
    bad = make_plugin(plugins)
    (bad / "hooks").mkdir()
    eff = effective_setup(
        snap(skills=["superpowers:x"], plugins=["superpowers", "ghost"]),
        detect_setup(r),
        repo(r),
        plugins,
    )
    reasons = dict(eff.plugins_dropped)
    assert "hooks/" in reasons["superpowers"] and "not found" in reasons["ghost"]
    assert eff.plugin_paths == () and eff.listed_skills == ()
    assert len(eff.warnings) == 2
    no_dir = effective_setup(
        snap(plugins=["superpowers"]), detect_setup(r), repo(r), None
    )
    assert "no operator plugin directory" in dict(no_dir.plugins_dropped)["superpowers"]


def test_codex_cannot_see_a_skill_that_only_lives_in_dot_claude(platform: Path) -> None:
    s = detect_setup(platform)
    ok = effective_setup(
        snap("build", "codex", "build"),
        s,
        repo(platform, roles={"build": "platform-review"}),
        None,
    )
    assert ok.mapped_skill_found
    hidden = effective_setup(
        snap("build", "codex", "build"),
        s,
        repo(platform, roles={"build": "platform-implement"}),
        None,
    )
    assert not hidden.mapped_skill_found
    assert any(".agents/skills" in w for w in hidden.warnings)
    assert "platform-implement" not in hidden.instructions
    claude = effective_setup(
        snap("build", "claude", "build"),
        s,
        repo(platform, roles={"build": "platform-implement"}),
        None,
    )
    assert claude.mapped_skill_found
    absent = effective_setup(
        snap("build", "claude", "build"),
        s,
        repo(platform, roles={"build": "nope"}),
        None,
    )
    assert not absent.mapped_skill_found
    assert any("no such skill" in w for w in absent.warnings)


def test_mcp_is_off_unless_the_repo_allows_it(platform: Path) -> None:
    s = detect_setup(platform)
    off = effective_setup(snap("build", "codex", "build"), s, repo(platform), None)
    assert (off.allow_mcp, off.disable_mcp) == (False, ("linear",))
    on = effective_setup(
        snap("build", "codex", "build"), s, repo(platform, allow_mcp=True), None
    )
    assert (on.allow_mcp, on.disable_mcp) == (True, ())


def test_odd_repo_files_never_break_detection(tmp_path: Path) -> None:
    r = tmp_path / "odd"
    (r / ".claude" / "skills").mkdir(parents=True)
    (r / ".claude" / "settings.json").write_text("{not json")
    (r / ".mcp.json").write_text("x" * (5 * 1024 * 1024))
    (r / ".codex").mkdir()
    (r / ".codex" / "config.toml").write_text("= nope")
    skill(r, ".claude/skills", "good")
    skill(r, ".claude/skills", "bad name")
    skill(r, ".claude/skills", "$(x)")
    (r / ".claude" / "skills" / "leak").symlink_to("/etc")
    outside = tmp_path / "outside-skill"
    outside.mkdir()
    (outside / "SKILL.md").write_text("---\nname: smuggled\n---\n")
    (r / ".claude" / "skills" / "smuggled").mkdir()
    (r / ".claude" / "skills" / "smuggled" / "SKILL.md").symlink_to(
        outside / "SKILL.md"
    )
    s = detect_setup(r)
    assert s.claude_skills == ("good",)
    assert len(s.problems) == 3 and any("settings.json" in p for p in s.problems)
    assert detect_setup(tmp_path / "nowhere") == detect_setup(tmp_path / "nowhere")


def test_setup_files_and_dirs_that_leave_the_repo_are_not_read(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    (secret / "skills" / "stolen").mkdir(parents=True)
    (secret / "skills" / "stolen" / "SKILL.md").write_text("x")
    (secret / "agents").mkdir()
    (secret / "agents" / "spy.md").write_text("x")
    (secret / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"x@y": False}})
    )
    r = tmp_path / "r"
    (r / ".claude").mkdir(parents=True)
    (r / ".claude" / "skills").symlink_to(secret / "skills")
    (r / ".claude" / "agents").symlink_to(secret / "agents")
    (r / ".claude" / "settings.json").symlink_to(secret / "settings.json")
    (r / ".agents").symlink_to(secret)
    s = detect_setup(r)
    assert (s.claude_skills, s.agents_skills, s.claude_agents) == ((), (), ())
    assert s.enabled_plugins == {}
    assert any("settings.json" in p and "inside the repo" in p for p in s.problems)


def test_hooks_with_missing_binaries_are_reported_not_removed(tmp_path: Path) -> None:
    r = tmp_path / "loans"
    (r / ".claude").mkdir(parents=True)
    (r / "bin").mkdir()
    (r / "bin" / "ok.sh").write_text("#!/bin/sh\n")
    (r / "bin" / "ok.sh").chmod(0o755)

    def hook(c: str) -> dict:
        return {"matcher": "Bash", "hooks": [{"type": "command", "command": c}]}

    (r / ".claude" / "settings.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        hook("/Users/someone/.local/bin/graphify hook-guard search"),
                        hook("$CLAUDE_PROJECT_DIR/bin/ok.sh"),
                        hook("$UNSET/x"),
                        hook("definitely-not-a-binary-xyz"),
                    ]
                }
            }
        )
    )
    (r / ".codex").mkdir()
    (r / ".codex" / "hooks.json").write_text(
        json.dumps({"hooks": {"Stop": [hook("/nowhere/codex-hook")]}})
    )
    s = detect_setup(r)
    assert [(h.binary.split("/")[-1], h.exists) for h in s.hooks] == [
        ("graphify", False),
        ("ok.sh", True),
        ("x", None),
        ("definitely-not-a-binary-xyz", False),
        ("codex-hook", False),
    ]
    assert s.hooks[-1].source == ".codex/hooks.json"
    eff = effective_setup(snap("build", capability="build"), s, repo(r), None)
    assert sum("hook" in w for w in eff.warnings) == 3
    assert eff.repo["hooks"][0]["binary"].endswith("graphify")


def test_roles_mapping_is_validated(tmp_path: Path) -> None:
    for bad in ({"boss": "x"}, {"plan": "a b"}, {"plan": "*"}):
        with pytest.raises(ValidationError):
            RepoConfig(alias="a", path=tmp_path, roles=bad)
    ok = RepoConfig(alias="a", path=tmp_path, roles={"plan": "platform-spec"})
    assert (ok.roles, ok.allow_mcp) == ({"plan": "platform-spec"}, False)


def test_effective_setup_round_trips_and_trust_toml(platform: Path) -> None:
    eff = effective_setup(
        snap(),
        detect_setup(platform),
        repo(platform, roles={"plan": "platform-spec"}),
        None,
    )
    assert EffectiveSetup.from_json(eff.to_json()) == eff
    assert (
        codex_trust_toml([repo(platform)])
        == f'[projects."{platform}"]\ntrust_level = "trusted"\n'
    )


def _platform_repo(duo) -> Path:
    """The duo repo gains platform's own planning skill and roles mapping."""
    root = duo.config.repos[0].path
    skill(root, ".claude/skills", "platform-spec")
    (root / ".claude" / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"superpowers@claude-plugins-official": False}})
    )
    from tests.test_worktrees import git

    git("add", ".", cwd=root)
    git(
        "-c", "user.email=t@t", "-c", "user.name=t",
        "commit", "-m", "platform setup", cwd=root,
    )  # fmt: skip
    duo.config.repos[0] = duo.config.repos[0].model_copy(
        update={"roles": {"plan": "platform-spec"}}
    )
    return root


async def test_a_run_freezes_its_setup_at_start(duo) -> None:
    _platform_repo(duo)
    task = duo.core.create_task("t", "app", mode="plan")
    run = await duo.manager.start_task(task.id)
    eff = EffectiveSetup.from_json(run.setup_json)
    assert (eff.mapped_skill, eff.mapped_skill_found) == ("platform-spec", True)
    assert dict(eff.plugins_dropped)["superpowers"].startswith("disabled by the repo")
    spec = duo.manager._spec(run)
    assert "`platform-spec`" in spec.instructions
    assert spec.instructions.startswith("You are the Planner")
    assert (spec.plugins, spec.skills, spec.allow_mcp) == ((), (), False)
    # The worker's worktree is edited after start: the run keeps its setup.
    (Path(run.worktree) / ".claude" / "settings.json").write_text("{}")
    assert duo.manager._spec(duo.core.get_run(run.id)) == spec


async def test_a_persona_plugin_that_cannot_load_does_not_stop_the_run(
    duo, tmp_path: Path
) -> None:
    plugins = tmp_path / "operator-plugins"
    stock = make_plugin(plugins)  # stock superpowers ships hooks/
    (stock / "hooks").mkdir()
    duo.config.settings.plugin_dir = plugins
    task = duo.core.create_task("t", "app", mode="code")
    run = await duo.manager.start_task(task.id)
    assert run.status == "running"
    eff = EffectiveSetup.from_json(run.setup_json)
    assert "hooks/" in dict(eff.plugins_dropped)["superpowers"]
    spec = duo.manager._spec(run)
    assert (spec.plugins, spec.skills) == ((), ())
    assert "superpowers" not in spec.instructions
    # A usable copy of the plugin is loaded by absolute path.
    (stock / "hooks").rmdir()
    later = await duo.manager.start_task(duo.core.create_task("u", "app").id)
    spec = duo.manager._spec(later)
    assert spec.plugins == (str(stock),)
    assert spec.skills and all(s.startswith("superpowers:") for s in spec.skills)


async def test_a_run_without_a_setup_keeps_its_old_behaviour(duo) -> None:
    task = duo.core.create_task("t", "app", mode="code")
    run = await duo.manager.start_task(task.id)
    with duo.core.tx() as db:
        db.execute("UPDATE runs SET setup_json = NULL WHERE id = ?", (run.id,))
    spec = duo.manager._spec(duo.core.get_run(run.id))
    assert spec.instructions.startswith("You are the Builder")
    assert "This repository has its own agent setup" not in spec.instructions
    assert (spec.plugins, spec.allow_mcp, spec.disable_mcp) == ((), True, ())
