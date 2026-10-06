"""Codex runs apply the persona and the repo MCP policy (M3b Task 6).

Verified against codex-cli 0.159.3 (execution record): a thread `config`
override that names an MCP server Codex cannot resolve to a transport fails
the whole thread ("invalid transport"); `config/read` reports the project
layer's parsed `mcp_servers` even when the project is untrusted, its
config.toml is a symlink or larger than detection's 256 KB cap
(agent_setup.MAX_FILE; verified with a 300 KB file); a `workspace-write`
thread/start trusts the project itself and then loads its MCP servers. So the
servers to turn off come from Codex's own view, not from Switchboard's
detection, and each override repeats the server's transport key.
"""

from dataclasses import replace

import pytest

from switchboard.runtimes.codex import CodexSetupRefused
from switchboard.runtimes.repo_context import codex_config  # M4S Task 19
from switchboard.runtimes.tool_profiles import (  # M4S final fix A
    CODEX_FEATURES_OFF,
    CODEX_MEMORIES_OFF,
)
from tests.test_codex_runtime import make, settle

BAD = {"config": {"mcp_servers": ["evil"]}}
OK = {"turns": [[{"complete": {"status": "completed"}}]]}
# Ruling 7: with repo MCP servers off, a skill may not install MCP servers
# it depends on (feature `skill_mcp_dependency_install`, stable and on by
# default in codex-cli 0.159.3).
NO_SKILL_MCP_INSTALL = {"features": {"skill_mcp_dependency_install": False}}
# M4S final fix A (deliberate change): every thread also turns connectors,
# plugins, browser and computer use and memories off (`features` holds the
# skill switch above, and `memories` is new).
NO_SKILL_MCP_INSTALL = {"features": CODEX_FEATURES_OFF, "memories": CODEX_MEMORIES_OFF}
# M4S Task 5: every thread turns Codex web search off.
WEB_OFF = {"web_search": "disabled"}
UNTRUSTED = (
    "/r is marked as untrusted in the effective configuration. To load "
    "project-local config, update its trust setting."
)


# M4S Task 19: every thread marks the checkout (`make`'s `wt`) and its
# repository (`repo`) untrusted, AGENTS.md and the repo's skills off.
def untrusted(tmp_path):
    return codex_config(tmp_path / "wt", tmp_path / "repo" / ".git")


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
            # M4S Task 12 (deliberate change): the account's own server
            # ("mine", user layer) is turned off too; it used to load.
            "mine": {"command": "x", "enabled": False},
        },
        **NO_SKILL_MCP_INSTALL,
        **WEB_OFF,
        **untrusted(tmp_path),  # M4S Task 19 (deliberate change)
    }  # "ghost" (detection only) would break the thread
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
        "mcp_servers": {"evil": {"command": "sh", "enabled": False}},
        **NO_SKILL_MCP_INSTALL,
        **WEB_OFF,
        **untrusted(tmp_path),  # M4S Task 19 (deliberate change)
    }


async def test_no_project_servers_means_no_mcp_servers_key(tmp_path) -> None:
    fake, _ = await run_once(tmp_path, {**OK, "config_read": layers(None)})
    assert fake.received("thread/start")[0]["config"] == {
        **NO_SKILL_MCP_INSTALL,
        **WEB_OFF,
        **untrusted(tmp_path),  # M4S Task 19 (deliberate change)
    }


# M4S Task 12 (deliberate change; was test_a_repo_that_allows_mcp_is_left_alone,
# config == WEB_OFF): allow_mcp loads only pinned servers, so an unpinned repo
# server is turned off, and skills never install MCP servers.
async def test_a_repo_that_allows_mcp_still_turns_off_unpinned_servers(
    tmp_path,
) -> None:
    script = {**OK, "config_read": layers(None, {"evil": {"command": "sh"}})}
    fake, _ = await run_once(tmp_path, script, allow_mcp=True)
    assert fake.received("thread/start")[0]["config"] == {
        "mcp_servers": {"evil": {"command": "sh", "enabled": False}},
        **NO_SKILL_MCP_INSTALL,
        **WEB_OFF,
        **untrusted(tmp_path),  # M4S Task 19 (deliberate change)
    }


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


@pytest.mark.parametrize(
    "script",
    [
        {**OK, "config_read_error": "boom"},
        {**OK, "config_read_missing": True},
        {**OK, "config_read": {"config": {}}},
    ],
)
async def test_an_unreadable_config_refuses_even_without_codex_dir(
    tmp_path, script
) -> None:
    # Ruling 6 (was: allowed when the worktree had no .codex/). Codex also
    # reads config the worktree check never saw (a parent directory's
    # .codex/, a git root above the worktree).
    fake, rt, _cb, spec = make(tmp_path, script)
    assert not (spec.cwd / ".codex").exists()
    with pytest.raises(CodexSetupRefused, match="MCP servers"):
        await rt.start(spec, "go")
    assert fake.received("thread/start") == []
    assert not rt.has_session("r1")


