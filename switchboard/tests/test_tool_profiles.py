# switchboard/tests/test_tool_profiles.py
"""M4S Task 5: per-role tool profiles in the persona snapshot, web tools off,
Codex web search off (spec §4; audit 4d, 5c).

Failure modes, written before the code:
1. a seed persona's snapshot (planner, builder, reviewer, stack reviewer)
   carries no profile, the wrong one, or one with WebFetch, WebSearch or Task;
2. an old snapshot JSON (no `tools`/`codex` keys, every run started before
   M4S) fails to load, loads with an empty profile, or with the build profile
   for a read-only run; an unknown capability gets the build profile (it must
   fail closed to read-only); the legacy (no persona) snapshot has none;
3. the snapshot's profile never reaches `RunSpec.tools`, or a resumed run
   gets another one;
4. `decide` asks (or allows) WebFetch/WebSearch instead of denying, for
   either capability, or an `auto_allow_commands` entry lets one through;
5. Claude options carry no `tools=` (every built-in tool, Task and the web
   tools included), the wrong profile for the capability, or a web tool;
   `can_use_tool` turns a WebFetch into an operator question;
6. Codex: the thread `config` lacks `web_search: "disabled"` on start or on
   resume, or loses it when the repo allows MCP servers;
7. Codex: a config layer or the effective config that turns web search on
   (`web_search = "live"`, `tools.web_search = true`) is accepted, or an
   unreadable/unknown `config/read` answer is (fail closed), and the refusal
   comes after the thread started or echoes a raw layer path;
   `tools.web_search = false` or no setting at all is refused (it must run:
   our thread override is then the only setter);
8. a `webSearch` stream item (the key ignored by this Codex) does not fail
   the run, fails it under another kind, or leaves the session open.
"""

import json
from dataclasses import replace

import pytest
from claude_agent_sdk import PermissionResultDeny, ToolPermissionContext

from switchboard.core import persona_resolve
from switchboard.core.personas import PersonaSnapshot
from switchboard.runtimes import tool_profiles
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.codex import CodexSetupRefused
from switchboard.runtimes.policy import decide
from switchboard.runtimes.tool_profiles import (
    BUILD_TOOLS,
    CODEX_SETTINGS,
    ORCHESTRATOR_TOOLS,
    READ_ONLY_TOOLS,
    WEB_TOOLS,
    profile_for,
)
from tests.test_claude_capability import open_run
from tests.test_claude_runtime import FakeClient, Recorder, spec
from tests.test_codex_runtime import item, make, settle
from tests.test_persona_resolution import duo, pid  # noqa: F401 (fixture)

OK = {"turns": [[{"complete": {"status": "completed"}}]]}
OFF = {"web_search": "disabled"}


# --- 1, 2: profiles and the snapshot -------------------------------------


def test_profiles_never_hold_web_tools_or_subagents() -> None:
    for profile in (BUILD_TOOLS, READ_ONLY_TOOLS, ORCHESTRATOR_TOOLS):
        assert not set(profile) & (WEB_TOOLS | {"Task", "Agent"})
        assert len(set(profile)) == len(profile)
    assert {"WebFetch", "WebSearch"} == WEB_TOOLS
    assert CODEX_SETTINGS == OFF


def test_profile_for_fails_closed() -> None:
    assert profile_for("build") == BUILD_TOOLS
    for capability in ("read_only", "", "BUILD", "yolo"):
        assert profile_for(capability) == READ_ONLY_TOOLS


@pytest.mark.parametrize(
    "mode, name, profile",
    [
        ("plan", "Planner", READ_ONLY_TOOLS),
        ("code", "Builder", BUILD_TOOLS),
        ("deliver", "Builder", BUILD_TOOLS),
        ("review", "Reviewer", READ_ONLY_TOOLS),
        ("review_stack", "Stack Reviewer", READ_ONLY_TOOLS),
    ],
)
def test_seed_persona_snapshots_carry_their_profile(duo, mode, name, profile) -> None:  # noqa: F811
    task = duo.core.create_task("t", "app", mode=mode)
    for snap in (
        persona_resolve.snapshot_for(
            duo.core, task, "codex" if name == "Reviewer" else "claude"
        ),
        persona_resolve.snapshot_for_persona(duo.core, pid(duo.core, name), mode),
    ):
        assert snap.name == name
        assert snap.tools == profile
        assert snap.codex == CODEX_SETTINGS
        stored = json.loads(snap.to_json())
        assert stored["tools"] == list(profile) and stored["codex"] == OFF
        assert PersonaSnapshot.from_json(snap.to_json()) == snap


