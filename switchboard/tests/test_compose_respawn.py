"""050 Task 4: `compose/agents.respawn`, a failed agent's Retry (spec
2026-11-03-048-050 §6; plan Q6).

Failure modes, written before the code (AGENTS.md):
1. the new agent gets another capability, runtime or brief;
2. the failure note is missing, unmarked, or pushes the brief past
   BRIEF_MAX;
3. a limited account is reused (the run would only meet the limit);
4. the checkout is fresh main instead of the failed agent's branch;
5. a live agent is respawned.
"""

import pytest

from switchboard.compose import admit, records
from switchboard.compose import agents as compose_agents
from switchboard.core import account_state as st
from switchboard.core import capacity


@pytest.fixture
def cfg(config):
    config.settings.compose.enabled = True
    config.repos[0].github = "o/app"
    return config


def failed_agent(core, cfg, *, brief="Build the login form", state="stopped"):
    capacity.sync_accounts(core, cfg.accounts)
    got = admit.admit_composed(
        core, cfg, title="Login", repo="app", goal="Users can log in",
        started_by="operator", origin="dashboard",
    )  # fmt: skip
    child = core.create_task("build: Login", "app", body=brief)
    with core.tx():
        records.insert_agent_tx(
            core, agent_id=child.id, task_id=got.task.id, ordinal=1,
            capability="build", runtime="claude", account="claude-a",
            branch=f"sb/{child.id}", checkout_ref="a" * 40, state=state,
            brief_digest="d",
        )  # fmt: skip
    return got.task.id, child.id


@pytest.fixture
def spawned(monkeypatch):
    calls = []

    async def fake_spawn(manager, core, config, task_id, **kw):
        calls.append({"task_id": task_id, **kw})
        return "new-agent"

    monkeypatch.setattr(compose_agents, "spawn", fake_spawn)
    monkeypatch.setattr(
        compose_agents, "_branch_ref", lambda repo, a: a.branch or a.checkout_ref
    )
    return calls


async def test_same_capability_runtime_brief_and_note(core, cfg, spawned):
    parent, agent = failed_agent(core, cfg)
    await compose_agents.respawn(None, core, cfg, agent, why="pytest exited 1")
    (call,) = spawned
    assert call["task_id"] == parent
    assert (call["capability"], call["runtime"]) == ("build", "claude")
    assert call["brief"].startswith("Build the login form\n\n")
    assert call["brief"].endswith(
        f"[Core] The previous agent ({agent}) failed: pytest exited 1"
    )
    assert call["account"] == "claude-a"
    assert call["checkout_ref"] == f"sb/{agent}"


async def test_long_brief_is_cut_to_fit(core, cfg, spawned):
    _, agent = failed_agent(core, cfg, brief="x" * compose_agents.BRIEF_MAX)
    await compose_agents.respawn(None, core, cfg, agent, why="crash")
    assert len(spawned[0]["brief"]) <= compose_agents.BRIEF_MAX
    assert "[Core] The previous agent" in spawned[0]["brief"]


async def test_limited_account_is_not_reused(core, cfg, spawned):
    _, agent = failed_agent(core, cfg)
    st.set_usable(core, "claude-a", False, "logged out")
    await compose_agents.respawn(None, core, cfg, agent, why="auth")
    assert spawned[0]["account"] is None


async def test_live_agent_is_refused(core, cfg, spawned):
    _, agent = failed_agent(core, cfg, state="running")
    with pytest.raises(ValueError, match="still running"):
        await compose_agents.respawn(None, core, cfg, agent, why="x")
    assert spawned == []
