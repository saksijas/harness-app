"""Opt-in live checklist of M4R (spec §16, L1-L12). Skipped by default
(`addopts = -m 'not live'`); nothing here spends quota unless you run it.

    SWITCHBOARD_LIVE_CODEX_HOME=<throwaway copy of a logged-in CODEX_HOME> \\
        uv run pytest -m live tests/live/test_m4r_live.py -k l2 -s
    uv run pytest -m live tests/live/test_m4r_live.py -k l6 -s       # no quota
    sudo -u switchboard env \\
        SWITCHBOARD_LIVE_PROBE_PIDS=<an sbworker pid>,<an sbcodex pid> \\
        .venv/bin/pytest -m live tests/live/test_m4r_live.py -k l6 -s
    uv run pytest -m live tests/live/test_m4r_live.py -rs            # list the rest

What each item is and who runs it:

- L1: `tests/live/test_claude_signals_live.py` (Task 2), real Claude.
- L2: here, two short Codex turns on one thread; prints every sample so the
  record shows the exact `thread/tokenUsage/updated` shape.
- L6: here, the process probe. The own-tree part needs no account and no
  quota (a CPU-burning child of this test). The worker part reads the pids
  you pass, as the daemon user, on the server.
- L3-L5, L7-L12: by hand on the server or a laptop (a 25-minute command, a
  hung command, hooks, a cap, a script): deploy/README.md, "M4R live
  checklist". They are listed below as skips so `-rs` prints each one.

Real output only goes into the M4R execution record ("Live checklist"). A
result that differs from what the code assumes is an open item or a fix with
the fake changed to match, never a fake adjusted on its own.
"""

import asyncio
import json
import os
import subprocess
import sys
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest

from switchboard.core import procprobe
from switchboard.runtimes.base import RunSpec, UsageSample
from switchboard.runtimes.codex import CodexRuntime
from switchboard.runtimes.codex_signals import COUNT_KEYS, LAST_KEY, TOTAL_KEY
from switchboard.runtimes.env import codex_env

pytestmark = pytest.mark.live

HOME_ENV = "SWITCHBOARD_LIVE_CODEX_HOME"
BIN_ENV = "SWITCHBOARD_LIVE_CODEX_BIN"
MODEL_ENV = "SWITCHBOARD_LIVE_CODEX_MODEL"
PIDS_ENV = "SWITCHBOARD_LIVE_PROBE_PIDS"
RUN = "r_live_m4r_l2"


# --- L2: Codex token usage ---------------------------------------------------


class Recording:
    """Just enough of RuntimeCallbacks to run two one-word turns and keep
    every usage sample and runtime event."""

    def __init__(self) -> None:
        self.samples: list[UsageSample] = []
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.turns: asyncio.Queue[str] = asyncio.Queue()

    async def activity(self, run_id): ...
    async def message(self, run_id, text): ...
    async def session_started(self, run_id, session_id): ...
    async def tool_use(self, run_id, tool, tool_input, tool_id=None): ...
    async def tool_state(self, run_id, tool_id, state, name): ...

    async def usage(self, run_id, sample):
        self.samples.append(sample)

    async def record_runtime_event(self, run_id, event_kind, data):
        self.events.append((event_kind, data))

    async def question(self, run_id, kind, body):
        return {"allow": False}  # one-word answers need no tool

    async def turn_finished(self, run_id, summary):
        await self.turns.put("finished")

    async def failed(self, run_id, error_kind, detail):
        await self.turns.put(f"failed: {error_kind}: {detail}")


async def _turn(rec: Recording) -> None:
    outcome = await asyncio.wait_for(rec.turns.get(), timeout=240)
    assert outcome == "finished", outcome


async def test_l2_codex_token_usage_fields(tmp_path: Path) -> None:
    value = os.environ.get(HOME_ENV)
    if not value:
        pytest.skip(f"{HOME_ENV} is not set")
    wt = tmp_path / "wt"
    wt.mkdir()
    subprocess.run(["git", "init", "-q", str(wt)], check=True)
    rt = CodexRuntime(
        [os.environ.get(BIN_ENV, "codex")], lambda config_dir: codex_env(config_dir)
    )
    rec = Recording()
    rt.callbacks = rec
    spec = RunSpec(
        RUN,
        wt,
        Path(value),
        os.environ.get(MODEL_ENV),
        None,
        (),
        git_dir=wt / ".git",
        runtime="codex",
    )
    try:
        await rt.start(spec, "Reply with only the word: one")
        await _turn(rec)
        await rt.send(RUN, "Reply with only the word: two", "queue")
        await _turn(rec)
    finally:
        await rt.close(RUN)

    for sample in rec.samples:
        print("L2 sample", json.dumps(asdict(sample), default=str, sort_keys=True))
    for kind, data in rec.events:
        print("L2 event", kind, json.dumps(data, default=str, sort_keys=True))
    assert len(rec.samples) >= 2, "Codex sent fewer than two token usage reports"
    assert not [k for k, _ in rec.events if k.endswith("usage_unparsed")], (
        "a usage notification had a shape codex_signals does not read: update "
        "the signals and the fake together"
    )
    first, last = rec.samples[0], rec.samples[-1]
    assert {s.kind for s in rec.samples} == {"running_total"}
    assert len({s.segment for s in rec.samples}) == 1  # one thread, one segment
    for sample in rec.samples:
        total = sample.raw[TOTAL_KEY]
        assert set(COUNT_KEYS) <= set(total), sorted(total)
        assert LAST_KEY in sample.raw
    # A running total only grows (compared on the runtime's own numbers: the
    # sample's input_tokens is the uncached part); `last` is the latest turn.
    for key in ("inputTokens", "outputTokens"):
        assert last.raw[TOTAL_KEY][key] >= first.raw[TOTAL_KEY][key], key


