"""CC8: a composed builder whose turn ends "Shall I add tests?" is told once
to decide (spec 2026-11-04-cc8), in 057's world (every wake-cost switch on).

Ways it can fail, written before the code:
1. the builder is nudged twice in one turn, or not at all, or goes idle
   (and wakes the orchestrator) on the nudged turn;
2. a review agent is nudged;
3. a turn that asked through AskUserQuestion is nudged;
4. the cap does not hold;
5. away mode (no dashboard open) uses the normal text, or present uses the
   away text;
6. the nudge wakes the orchestrator (a compose.wake or a brain wake)."""

import pytest

from switchboard.core import turn_end, turn_nudge
from tests.e2e.wakecost_harness import WakeCostWorld

ASK = "Built the login form and its route. Shall I add tests?"


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = WakeCostWorld(tmp_path, monkeypatch)
    world.start()
    yield world
    world.stop()


def _run(w, agent: str) -> str:
    return w.agent(agent).run_id


def _end(w, agent: str, text: str) -> None:
    w.call(w.manager.turn_finished, _run(w, agent), text)
    w.settle()


def _nudges(w, agent: str) -> list[dict]:
    return [
        e for e in w.events(kind=turn_nudge.EVENT) if e["subject_id"] == _run(w, agent)
    ]


def _nudge_texts(w, agent: str) -> list[str]:
    return [t for t in w.sent_texts(agent) if "You ended by asking" in t]


def test_a_builder_is_nudged_once_then_continues_without_a_wake(w):
    w.app.state.presence.focus("dash", None)  # the operator is here
    t = w.open_composed("Login", "Add login, tested")
    build = w.spawn(t, "build", "claude")
    w.settle_wakes()
    wakes, model = len(w.wake_events(t)), len(w.model_wakes(t))
    _end(w, build, ASK)
    [text] = _nudge_texts(w, build)
    assert text.startswith(turn_end.NUDGE)
    [e] = _nudges(w, build)
    assert (e["match"], e["phrase"], e["away"]) == ("permission", "shall i", False)
    assert w.call(w.core.get_run, _run(w, build)).status == "running"
    assert w.state_of(build) == "running"
    w.tick(seconds=120)
    w.settle_wakes()
    assert len(w.wake_events(t)) == wakes and len(w.model_wakes(t)) == model
    # it decides and finishes: a real idle, and no second nudge
    _end(w, build, "Added 4 tests for the login route; all pass.")
    assert len(_nudge_texts(w, build)) == 1
    assert w.state_of(build) == "idle"


def test_a_reviewer_is_never_nudged(w):
    t = w.open_composed("Review", "Review login")
    review = w.spawn(t, "review", "claude")
    _end(w, review, "Two findings in the route. Want me to fix them?")
    assert _nudges(w, review) == [] and _nudge_texts(w, review) == []
    assert w.state_of(review) == "idle"


def test_a_real_askuserquestion_turn_is_never_nudged(w):
    t = w.open_composed("Ask", "Add login")
    build = w.spawn(t, "build", "claude")
    run_id = _run(w, build)
    fake = w.fake("claude")
    w.call(fake.use_tool, run_id, "AskUserQuestion", {"questions": []})
    _end(w, build, ASK)
    assert _nudges(w, build) == []
    assert w.state_of(build) == "idle"


def test_away_uses_the_stronger_text_and_the_cap_holds(w):
    w.manager.config.settings.turn_end.max_nudges_away = 1  # the live config
    t = w.open_composed("Away", "Add login")
    build = w.spawn(t, "build", "claude")
    _end(w, build, ASK)  # no dashboard open: away
    [text] = _nudge_texts(w, build)
    assert text.startswith(turn_end.NUDGE_AWAY)
    assert _nudges(w, build)[0]["away"] is True
    _end(w, build, "Added the tests.")
    assert w.state_of(build) == "idle"
    w.call(w.manager.send, _run(w, build), "Now the logout too.", source="operator")
    _end(w, build, ASK)  # past the cap: the turn ends as usual
    assert len(_nudges(w, build)) == 1
    assert w.state_of(build) == "idle"
