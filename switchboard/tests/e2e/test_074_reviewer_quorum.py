"""074: a review that answers "unavailable" is asked again 3 times, 5 min
apart; then the round moves on without it when the other reviewers of the
commit approved (spec 2026-11-10-074).

Ways it can fail, written before the code:
1. an overloaded review is resumed at once (it meets the same outage), or
   ends with a failure wake on the first answer;
2. the retry comes before 5 min, never, more than 3 times, on another
   commit, or after the old agent ended (the orchestrator's all_idle met
   with nobody reviewing);
3. after the 3rd retry it is skipped while another reviewer asked for
   changes or none is there; or it is not skipped although the other
   reviewer approved, and the orchestrator is woken for nothing;
4. a usage-limit / quota text is taken for "unavailable" (the account
   logic owns it);
5. a daemon restart while it waits forgets the retry;
6. the skip is not recorded (event) or not shown (notebook, card)."""

from datetime import timedelta

import pytest

from switchboard.compose import records, review_quorum
from tests.e2e.compose_harness import ComposeWorld, settle_orchestrator
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.wakecost_harness import WakeCostWorld

ARTIFACT = "reviewer_quorum"
OVERLOADED = 'API Error: 529 {"type":"error","error":{"type":"overloaded_error"}}'


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = WakeCostWorld(tmp_path, monkeypatch)
    w.edit_settings(max_concurrent_runs=6)
    w.start()
    yield w
    w.stop()


def _build(w) -> str:
    t = w.open_composed("Add login", "Add login, tested")
    build = w.spawn(t, "build", "claude")
    run = w.call(w.core.get_run, w.agent(build).run_id)
    w.call(w.manager.turn_finished, run.id, "Built the login form.")
    w.settle()
    return t


def _fail(w, agent: str, detail: str = OVERLOADED) -> str:
    run_id = w.agent(agent).run_id
    w.call(w.manager.failed, run_id, "crash", detail)
    w.settle()
    return run_id


def _reviews(w, t: str) -> list[records.Agent]:
    return [a for a in w.call(records.agents, w.core, t) if a.capability == "review"]


def _failed_wakes(w, t: str) -> list[str]:
    """The `compose.agent_failed` invariant lines (each one wakes)."""
    return [x for x in w.notebook(t).splitlines() if "re-brief or spawn another" in x]


def _retry_of(w, agent: str) -> str:
    """The review agent Core asked again in place of `agent`."""
    [ev] = [
        e for e in w.events(kind=review_quorum.RETRY_EVENT)
        if e["from_agent"] == agent
    ]  # fmt: skip
    return str(ev["subject_id"])


def _overload_three_retries(w, t: str, first: str) -> str:
    """`first` and its 3 retries answer overloaded; the last agent's id."""
    current = first
    for n in (1, 2, 3):
        _fail(w, current)
        assert w.agent(current).state == "waiting", n
        w.tick(minutes=4)
        assert w.agent(current).state == "waiting", "not before 5 min"
        w.tick(minutes=1.5)
        assert w.agent(current).state == "stopped"
        new = w.agent(_retry_of(w, current))
        assert new.checkout_ref == w.agent(first).checkout_ref
        assert new.runtime == "claude"
        assert f"retry {n} of 3" in w.task(new.agent_id)["body"]
        current = new.agent_id
    return current


def test_overloaded_review_is_asked_again_then_skipped_by_the_quorum(world):
    w = world
    t = _build(w)
    other = w.spawn(t, "review", "claude")
    first = w.spawn(t, "review", "claude")
    assert w.agent(other).checkout_ref == w.agent(first).checkout_ref
    w.agents.verdict(other, "approve", "looks right")
    w.settle()
    w.record("1 two reviewers of one commit, one approved", other=other, first=first)

    run_id = _fail(w, first)
    assert w.call(w.core.get_run, run_id).status == "failed"
    assert w.events(kind="crash.first") == [], "never resumed at once"
    assert _failed_wakes(w, t) == []
    assert 'answered "overloaded": Core asks again at' in w.notebook(t)
    card = w.api("GET", f"/api/tasks/{t}/situation").json()
    assert any("retry 1 of 3" in x for x in card["done_so_far"]), card
    w.record("2 overloaded: waiting, retry 1 due in 5 min",
             state=w.agent(first).state)  # fmt: skip

    last = _overload_three_retries(w, t, first)
    assert len(_reviews(w, t)) == 5  # other, first and 3 retries
    w.record("3 asked again 3 times, 5 min apart, same commit", last=last)

    _fail(w, last)
    assert w.agent(last).state == "stopped"
    [skip] = [e for e in w.events(kind=review_quorum.SKIPPED_EVENT)]
    assert skip["subject_id"] == last and skip["reason"] == "overloaded"
    assert skip["clean"] == [other] and skip["retries"] == 3
    assert skip["origin"] == first
    assert f'Agent {last} (review) skipped: "overloaded" after 3 retries' in w.notebook(
        t
    )
    card = w.api("GET", f"/api/tasks/{t}/situation").json()
    said = f'Agent {last} (review): skipped: "overloaded" after 3 retries'
    assert any(x.startswith(said) for x in card["done_so_far"]), card
    assert _failed_wakes(w, t) == []
    assert w.events(kind="crash.first") == []
    w.record("4 the 4th answer: skipped, the other reviewer approved",
             skipped=last, clean=skip["clean"])  # fmt: skip
    write_world_artifact(w, ARTIFACT, "quorum")


