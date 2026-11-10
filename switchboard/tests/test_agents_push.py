"""agents push: a composed build agent pushes its own task branch through
Core (operator, 2026-11-06: "enable agents to make the commit and push, not
only core").

With `agents_push` on (repos.yaml, inheriting switchboard.yaml; unset: on
for a laptop, off on a server), a Claude build agent's plain
`git push origin HEAD[:<branch>]` is intercepted: Core runs its own push of
the agent's branch (`compose.publish.push_composed`: the target check, the
plan gate, fast-forward, protection and the secret scan) with its own
credentials, and the agent's command gets Core's result instead of running.

Ways it could go wrong, written before the code:
1. a force push, a tag push, a delete, `--no-verify`, another remote, more
   than one refspec, main/master, or a shell line passes as an own push;
2. a review or read agent, a non-composed run, or a repo with the setting
   off gets the push;
3. the server default is on;
4. the agent's git push itself runs (Core must perform it), or Core's
   refusal is lost;
5. the builder is not told it may push.
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from switchboard.config import repo_agents_push
from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.policy import (
    AGENT_PUSH,
    AGENTS_NEVER_PUBLISH,
    agent_push_target,
    decide,
)

OWN = (
    ("git push", ""),
    ("git push origin", ""),
    ("git push origin HEAD", ""),
    ("git push -u origin HEAD", ""),
    ("git push --set-upstream origin HEAD:sb/t_1-fix", "sb/t_1-fix"),
    ("git push origin HEAD:refs/heads/sb/t_1-fix", "sb/t_1-fix"),
    ("git push -q origin HEAD:sb/t_1", "sb/t_1"),
)
DENIED = (
    "git push -f origin HEAD",
    "git push --force origin HEAD",
    "git push --force-with-lease origin HEAD",
    "git push origin +HEAD:sb/t_1",
    "git push --tags",
    "git push origin v1.0",
    "git push origin HEAD:refs/tags/v1",
    "git push --no-verify origin HEAD",
    "git push --delete origin sb/t_1",
    "git push origin :sb/t_1",
    "git push upstream HEAD",
    "git push origin HEAD:main",
    "git push origin HEAD:master",
    "git push origin HEAD:sb/a HEAD:sb/b",
    "git push --all origin",
    "git push --mirror origin",
    "git push origin HEAD; rm -rf x",
    "git push origin $(git branch --show-current)",
    "GIT_SSH_COMMAND=x git push origin HEAD",
    "git -c core.sshCommand=x push origin HEAD",
    "gh pr merge 3",
    "gh pr create --fill",
)


def test_own_push_forms_are_read():
    for cmd, target in OWN:
        assert agent_push_target(cmd) == target, cmd
    for cmd in DENIED:
        assert agent_push_target(cmd) is None, cmd


def bash(cmd: str, tmp_path: Path, **kw):
    return decide("Bash", {"command": cmd}, tmp_path, (), "build", **kw)


def test_decide_allows_only_an_own_push_with_the_setting(tmp_path):
    on = {"compose_child": True, "agents_push": True}
    for cmd, _ in OWN:
        d = bash(cmd, tmp_path, **on)
        assert (d.kind, d.reason) == ("allow", AGENT_PUSH), cmd
    for cmd in DENIED:
        d = bash(cmd, tmp_path, **on)
        assert d.reason != AGENT_PUSH, cmd
        if "push" in cmd or "pr " in cmd:
            assert (d.kind, d.reason) == ("deny", AGENTS_NEVER_PUBLISH), cmd
    # the setting off: every push stays Core's (031 Task 5)
    d = bash("git push origin HEAD", tmp_path, compose_child=True)
    assert (d.kind, d.reason) == ("deny", AGENTS_NEVER_PUBLISH)
    # never for a run that is not a composed agent
    d = bash("git push origin HEAD", tmp_path, agents_push=True)
    assert d.reason != AGENT_PUSH


def spec(**kw) -> RunSpec:
    return RunSpec(
        run_id="r", cwd=Path("/w"), config_dir=Path("/c"), model=None,
        session_id=None, auto_allow_commands=(), **kw,
    )  # fmt: skip


def test_run_spec_keeps_it_for_a_composed_build_agent_only():
    assert spec(compose_child=True, agents_push=True).agents_push is True
    assert spec(agents_push=True).agents_push is False
    assert (
        spec(compose_child=True, agents_push=True, capability="read_only").agents_push
        is False
    )


def test_the_setting_laptop_on_server_off(config):
    alias = config.repos[0].alias
    assert repo_agents_push(config, alias) is True  # a laptop
    config.settings.worker_user = "sbworker"
    assert repo_agents_push(config, alias) is False  # a server
    config.settings.agents_push = True
    assert repo_agents_push(config, alias) is True  # opted in
    config.repos[0].agents_push = False
    assert repo_agents_push(config, alias) is False  # the repo's own
    assert repo_agents_push(config, "nope") is False  # fail closed


# --- the Claude runtime: Core performs it ------------------------------------------


async def test_claude_can_use_tool_hands_the_push_to_core(tmp_path):
    from claude_agent_sdk import PermissionResultDeny, ToolPermissionContext

    from switchboard.runtimes.claude import ClaudeRuntime
    from tests.test_claude_runtime import FakeClient, Recorder

    asked = []

    class Rec(Recorder):
        async def agent_push(self, run_id, command):
            asked.append((run_id, command))
            return "Core pushed your branch: sb/t_1 at abc123"

    FakeClient.instances.clear()
    rt = ClaudeRuntime(client_factory=FakeClient)
    rt.callbacks = Rec()
    s = RunSpec(
        run_id="r_1", cwd=tmp_path, config_dir=tmp_path / "cfg", model=None,
        session_id=None, auto_allow_commands=(), compose_child=True,
        agents_push=True,
    )  # fmt: skip
    await rt.start(s, "go")
    client = FakeClient.instances[0]
    got = await client.options.can_use_tool(
        "Bash", {"command": "git push origin HEAD"}, ToolPermissionContext()
    )
    assert isinstance(got, PermissionResultDeny)  # the agent's push never runs
    assert "Core pushed your branch" in got.message
    assert asked == [("r_1", "git push origin HEAD")]
    await rt.close("r_1")


# --- RunManager.agent_push ---------------------------------------------------------


@pytest.fixture
def pushing(harness, monkeypatch):
    from switchboard.compose import publish, records

    got: list[dict] = []
    agent = SimpleNamespace(agent_id="t_child", task_id="t_parent", capability="build")
    monkeypatch.setattr(records, "agent_for_run", lambda core, run_id: agent)

    async def push_composed(core, config, runner, wake, task_id, **kw):
        got.append({"task_id": task_id, "wake": wake.kind, **kw})
        if kw["target_branch"] == "sb/other":
            from switchboard.orchestrator.repo_tools import Refused

            raise Refused("not pushed: task t_parent pushes only to its branch")
        return {"status": "pushed", "sha": "abc123", "target_branch": "sb/t_parent",
                "warnings": []}  # fmt: skip

    monkeypatch.setattr(publish, "push_composed", push_composed)
    return harness, got, agent


def test_agent_push_runs_cores_push_of_the_agents_branch(pushing):
    harness, got, _ = pushing
    text = asyncio.run(harness.manager.agent_push("r_x", "git push origin HEAD"))
    assert got == [{"task_id": "t_parent", "wake": "agent_push",
                    "agent_id": "t_child", "target_branch": None}]  # fmt: skip
    assert "pushed" in text and "abc123" in text


def test_agent_push_returns_cores_refusal(pushing):
    harness, got, _ = pushing
    text = asyncio.run(
        harness.manager.agent_push("r_x", "git push origin HEAD:sb/other")
    )
    assert got[0]["target_branch"] == "sb/other"
    assert "not pushed" in text


def test_agent_push_refuses_a_review_agent(pushing):
    harness, got, agent = pushing
    agent.capability = "review"
    text = asyncio.run(harness.manager.agent_push("r_x", "git push origin HEAD"))
    assert got == [] and "not pushed" in text


# --- the builder is told ------------------------------------------------------------


def test_the_build_prompt_says_it_may_push(harness, monkeypatch):
    from switchboard.compose import agents

    line = agents.AGENT_PUSH_LINE
    assert "git push origin HEAD" in line and "Core" in line
    assert "force" in line
    core = harness.core
    child = core.create_task("child", harness.manager.config.repos[0].alias)
    monkeypatch.setattr(agents, "_docs_parts", lambda core, agent: [])
    for capability, push, shown in (
        ("build", True, True), ("build", False, False), ("review", True, False),
    ):  # fmt: skip
        agent = SimpleNamespace(agent_id=child.id, task_id="t_p", capability=capability)
        assert (line in agents.prompt_for(core, agent, push=push)) is shown
