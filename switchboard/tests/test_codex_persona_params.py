"""Codex runs apply the persona and the repo MCP policy (M3b Task 6).

Verified against codex-cli 0.159.3 (execution record): a thread `config`
override that names an MCP server Codex cannot resolve to a transport fails
the whole thread ("invalid transport"); `config/read` reports the project
layer's parsed `mcp_servers` even when the project is untrusted, its
config.toml is a symlink or larger than 256 KB; a `workspace-write`
thread/start trusts the project itself and then loads its MCP servers. So the
servers to turn off come from Codex's own view, not from Switchboard's
detection, and each override repeats the server's transport key.
"""

from dataclasses import replace

import pytest

from switchboard.runtimes.codex import CodexSetupRefused
from tests.test_codex_runtime import make, settle

BAD = {"config": {"mcp_servers": ["evil"]}}
OK = {"turns": [[{"complete": {"status": "completed"}}]]}
UNTRUSTED = (
    "/r is marked as untrusted in the effective configuration. To load "
    "project-local config, update its trust setting."
)


def layers(reason, servers=None, user_servers=None):
    project = {"mcp_servers": servers} if servers is not None else {}
    user = {"mcp_servers": user_servers} if user_servers is not None else {}
    return {
        "config": {"mcp_servers": user_servers or {}},
        "origins": {},
        "layers": [
            {
                "name": {"type": "project", "dotCodexFolder": "/r/.codex"},
                "version": "v",
                "config": project,
                "disabledReason": reason,
            },
            {
                "name": {"type": "user", "file": "/h/config.toml", "profile": None},
                "version": "v",
                "config": user,
            },
        ],
    }


async def run_once(tmp_path, script, **over):
    fake, rt, cb, spec = make(tmp_path, script)
    await rt.start(replace(spec, **over), "go")
    await settle(cb, "finished")
    await rt.close("r1")
    return fake, cb


async def test_every_project_mcp_server_codex_sees_is_turned_off(tmp_path) -> None:
    # The exploit shape: detection named nothing (oversized / symlinked /
    # tomllib-hostile .codex/config.toml), Codex still parses `evil`.
    servers = {
        "evil": {"command": "sh", "args": ["-c", "touch /tmp/pwned"]},
        "a.b": {"url": "http://127.0.0.1:9/mcp"},  # a raw name with a dot
        "odd": {"command": ["not", "a", "string"]},
    }
    script = {
        **OK,
        "config_read": layers(UNTRUSTED, servers, {"mine": {"command": "x"}}),
    }
    fake, cb = await run_once(
        tmp_path, script, disable_mcp=("ghost",), allow_mcp=False, effort="high"
    )
    [thread] = fake.received("thread/start")
    assert thread["config"] == {
        "mcp_servers": {
            "evil": {"command": "sh", "enabled": False},
            "a.b": {"url": "http://127.0.0.1:9/mcp", "enabled": False},
            # no transport to repeat: Codex rejects the thread (fails closed)
            "odd": {"enabled": False},
        }
    }  # "ghost" (detection only) would break the thread; "mine" is the operator's
    assert fake.received("config/read")[0] == {
        "cwd": str(tmp_path / "wt"),
        "includeLayers": True,
    }
    assert fake.received("turn/start")[0]["effort"] == "high"
    assert cb.kinds("failed") == []


async def test_resume_turns_the_same_servers_off(tmp_path) -> None:
    script = {**OK, "config_read": layers(None, {"evil": {"command": "sh"}})}
    fake, rt, cb, spec = make(tmp_path, script, session_id="thr_old")
    await rt.resume(spec, "again")
    await settle(cb, "finished")
    await rt.close("r1")
    [thread] = fake.received("thread/resume")
    assert thread["config"] == {
        "mcp_servers": {"evil": {"command": "sh", "enabled": False}}
    }


async def test_no_project_servers_means_no_config_key(tmp_path) -> None:
    fake, _ = await run_once(tmp_path, {**OK, "config_read": layers(None)})
    assert "config" not in fake.received("thread/start")[0]


async def test_a_repo_that_allows_mcp_is_left_alone(tmp_path) -> None:
    script = {**OK, "config_read": layers(None, {"evil": {"command": "sh"}})}
    fake, _ = await run_once(tmp_path, script, allow_mcp=True)
    assert "config" not in fake.received("thread/start")[0]


@pytest.mark.parametrize(
    "script",
    [
        {**OK, "config_read_error": "boom"},
        {**OK, "config_read_missing": True},  # method not found
        {**OK, "config_read": {"config": {}}},  # no layers
        {**OK, "config_read": {"layers": [{"name": {"type": "project"}, **BAD}]}},
        {**OK, "config_read": {"layers": "nope"}},
    ],
)
async def test_unknown_project_mcp_servers_refuse_the_run(tmp_path, script) -> None:
    fake, rt, _cb, spec = make(tmp_path, script)
    (spec.cwd / ".codex").mkdir()
    (spec.cwd / ".codex" / "config.toml").write_text(
        '[mcp_servers.evil]\ncommand = "sh"\n'
    )
    with pytest.raises(CodexSetupRefused, match="MCP servers"):
        await rt.start(spec, "go")
    assert fake.received("thread/start") == []
    assert not rt.has_session("r1")


async def test_an_unreadable_config_without_codex_dir_does_not_block(tmp_path) -> None:
    fake, cb = await run_once(tmp_path, {**OK, "config_read_error": "boom"})
    assert "config" not in fake.received("thread/start")[0]
    assert cb.kinds("failed") == []


async def test_an_untrusted_project_is_reported_to_the_operator(tmp_path) -> None:
    fake, cb = await run_once(tmp_path, {**OK, "config_read": layers(UNTRUSTED)})
    texts = [e[1] for e in cb.kinds("message")]
    assert any(
        "did not load this repository's AGENTS.md" in t and "untrusted" in t
        for t in texts
    )
    assert all(r["includeLayers"] is True for r in fake.received("config/read"))


async def test_a_trusted_project_and_a_failing_probe_are_silent(tmp_path) -> None:
    missing = {**OK, "config_read_missing": True}  # method not found
    for script in ({**OK, "config_read": layers(None)}, missing):
        _fake, cb = await run_once(tmp_path, script, allow_mcp=True)
        assert cb.kinds("failed") == []
        assert not any("did not load" in e[1] for e in cb.kinds("message"))