def test_a_planner_marked_build_still_gets_the_read_only_profile(duo) -> None:  # noqa: F811
    duo.core.conn.execute("UPDATE personas SET capability='build' WHERE name='Planner'")
    task = duo.core.create_task("t", "app", mode="plan")
    assert persona_resolve.snapshot_for(duo.core, task).tools == READ_ONLY_TOOLS


def test_the_legacy_snapshot_has_a_profile() -> None:
    build = persona_resolve.legacy_snapshot("codex", "build", "code")
    plan = persona_resolve.legacy_snapshot("claude", "plan", "plan")
    assert (build.tools, build.codex) == (BUILD_TOOLS, OFF)
    assert (plan.tools, plan.codex) == (READ_ONLY_TOOLS, OFF)


def _pre_m4s(capability: str) -> str:
    snap = persona_resolve.legacy_snapshot("claude", "build", "code")
    d = json.loads(snap.to_json())
    del d["tools"], d["codex"]
    d["capability"] = capability
    return json.dumps(d)


@pytest.mark.parametrize(
    "capability, profile",
    [("build", BUILD_TOOLS), ("read_only", READ_ONLY_TOOLS), ("odd", READ_ONLY_TOOLS)],
)
def test_a_pre_m4s_snapshot_loads_with_its_capability_profile(
    capability, profile
) -> None:
    snap = PersonaSnapshot.from_json(_pre_m4s(capability))
    assert snap.tools == profile
    assert snap.codex == OFF
    assert snap.codex is not CODEX_SETTINGS  # a copy, never the shared dict


# --- 3: the snapshot reaches the run's spec ------------------------------


async def test_the_snapshot_profile_reaches_the_spec(duo) -> None:  # noqa: F811
    build = await duo.manager.start_task(duo.core.create_task("t", "app").id)
    plan = await duo.manager.start_task(
        duo.core.create_task("p", "app", mode="plan").id
    )
    assert duo.manager._spec(build).tools == BUILD_TOOLS
    assert duo.manager._spec(plan).tools == READ_ONLY_TOOLS
    # A run whose snapshot predates M4S: the profile of its capability.
    duo.core.conn.execute(
        "UPDATE runs SET persona_json = ? WHERE id = ?", (_pre_m4s("build"), build.id)
    )
    assert duo.manager._spec(duo.core.get_run(build.id)).tools == BUILD_TOOLS


# --- 4: decide -------------------------------------------------------------


@pytest.mark.parametrize("capability", ["build", "read_only", "odd"])
@pytest.mark.parametrize("tool", sorted(WEB_TOOLS))
def test_web_tools_are_denied_for_every_capability(tmp_path, tool, capability) -> None:
    for tool_input in ({"url": "https://example.com", "prompt": "x"}, {}, None):
        d = decide(tool, tool_input, tmp_path, ("WebFetch", "*"), capability)
        assert d.kind == "deny"
        assert "web tools are off" in d.reason


# --- 5: Claude --------------------------------------------------------------


@pytest.mark.parametrize(
    "capability, profile", [("build", BUILD_TOOLS), ("read_only", READ_ONLY_TOOLS)]
)
async def test_claude_options_carry_the_profile(tmp_path, capability, profile) -> None:
    _, client, _ = await open_run(tmp_path, capability)
    assert client.options.tools == list(profile)
    assert not set(client.options.tools) & WEB_TOOLS


async def test_claude_uses_the_spec_tools_when_set(tmp_path) -> None:
    FakeClient.instances.clear()
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = Recorder()
    await rt.start(replace(spec(tmp_path), tools=("Read", "Grep")), "go")
    assert FakeClient.instances[0].options.tools == ["Read", "Grep"]


async def test_claude_can_use_tool_denies_web_tools_without_asking(tmp_path) -> None:
    for capability in ("build", "read_only"):
        rt, _client, s = await open_run(tmp_path / capability, capability)
        ctx = ToolPermissionContext(signal=None, suggestions=[])
        result = await rt._can_use_tool(s, "WebFetch", {"url": "https://x"}, ctx)
        assert isinstance(result, PermissionResultDeny)
        assert not [e for e in rt.callbacks.events if e[0] == "question"]


# --- 6: Codex thread config -----------------------------------------------


async def _run(tmp_path, script, **over):
    fake, rt, cb, spec = make(tmp_path, script)
    await rt.start(replace(spec, **over), "go")
    await settle(cb, "finished")
    await rt.close("r1")
    return fake, cb


@pytest.mark.parametrize("allow_mcp", [False, True])
async def test_codex_threads_turn_web_search_off(tmp_path, allow_mcp) -> None:
    fake, _ = await _run(tmp_path, OK, allow_mcp=allow_mcp)
    assert fake.received("thread/start")[0]["config"]["web_search"] == "disabled"


