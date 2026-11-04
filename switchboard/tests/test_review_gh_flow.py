"""055 Task 5: the flow's edges, on ComposeWorld with the fake gh (spec D1,
D7, D8, D11, D12). The happy path is the E2E world
(tests/e2e/test_review_conversation_world.py).

Failure modes, written before the code (AGENTS.md):
1. a verdict on a task with no PR posts somewhere, or says nothing;
2. an `approve` while findings are open leaves their threads unresolved
   (or crew would still see an unanswered finding);
3. an ended reviewer stops the loop instead of being respawned at the
   head for the recheck;
4. a capped round still blocks the finish (the operator owns it);
5. with crew on, the PR reaches the captain queue before its approval, or
   never after it.
"""

import pytest

from tests.crew_fixtures import fake_crew
from tests.e2e.compose_harness import ComposeWorld
from tests.e2e.test_review_conversation_world import DELTA, FINDING, TWO, opened, world


@pytest.fixture
def w(tmp_path, monkeypatch):
    world_ = world(tmp_path, monkeypatch)
    yield world_
    world_.stop()


def test_no_pr_yet_posts_nothing(w):
    t = w.open_composed("Add login", "Add login, tested")
    r = w.spawn(t, "review", "claude")
    said = w.agents.tool(r, "verdict", {"kind": "changes", "findings": TWO})
    assert said.endswith("Not posted on GitHub: the task has no PR yet."), said
    assert "review_calls" not in w.gh_state()
    assert "review not posted on GitHub: the task has no PR yet" in w.notebook(t)


def test_approve_accepts_and_resolves_every_open_finding(w):
    p = opened(w)
    p.verdict("changes", findings=TWO)
    fix = w.agents.commit(p.b, {"app/login.py": "def check(u, pw):\n    return pw\n"})
    for c, n in zip(p.roots(), (1, 2), strict=True):
        p.add(
            "review_comment", f"delta #{n} at {fix[:7]}: done", in_reply_to=c["gh_id"]
        )
    p.push()
    p.verdict("approve", text="fine")
    body = p.reviews()[-1]["body"]
    assert sorted(int(m) for m in DELTA.findall(body)) == [1, 2]
    assert FINDING.findall(body) == []
    assert all(t["isResolved"] for t in p.threads())
    assert {f["state"] for f in p.findings()} == {"accepted"}


def test_an_ended_reviewer_is_respawned_at_the_head(w):
    p = opened(w)
    p.verdict("changes", findings=TWO[:1])
    got = w.tool_call("stop_agent", {"agent_id": p.r})
    assert not got["is_error"], got
    w.settle()
    fix = w.agents.commit(p.b, {"app/login.py": "def login(u, pw):\n    return pw\n"})
    p.add(
        "review_comment",
        f"delta #1 at {fix[:7]}: done",
        in_reply_to=p.roots()[0]["gh_id"],
    )
    p.push()
    reviewers = [
        a
        for a in w.rows(
            "SELECT agent_id, capability, state, checkout_ref"
            " FROM compose_agents ORDER BY ordinal"
        )
        if a["capability"] == "review"
    ]
    assert len(reviewers) == 2 and reviewers[1]["checkout_ref"] == p.head()
    rnd = p.rounds()[0]
    assert rnd["state"] == "recheck"
    new = reviewers[1]["agent_id"]
    assert (
        w.rows("SELECT reviewer_agent FROM gh_review_rounds")[0]["reviewer_agent"]
        == new
    )


def test_a_capped_round_lets_the_finish_through(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, rounds=1)
    try:
        p = opened(w)
        p.verdict("changes", findings=TWO[:1])
        fix = w.agents.commit(
            p.b, {"app/login.py": "def login(u, pw):\n    return 1\n"}
        )
        p.add(
            "review_comment",
            f"delta #1 at {fix[:7]}: x",
            in_reply_to=p.roots()[0]["gh_id"],
        )
        p.push()
        p.verdict("changes", followups=[{"n": 1, "text": "no"}])
        assert p.rounds()[-1]["state"] == "capped"
        from switchboard.review_gh import flow

        assert w.call(flow.finish_block, w.core, w.config, p.t) is None
    finally:
        w.stop()


def test_crew_captain_waits_for_the_approval(tmp_path, monkeypatch):
    fake = fake_crew(tmp_path / "crew")
    w = ComposeWorld(tmp_path, monkeypatch)
    w.edit_settings(
        crew=fake.config, review={"github_conversation": True, "github_rounds": 3}
    )
    w.start()
    w.set_gh(review_writes=True)
    try:
        fake.set(captain_rules={"*": ["captain glob app/**: app/login.py"]})
        p = opened(w)
        assert [c for c in fake.calls() if c["argv"][0] == "ready"]
        assert not [q for q in fake.state.get("captain", []) if q["number"] == p.n]
        p.verdict("approve", text="looks right")
        queued = [q for q in fake.state.get("captain", []) if q["number"] == p.n]
        assert queued and queued[0]["reason"] == "captain glob app/**: app/login.py"
        assert "queued for the captain" in w.notebook(p.t)
    finally:
        w.stop()
