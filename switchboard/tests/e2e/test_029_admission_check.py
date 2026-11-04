"""029 Task 3, the E2E world (spec 2026-11-04-029): a composed task's review
on GitHub (055 on, the fake gh) in 057's world (every wake-cost switch on).

Ways it can fail, written before the code:
1. an approve that says "could not verify the migration" is posted as
   `verdict: approve at <sha>`, or bounced more than once;
2. the reviewer's answer with a finding is not posted as `changes`;
3. a failure 028 recorded as inherited is bounced;
4. a second admission after the bounce loops, is posted with a verdict
   line crew reads as an approve, enqueues the captain, or wakes the
   orchestrator."""

import re

import pytest

from switchboard.compose import admission_check as ac
from switchboard.review_gh import text as gh_text
from tests.e2e.test_review_conversation_world import opened
from tests.e2e.wakecost_harness import WakeCostWorld

ADMITS = "Approve. I could not verify the migration."
CREW_VERDICT = re.compile(
    r"^[ \t]*verdict:[ \t]*(approve|changes)[ \t]+at[ \t]+(\S+)[ \t]*$", re.I | re.M
)
FINDING = [
    {
        "severity": "Important",
        "path": "app/login.py",
        "line": 1,
        "text": "the migration has no down step",
    }
]


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = WakeCostWorld(tmp_path, monkeypatch)
    world.edit_settings(review={"github_conversation": True})
    world.start()
    world.set_gh(review_writes=True)
    yield world
    world.stop()


def _wakes(w, t) -> tuple[int, int]:
    w.settle_wakes()
    return len(w.wake_events(t)), len(w.model_wakes(t))


def test_bounced_once_then_the_answer_is_a_finding(w):
    p = opened(w)
    head = p.head()
    before = _wakes(w, p.t)
    said = p.verdict("approve", text=ADMITS)
    assert said == ac.BOUNCE_REVIEW.format(line="I could not verify the migration.")
    assert p.reviews() == [] and p.rounds() == []  # nothing posted
    assert _wakes(w, p.t) == before  # a bounce wakes no one
    said = p.verdict("changes", text="Listed it as a finding.", findings=FINDING)
    assert "Core posted it on PR" in said, said
    (rev,) = p.reviews()
    assert CREW_VERDICT.findall(rev["body"]) == [("changes", head)]
    assert [e["outcome"] for e in w.events(kind=ac.OUTCOME)] == ["finding"]


def test_an_inherited_failure_is_not_bounced(w):
    p = opened(w)

    def inherited():
        with w.core.tx():
            w.core.conn.execute(
                "INSERT INTO helper_requests (id, parent_task_id, parent_run_id,"
                " kind, brief, state, created_at, updated_at)"
                " VALUES ('hr_e2e', ?, 'run_x', 'test', 'b', 'done', 't', 't')",
                (p.b,),
            )
            w.core.conn.execute(
                "INSERT INTO check_classes (helper_id, seq, name, head_sha, class,"
                " shared_ids_json, created_at)"
                " VALUES ('hr_e2e', 1, 'pytest', ?, 'inherited', '[]', 't')",
                ("a" * 40,),
            )

    w.call(inherited)
    said = p.verdict("approve", text="Approve. The pool test failure is pre-existing.")
    assert "Core posted it on PR" in said, said
    assert w.events(kind=ac.BOUNCED) == []
    (rev,) = p.reviews()
    assert CREW_VERDICT.findall(rev["body"]) == [("approve", p.head())]
    assert p.rounds()[0]["state"] == "approved"


def test_a_second_admission_is_flagged_no_loop_no_wake(w):
    p = opened(w)
    before = _wakes(w, p.t)
    assert "did not accept" in p.verdict("approve", text=ADMITS)
    said = p.verdict("approve", text="Approve; the migration still can't be verified.")
    assert said.endswith(ac.FLAGGED_NOTE) and "Core posted it on PR" in said
    (rev,) = p.reviews()
    assert CREW_VERDICT.search(rev["body"]) is None  # crew reads no approve
    assert "admits: the migration still can't be verified." in rev["body"]
    assert gh_text.NOT_CLEAN in rev["body"]
    [rnd] = p.rounds()
    assert (rnd["verdict"], rnd["state"]) == ("approve", "done")  # no captain
    assert len(w.events(kind=ac.BOUNCED)) == 1
    assert [e["outcome"] for e in w.events(kind=ac.OUTCOME)] == ["flagged"]
    card = w.api("GET", f"/api/tasks/{p.t}/situation").json()["done_so_far"]
    assert any(x.startswith(f"Agent {p.r} (review) approved, but admits") for x in card)
    assert _wakes(w, p.t) == before
