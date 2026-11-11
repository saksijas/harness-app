"""076b (spec 2026-11-11-076b-review-per-plan-task-design): the per-plan-task
review gate's pieces in isolation (end to end:
tests/e2e/test_076b_plan_task_review.py).

Ways it can fail, written first: task A's approve passes task B's head when
both heads are the same commit (B built nothing on A); the agents filter
drops nothing, or drops the matching agent; a plan reviewer is not known as
one, or another task's or a plain reviewer is; Core's plan reviewers count
for the orchestrator's waits; the setting is on by default or a misspelling
loads."""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from switchboard.compose import plan_graph, records
from switchboard.compose import review_gate as rg
from switchboard.config import RepoConfig
from switchboard.core.service import Core
from switchboard.core.store import connect

T = "t_task"
A = "a" * 40


@pytest.fixture
def core(tmp_path, monkeypatch):
    c = Core(connect(tmp_path / "sb.sqlite"))
    c.test_agents = {}

    def agents(core_, task_id, **kw):
        return [SimpleNamespace(agent_id=k, capability="review", state=s)
                for k, s in c.test_agents.items()]  # fmt: skip

    monkeypatch.setattr(records, "agents", agents)
    yield c
    c.conn.close()


def verdict(core, agent_id, kind, head):
    core.test_agents[agent_id] = "idle"
    me = SimpleNamespace(agent_id=agent_id, task_id=T)
    with core.tx():
        rg.record_tx(
            core, me, kind, head, rg.passes(kind, flagged=False, process=False)
        )


def test_task_as_verdict_never_passes_task_bs_head(core):
    verdict(core, "r_a", "approve", A)  # A's reviewer approved A's tip
    # B built nothing on A: its head is the same commit
    assert rg.refusal(core, T, "sb/t-A", A, agents={"r_a"}) is None
    why = rg.refusal(core, T, "sb/t-B", A, agents={"r_b"})
    assert why is not None and "has no review" in why, why
    assert rg.refusal(core, T, "sb/t-B", A) is None  # unfiltered: as 076 today


def test_the_filter_keeps_the_matching_agents_changes(core):
    verdict(core, "r_a", "approve", A)
    verdict(core, "r_b", "changes", A)
    assert "r_b asked for changes" in rg.refusal(core, T, "sb/t-B", A, agents={"r_b"})
    assert rg.refusal(core, T, "sb/t-A", A, agents={"r_a"}) is None


def test_the_review_mark_names_task_and_key():
    mark = plan_graph.review_mark("t_1", "B-2")
    assert plan_graph.parse_review_mark(f"{mark}\n\nmore") == ("t_1", "B-2")
    # a retry's brief (review_quorum, review_fallback) keeps it as its head
    assert plan_graph.parse_review_mark(f"{mark}\n\n[Core] moved") == ("t_1", "B-2")
    assert plan_graph.parse_review_mark("Review the login change.") is None
    assert plan_graph.parse_review_mark(f"quoted: {mark}") is None


def test_the_setting():
    repo = RepoConfig(alias="app", path="/tmp/app", github="acme/app")
    assert repo.review.per_plan_task is False
    assert not rg.per_plan_task(repo)
    on = RepoConfig(alias="app", path="/tmp/app", review={"per_plan_task": True})
    assert rg.per_plan_task(on)
    with pytest.raises(ValidationError):
        RepoConfig(alias="app", path="/tmp/app", review={"per_plan_tasks": True})


def test_reviewing_is_a_started_state():
    assert "reviewing" in plan_graph.STATES
    assert "reviewing" in plan_graph.STARTED
    assert "reviewing" not in plan_graph.STACKABLE  # no PR yet: nothing stacks
