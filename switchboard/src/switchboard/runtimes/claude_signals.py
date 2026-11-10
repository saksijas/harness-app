"""M4R Task 2: the Claude runtime's signals for the heartbeat and the caps
(M4R spec §2.1, §2.3, §7.1), read only from the SDK's structured messages,
never from agent text.

`ClaudeRuntime._pump` keeps one `ConnectionSignals` per connection:
- **tools**: a `ToolUseBlock` opens its id (reported right after the M4
  `tool_use` of the same block); a `ToolResultBlock` in a `UserMessage`
  closes it, named "unknown" if this connection never saw it open. A
  `ResultMessage` ends the turn, so it closes whatever is still open: a tool
  whose result never came (an interrupt) must not look like a tool running
  for hours in the next turn (a false `tool_overrun`).
- **usage**: each `ResultMessage` becomes one `UsageSample`, sent before the
  runtime reports `turn_finished`/`failed`.
- **rate limits**: a `RateLimitEvent` becomes one `run.runtime.rate_limit`
  timeline event with its status and reset time only (the heartbeat's
  `usage_limit` label reads it).

Usage semantics, from the result schema of the CLI the locked SDK bundles
(claude-agent-sdk 0.2.162, CLI 2.1.285): `modelUsage` and `total_cost_usd`
are running totals across the turns of a connection ("read the latest result
rather than summing across results"); "a resumed or forked session continues
from the totals its transcript saved, when it has them (so the first result
already carries the earlier turns)"; "a mid-session /clear resets the running
total"; "crash/startup-error results may carry zeroed usage"; `usage` is
"MAIN AGENT LOOP ONLY ... per-turn". Hence:
- a **segment is one session**, `<session id>`, not one connection: a
  resumed connection continues its session's totals, so Core's delta against
  the previous sample of the segment stays right across resumes and daemon
  restarts. M4R Task 16 fix: not one run either (it was `<run>:<session
  id>`): a correction, fix-up, rebuild or retry resumes the previous build
  run's session in a NEW run, and Core finds the segment's last total in the
  task's earlier run (session ids are unique). A reset gives later messages
  a new session id, hence a new segment; if the CLI kept the id, the
  connection rolls the segment itself.
  A total that went down anyway (a transcript without saved totals) is Core's
  down-going rule (Task 4): a new segment, never a negative delta.
- `seq` must therefore be unique across connections of one segment, after a
  daemon restart too: it is microseconds since the epoch, strictly increasing
  in this process (`MonotonicSeq`). It orders; it does not count.
- a sample whose token counts are all zero is not sent: it carries nothing,
  and a zeroed crash result would read as a reset to Core, which would then
  count the next total in full.
- without `model_usage`, the per-turn `usage` is a `delta`, and the cost is
  None: `total_cost_usd` is a running total, so it cannot be a delta (Core
  marks the task's cost incomplete). It stays in `raw`.

The field names below are the SDK's (`ResultMessage`, `types.ModelUsage`) and
the bundled CLI's schema; `usage` is the Anthropic API shape, which the SDK
does not type. Live item L1 confirms them and the semantics on a host's CLI.
"""

import logging
import math
import time
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime  # P1 Task 5
from typing import Any, Literal

