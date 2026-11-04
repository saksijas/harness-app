"""CC8 Task 2: Core's response at turn end (core/turn_nudge.py) on a bare
RunManager with the fake runtime (manual runs).

Ways it can fail: the nudge is not sent, or sent twice in one turn, or past
the cap; the run goes idle (a run_idle wake) on a nudged turn; a reviewer,
a read-only run, a step run or a routed question is nudged; away mode is
not used; the nudge records a turn source and so changes who started the
turn."""

import asyncio
import dataclasses

import pytest

from switchboard import attention_store
from switchboard.core import capacity, turn_end, turn_nudge
from switchboard.core.persona_seed import seed_personas
from switchboard.core.runs import TURN_SOURCE_EVENT, RunManager
from switchboard.core.service import Core
from switchboard.core.store import connect
from switchboard.runtimes.fake import FakeRuntime
from tests.test_worktrees import make_repo

ASK = "Implemented the login form. Shall I add tests?"


@pytest.fixture
def env(tmp_path, config):
    make_repo(config.repos[0].path)
    core = Core(connect(tmp_path / "db.sqlite"))
    capacity.sync_accounts(core, config.accounts)
    seed_personas(core)
    fake = FakeRuntime()
    manager = RunManager(core, config, {"claude": fake})
    fake.callbacks = manager
    seen: list[str] = []

    async def listener(kind, data):
        seen.append(kind)

    manager.listeners.append(listener)
    presence = attention_store.Presence()
    presence.focus("s1", None)  # the operator has the dashboard open
    attention_store.bind_presence(core, presence)
    yield core, manager, fake, seen, presence
    attention_store.bind_presence(core, None)


def _nudges(core, run_id):
    return [e for e in core.events_for("run", run_id) if e["kind"] == turn_nudge.EVENT]


def _sent(fake, run_id):
    return [t for r, t, _ in fake.sent if r == run_id]


async def _start(manager, core, **kw):
    return await manager.start_task(core.create_task("T", "app", **kw).id)


async def test_a_builder_asking_gets_one_nudge_then_idles(env):
    core, manager, fake, seen, _ = env
    run = await _start(manager, core)
    await manager.turn_finished(run.id, ASK)
    [text] = _sent(fake, run.id)
    assert text.startswith(turn_end.NUDGE)
    assert 'ended with: "Shall I add tests?"' in text
    assert core.get_run(run.id).status == "running"
    assert "run_idle" not in seen
    [e] = _nudges(core, run.id)
    assert (e["match"], e["phrase"], e["n"], e["away"]) == (
        "permission", "shall i", 1, False,
    )  # fmt: skip
    # the nudged turn ends asking again: once per turn, so a real idle now
    await manager.turn_finished(run.id, ASK)
    assert len(_sent(fake, run.id)) == 1
    assert core.get_run(run.id).status == "idle"
    assert seen.count("run_idle") == 1


async def test_the_nudge_records_no_turn_source(env):
    core, manager, _, _, _ = env
    run = await _start(manager, core)
    await manager.send(run.id, "go", source="operator")
    await manager.turn_finished(run.id, ASK)
    sources = [
        e["source"] for e in core.events_for("run", run.id)
        if e["kind"] == TURN_SOURCE_EVENT
    ]  # fmt: skip
    assert sources == ["operator"]


async def test_the_cap_holds(env):
    core, manager, fake, _, _ = env
    run = await _start(manager, core)
    for _ in range(5):
        await manager.turn_finished(run.id, ASK)  # nudged (or idle at cap)
        await manager.turn_finished(run.id, "Added it.")  # the nudged turn ends
        if core.get_run(run.id).status == "idle":
            await manager.send(run.id, "next", source="operator")
    assert len(_nudges(core, run.id)) == 3
    assert len([t for t in _sent(fake, run.id) if t.startswith(turn_end.NUDGE)]) == 3


async def test_off_sends_nothing(env):
    core, manager, fake, _, _ = env
    manager.config.settings.turn_end.nudge = False
    run = await _start(manager, core)
    await manager.turn_finished(run.id, ASK)
    assert _sent(fake, run.id) == [] and core.get_run(run.id).status == "idle"


async def test_a_decided_turn_is_not_nudged(env):
    core, manager, fake, _, _ = env
    run = await _start(manager, core)
    await manager.turn_finished(run.id, "Done. Added tests; all pass.")
    assert _sent(fake, run.id) == [] and _nudges(core, run.id) == []


async def test_a_planner_is_nudged_a_reviewer_is_not(env):
    core, manager, _, _, _ = env
    plan = await _start(manager, core, mode="plan")
    await manager.turn_finished(plan.id, "Plan written. Should I start building?")
    assert len(_nudges(core, plan.id)) == 1
    # a manual review run (the seeded reviewer is Codex): its snapshot's role
    review = await _start(manager, core, mode="plan")
    snap = manager.snapshot_of(review)
    as_review = dataclasses.replace(snap, role="review", mode="review")
    core.conn.execute(
        "UPDATE runs SET persona_json = ? WHERE id = ?",
        (as_review.to_json(), review.id),
    )
    await manager.turn_finished(review.id, "Two findings. Want me to fix them?")
    assert _nudges(core, review.id) == []
    assert core.get_run(review.id).status == "idle"


async def test_a_step_run_is_not_nudged(env):
    core, manager, _, _, _ = env
    run = await _start(manager, core)
    core.conn.execute("UPDATE runs SET step_id = 'st_1' WHERE id = ?", (run.id,))
    await manager.turn_finished(run.id, ASK)
    assert _nudges(core, run.id) == []


async def test_an_asked_question_is_not_nudged(env):
    core, manager, fake, _, _ = env
    run = await _start(manager, core)
    await fake.use_tool(run.id, "AskUserQuestion", {"questions": []})
    await manager.turn_finished(run.id, ASK)
    assert _nudges(core, run.id) == []
    # the mark lasts one turn only
    await manager.send(run.id, "next", source="operator")
    await manager.turn_finished(run.id, ASK)
    assert len(_nudges(core, run.id)) == 1


async def test_a_pending_question_is_not_nudged(env):
    core, manager, fake, _, _ = env
    run = await _start(manager, core)
    fake.ask(run.id, "permission", {"tool": "Bash", "input": {"command": "x"}})
    await asyncio.sleep(0)
    assert core.pending_question_for(run.id) is not None
    await manager.turn_finished(run.id, ASK)
    assert _nudges(core, run.id) == []


async def test_away_uses_the_stronger_text_and_five(env):
    core, manager, fake, _, presence = env
    presence.drop("s1")  # no dashboard open: away
    run = await _start(manager, core)
    for _ in range(7):
        await manager.turn_finished(run.id, ASK)
        await manager.turn_finished(run.id, "Added it.")
        if core.get_run(run.id).status == "idle":
            await manager.send(run.id, "next", source="operator")
    nudges = _nudges(core, run.id)
    assert len(nudges) == 5 and all(e["away"] for e in nudges)
    assert _sent(fake, run.id)[0].startswith(turn_end.NUDGE_AWAY)


async def test_an_interrupted_turn_is_not_nudged(env):
    core, manager, fake, _, _ = env
    run = await _start(manager, core)
    fake._live.add(run.id)
    await manager.interrupt(run.id)
    await manager.turn_finished(run.id, ASK)
    assert _nudges(core, run.id) == [] and core.get_run(run.id).status == "idle"