def test_a_reviewer_replaced_by_its_retry_does_not_block_the_quorum(world):
    w = world
    t = _build(w)
    other = w.spawn(t, "review", "claude")
    first = w.spawn(t, "review", "claude")
    _fail(w, other)
    w.tick(minutes=5.5)
    other2 = _retry_of(w, other)
    w.agents.verdict(other2, "approve", "looks right")
    w.settle()
    last = _overload_three_retries(w, t, first)
    _fail(w, last)
    [skip] = w.events(kind=review_quorum.SKIPPED_EVENT)
    assert skip["subject_id"] == last
    assert skip["clean"] == [other2], "the replaced reviewer is not counted"
    assert _failed_wakes(w, t) == []


def test_no_quorum_when_the_other_reviewer_asked_for_changes(world):
    w = world
    t = _build(w)
    other = w.spawn(t, "review", "claude")
    first = w.spawn(t, "review", "claude")
    w.agents.verdict(other, "changes", "the login test is missing")
    w.settle()
    last = _overload_three_retries(w, t, first)
    _fail(w, last)
    assert w.agent(last).state == "stopped"
    assert w.events(kind=review_quorum.SKIPPED_EVENT) == []
    [wake] = _failed_wakes(w, t)
    assert f"Agent {last} (review) failed" in wake
    assert '"overloaded" after 3 retries' in w.notebook(t)


def test_a_lone_reviewer_is_never_skipped(world):
    w = world
    t = _build(w)
    first = w.spawn(t, "review", "claude")
    last = _overload_three_retries(w, t, first)
    _fail(w, last)
    assert w.events(kind=review_quorum.SKIPPED_EVENT) == []
    assert len(_failed_wakes(w, t)) == 1


def test_a_retry_that_answers_gives_the_verdict(world):
    w = world
    t = _build(w)
    first = w.spawn(t, "review", "claude")
    _fail(w, first, "Request timed out")
    w.tick(minutes=5.5)
    [new] = [a for a in _reviews(w, t) if a.agent_id != first]
    w.agents.verdict(new.agent_id, "approve", "fine")
    w.settle()
    assert f"{new.agent_id} review: approve" in w.notebook(t)
    ev = w.events(kind=review_quorum.UNAVAILABLE_EVENT)[0]
    assert ev["reason"] == "timed out"
    assert w.events(kind=review_quorum.SKIPPED_EVENT) == []


def test_a_quota_text_is_not_unavailable(world):
    w = world
    t = _build(w)
    first = w.spawn(t, "review", "claude")
    _fail(w, first, "usage limit reached, service unavailable")
    assert w.events(kind=review_quorum.UNAVAILABLE_EVENT) == []
    assert w.agent(first).state != "waiting"


def test_a_restart_while_waiting_keeps_the_retry(world):
    w: ComposeWorld = world
    t = _build(w)
    first = w.spawn(t, "review", "claude")
    _fail(w, first, "503 Service Unavailable")
    w.restart()
    settle_orchestrator(w)
    assert w.agent(first).state == "waiting"
    w.tick(minutes=5.5)
    assert w.agent(first).state == "stopped"
    [new] = [a for a in _reviews(w, t) if a.agent_id != first]
    assert new.state not in records.ENDED_STATES


def test_unavailable_reads_only_provider_outages():
    u = review_quorum.unavailable
    assert u("crash", OVERLOADED) == "overloaded"
    assert u("crash", "stream timed out") == "timed out"
    assert u("crash", "502 Bad Gateway") == "unavailable"
    assert u("crash", "You've hit your usage limit") is None
    assert u("crash", "429 Too Many Requests, service unavailable") is None
    assert u("rate_limit", OVERLOADED) is None
    assert u("crash", "ValueError: boom") is None
    assert timedelta(minutes=5) == review_quorum.RETRY_AFTER
