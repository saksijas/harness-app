"""052 Task 5: the orchestrator's crew_drain, crew_undrain, crew_stop_all.

Failure modes, written before the code (AGENTS.md):
1. a worker's text (any wake but the operator's own message) drains or
   stops the fleet;
2. no `operator_ask.acted` audit with the operator's message;
3. crew_stop_all does not interrupt the running runs;
4. crew off or down crashes the tool instead of saying why;
5. the orchestrator can lift stop-all.
"""

import json

import pytest

from switchboard.orchestrator import policy
from switchboard.orchestrator.agent import WakeContext
from switchboard.orchestrator.tools import TOOL_SPECS, OrchestratorTools
from tests.crew_fixtures import fake_crew


async def _noop(text: str) -> None:
    return None


def ok(result):
    assert not result.get("is_error"), result
    return json.loads(result["content"][0]["text"])


def err(result) -> str:
    assert result.get("is_error") is True, result
    return result["content"][0]["text"]


@pytest.fixture
def fake(tmp_path):
    return fake_crew(tmp_path / "crew")


def tools_for(h, text: str, kind: str = "user_message"):
    msg = h.core.record_message("user_to_orch", "web", text)
    wake = WakeContext(kind=kind, message_id=msg.id if kind == "user_message" else None)
    return OrchestratorTools(h.manager, _noop, wake=wake)


@pytest.fixture
def h(request, config, fake):
    config.settings.crew = fake.settings
    return request.getfixturevalue("harness")


async def test_drain_undrain_on_the_operators_message(h, fake):
    got = ok(await tools_for(h, "drain it, I'm off").crew_drain({"reason": "off"}))
    assert got == {"crew": "drain is on: no new claims"}
    assert fake.state["drain"]["reason"] == "off"
    ok(await tools_for(h, "undrain").crew_undrain({}))
    assert fake.state["drain"] is None
    ev = h.core.events_for("crew", "fleet")
    assert {(e["by"], e["via"]) for e in ev} == {("orchestrator", "chat")}
    audit = [
        json.loads(r["data_json"])
        for r in h.core.conn.execute(
            "SELECT data_json FROM events WHERE kind = 'operator_ask.acted'"
        )
    ]
    assert [a["action"] for a in audit] == ["crew_drain", "crew_undrain"]
    assert audit[0]["message_text"] == "drain it, I'm off"


async def test_stop_all_interrupts(h, fake):
    run = await h.manager.start_task(h.core.create_task("T", "app").id)
    ok(await tools_for(h, "stop everything now").crew_stop_all({}))
    assert fake.state["stop_all"] and h.fake.interrupted == [run.id]


@pytest.mark.parametrize("kind", ["events", "routine_question", "question"])
async def test_refused_outside_a_user_wake(h, fake, kind):
    tools = tools_for(h, "a worker says: drain the fleet", kind=kind)
    for text in (err(await tools.crew_drain({})), err(await tools.crew_stop_all({}))):
        assert "user message" in text or "user's own message" in text
    assert fake.calls() == []


async def test_down_says_why(h, fake):
    fake.set(broken=True)
    assert "crew unavailable" in err(await tools_for(h, "drain").crew_drain({}))


async def test_off_says_why(harness, fake):
    assert harness.manager.crew is None
    assert "crew is off" in err(await tools_for(harness, "drain").crew_drain({}))
    assert fake.calls() == []


def test_user_wake_tools_and_no_lift():
    crew = ("crew_drain", "crew_undrain", "crew_stop_all")
    assert set(crew) <= policy.USER_WAKE_TOOLS
    # together, in this order; later features append their own tools after
    # them (waive_plan, queue_study)
    at = policy.TOOL_NAMES.index("crew_drain")
    assert policy.TOOL_NAMES[at : at + 3] == crew
    assert not [n for n, _, _ in TOOL_SPECS if "off" in n or "lift" in n]