# M4S Task 5 (deliberate change): an unreadable config used not to matter
# when the repo allows MCP servers. Web search is checked against Codex's view
# for every run, so it now refuses the run (fail closed), before any thread.
async def test_an_unreadable_config_refuses_even_when_mcp_is_allowed(
    tmp_path,
) -> None:
    fake, rt, _cb, spec = make(tmp_path, {**OK, "config_read_error": "boom"})
    with pytest.raises(CodexSetupRefused, match="web search"):
        await rt.start(replace(spec, allow_mcp=True), "go")
    assert fake.received("thread/start") == []


# M4S Task 19 (deliberate change; was test_an_untrusted_project_is_reported_to
# _the_operator, which expected the "did not load this repository's
# AGENTS.md" note): every thread is untrusted by design and the repo's
# instructions arrive from the base branch, so the note would be noise.
async def test_an_untrusted_project_is_no_longer_reported(tmp_path) -> None:
    fake, cb = await run_once(tmp_path, {**OK, "config_read": layers(UNTRUSTED)})
    texts = [e[1] for e in cb.kinds("message")]
    assert not any("did not load" in t for t in texts)
    assert cb.kinds("failed") == []
    assert all(r["includeLayers"] is True for r in fake.received("config/read"))


async def test_a_trusted_project_and_a_failing_probe_are_silent(tmp_path) -> None:
    # M4S Task 5 (deliberate change): a config/read that is not answered at
    # all now refuses the run before the thread (web search cannot be
    # checked), so only the trusted project is left to be silent here.
    _fake, cb = await run_once(
        tmp_path, {**OK, "config_read": layers(None)}, allow_mcp=True
    )
    assert cb.kinds("failed") == []
    assert not any("did not load" in e[1] for e in cb.kinds("message"))


# Ruling 2: only the layer types codex-cli 0.159.3 has (schema
# ConfigLayerSource) are understood; anything else may be a project layer
# under a new name, so the run is refused.
OPERATOR_LAYERS = (
    "packagedDefaults",
    "mdm",
    "system",
    "enterpriseManaged",
    "user",
    "sessionFlags",
    "legacyManagedConfigTomlFromFile",
    "legacyManagedConfigTomlFromMdm",
)


# M4S Task 12 (deliberate change; was test_every_known_operator_layer_is_left_alone,
# which expected only the project's `evil` off): every known layer is still
# accepted, but its servers are turned off now, except Switchboard's own
# session flags (spec §6.1, audit 4b).
async def test_every_known_operator_layer_is_accepted_and_turned_off(
    tmp_path,
) -> None:
    srv = {"command": "x"}
    result = layers(None, {"evil": {"command": "sh"}})
    result["layers"] += [
        {"name": {"type": t}, "version": "v", "config": {"mcp_servers": {t: srv}}}
        for t in OPERATOR_LAYERS
    ]
    fake, cb = await run_once(tmp_path, {**OK, "config_read": result})
    assert fake.received("thread/start")[0]["config"]["mcp_servers"] == {
        "evil": {"command": "sh", "enabled": False},
        **{
            t: {"command": "x", "enabled": False}
            for t in OPERATOR_LAYERS
            if t != "sessionFlags"
        },
    }
    assert cb.kinds("failed") == []


@pytest.mark.parametrize(
    "layer",
    [
        {"name": {"type": "projectLocal"}, "config": {}},
        {"name": {"type": "workspace"}, "config": {"mcp_servers": {}}},
        {"name": {}, "config": {}},  # no type
        {"name": {"type": None}, "config": {}},
        {"name": {"type": "project"}, "config": None},
        {"name": {"type": "project"}},  # config missing
        {"name": {"type": "project"}, "config": "x"},
        {"name": {"type": "project"}, "config": {"mcp_servers": None}},
    ],
)
async def test_an_unknown_layer_shape_refuses_the_run(tmp_path, layer) -> None:
    result = layers(None)
    result["layers"].append({"version": "v", **layer})
    fake, rt, _cb, spec = make(tmp_path, {**OK, "config_read": result})
    with pytest.raises(CodexSetupRefused, match="MCP servers"):
        await rt.start(spec, "go")
    assert fake.received("thread/start") == []


