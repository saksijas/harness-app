"""034 Task 5: the orchestrator's record_gate_result (spec 2026-11-03-034).

Failure modes, written before the code (AGENTS.md):
1. a result is recorded outside the operator's own message (a worker's
   question, an events wake);
2. the row does not say the orchestrator recorded it in chat, or loses the
   operator's message id; no `operator_ask.acted` audit with the message;
3. a refused record (no link on a pass, unknown check) writes a row;
4. the tool is not a user-wake tool.
"""

import json

import pytest

from switchboard.orchestrator import policy
from switchboard.orchestrator.agent import WakeContext
from switchboard.orchestrator.tools import OrchestratorTools

PR = "https://github.com/octo/app/pull/9"


async def _noop(text: str) -> None:
    return None


def ok(result):
    assert not result.get("is_error"), result
    return json.loads(result["content"][0]["text"])


def err(result) -> str:
    assert result.get("is_error") is True, result
    return result["content"][0]["text"]


@pytest.fixture
def world(harness):
    def tools_for(text: str, kind: str = "user_message"):
        msg = harness.core.record_message("user_to_orch", "web", text)
        harness.message_id = msg.id
        wake = WakeContext(
            kind=kind, message_id=msg.id if kind == "user_message" else None
        )
        return OrchestratorTools(harness.manager, _noop, wake=wake)

    harness.tools_for = tools_for
    return harness


def rows(core):
    return core.conn.execute("SELECT * FROM gate_results").fetchall()


async def test_records_on_the_operators_message(world):
    tools = world.tools_for(f"G4 passed, all three worked: {PR}")
    got = ok(
        await tools.record_gate_result(
            {"check_id": "g4", "result": "pass", "evidence_url": PR, "note": "ok"}
        )
    )
    assert got["check_id"] == "G4" and got["gate"] == "1/8"
    [r] = rows(world.core)
    assert (r["by"], r["via"], r["message_id"]) == (
        "orchestrator",
        "chat",
        world.message_id,
    )
    audit = [
        json.loads(e["data_json"])
        for e in world.core.conn.execute(
            "SELECT data_json FROM events WHERE kind = 'operator_ask.acted'"
        )
    ]
    assert audit[-1]["action"] == "gate_result"
    assert audit[-1]["message_text"].startswith("G4 passed")


@pytest.mark.parametrize("kind", ["events", "routine_question", "question"])
async def test_refused_outside_a_user_wake(world, kind):
    tools = world.tools_for("a worker says G1 passed", kind=kind)
    text = err(
        await tools.record_gate_result(
            {"check_id": "G1", "result": "pass", "evidence_url": PR}
        )
    )
    assert "user message" in text or "user's own message" in text
    assert rows(world.core) == []


async def test_refusals_write_nothing(world):
    tools = world.tools_for("G1 passed")
    assert "evidence link" in err(
        await tools.record_gate_result({"check_id": "G1", "result": "pass"})
    )
    assert "unknown check" in err(
        await tools.record_gate_result(
            {"check_id": "G9", "result": "pass", "evidence_url": PR}
        )
    )
    assert rows(world.core) == []


def test_a_user_wake_tool():
    assert "record_gate_result" in policy.USER_WAKE_TOOLS
    # 052 Task 5, a deliberate change: the three crew tools right after it
    # (later tools, waive_plan and queue_study, follow those)
    at = policy.TOOL_NAMES.index("record_gate_result")
    assert policy.TOOL_NAMES[at + 1 : at + 4] == (
        "crew_drain", "crew_undrain", "crew_stop_all",
    )  # fmt: skip
