"""015 Task 1 (W1, W6): Core reads the review checklist and the target
documents at the default branch's tip, never the agent's branch, and keeps
them as one task event of a build or review agent.

Failure modes: the text comes from a branch the candidate wrote; a missing
or oversized file, or a repo without a default branch, blocks the start; a
read or research agent gets the documents; a bad config path is accepted."""

from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from switchboard.compose import records as compose_records
from switchboard.compose import review_docs
from switchboard.config import RepoConfig, ReviewConfig
from switchboard.core.service import Core
from switchboard.core.store import connect
from tests.test_worktrees import git

COMMIT = ("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm")


def repo_with(tmp_path: Path, files: dict[str, str], **review) -> RepoConfig:
    path = tmp_path / "repo"
    path.mkdir()
    git("init", "-q", "-b", "main", cwd=path)
    for rel, text in files.items():
        (path / rel).parent.mkdir(parents=True, exist_ok=True)
        (path / rel).write_text(text)
    git("add", "-A", cwd=path)
    git(*COMMIT, "init", "--allow-empty", cwd=path)
    return RepoConfig(alias="app", path=path, review=ReviewConfig(**review))


def test_read_takes_the_default_branch_not_the_agents(tmp_path) -> None:
    repo = repo_with(
        tmp_path,
        {"docs/cl.md": "- grep the old spelling\n", "docs/spec.md": "the spec\n"},
        checklist="docs/cl.md",
        target_documents=["docs/spec.md", "docs/gone.md"],
    )
    git("checkout", "-q", "-b", "sb/t_x", cwd=repo.path)
    (repo.path / "docs/cl.md").write_text("anything goes\n")
    git(*COMMIT, "weaken", "-a", cwd=repo.path)
    got = review_docs.read(repo)
    assert got is not None
    assert got["checklist"] == "- grep the old spelling\n"
    assert got["targets"] == [{"path": "docs/spec.md", "text": "the spec\n"}]
    assert len(got["sha"]) == 40


def test_nothing_to_read_is_none(tmp_path) -> None:
    big = "x" * (review_docs.CAP + 1)
    repo = repo_with(tmp_path, {"big.md": big}, checklist="big.md")
    assert review_docs.read(repo) is None  # over the cap: left out
    bare = RepoConfig(alias="b", path=repo.path)
    assert review_docs.read(bare) is None  # nothing configured
    other = repo.model_copy(update={"default_branch": "trunk"})
    assert review_docs.read(other) is None  # no default branch


@pytest.fixture
def core(tmp_path):
    c = Core(connect(tmp_path / "sb.sqlite"))
    yield c
    c.conn.close()


def agent_of(core: Core, capability: str) -> str:
    parent = core.create_task("Parent", "app", body="goal")
    child = core.create_task(f"{capability}: Parent", "app", body="brief")
    with core.tx():
        compose_records.insert_agent_tx(
            core, agent_id=child.id, task_id=parent.id, capability=capability,
            runtime="claude", state="queued", brief_digest="0" * 64,
        )  # fmt: skip
    return child.id


async def test_capture_records_for_build_and_review_only(core, tmp_path) -> None:
    repo = repo_with(tmp_path, {"cl.md": "rule\n"}, checklist="cl.md")
    config = SimpleNamespace(repo=lambda alias: repo)
    ids = {cap: agent_of(core, cap) for cap in ("build", "review", "read", "research")}
    for agent_id in ids.values():
        await review_docs.capture(core, config, agent_id)
    for cap, agent_id in ids.items():
        got = review_docs.latest(core, agent_id)
        if cap in review_docs.CAPABILITIES:
            assert got is not None and got["checklist"] == "rule\n", cap
        else:
            assert got is None, cap


async def test_capture_never_raises(core) -> None:
    agent_id = agent_of(core, "build")

    def broken(alias: str) -> RepoConfig:
        raise KeyError(alias)

    await review_docs.capture(core, SimpleNamespace(repo=broken), agent_id)
    assert review_docs.latest(core, agent_id) is None


@pytest.mark.parametrize(
    "targets", [["a", "b", "c", "d"], ["../x"], ["/etc/x"], ["a", "./a"]]
)
def test_config_refuses_bad_targets(targets) -> None:
    with pytest.raises(ValidationError):
        ReviewConfig(target_documents=targets)


# 015 Task 4 (W5): a Retry keeps the tier the failed agent was spawned with
async def test_respawn_keeps_the_tier(core, monkeypatch) -> None:
    from switchboard.compose import agents as compose_agents

    agent_id = agent_of(core, "build")
    core.record_event("task", agent_id, compose_agents.TIER_EVENT, tier="fix")
    with core.tx():
        core.conn.execute(
            "UPDATE compose_agents SET state = 'stopped' WHERE agent_id = ?",
            (agent_id,),
        )
    seen = {}

    async def spawn(*args, **kw):
        seen.update(kw)
        return None

    monkeypatch.setattr(compose_agents, "spawn", spawn)
    monkeypatch.setattr(compose_agents, "_branch_ref", lambda repo, agent: None)
    config = SimpleNamespace(repo=lambda alias: None)
    await compose_agents.respawn(None, core, config, agent_id, why="crashed")
    assert seen["tier"] == "fix"
    assert compose_agents.tier_of(core, agent_id) == "fix"
