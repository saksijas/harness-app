"""Opt-in live item L1 (M4R spec §16) for the Claude signals (M4R Task 2):
the usage shape and semantics of a real CLI, and the session pid.

    SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR=<a throwaway logged-in config dir> \\
        uv run pytest -m live tests/live/test_claude_signals_live.py -s

Three one-word turns: two on one connection, then a resume of the session
on a new connection. Every sample is printed (raw numbers included) for the
M4R execution record. It pins the field names `claude_signals` reads and
that `model_usage` is a running total; whether a resumed session continues
its totals (what the bundled CLI's schema says) is printed, not asserted:
either way the session-keyed segment is right (Core's down-going rule covers
a restart from zero).
"""

import asyncio
import json
import os
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

import pytest

from switchboard.runtimes.base import RunSpec, UsageSample
from switchboard.runtimes.claude import ClaudeRuntime
from switchboard.runtimes.claude_signals import MODEL_USAGE_KEYS, TURN_USAGE_KEYS

pytestmark = pytest.mark.live

CONFIG_ENV = "SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR"
RUN = "r_live_signals"


class Recording:
    def __init__(self) -> None:
        self.session = ""
        self.samples: list[UsageSample] = []
        self.tools: list[tuple[str, str, str]] = []
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.turns: asyncio.Queue[str] = asyncio.Queue()

    async def activity(self, run_id): ...
    async def message(self, run_id, text): ...
    async def tool_use(self, run_id, tool, tool_input, tool_id=None): ...

    async def session_started(self, run_id, session_id):
        self.session = session_id

    async def tool_state(self, run_id, tool_id, state, name):
        self.tools.append((tool_id, state, name))

    async def usage(self, run_id, sample):
        self.samples.append(sample)

    async def record_runtime_event(self, run_id, event_kind, data):
        self.events.append((event_kind, data))

    async def question(self, run_id, kind, body):
        return {"allow": False}  # one-word answers need no tool

    async def turn_finished(self, run_id, summary):
        await self.turns.put("finished")

    async def failed(self, run_id, error_kind, detail):
        await self.turns.put(f"failed: {error_kind}")


async def _turn(rec: Recording) -> None:
    assert await asyncio.wait_for(rec.turns.get(), timeout=180) == "finished"


def _turn_output(sample: UsageSample) -> int:
    return int((sample.raw.get("usage") or {}).get("output_tokens", 0))


async def test_l1_usage_shape_running_totals_resume_and_pid(tmp_path):
    value = os.environ.get(CONFIG_ENV)
    if not value:
        pytest.skip(f"{CONFIG_ENV} is not set")
    rec = Recording()
    rt = ClaudeRuntime()
    rt.callbacks = rec
    spec = RunSpec(RUN, tmp_path, Path(value), None, None, ())
    await rt.start(spec, "Reply with only the word: one")
    await _turn(rec)
    pid = rt.session_pid(RUN)
    assert pid is not None
    os.kill(pid, 0)  # alive, and ours to signal
    await rt.send(RUN, "Reply with only the word: two", "queue")
    await _turn(rec)
    await rt.close(RUN)
    assert rt.session_pid(RUN) is None
    await rt.resume(replace(spec, session_id=rec.session), "Reply: three")
    await _turn(rec)
    await rt.close(RUN)

    for sample in rec.samples:
        print("L1 sample", json.dumps(asdict(sample), default=str, sort_keys=True))
    first, second, third = rec.samples
    assert {s.kind for s in rec.samples} == {"running_total"}
    assert first.segment == second.segment == third.segment
    entry = next(iter(first.raw["model_usage"].values()))
    required = set(MODEL_USAGE_KEYS.values()) - {"thinkingTokens"}
    assert required <= set(entry), sorted(entry)
    assert set(TURN_USAGE_KEYS.values()) <= set(first.raw["usage"])
    # A running total includes the earlier turn; a per-turn value would not.
    assert second.output_tokens >= first.output_tokens + _turn_output(second)
    assert second.cost_usd is not None and second.cost_usd >= (first.cost_usd or 0)
    continued = third.output_tokens >= second.output_tokens + _turn_output(third)
    print("L1 resume continued the session's totals:", continued)
