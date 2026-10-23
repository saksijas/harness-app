import asyncio
import os
from pathlib import Path

import pytest

from switchboard.runtimes.base import RunSpec
from switchboard.runtimes.claude import ClaudeRuntime

pytestmark = pytest.mark.live


class Answering:
    def __init__(self):
        self.finished = asyncio.Event()
        self.questions = []
        self.summary = ""

    async def activity(self, run_id): ...
    async def session_started(self, run_id, session_id): ...
    async def message(self, run_id, text): ...

    async def question(self, run_id, kind, body):
        self.questions.append((kind, body))
        if kind == "decision":
            q = body["questions"][0]
            return {"answers": {q["question"]: q["options"][1]["label"]}}
        return {"allow": True}

    async def turn_finished(self, run_id, summary):
        self.summary = summary
        self.finished.set()

    async def failed(self, run_id, error_kind, detail):
        raise AssertionError(f"{error_kind}: {detail}")


async def test_ask_user_question_round_trip(tmp_path):
    config_dir = Path(os.environ["SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR"])
    rec = Answering()
    rt = ClaudeRuntime()
    rt.callbacks = rec
    spec = RunSpec("r_live", tmp_path, config_dir, "claude-opus-5-5", None, ())
    await rt.start(
        spec,
        (
            "Use the AskUserQuestion tool once to ask me to pick between 'red' and "
            "'blue' (in that order), then reply with only the colour I picked."
        ),
    )
    await asyncio.wait_for(rec.finished.wait(), timeout=180)
    await rt.close("r_live")
    assert rec.questions and rec.questions[0][0] == "decision"
    assert "blue" in rec.summary.lower()


# skip permissions: the design rests on four CLI facts under
# bypassPermissions (CLI 2.1.285). Re-run on every CLI upgrade.
async def test_bypass_permissions_still_routes_ask_and_hook_decisions(
    tmp_path, monkeypatch
):
    from switchboard.runtimes import claude as claude_mod
    from switchboard.runtimes.policy import Decision

    config_dir = Path(os.environ["SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR"])
    real_decide = claude_mod.decide

    def decide(tool_name, tool_input, *args, **kwargs):
        command = str((tool_input or {}).get("command", ""))
        if tool_name == "Bash" and "DENYME" in command:
            return Decision("deny", "denied by the live test's hook")
        if tool_name == "Bash" and "ASKME" in command:
            return Decision("ask", "asked by the live test's hook")
        return real_decide(tool_name, tool_input, *args, **kwargs)

    monkeypatch.setattr(claude_mod, "decide", decide)
    rec = Answering()
    rt = ClaudeRuntime()
    rt.callbacks = rec
    asked: list[tuple[str, dict]] = []
    real_can_use_tool = rt._can_use_tool

    async def can_use_tool(spec, tool_name, tool_input, context, **kw):
        asked.append((tool_name, dict(tool_input)))
        return await real_can_use_tool(spec, tool_name, tool_input, context, **kw)

    rt._can_use_tool = can_use_tool
    spec = RunSpec(
        "r_live_skip", tmp_path, config_dir, "claude-opus-5-5", None, (),
        skip_permissions=True,
    )  # fmt: skip
    await rt.start(
        spec,
        (
            "Do these steps in order, one tool call each, and do not skip any "
            "even if one fails:\n"
            "1. Run the Bash command `echo plain-ok > plain.txt`.\n"
            "2. Run the Bash command `echo DENYME > denied.txt`.\n"
            "3. Run the Bash command `echo ASKME > asked.txt`.\n"
            "4. Use the AskUserQuestion tool once to ask me to pick between "
            "'red' and 'blue' (in that order).\n"
            "Then reply with only the colour I picked."
        ),
    )
    await asyncio.wait_for(rec.finished.wait(), timeout=300)
    await rt.close("r_live_skip")
    names = [(n, i.get("command", "")) for n, i in asked]
    print("can_use_tool calls:", names)
    print("questions:", [k for k, _ in rec.questions])
    # a Bash command the hook lets through runs with no can_use_tool call
    assert (tmp_path / "plain.txt").read_text().strip() == "plain-ok"
    assert not any("plain-ok" in c for _, c in names)
    # a hook deny still blocks the call
    assert not (tmp_path / "denied.txt").exists()
    # a hook ask still reaches can_use_tool (the operator allowed it)
    assert any("ASKME" in c for _, c in names)
    assert ("permission" in [k for k, _ in rec.questions])
    assert (tmp_path / "asked.txt").read_text().strip() == "ASKME"
    # AskUserQuestion reaches the operator and the answer comes back
    assert "decision" in [k for k, _ in rec.questions]
    assert "blue" in rec.summary.lower()
