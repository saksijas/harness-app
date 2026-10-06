from dataclasses import replace
from pathlib import Path

import pytest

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
    # M4S Task 19 (deliberate change; was ["project"]): the checkout's own
    # setup never loads; its instructions arrive as fenced data instead.
    assert o.setting_sources == []
    assert o.permission_mode == "default"
    assert not o.allowed_tools  # nothing auto-approved outside can_use_tool


# M3b Task 6 review, ruling 3. With system_prompt=None the SDK sends
# `--system-prompt ""`: M2/M3a workers ran with an EMPTY system prompt, not
# Claude Code's. Every new session gets the claude_code preset (the persona
# text appended when there is one); only a resumed pre-M3b session (no stored
# setup) keeps its old options, so a session is never changed mid-way.
# (Was test_defaults_match_the_m2_options: system_prompt None.)
CLAUDE_CODE = {"type": "preset", "preset": "claude_code"}


async def test_a_new_session_without_instructions_gets_claude_codes_prompt(
    tmp_path,
) -> None:
    o = await options_for(tmp_path)
    assert o.system_prompt == CLAUDE_CODE
    assert o.effort is None and o.plugins == []


def cli_args(options) -> list[str]:
    from dataclasses import replace as dc_replace

    from claude_agent_sdk._internal.transport.subprocess_cli import (
        SubprocessCLITransport,
    )

    t = SubprocessCLITransport("x", dc_replace(options, cli_path="/bin/claude"))
    return t._build_command()


async def test_the_preset_maps_to_the_cli_default_prompt(tmp_path) -> None:
    # SDK 0.2.162: preset without `append` -> no prompt flag (the CLI's own
    # prompt); with `append` -> --append-system-prompt; None -> "" (empty).
    args = cli_args(await options_for(tmp_path))
    assert "--system-prompt" not in args and "--append-system-prompt" not in args
    args = cli_args(await options_for(tmp_path, instructions="Be the Planner."))
    assert "--system-prompt" not in args
    assert args[args.index("--append-system-prompt") + 1] == "Be the Planner."


@pytest.mark.parametrize("instructions", ["", "You are the Builder."])
async def test_resuming_a_pre_m3b_session_keeps_its_old_options(
    tmp_path, instructions
) -> None:
    FakeClient.instances.clear()
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = Recorder()
    s = replace(
        spec(tmp_path, session_id="s-old"),
        instructions=instructions,
        legacy_setup=True,
    )
    await rt.resume(s, "again")
    o = FakeClient.instances[0].options
    assert o.resume == "s-old"
    # Every run without a stored setup was started by code whose Claude
    # runtime sent no persona text (instructions reached Claude only after
    # setups were stored): its session had the empty prompt, and keeps it.
    assert o.system_prompt is None
    args = cli_args(o)
    assert args[args.index("--system-prompt") + 1] == ""
    assert "--append-system-prompt" not in args


async def test_a_pre_m3b_run_that_lost_its_session_gets_the_preset(tmp_path) -> None:
    FakeClient.instances.clear()
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = Recorder()
    # session_id None: _deliver reopens with a fresh session (resume=None)
    await rt.resume(replace(spec(tmp_path), legacy_setup=True), "again")
    o = FakeClient.instances[0].options
    assert o.resume is None and o.system_prompt == CLAUDE_CODE


# M4S Task 12 (deliberate change; was test_a_repo_that_allows_mcp_gets_its_mcp_servers,
# strict_mcp_config False): every run is strict, and an allow_mcp repo's
# servers are passed by Switchboard after the pin check (test_mcp_pins.py);
# with no .mcp.json there are none.
async def test_a_repo_that_allows_mcp_stays_strict(tmp_path) -> None:
    o = await options_for(tmp_path, allow_mcp=True)
    assert o.strict_mcp_config is True and o.mcp_servers == {}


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