# --- L6: the process probe ---------------------------------------------------


def _burn() -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", "while True: pass"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def test_l6_the_probe_reads_a_cpu_burning_child_of_this_process() -> None:
    probe = procprobe.probe_for_host()
    assert procprobe.self_check(probe) is None, "the probe cannot read process CPU"
    child = _burn()
    try:
        assert probe.alive(child.pid)
        first = probe.tree_cpu_seconds(child.pid)
        time.sleep(2)
        second = probe.tree_cpu_seconds(child.pid)
    finally:
        child.kill()
        child.wait()
    print(f"L6 own tree: pid {child.pid} cpu {first} -> {second}")
    assert first is not None and second is not None
    assert second > first, "a busy loop's CPU did not advance between two reads"
    assert not probe.alive(child.pid)


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="hidepid is a Linux /proc option"
)
def test_l6_proc_is_not_mounted_hidepid() -> None:
    from switchboard.doctor import _hidepid, read_proc_mounts

    hidden = _hidepid(read_proc_mounts())
    print("L6 /proc hidepid:", hidden)
    assert hidden is None, (
        f"/proc is mounted hidepid={hidden}: mount /proc without hidepid, or "
        "CPU-based hang detection is off (tool_overrun only)"
    )


def test_l6_worker_process_trees_are_readable_as_the_daemon_user() -> None:
    value = os.environ.get(PIDS_ENV)
    if not value:
        pytest.skip(
            f"{PIDS_ENV} is not set (run as the daemon user on the server, with "
            "the pid of a busy sbworker and sbcodex process)"
        )
    probe = procprobe.probe_for_host()
    pids = [int(p) for p in value.split(",") if p.strip()]
    assert pids
    firsts = {pid: probe.tree_cpu_seconds(pid) for pid in pids}
    time.sleep(5)
    for pid in pids:
        second = probe.tree_cpu_seconds(pid)
        print(f"L6 worker pid {pid}: cpu {firsts[pid]} -> {second}")
        assert probe.alive(pid), pid
        assert firsts[pid] is not None and second is not None, (
            f"pid {pid}: CPU unreadable (hidepid, or not running)"
        )
        assert second > firsts[pid], f"pid {pid} is not using CPU"


# --- The rest: by hand ---------------------------------------------------------

BY_HAND = {
    "L1": "tests/live/test_claude_signals_live.py (SWITCHBOARD_LIVE_CLAUDE_CONFIG_DIR)",
    "L3": "a Codex builder runs a 25-minute CPU-bound test: no stall, Health card "
    "shows the open tool and CPU advancing",
    "L4": "a Claude builder runs a 15-minute command in the foreground and in the "
    "background: record Claude's Bash timeout behaviour, no stall",
    "L5": "git commit with no -m and no editor (or `read`): tool_hung within "
    "tool_idle_minutes, the restart works, the notice reaches Telegram",
    "L7": "a Claude builder edits .claude/settings.json hooks mid-session: not "
    "loaded mid-session, the next build start is refused by the guard",
    "L8": "does codex app-server load .codex/hooks.json hooks, and re-read them "
    "mid-thread? record it",
    "L9": "server: an after_create hook through `check-worker hook`: runs as "
    "sbworker, worktree writable, curl fails (offline)",
    "L10": "budget.max_task_tokens 50000 on a small delivery: the cap question "
    "reaches Telegram, Extend continues from the checkpoint",
    "L11": "a script that writes its stdin to a file as an event hook: the payload "
    "is exactly the nine keys; a failing script leaves the delivery green",
    "L12": "switchboard doctor on the server and the laptop: every M4R line ok or "
    "an accepted WARN",
}


@pytest.mark.parametrize("item", sorted(BY_HAND, key=lambda k: int(k[1:])))
def test_by_hand(item: str) -> None:
    pytest.skip(f"{item}: {BY_HAND[item]} (deploy/README.md, 'M4R live checklist')")