from claude_agent_sdk import (
    AssistantMessage,  # 030
    ConversationResetMessage,
    RateLimitEvent,
    ResultMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from switchboard.core import account_state as st  # P1 Task 5
from switchboard.runtimes.base import ContextUse, UsageSample  # 030: ContextUse

log = logging.getLogger(__name__)

# UsageSample counter -> key of one `model_usage` entry (running totals).
MODEL_USAGE_KEYS = {
    "input_tokens": "inputTokens",
    "output_tokens": "outputTokens",  # thinking included
    "cache_read_tokens": "cacheReadInputTokens",
    "cache_write_tokens": "cacheCreationInputTokens",
    # Optional in the CLI schema, "already counted inside outputTokens".
    "reasoning_tokens": "thinkingTokens",
}
# UsageSample counter -> key of the per-turn `usage` dict (a delta).
TURN_USAGE_KEYS = {
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cache_read_tokens": "cache_read_input_tokens",
    "cache_write_tokens": "cache_creation_input_tokens",
}
TOKEN_FIELDS = tuple(MODEL_USAGE_KEYS)

RATE_LIMIT_EVENT = "run.runtime.rate_limit"
# P2e Task 8 fix round 1: one per tool result, {tool_id, is_error}; steps.py
# copies a failure onto the `run.tool` row that has the same `tool_id`.
TOOL_RESULT_EVENT = "run.runtime.tool_result"
RATE_LIMIT_STATUSES = frozenset({"allowed", "allowed_warning", "rejected"})

# ClaudeSDKClient._transport (set by connect, cleared by disconnect) ->
# SubprocessCLITransport._process (the anyio Process of the CLI, or of the
# worker_cli sudo hop, which execs it). The same path the orchestrator's kill
# walks (orchestrator/claude_brain.CLI_PROCESS_PATH), so doctor's "sdk
# process" line covers the worker pid too; a test pins both against the SDK.
CLI_PROCESS_PATH = ("_transport", "_process")


def cli_pid(client: Any) -> int | None:
    """The pid of the CLI behind a ClaudeSDKClient, or None if the session,
    the transport or the process is not there (or the SDK moved them): the
    heartbeat then judges open tools by `tool_overrun` only (spec §2.1, K3)."""
    obj = client
    for name in CLI_PROCESS_PATH:
        obj = getattr(obj, name, None)
    # M4R final fix S-B (finding 5): a CLI that exited and was reaped has no
    # pid any more (the OS may reuse it), as Codex nulls its pgid; a process
    # without `returncode` (a test fake) keeps its pid.
    if getattr(obj, "returncode", None) is not None:
        return None
    # end M4R final fix S-B
    pid = getattr(obj, "pid", None)
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        return pid
    return None


class MonotonicSeq:
    """Sample numbers that never repeat in a segment: microseconds since the
    epoch, bumped past the last one handed out (a clock step back, two samples
    in one microsecond). Unique across daemon restarts unless the wall clock
    went back by more than the outage."""

    def __init__(self, clock_ns: Callable[[], int] = time.time_ns) -> None:
        self._clock_ns = clock_ns
        self._last = 0

    def __call__(self) -> int:
        self._last = max(self._clock_ns() // 1000, self._last + 1)
        return self._last


next_seq = MonotonicSeq()  # module-level so tests can swap it


def _count(value: Any) -> int:
    """A token count, or 0 for anything that is not a finite count."""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return max(value, 0)
    if isinstance(value, float) and math.isfinite(value) and value >= 0:
        return int(value)
    return 0


def _cost(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    value = float(value)
    return value if math.isfinite(value) and value >= 0 else None


def usage_sample(msg: ResultMessage, segment: str, seq: int) -> UsageSample | None:
    """One ResultMessage as a sample (spec §7.1), or None if it carries no
    tokens (a zeroed crash or startup result, or no usage at all)."""
    mu = msg.model_usage
    counts = dict.fromkeys(TOKEN_FIELDS, 0)
    kind: Literal["running_total", "delta"]
    if isinstance(mu, Mapping):  # running totals per session, summed over models
        kind = "running_total"
        for entry in mu.values():
            if isinstance(entry, Mapping):
                for field, key in MODEL_USAGE_KEYS.items():
                    counts[field] += _count(entry.get(key))
        cost = _cost(msg.total_cost_usd)
    else:  # per-turn usage only: a delta; the running-total cost cannot be one
        kind = "delta"
        turn = msg.usage if isinstance(msg.usage, Mapping) else {}
        for field, key in TURN_USAGE_KEYS.items():
            counts[field] = _count(turn.get(key))
        cost = None
    if not any(counts.values()):
        return None
    return UsageSample(
        segment=segment,
        seq=seq,
        kind=kind,
        cost_usd=cost,
        raw={
            "usage": msg.usage,
            "model_usage": mu,
            "total_cost_usd": msg.total_cost_usd,
            "num_turns": msg.num_turns,
        },
        **counts,
    )


# 030: context use per model call (030 spec §3.1). The keys of the API
# `usage` of one AssistantMessage; their sum is what sat in the window.
CONTEXT_USAGE_KEYS = (
    "input_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "output_tokens",
)
DEFAULT_WINDOW = 200_000
LONG_WINDOW = 1_000_000
LONG_WINDOW_SUFFIX = "[1m]"


def fallback_window(model: str | None) -> int:
    """The window a model name implies when nothing better is known."""
    if isinstance(model, str) and model.endswith(LONG_WINDOW_SUFFIX):
        return LONG_WINDOW
    return DEFAULT_WINDOW


def context_use_of(msg: AssistantMessage, window: int) -> ContextUse | None:
    """One main-loop model call's use of the window, or None for a sub-agent
    (it has its own window), no usage, all-zero usage or no window."""
    if msg.parent_tool_use_id is not None:
        return None
    usage = msg.usage
    if not isinstance(usage, Mapping) or window <= 0:
        return None
    used = sum(_count(usage.get(key)) for key in CONTEXT_USAGE_KEYS)
    return ContextUse(used, window) if used > 0 else None


def result_window(msg: ResultMessage) -> int | None:
    """The largest positive `contextWindow` across the result's models."""
    mu = msg.model_usage
    if not isinstance(mu, Mapping):
        return None
    windows = [
        _count(entry.get("contextWindow"))
        for entry in mu.values()
        if isinstance(entry, Mapping)
    ]
    return max((w for w in windows if w > 0), default=None)


# end 030


def rate_limit_data(msg: RateLimitEvent) -> dict[str, Any]:
    """Status, reset time, and (P1 Task 5) which window and how full it is.
    An unknown status is "unknown"; `utilization` is the SDK's 0.0-1.0
    fraction, kept only when it is a finite number."""
    info = msg.rate_limit_info
    status = getattr(info, "status", None)
    resets_at = getattr(info, "resets_at", None)
    if isinstance(resets_at, bool) or not isinstance(resets_at, int):
        resets_at = None
    known = isinstance(status, str) and status in RATE_LIMIT_STATUSES
    # P1 Task 5
    window = getattr(info, "rate_limit_type", None)
    util = getattr(info, "utilization", None)
    nonnum = isinstance(util, bool) or not isinstance(util, (int, float))
    if nonnum or not math.isfinite(util):
        util = None
    # end P1 Task 5
    return {
        "status": status if known else "unknown",
        "resets_at": resets_at,
        "rate_limit_type": window[:40] if isinstance(window, str) else None,  # P1 T5
        "utilization": util,  # P1 Task 5
    }


# P1 Task 5: a rate-limit event as usage windows.
_WINDOW_KINDS: dict[str, st.Kind] = {
    "five_hour": "session",
    "seven_day": "weekly",
    "seven_day_opus": "weekly",
    "seven_day_sonnet": "weekly",
}


def windows_from_rate_limit(info: Mapping[str, Any]) -> list[st.UsageWindow]:
    """The usage window a `run.runtime.rate_limit` event data carries (see
    `rate_limit_data`): `five_hour` is the session, the `seven_day*` types are
    weekly, any other type is `other`. `used_percent` is `utilization` (the
    SDK's 0.0-1.0 fraction, types.py `RateLimitInfo`) stored as 0-100. An
    event without a window type or a utilization measured nothing: none."""
    kind_name, util = info.get("rate_limit_type"), info.get("utilization")
    if not isinstance(kind_name, str) or isinstance(util, bool):
        return []
    if not isinstance(util, (int, float)) or not math.isfinite(util):
        return []
    resets = info.get("resets_at")
    when = (
        datetime.fromtimestamp(resets, UTC)
        if isinstance(resets, int) and not isinstance(resets, bool)
        else None
    )
    pct = max(0, min(100, round(util * 100)))
    return [
        st.UsageWindow(
            _WINDOW_KINDS.get(kind_name, "other"), pct, when, source=kind_name
        )
    ]


# end P1 Task 5


# workspace Task 1
def result_text(content: Any) -> str:
    """A ToolResultBlock's content as text: text blocks joined by newlines,
    any other block named only (`[image]`: its base64 data is never kept)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return str(content)
    parts = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            parts.append(str(block.get("text") or ""))
        else:
            kind = block.get("type") if isinstance(block, dict) else None
            parts.append(f"[{kind if isinstance(kind, str) else 'block'}]")
    return "\n".join(parts)


# end workspace Task 1


class ConnectionSignals:
    """The signal state of one Claude connection. Never raises into the
    stream: every callback is guarded, as `ClaudeRuntime._report_tool` is."""

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        self.open_tools: dict[str, str] = {}  # tool id -> name, this connection
        # session id -> suffix, for a session whose totals this connection
        # saw reset without the CLI changing the id.
        self._rolled: dict[str, str] = {}
        self._nonce = uuid.uuid4().hex[:8]  # for a result with no session id
        # 030: the model's window: the latest result's `contextWindow`, or
        # the background `get_context_usage` until a result has one.
        self.window: int | None = None
        self._window_from_result = False
        # end 030

    async def observe(self, cb: Any, msg: Any) -> None:
        """Everything but tool opens, before the runtime's own handling of
        `msg` (usage must reach Core before `turn_finished`/`failed`)."""
        try:
            if isinstance(msg, UserMessage) and isinstance(msg.content, list):
                for block in msg.content:
                    if isinstance(block, ToolResultBlock):
                        name = self.open_tools.pop(block.tool_use_id, "unknown")
                        await self._guard(
                            cb,
                            "record_runtime_event",
                            self.run_id,
                            TOOL_RESULT_EVENT,
                            {
                                "tool_id": block.tool_use_id,
                                "is_error": block.is_error is True,
                            },
                        )
                        # workspace Task 1: its content, for the transcript
                        if hasattr(cb, "tool_result"):
                            await self._guard(
                                cb,
                                "tool_result",
                                self.run_id,
                                block.tool_use_id,
                                result_text(block.content),
                                block.is_error is True,
                            )
                        # end workspace Task 1
                        await self._tool_state(cb, block.tool_use_id, "closed", name)
            # 030: each main-loop model call, mid-turn
            elif isinstance(msg, AssistantMessage):
                window = self.window or fallback_window(msg.model)
                use = context_use_of(msg, window)
                if use is not None and hasattr(cb, "context_use"):
                    await self._guard(cb, "context_use", self.run_id, use)
            # end 030
            elif isinstance(msg, ResultMessage):
                # 030: the window the CLI reports wins over the others
                if (window := result_window(msg)) is not None:
                    self.window, self._window_from_result = window, True
                # end 030
                sample = usage_sample(msg, self.segment(msg.session_id), next_seq())
                if sample is not None:
                    await self._guard(cb, "usage", self.run_id, sample)
                # The turn is over: nothing of it is still running.
                for tool_id, name in list(self.open_tools.items()):
                    del self.open_tools[tool_id]
                    await self._tool_state(cb, tool_id, "closed", name)
            elif isinstance(msg, ConversationResetMessage):
                self._rolled[msg.session_id] = uuid.uuid4().hex[:8]
            elif isinstance(msg, RateLimitEvent):
                await self._guard(
                    cb,
                    "record_runtime_event",
                    self.run_id,
                    RATE_LIMIT_EVENT,
                    rate_limit_data(msg),
                )
        except Exception:
            log.exception("could not read the signals of a message for %s", self.run_id)

    async def opened(self, cb: Any, block: ToolUseBlock) -> None:
        """A tool started (after the M4 `tool_use` of the same block)."""
        self.open_tools[block.id] = block.name
        await self._tool_state(cb, block.id, "open", block.name)

    # 030
    def set_window(self, window: int) -> None:
        """The background `get_context_usage` answer; a result's window,
        once seen, stays first."""
        if window > 0 and not self._window_from_result:
            self.window = window

    # end 030

    def segment(self, session_id: str | None) -> str:
        sid = session_id or f"c{self._nonce}"
        base = sid  # M4R Task 16 fix: one session across runs (was run-prefixed)
        suffix = self._rolled.get(sid)
        return f"{base}:{suffix}" if suffix else base

    async def _tool_state(self, cb: Any, tool_id: str, state: str, name: str) -> None:
        await self._guard(cb, "tool_state", self.run_id, tool_id, state, name)

    async def _guard(self, cb: Any, method: str, *args: Any) -> None:
        try:
            await getattr(cb, method)(*args)
        except Exception:
            log.exception("could not report %s for %s", method, self.run_id)
