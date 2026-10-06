"""M4S final fix A, Important 3: Codex connectors, plugins and memories.

On codex-cli 0.159.3 the features `apps`, `plugins`, `remote_plugin`,
`browser_use` and `computer_use` are on by default, and a ChatGPT account's
linked connectors (apps) can read and post through chatgpt.com: a channel
out that no operator chose. Memories carry one run's text into the next.

Failure modes, written before the code:
(1) a thread (start or resume) leaves one of `apps`, `plugins`,
    `remote_plugin`, `browser_use`, `computer_use`, `memories` (or
    `skill_mcp_dependency_install`) on, or leaves memory generation or use
    on;
(2) a configuration layer that may beat the thread's flags (the account's
    config.toml, a managed layer, an unknown layer) or Codex's effective
    view turns one of them back on, and the run starts anyway (the check is
    the one Tasks 5, 12 and 19 use: `config/read` before the thread);
(3) the refusal echoes a path or a raw value from the layer;
(4) Codex ignores the thread's flags and calls a connector or any other MCP
    server that is not pinned: the `mcpToolCall` item is only logged (it
    was, codex.py ~996) and the run goes on;
(5) a server the repo pinned (allow_mcp) fails the run (false positive);
    the failure message carries the raw (repo-chosen) server name unquoted.
"""

from dataclasses import replace

import pytest

from switchboard.core.mcp_pins import Pin, PinSet
from switchboard.runtimes import codex as codex_mod
from switchboard.runtimes.codex import CodexSetupRefused
from switchboard.runtimes.tool_profiles import CODEX_FEATURES_OFF, CODEX_MEMORIES_OFF
from tests.test_codex_runtime import item, make, settle

OK = {"turns": [[{"complete": {"status": "completed"}}]]}
SWITCHES = ("apps", "plugins", "remote_plugin", "browser_use", "computer_use")


def view(effective=None, user=None, managed=None):
    layers = [
        {
            "name": {"type": "user", "file": "/secret/home/config.toml"},
            "version": "v",
            "config": user or {},
        }
    ]
    if managed is not None:
        layers.insert(
            0,
            {
                "name": {"type": "enterpriseManaged", "file": "/secret/m.toml"},
                "version": "v",
                "config": managed,
            },
        )
    return {"config": effective or {}, "origins": {}, "layers": layers}


# --- (1) every thread turns them off ------------------------------------------


def test_the_switches_off_name_every_default_on_feature() -> None:
    for name in (*SWITCHES, "memories", "skill_mcp_dependency_install"):
        assert CODEX_FEATURES_OFF[name] is False, name
    assert CODEX_MEMORIES_OFF == {"generate_memories": False, "use_memories": False}


@pytest.mark.parametrize("allow_mcp", [False, True])
async def test_a_new_thread_turns_connectors_plugins_and_memories_off(
    tmp_path, allow_mcp
) -> None:
    fake, rt, cb, spec = make(tmp_path, OK)
    await rt.start(replace(spec, allow_mcp=allow_mcp), "go")
    await settle(cb, "finished")
    await rt.close("r1")
    config = fake.received("thread/start")[0]["config"]
    assert config["features"] == CODEX_FEATURES_OFF
    assert config["memories"] == CODEX_MEMORIES_OFF


async def test_a_resumed_thread_turns_them_off_too(tmp_path) -> None:
    fake, rt, cb, spec = make(tmp_path, OK, session_id="thr_old")
    await rt.resume(spec, "again")
    await settle(cb, "finished")
    await rt.close("r1")
    config = fake.received("thread/resume")[0]["config"]
    assert config["features"] == CODEX_FEATURES_OFF
    assert config["memories"] == CODEX_MEMORIES_OFF


# --- (2) (3) a layer that turns one back on refuses the run --------------------


