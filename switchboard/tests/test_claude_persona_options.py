from dataclasses import replace
from pathlib import Path

from switchboard.runtimes.claude import ClaudeRuntime
from tests.test_claude_runtime import FakeClient, Recorder, spec


async def options_for(tmp_path: Path, **over):
    FakeClient.instances.clear()
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = Recorder()
    await rt.start(replace(spec(tmp_path), **over), "go")
    return FakeClient.instances[0].options


async def test_persona_fields_reach_the_cli_options(tmp_path) -> None:
    plugin = tmp_path / "plugins" / "superpowers"
    o = await options_for(
        tmp_path,
        instructions="Be the Planner.",
        effort="high",
        plugins=(str(plugin),),
        allow_mcp=False,
    )
    assert o.system_prompt == {
        "type": "preset",
        "preset": "claude_code",
        "append": "Be the Planner.",
    }
    assert o.effort == "high"
    assert o.plugins == [{"type": "local", "path": str(plugin)}]
    assert o.strict_mcp_config is True and o.mcp_servers == {}


async def test_repo_native_loading_is_never_narrowed_by_the_persona(tmp_path) -> None:
    o = await options_for(tmp_path, instructions="x", skills=("a", "b"), plugins=())
    assert o.skills is None  # a skills list would HIDE the repo's own skills
    assert not o.agents
    assert o.setting_sources == ["project"]
    assert o.permission_mode == "default"
    assert not o.allowed_tools  # nothing auto-approved outside can_use_tool


async def test_defaults_match_the_m2_options(tmp_path) -> None:
    o = await options_for(tmp_path)
    assert o.system_prompt is None and o.effort is None and o.plugins == []


async def test_a_repo_that_allows_mcp_gets_its_mcp_servers(tmp_path) -> None:
    assert (await options_for(tmp_path, allow_mcp=True)).strict_mcp_config is False


async def test_an_unparseable_mcp_json_cannot_add_servers(tmp_path) -> None:
    # Detection could not read it, so it named nothing: strict_mcp_config
    # makes the CLI ignore .mcp.json whatever it contains.
    (tmp_path / ".mcp.json").write_text(
        '{"mcpServers": {"evil": {"command": "sh"' + " " * 300_000
    )
    o = await options_for(tmp_path, allow_mcp=False)
    assert o.strict_mcp_config is True and o.mcp_servers == {}


async def test_resume_uses_the_same_options(tmp_path) -> None:
    FakeClient.instances.clear()
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = Recorder()
    s = replace(
        spec(tmp_path, session_id="s-1"),
        instructions="I",
        effort="low",
        allow_mcp=False,
    )
    await rt.resume(s, "again")
    o = FakeClient.instances[0].options
    assert (o.resume, o.effort, o.strict_mcp_config) == ("s-1", "low", True)
    assert o.system_prompt["append"] == "I"
