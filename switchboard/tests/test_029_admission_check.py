"""029 Task 2: Core's response to a pass that admits a failure
(compose/admission_check.py), in 057's world (every wake-cost switch on).

Ways it can fail: an admitting approval is recorded clean, or bounced twice,
or loops; the answer is not measured; 028's inherited failure is bounced;
the cap does not hold; an unanswered bounce loses the approval; the flag is
missing from the notebook, the situation card or 055's body (or 055 keeps
a `verdict: approve` line crew would read); a builder's "tests pass … fails
on CI" is not sent back once; the switch off changes anything."""

import re

import pytest

from switchboard.compose import admission_check as ac
from switchboard.review_gh import text as gh_text
from tests.e2e.wakecost_harness import WakeCostWorld

ADMITS = "Approve. I could not verify the migration."
LINE = "I could not verify the migration."
CREW_VERDICT = re.compile(
    r"^[ \t]*verdict:[ \t]*(approve|changes)[ \t]+at[ \t]+(\S+)[ \t]*$", re.I | re.M
)


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = WakeCostWorld(tmp_path, monkeypatch)
    world.start()
    yield world
    world.stop()


def _verdict(w, agent: str, kind: str, text: str, **extra) -> str:
    return w.agents.tool(agent, "verdict", {"kind": kind, "text": text, **extra})


def _outcomes(w) -> list[str]:
    return [e["outcome"] for e in w.events(kind=ac.OUTCOME)]


def _review(w, title="Login"):
    t = w.open_composed(title, "Add login, tested")
    return t, w.spawn(t, "review", "claude")


def _card(w, t) -> list[str]:
    return w.api("GET", f"/api/tasks/{t}/situation").json()["done_so_far"]


def test_bounce_then_a_finding(w):
    t, r = _review(w)
    said = _verdict(w, r, "approve", ADMITS)
    assert said == ac.BOUNCE_REVIEW.format(line=LINE)
    [b] = w.events(kind=ac.BOUNCED)
    assert (b["role"], b["family"], b["line"]) == ("review", "unverified", LINE)
    nb = w.notebook(t)
    assert f"{r} review: approve held" in nb and f"{r} review: approve\n" not in nb
    said = _verdict(w, r, "changes", "The migration has no down step: a finding.")
    assert "admits" not in said
    assert _outcomes(w) == ["finding"]
    assert f"{r} review: changes" in w.notebook(t)


def test_bounce_then_explained(w):
    t, r = _review(w)
    _verdict(w, r, "approve", ADMITS)
    _verdict(w, r, "approve", "The migration is covered by test_migrate; it ran green.")
    assert _outcomes(w) == ["explained"]
    assert _card(w, t) == [] or not any("admits" in x for x in _card(w, t))


def test_second_admission_is_flagged_never_bounced_again(w):
    t, r = _review(w)
    _verdict(w, r, "approve", ADMITS)
    said = _verdict(w, r, "approve", "Approve; the migration still can't be verified.")
    assert said.endswith(ac.FLAGGED_NOTE)
    assert len(w.events(kind=ac.BOUNCED)) == 1 and _outcomes(w) == ["flagged"]
    assert f'{r} review: approve, admits: "' in w.notebook(t)
    assert any(
        x.startswith(f"Agent {r} (review) approved, but admits:") for x in _card(w, t)
    )
    # a later clean verdict clears the card's flag
    _verdict(w, r, "approve", "Rechecked with a database: the migration runs.")
    assert not any("admits" in x for x in _card(w, t))


def _inherited(w, owner: str) -> None:
    def go():
        core = w.core
        with core.tx():
            core.conn.execute(
                "INSERT INTO helper_requests (id, parent_task_id, parent_run_id,"
                " kind, brief, state, created_at, updated_at)"
                " VALUES ('hr_029', ?, 'run_x', 'test', 'b', 'done', 't', 't')",
                (owner,),
            )
            core.conn.execute(
                "INSERT INTO check_classes (helper_id, seq, name, head_sha,"
                " class, shared_ids_json, created_at)"
                " VALUES ('hr_029', 1, 'pytest', ?, 'inherited', ?, 't')",
                ("a" * 40, '["tests/test_db.py::test_pool"]'),
            )

    w.call(go)