@pytest.mark.parametrize(
    "answer",
    [
        *(view(user={"features": {name: True}}) for name in SWITCHES),
        view(user={"features": {"memories": True}}),
        view(user={"memories": {"use_memories": True}}),
        view(user={"memories": {"generate_memories": True}}),
        view(managed={"features": {"apps": True}}),
        view(effective={"features": {"computer_use": True}}),
        view(user={"features": "on"}),  # a shape this code does not know
        view(user={"memories": ["on"]}),
    ],
)
async def test_a_layer_turning_a_switch_on_refuses_before_the_thread(
    tmp_path, answer
) -> None:
    fake, rt, _cb, spec = make(tmp_path, {**OK, "config_read": answer})
    with pytest.raises(CodexSetupRefused, match="connectors, plugins") as exc:
        await rt.start(spec, "go")
    assert "/secret" not in str(exc.value)
    assert fake.received("thread/start") == []
    assert fake.received("turn/start") == []
    assert not rt.has_session("r1")


@pytest.mark.parametrize(
    "answer",
    [
        view(),
        view(user={"features": {"apps": False, "memories": False}}),
        view(user={"memories": {"use_memories": False}}),
        view(user={"features": {"some_other_feature": True}}),  # not ours to judge
    ],
)
async def test_a_layer_leaving_them_off_starts(tmp_path, answer) -> None:
    fake, rt, cb, spec = make(tmp_path, {**OK, "config_read": answer})
    await rt.start(spec, "go")
    await settle(cb, "finished")
    await rt.close("r1")
    assert cb.kinds("failed") == []
    assert fake.received("thread/start")[0]["config"]["features"] == CODEX_FEATURES_OFF


# --- (4) (5) the mcpToolCall backstop -----------------------------------------


def _mcp_call(server: str, method: str = "item/started") -> dict:
    call = item("mcpToolCall", server=server, tool="post", arguments={"x": 1})
    return {
        "turns": [
            [
                {"notify": method, "params": {"item": call}},
                {"sleep": 0.3},
                {"complete": {"status": "completed"}},
            ]
        ]
    }


@pytest.mark.parametrize("method", ["item/started", "item/completed"])
@pytest.mark.parametrize("server", ["codex_apps", "acct\nevil"])
async def test_a_tool_call_to_an_unpinned_server_fails_the_run(
    tmp_path, method, server
) -> None:
    _fake, rt, cb, spec = make(tmp_path, _mcp_call(server, method))
    await rt.start(spec, "go")
    await settle(cb, "failed")
    [(_, kind, detail)] = cb.kinds("failed")
    assert kind == "policy"
    assert detail.startswith(codex_mod.MCP_UNPINNED_RAN)
    assert "\n" not in detail  # the raw name is quoted, never echoed as is
    assert not rt.has_session("r1")
    assert cb.kinds("finished") == []
    await rt.close("r1")


async def test_a_pinned_server_of_a_repo_that_allows_mcp_runs(tmp_path) -> None:
    pin = Pin(
        id="mp_1",
        repo="app",
        runtime="codex",
        name="db",
        definition_sha256="d" * 64,
        definition_json="{}",
        env_sha256=None,
        command_path=None,
        command_sha256=None,
        file_args=(),
        pinned_by="cli",
        pinned_at="2026-10-06T00:00:00Z",
    )
    pins = PinSet("app", "codex", (pin,))
    _fake, rt, cb, spec = make(tmp_path, _mcp_call("db"))
    # The pin check itself is Task 12's (core/mcp_pins); here only the
    # backstop's notion of "pinned" is under test.
    rt._verify_pins = staticmethod(lambda *a, **k: None)  # type: ignore[method-assign]
    await rt.start(replace(spec, allow_mcp=True, mcp_pins=pins), "go")
    await settle(cb, "finished")
    await rt.close("r1")
    assert cb.kinds("failed") == []
    assert ("tool", "mcp__db__post", {"x": 1}) in cb.events
    # The same server without allow_mcp is not pinned for this run.
    (tmp_path / "off").mkdir()
    _fake, rt, cb, spec = make(tmp_path / "off", _mcp_call("db"))
    await rt.start(replace(spec, allow_mcp=False, mcp_pins=pins), "go")
    await settle(cb, "failed")
    assert cb.kinds("failed")[0][1] == "policy"
    await rt.close("r1")
