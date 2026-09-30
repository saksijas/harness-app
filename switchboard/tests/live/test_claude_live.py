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
