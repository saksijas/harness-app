"""076 end to end (spec 2026-11-11-076-review-before-pr-design): with the
repo's `review.required_before_pr` on, a composed task's `open_pr` is
refused until a review agent's latest verdict at the PR head's SHA passed,
on the real daemon (ComposeWorld, the fake runtimes and GitHub).

Ways it can fail, written before the code:
1. a PR opens with no review, a stale review (an older SHA), or a `changes`
   at the head;
2. an approve at the head is refused, or a changes-resolved (process demands
   only) is;
3. a flagged approve (029) counts;
4. a refusal writes a PR row, an event or a Core line;
5. a stack's upper PR opens on the lower PR's review;
6. with the setting off anything changes;
7. a CC4 held verdict on idle, or 029's held approve, records no head."""

import pytest

from switchboard.compose import review_gate as rgate
from tests.e2e.compose_harness import ComposeWorld, approved_task, outcome
from tests.e2e.m4_harness import write_world_artifact

ARTIFACT = "076_review_before_pr"
ON = {"review": {"required_before_pr": True}}
PROCESS = [{"severity": "Important", "text": "split this PR into two"}]
ADMITS = "Approve. I could not verify the migration."


def world(tmp_path, monkeypatch, *, on: bool = True, **settings) -> ComposeWorld:
    w = ComposeWorld(tmp_path, monkeypatch)
    if on:
        w.edit_repo(**ON)
    if settings:
        w.edit_settings(**settings)
    w.start()
    return w


@pytest.fixture
def w(tmp_path, monkeypatch):
    world_ = world(tmp_path, monkeypatch)
    yield world_
    world_.stop()


def push(w: ComposeWorld, t: str, agent: str, target: str | None = None) -> None:
    args = {"task": t, "agent_id": agent}
    if target is not None:
        args["target_branch"] = target
    got = outcome(w.brain_task_wake(t, calls=[("push_branch", args)]))
    assert not got.refused and got.status == "pushed", got


def open_pr(w: ComposeWorld, t: str, **extra) -> object:
    args = {"task": t, "title": "Login", "body": "b", **extra}
    return outcome(w.brain_task_wake(t, calls=[("open_pr", args)]))


def review(w: ComposeWorld, t: str, sha: str, kind: str, **body) -> str:
    """A review agent at `sha` gives one verdict and goes idle."""
    r = w.spawn(t, "review", "claude", checkout_ref=sha)
    said = w.agents.tool(r, "verdict", {"kind": kind, "text": "Read it.", **body})
    assert "reported to the orchestrator" in said, said
    w.agents.idle(r, "Reviewed.")
    return r


def written(w: ComposeWorld, t: str) -> tuple[int, int, int]:
    """(PR rows, task events, notebook rows): a refusal changes none (the
    wake's own `compose.turn` aside)."""
    prs = w.rows("SELECT COUNT(*) AS n FROM compose_prs WHERE task_id = ?", t)
    ev = w.rows(
        "SELECT COUNT(*) AS n FROM events WHERE subject_id = ?"
        " AND kind != 'compose.turn'",
        t,
    )
    nb = w.rows("SELECT COUNT(*) AS n FROM notebook_entries WHERE task_id = ?", t)
    return prs[0]["n"], ev[0]["n"], nb[0]["n"]


def refused(w: ComposeWorld, t: str, **extra) -> str:
    before = written(w, t)
    got = open_pr(w, t, **extra)
    assert got.refused, got
    assert written(w, t) == before  # 4 a refusal writes nothing
    return str(got.reason)


def test_a_pr_opens_only_on_a_reviewed_head_each_pr_of_a_stack(w):
    a = w.agents
    t, b = approved_task(w, a)
    old = a.commit(b, {"app/login.py": "def login():\n    return 0\n"})
    push(w, t, b)

    # 1 no review at all
    why = refused(w, t)
    assert f"sb/{t} at {old[:12]} has no review" in why and old in why, why
    w.record("1 no review", why=why)

    # 1 a review of an older head is stale
    review(w, t, old, "approve")
    head = a.commit(b, {"app/login.py": "def login():\n    return True\n"})
    push(w, t, b)
    why = refused(w, t)
    assert f"at {head[:12]} was reviewed only at {old[:12]}" in why, why
    w.record("2 stale", why=why)

    # 1 a `changes` at the head refuses
    r = review(w, t, head, "changes", findings=[
        {"severity": "Important", "path": "app/login.py", "line": 2,
         "text": "login() always succeeds"}])  # fmt: skip
    why = refused(w, t)
    assert f"at {head[:12]}: {r} asked for changes" in why, why
    w.record("3 changes", why=why)

    # 3 a flagged approve (029: it admits a failure, twice) does not count
    flagged = w.spawn(t, "review", "claude", checkout_ref=head)
    assert "did not accept" in a.tool(
        flagged, "verdict", {"kind": "approve", "text": ADMITS}
    )
    a.idle(flagged, "Reviewed.")  # 7 029's held approve: recorded, flagged
    (ev,) = [e for e in w.events(kind=rgate.EVENT) if e["subject_id"] == flagged]
    assert (ev["head"], ev["kind"], ev["passes"]) == (head, "approve", False), ev

    # 2 the builder fixes it; changes-resolved (process demands only) passes
    fixed = a.commit(b, {"app/login.py": "def login(ok):\n    return ok\n"})
    push(w, t, b)
    review(w, t, fixed, "changes", findings=PROCESS)
    one = open_pr(w, t)
    assert not one.refused, one
    w.record("4 opened", position=one.result["position"], head=fixed)

    # 5 a stack: the upper head needs its own review
    up = a.commit(b, {"app/api.py": "def api():\n    return 1\n"})
    push(w, t, b, f"sb/{t}-api")
    why = refused(w, t, branch=f"sb/{t}-api")
    assert f"sb/{t}-api at {up[:12]} was reviewed only at {fixed[:12]}" in why, why
    review(w, t, up, "approve")
    two = open_pr(w, t, branch=f"sb/{t}-api")
    assert not two.refused, two
    assert (two.result["position"], two.result["base"]) == (2, f"sb/{t}")
    w.record("5 stack", why=why, position=two.result["position"])
    write_world_artifact(w, ARTIFACT, "gate")


def test_cc4_held_verdict_records_its_head(tmp_path, monkeypatch):
    """7 CC4's unanswered pass: the held approve Core records on idle counts."""
    w = world(tmp_path, monkeypatch, review={"pipeline": True})
    try:
        a = w.agents
        t, b = approved_task(w, a)
        head = a.commit(b, {"app/login.py": "def login():\n    return True\n"})
        push(w, t, b)
        r = w.spawn(t, "review", "claude", checkout_ref=head)
        said = a.tool(r, "verdict", {"kind": "approve", "text": "Fine.",
                                     "findings": [{"severity": "Minor",
                                                   "path": "app/login.py",
                                                   "text": "a docstring",
                                                   "confidence": 0.9}]})  # fmt: skip
        assert said.startswith("Second pass (Core)"), said
        assert refused(w, t)  # the held verdict is not recorded yet
        a.idle(r, "Reviewed.")
        (ev,) = w.events(kind=rgate.EVENT)
        assert (ev["head"], ev["kind"], ev["passes"]) == (head, "approve", True), ev
        assert not open_pr(w, t).refused
    finally:
        w.stop()


def test_off_opens_unreviewed_as_today(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, on=False)
    try:
        a = w.agents
        t, b = approved_task(w, a)
        a.commit(b, {"app/login.py": "def login():\n    return True\n"})
        push(w, t, b)
        assert not open_pr(w, t).refused
    finally:
        w.stop()