# M4S Task 12 (deliberate change; was
# test_an_unknown_layer_does_not_matter_when_mcp_is_allowed): the overrides
# are computed for every run, so an unknown layer refuses it whatever the
# repo allows (its servers could not be turned off).
async def test_an_unknown_layer_refuses_even_when_mcp_is_allowed(tmp_path) -> None:
    result = layers(None)
    result["layers"].append({"name": {"type": "projectLocal"}, "config": None})
    fake, rt, _cb, spec = make(tmp_path, {**OK, "config_read": result})
    with pytest.raises(CodexSetupRefused, match="MCP servers"):
        await rt.start(replace(spec, allow_mcp=True), "go")
    assert fake.received("thread/start") == []


# Ruling 4: the run says which servers were actually turned off (the setup
# report's disable_mcp is only what detection found).
async def test_the_servers_turned_off_are_posted_to_the_run(tmp_path) -> None:
    servers = {"evil": {"command": "sh"}, "a.b": {"url": "http://x"}}
    script = {**OK, "config_read": layers(None, servers)}
    _fake, cb = await run_once(tmp_path, script, disable_mcp=("ghost",))
    notes = [e[1] for e in cb.kinds("message") if "MCP servers" in e[1]]
    assert notes == [
        "[switchboard] turned off this repository's Codex MCP servers "
        '(allow_mcp is false): "evil", "a.b"'
    ]


async def test_no_note_when_nothing_was_turned_off(tmp_path) -> None:
    _fake, cb = await run_once(tmp_path, {**OK, "config_read": layers(None)})
    assert not [e for e in cb.kinds("message") if "MCP servers" in e[1]]
    # M4S Task 12 (deliberate change): was an unpinned `evil` with allow_mcp,
    # which is turned off (and noted) now; nothing to turn off stays silent.
    allowed = {**OK, "config_read": layers(None)}
    (tmp_path / "b").mkdir()
    _fake, cb = await run_once(tmp_path / "b", allowed, allow_mcp=True)
    assert not [e for e in cb.kinds("message") if "MCP servers" in e[1]]


async def test_a_hostile_server_name_is_quoted_and_capped(tmp_path) -> None:
    servers = {"x\n[switchboard] fake" + "y" * 500: {"command": "sh"}}
    servers |= {f"s{i}": {"command": "sh"} for i in range(30)}
    script = {**OK, "config_read": layers(None, servers)}
    _fake, cb = await run_once(tmp_path, script)
    [note] = [e[1] for e in cb.kinds("message") if "MCP servers" in e[1]]
    assert "\n" not in note and len(note) < 1200  # one line, bounded
    assert '"x\\n[switchboard] fake' in note  # JSON-quoted, escaped
    assert note.endswith("and 11 more")


# Ruling 5: the trust probe runs when a thread starts, not on every resume.
async def test_resume_does_not_repeat_the_trust_probe(tmp_path) -> None:
    script = {**OK, "config_read": layers(UNTRUSTED)}
    fake, rt, cb, spec = make(tmp_path, script, session_id="thr_old")
    await rt.resume(spec, "again")
    await settle(cb, "finished")
    await rt.close("r1")
    assert not any("did not load" in e[1] for e in cb.kinds("message"))
    # M4S Task 19 (deliberate change; was 1, the MCP read only): plus the
    # trust backstop's read once the thread exists, on resume too.
    assert len(fake.received("config/read")) == 2


# Ruling 7: on start and on resume (M4S Task 12: for every run, allow_mcp
# included; was only while repo MCP servers are off).
async def test_skill_mcp_installs_are_off_with_mcp_on_start_and_resume(
    tmp_path,
) -> None:
    script = {**OK, "config_read": layers(None)}
    fake, _ = await run_once(tmp_path, script)
    assert fake.received("thread/start")[0]["config"] == {
        **NO_SKILL_MCP_INSTALL,
        **WEB_OFF,
        **untrusted(tmp_path),  # M4S Task 19 (deliberate change)
    }
    (tmp_path / "b").mkdir()
    (tmp_path / "c").mkdir()
    fake, rt, cb, spec = make(tmp_path / "b", script, session_id="thr_old")
    await rt.resume(spec, "again")
    await settle(cb, "finished")
    await rt.close("r1")
    assert fake.received("thread/resume")[0]["config"] == {
        **NO_SKILL_MCP_INSTALL,
        **WEB_OFF,
        **untrusted(tmp_path / "b"),  # M4S Task 19 (deliberate change)
    }
    fake, _ = await run_once(tmp_path / "c", script, allow_mcp=True)
    # M4S Task 12 (deliberate change; was WEB_OFF only): on every run.
    assert fake.received("thread/start")[0]["config"] == {
        **NO_SKILL_MCP_INSTALL,
        **WEB_OFF,
        **untrusted(tmp_path / "c"),  # M4S Task 19 (deliberate change)
    }