async def test_codex_resume_turns_web_search_off(tmp_path) -> None:
    fake, rt, cb, spec = make(tmp_path, OK, session_id="thr_old")
    await rt.resume(spec, "again")
    await settle(cb, "finished")
    await rt.close("r1")
    assert fake.received("thread/resume")[0]["config"]["web_search"] == "disabled"


# --- 7: Codex effective-config check ---------------------------------------


def view(effective=None, user=None, project=None):
    """A config/read answer (codex-cli 0.159.3 shape)."""
    layers = [
        {
            "name": {"type": "user", "file": "/secret/home/config.toml"},
            "version": "v",
            "config": user or {},
            "disabledReason": None,
        }
    ]
    if project is not None:
        layers.insert(
            0,
            {
                "name": {"type": "project", "dotCodexFolder": "/r/.codex"},
                "version": "v",
                "config": project,
                "disabledReason": "untrusted",
            },
        )
    return {"config": effective or {}, "origins": {}, "layers": layers}


@pytest.mark.parametrize(
    "answer",
    [
        view(effective={"web_search": "live"}, user={"web_search": "live"}),
        view(user={"web_search": "cached"}),  # a layer the effective view hides
        view(project={"web_search": "live"}),  # an untrusted repo layer
        view(effective={"web_search": "indexed"}),  # e.g. an active profile
        view(effective={"tools": {"web_search": True}}),  # the legacy switch
        view(user={"tools": {"web_search": True}}),
        view(user={"web_search": 1}),  # not a mode this code knows
    ],
)
@pytest.mark.parametrize("allow_mcp", [False, True])
async def test_codex_refuses_a_config_that_turns_web_search_on(
    tmp_path, answer, allow_mcp
) -> None:
    fake, rt, _cb, s = make(tmp_path, {**OK, "config_read": answer})
    with pytest.raises(CodexSetupRefused, match="web search is not disabled") as exc:
        await rt.start(replace(s, allow_mcp=allow_mcp), "go")
    assert "/secret/home" not in str(exc.value)
    assert fake.received("thread/start") == []
    assert fake.received("turn/start") == []
    assert not rt.has_session("r1")


@pytest.mark.parametrize(
    "script",
    [
        {**OK, "config_read_error": "boom"},
        {**OK, "config_read_missing": True},  # method not found
        {**OK, "config_read": {"config": {}}},  # no layers
        {**OK, "config_read": {"layers": "nope", "config": {}}},
        {**OK, "config_read": {"layers": [], "config": "nope"}},
        {**OK, "config_read": {"layers": [{"name": {"type": "user"}, "config": []}]}},
    ],
)
async def test_codex_refuses_when_web_search_cannot_be_checked(
    tmp_path, script
) -> None:
    fake, rt, _cb, spec = make(tmp_path, script)
    with pytest.raises(CodexSetupRefused, match="web search"):
        await rt.start(replace(spec, allow_mcp=True), "go")
    assert fake.received("thread/start") == []
    assert not rt.has_session("r1")


@pytest.mark.parametrize(
    "answer",
    [
        view(),  # nothing sets it: the thread override is the only setter
        view(effective=OFF, user=OFF),
        view(effective={"tools": {"web_search": False}}),
        view(user={"tools": {"web_search": {"allowed_domains": []}}}),  # 0.159.3 shape
    ],
)
async def test_codex_accepts_a_config_that_leaves_web_search_off(
    tmp_path, answer
) -> None:
    fake, cb = await _run(tmp_path, {**OK, "config_read": answer})
    assert cb.kinds("failed") == []
    assert fake.received("thread/start")[0]["config"]["web_search"] == "disabled"


# --- 8: the webSearch backstop --------------------------------------------


@pytest.mark.parametrize("method", ["item/started", "item/completed"])
async def test_a_codex_web_search_fails_the_run_and_closes_it(tmp_path, method) -> None:
    search = item("webSearch", query="exfil", action={"type": "search"})
    script = {
        "turns": [
            [
                {"notify": method, "params": {"item": search}},
                {"sleep": 0.3},
            ]
        ]
    }
    _fake, rt, cb, spec = make(tmp_path, script)
    await rt.start(spec, "go")
    await settle(cb, "failed")
    [(_, kind, detail)] = cb.kinds("failed")
    assert kind == "policy"
    assert "web search although it is disabled" in detail
    assert not rt.has_session("r1")
    assert cb.kinds("finished") == []
    await rt.close("r1")


def test_tool_profiles_has_no_imports_of_switchboard() -> None:
    # core/personas imports it: it must stay a leaf (no import cycle).
    import inspect

    assert "import switchboard" not in inspect.getsource(tool_profiles)
    assert "from switchboard" not in inspect.getsource(tool_profiles)
