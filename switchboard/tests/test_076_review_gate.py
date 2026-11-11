"""076: the review gate's decision in isolation (the record paths and the
open_pr refusal end to end: tests/e2e/test_076_review_before_pr.py).

Ways it can fail, written first: a head nobody reviewed passes; an approve
of an older SHA passes (stale); a `changes` at the head passes, or still
refuses after a later approve of a new head; one reviewer's approve hides
another's `changes` at the same head; the lower PR's review passes the
upper PR's head; a flagged approve or an escalate passes; changes-resolved
refuses; a verdict whose turn is still live counts; the setting is on by
default or a misspelling loads."""

from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from switchboard.compose import records
from switchboard.compose import review_gate as rg
from switchboard.config import RepoConfig
from switchboard.core.service import Core
from switchboard.core.store import connect

T = "t_task"
A, B, C = "a" * 40, "b" * 40, "c" * 40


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


def verdict(core, agent_id, kind, head, *, ok=None, state="idle"):
    core.test_agents[agent_id] = state
    me = SimpleNamespace(agent_id=agent_id, task_id=T)
    if ok is None:
        ok = rg.passes(kind, flagged=False, process=False)
    with core.tx():
        rg.record_tx(core, me, kind, head, ok)


def test_allow_an_approve_at_the_head(core):
    verdict(core, "r1", "approve", A)
    assert rg.refusal(core, T, "sb/t", A) is None


def test_refuse_with_no_review(core):
    why = rg.refusal(core, T, "sb/t", A)
    assert why.startswith(f"no PR opened: sb/t at {A[:12]} has no review"), why
    assert A in why and "required_before_pr" in why


def test_stale_head(core):
    verdict(core, "r1", "approve", A)
    why = rg.refusal(core, T, "sb/t", B)
    assert f"at {B[:12]} was reviewed only at {A[:12]}" in why, why


def test_changes_refuses_until_a_new_head_is_approved(core):
    verdict(core, "r1", "changes", A)
    assert "r1 asked for changes" in rg.refusal(core, T, "sb/t", A)
    verdict(core, "r2", "approve", B)
    assert rg.refusal(core, T, "sb/t", B) is None
    assert "r1 asked for changes" in rg.refusal(core, T, "sb/t", A)


def test_the_latest_verdict_of_an_agent_counts(core):
    verdict(core, "r1", "changes", A)
    verdict(core, "r1", "approve", A)
    assert rg.refusal(core, T, "sb/t", A) is None
    verdict(core, "r1", "changes", A)
    assert rg.refusal(core, T, "sb/t", A) is not None


def test_one_changes_at_the_head_refuses_another_approve(core):
    verdict(core, "r1", "approve", A)
    verdict(core, "r2", "changes", A)
    assert "r2 asked for changes" in rg.refusal(core, T, "sb/t", A)


def test_a_stack_needs_each_head_reviewed(core):
    verdict(core, "r1", "approve", A)  # the lower PR's head
    assert rg.refusal(core, T, "sb/t", A) is None
    why = rg.refusal(core, T, "sb/t-api", B)  # the upper PR's head
    assert why.startswith(f"no PR opened: sb/t-api at {B[:12]} was reviewed"), why
    verdict(core, "r2", "approve", B)
    assert rg.refusal(core, T, "sb/t-api", B) is None


def test_what_passes():
    assert rg.passes("approve", flagged=False, process=False)
    assert not rg.passes("approve", flagged=True, process=False)
    assert rg.passes("changes", flagged=False, process=True)  # changes-resolved
    assert not rg.passes("changes", flagged=False, process=False)
    assert not rg.passes("escalate", flagged=False, process=True)


def test_a_flagged_approve_refuses(core):
    verdict(core, "r1", "approve", A, ok=False)
    why = rg.refusal(core, T, "sb/t", A)
    assert "r1's approve does not pass" in why, why


def test_a_verdict_in_a_live_turn_does_not_count(core):
    verdict(core, "r1", "approve", A, state="running")
    assert "has no review" in rg.refusal(core, T, "sb/t", A)
    core.test_agents["r1"] = "stopped"  # ended after its verdict: counts
    assert rg.refusal(core, T, "sb/t", A) is None


def test_a_head_that_is_not_a_commit_never_matches(core):
    verdict(core, "r1", "approve", "sb/r1")
    assert "has no review" in rg.refusal(core, T, "sb/t", A)


def test_the_setting():
    repo = RepoConfig(alias="app", path="/tmp/app", github="acme/app")
    assert repo.review.required_before_pr is False
    on = RepoConfig(alias="app", path="/tmp/app", review={"required_before_pr": True})
    assert rg.on(on)
    with pytest.raises(ValidationError):
        RepoConfig(alias="app", path="/tmp/app", review={"required_before_prs": True})