def test_inherited_failure_is_not_bounced(w):
    t = w.open_composed("Pool", "Fix the pool")
    b = w.spawn(t, "build", "claude")
    _inherited(w, b)
    r = w.spawn(t, "review", "claude")
    said = _verdict(
        w, r, "approve", "Approve. The pool test failure is pre-existing on main."
    )
    assert said != ac.BOUNCE_REVIEW.format(line="x") and "did not accept" not in said
    assert w.events(kind=ac.BOUNCED) == []
    # 028 never excuses what was not verified
    assert "did not accept" in _verdict(w, r, "approve", ADMITS)


def test_task_cap(w):
    _, r = _review(w, "Cap")
    for _ in range(2):
        assert "did not accept" in _verdict(w, r, "approve", ADMITS)
        _verdict(w, r, "changes", "finding")
    said = _verdict(w, r, "approve", ADMITS)
    assert said.endswith(ac.FLAGGED_NOTE)
    assert len(w.events(kind=ac.BOUNCED)) == 2
    assert _outcomes(w)[-1] == "flagged"


def test_unanswered_bounce_is_flagged_on_idle(w):
    t, r = _review(w)
    _verdict(w, r, "approve", ADMITS)
    w.call(w.manager.turn_finished, w.agent(r).run_id, "I think it is fine.")
    w.settle()
    assert _outcomes(w) == ["unanswered"]
    assert f'{r} review: approve, admits: "{LINE}"' in w.notebook(t)
    assert any("approved, but admits" in x for x in _card(w, t))


def test_off_changes_nothing(w):
    w.manager.config.settings.review.admission_check = False
    t, r = _review(w)
    said = _verdict(w, r, "approve", ADMITS)
    assert "did not accept" not in said
    assert w.events(kind=ac.BOUNCED) == [] and w.events(kind=ac.OUTCOME) == []
    assert f"{r} review: approve" in w.notebook(t)


def _end(w, agent: str, text: str) -> None:
    w.call(w.manager.turn_finished, w.agent(agent).run_id, text)
    w.settle()


def test_builder_pass_with_a_failure_is_sent_back_once(w):
    t = w.open_composed("Build", "Add login")
    b = w.spawn(t, "build", "claude")
    _end(w, b, "Done. All tests pass. test_login fails on CI though.")
    want = ac.BOUNCE_BUILD.format(line="test_login fails on CI though.")
    assert [x for x in w.sent_texts(b) if x == want] == [want]
    assert w.call(w.core.get_run, w.agent(b).run_id).status == "running"
    _end(w, b, "Fixed test_login; all tests pass, CI included.")
    assert _outcomes(w) == ["fixed"]
    assert w.state_of(b) == "idle"


def test_builder_still_contradicting_is_flagged(w):
    t = w.open_composed("Build2", "Add login")
    b = w.spawn(t, "build", "claude")
    _end(w, b, "All tests pass. test_login fails on CI.")
    _end(w, b, "All tests pass; test_login still fails on CI.")
    assert _outcomes(w) == ["flagged"]
    assert f"Agent {b} (build) says the tests pass but admits" in w.notebook(t)
    assert w.state_of(b) == "idle"


def test_flagged_body_has_no_verdict_line():
    sha = "b" * 40
    body = gh_text.review_body("ok", [], [], "approve", sha, 1, admits=[LINE])
    assert CREW_VERDICT.search(body) is None
    assert f"admits: {LINE}" in body and gh_text.NOT_CLEAN in body
    clean = gh_text.review_body("ok", [], [], "approve", sha, 1)
    assert CREW_VERDICT.search(clean).group(1) == "approve"
