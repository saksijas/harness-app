"""059 agents unblock: a composed build agent's new worktree gets the repo's
`workspace.copy` list, as a manual run's does (gap G3 of 031 Task 14).

Incident (2026-11-06, jo-loans): every composed builder started without
.env.local (no database) and had to ask the operator for it.

Ways it could go wrong: the copy is skipped for a build agent; a read or
review checkout (not the agent's own worktree) gets it; a second start of
the same worktree copies again; the events differ from a manual run's
(`workspace.copied` with the worktree and entries).
"""

import asyncio
import subprocess
from types import SimpleNamespace

import pytest

from switchboard.compose import fetch, review_docs


@pytest.fixture
def setup(harness, monkeypatch):
    async def nothing(*_a, **_k):
        return None

    monkeypatch.setattr(fetch, "prefetch", nothing)
    monkeypatch.setattr(review_docs, "capture", nothing)
    repo = harness.manager.config.repos[0]
    (repo.path / ".env.local").write_text("DATABASE_URL=local\n")
    repo.workspace.copy = [".env.local"]
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo.path, check=True,
        capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip
    return harness, repo, sha


def _start(harness, repo, sha, capability: str):
    core, manager = harness.core, harness.manager
    task = core.create_task("child", repo.alias)
    agent = SimpleNamespace(capability=capability, checkout_ref=sha, agent_id=task.id)

    async def go():
        return await manager._agent_workspace(task, agent, repo, None)

    path, _ = asyncio.run(go())
    copied = [
        e for e in core.events_for("task", task.id) if e["kind"] == "workspace.copied"
    ]
    return task, agent, path, copied


def test_a_build_agents_new_worktree_gets_the_copy_list(setup):
    harness, repo, sha = setup
    task, agent, path, copied = _start(harness, repo, sha, "build")
    assert (path / ".env.local").read_text() == "DATABASE_URL=local\n"
    assert [(e["worktree"], e["entries"]) for e in copied] == [
        (str(path), [".env.local"])
    ]

    async def again():
        return await harness.manager._agent_workspace(task, agent, repo, None)

    asyncio.run(again())  # the same worktree again: copied once
    n = [
        e
        for e in harness.core.events_for("task", task.id)
        if e["kind"] == "workspace.copied"
    ]
    assert len(n) == 1


def test_a_read_checkout_gets_no_copy_list(setup):
    harness, repo, sha = setup
    _, _, path, copied = _start(harness, repo, sha, "review")
    assert not (path / ".env.local").exists()
    assert copied == []
