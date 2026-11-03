"""M4R Task 3: the Codex app-server's signals for the heartbeat and for usage
(M4R spec §2.2), kept out of codex.py, which only calls in.

Shapes are codex-cli 0.159.3's (`codex app-server generate-json-schema`):

- `item/started` / `item/completed` carry `item`, with a string `id` and a
  `type`. The tool kinds are `commandExecution`, `fileChange` and
  `mcpToolCall` (spec §2.2). Every other kind (agent text, reasoning, plans,
  the routine tool's `dynamicToolCall`, ...) is not a tool here: an open
  "tool" that never closes would hold off `silent` and later read as
  `tool_overrun`. A `webSearch` never gets here (M4S's backstop fails the run
  first).
- `thread/tokenUsage/updated` carries `threadId` and `tokenUsage` with
  `total` and `last`. Each is a TokenUsageBreakdown: `inputTokens` (taken as
  including the cached ones, as the plan does), `cachedInputTokens`,
  `outputTokens` (reasoning included), `reasoningOutputTokens`,
  `totalTokens` and `cacheWriteInputTokens`. `total` is the thread's running
  total; Core (Task 4) turns it into deltas per segment, which is the thread
  id. `cacheWriteInputTokens` is not split out: under that reading it is
  inside `inputTokens` already, and splitting it would count it twice.
  `raw` keeps both breakdowns whole. Live item L2 confirms all of this on a
  real thread, including what a resumed thread's `total` starts from.

Codex reports no cost: `cost_usd` is always None (spec R13).

Every callback is guarded. A raising one is logged and the stream goes on.
A callbacks object from before M4R (a test double without these methods) is
not told at all.
"""

import logging
from dataclasses import dataclass, field
from typing import Any

from switchboard.runtimes.base import (  # 030: ContextUse
    ContextUse,
    RuntimeCallbacks,
    UsageSample,
)

log = logging.getLogger(__name__)

ITEM_COMPLETED = "item/completed"
TURN_COMPLETED = "turn/completed"
TOKEN_USAGE = "thread/tokenUsage/updated"
TOOL_ITEM_TYPES = frozenset({"commandExecution", "fileChange", "mcpToolCall"})
UNKNOWN_TOOL = "unknown"  # a close whose open was never seen (base protocol)
# ThreadTokenUsageUpdatedNotification, codex-cli 0.159.3
THREAD_KEY = "threadId"
USAGE_KEY = "tokenUsage"
TOTAL_KEY = "total"
LAST_KEY = "last"
INPUT_KEY = "inputTokens"
CACHED_KEY = "cachedInputTokens"
OUTPUT_KEY = "outputTokens"
REASONING_KEY = "reasoningOutputTokens"
COUNT_KEYS = (INPUT_KEY, CACHED_KEY, OUTPUT_KEY, REASONING_KEY)
# Another shape: one timeline note per session, naming key names only.
USAGE_UNPARSED = "run.runtime.usage_unparsed"
# P2e Task 8 fix round 1: one per finished tool item, {tool_id, is_error}
TOOL_RESULT = "run.runtime.tool_result"
MAX_UNPARSED_KEYS = 20
MAX_KEY_CHARS = 40
MAX_SEGMENT_CHARS = 200
# 030: the model's window, on `tokenUsage` (null from the fake app-server)
WINDOW_KEY = "modelContextWindow"
TOTAL_TOKENS_KEY = "totalTokens"


def tool_name(item: dict[str, Any]) -> str | None:
    """The name M4's `tool_use` row gives this item (as
    CodexRuntime._report_tool does); None when the item is not a tool."""
    kind = item.get("type")
    if kind == "commandExecution":
        return "Bash"
    if kind == "fileChange":
        return "Edit"
    if kind == "mcpToolCall":
        return f"mcp__{item.get('server')}__{item.get('tool')}"
    return None


def _item_id(item: Any) -> str | None:
    """A tool item's id; None for anything else (no id, not a tool kind)."""
    if not isinstance(item, dict) or item.get("type") not in TOOL_ITEM_TYPES:
        return None
    ident = item.get("id")
    return ident if isinstance(ident, str) and ident else None


def item_failed(item: Any) -> bool:
    """A finished tool item that failed: status "failed", or a command that
    exited non-zero (a boolean is not an exit code)."""
    if not isinstance(item, dict):
        return False
    code = item.get("exitCode")
    return item.get("status") == "failed" or (
        isinstance(code, int) and not isinstance(code, bool) and code != 0
    )


# workspace Task 1
def result_content(item: dict[str, Any]) -> dict[str, Any]:
    """What a finished tool item gave back: a command's output and exit code,
    a file change's changes (with their unified diffs), an MCP call's result
    and error."""
    kind = item.get("type")
    if kind == "commandExecution":
        return {
            "output": item.get("aggregatedOutput") or "",
            "exit_code": item.get("exitCode"),
        }
    if kind == "fileChange":
        return {"changes": item.get("changes") or []}
    return {"result": item.get("result"), "error": item.get("error")}


# end workspace Task 1


def _count(breakdown: dict[str, Any], key: str) -> int:
    """A token count; a missing, negative, fractional, boolean or string
    value counts as 0 (never guessed at)."""
    value = breakdown.get(key)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0


def _keys(obj: dict[str, Any]) -> list[str]:
    return sorted(str(k)[:MAX_KEY_CHARS] for k in obj)[:MAX_UNPARSED_KEYS]


@dataclass(frozen=True)
class Unparsed:
    problem: str
    keys: list[str]


def read_usage(params: dict[str, Any]) -> dict[str, Any] | Unparsed:
    """The notification's `tokenUsage`, or why it is another shape."""
    usage = params.get(USAGE_KEY)
    if not isinstance(usage, dict):
        return Unparsed("no tokenUsage object", _keys(params))
    total = usage.get(TOTAL_KEY)
    if not isinstance(total, dict):
        return Unparsed("no tokenUsage.total object", _keys(usage))
    if not any(key in total for key in COUNT_KEYS):
        return Unparsed("tokenUsage.total has none of the known fields", _keys(total))
    return usage


def sample(usage: dict[str, Any], segment: str, seq: int) -> UsageSample:
    """A running-total sample from a well-formed `tokenUsage`."""
    total, last = usage[TOTAL_KEY], usage.get(LAST_KEY)
    inp, cached = _count(total, INPUT_KEY), _count(total, CACHED_KEY)
    return UsageSample(
        segment=segment,
        seq=seq,
        kind="running_total",
        input_tokens=max(0, inp - cached),
        output_tokens=_count(total, OUTPUT_KEY),
        cache_read_tokens=cached,
        cache_write_tokens=0,
        reasoning_tokens=_count(total, REASONING_KEY),
        cost_usd=None,
        raw={
            "total": dict(total),
            "last": dict(last) if isinstance(last, dict) else last,
        },
    )


# 030: context use (030 spec §3.2). `last` is one model request, which is
# what Codex's own percentage reads too (live item L2-030).
def context_use(usage: dict[str, Any]) -> ContextUse | None:
    """The window's use from a well-formed `tokenUsage`, or None without a
    positive window or any tokens in `last`."""
    window, last = usage.get(WINDOW_KEY), usage.get(LAST_KEY)
    if not isinstance(window, int) or isinstance(window, bool) or window <= 0:
        return None
    if not isinstance(last, dict):
        return None
    total = last.get(TOTAL_TOKENS_KEY)
    if isinstance(total, int) and not isinstance(total, bool) and total >= 0:
        used = total
    else:
        used = _count(last, INPUT_KEY) + _count(last, OUTPUT_KEY)
    return ContextUse(used, window) if used > 0 else None


# end 030


async def _tell(cb: RuntimeCallbacks, method: str, run_id: str, *args: Any) -> None:
    fn = getattr(cb, method, None)
    if fn is None:  # callbacks from before M4R: nobody to tell
        return
    try:
        await fn(run_id, *args)
    except Exception:  # signals must never break the stream
        log.exception("could not report Codex %s for %s", method, run_id)


@dataclass
class SessionSignals:
    """One Codex session's signal state (CodexRuntime's `_Session.signals`)."""

    open_tools: dict[str, str] = field(default_factory=dict)  # item id -> name
    seqs: dict[str, int] = field(default_factory=dict)  # segment -> last seq
    unparsed_told: bool = False

    async def opened(
        self, cb: RuntimeCallbacks, run_id: str, item: dict[str, Any]
    ) -> None:
        """`item/started`, after M4's `tool_use` row: a tool item opens."""
        ident = _item_id(item)
        if ident is None:
            return
        name = tool_name(item) or UNKNOWN_TOOL
        self.open_tools[ident] = name
        await _tell(cb, "tool_state", run_id, ident, "open", name)

    async def observe(
        self,
        cb: RuntimeCallbacks,
        run_id: str,
        method: str,
        params: dict[str, Any],
        thread_id: str,
    ) -> None:
        """Every notification, before codex.py's own branches: a tool item
        closes; a turn's end closes whatever it left open (nothing runs
        after it, and an open tool would read as a stall); usage."""
        if method == ITEM_COMPLETED:
            item = params.get("item")
            ident = _item_id(item)
            if ident is not None:
                await _tell(
                    cb,
                    "record_runtime_event",
                    run_id,
                    TOOL_RESULT,
                    {"tool_id": ident, "is_error": item_failed(item)},
                )
                # workspace Task 1: its content, for the transcript
                await _tell(
                    cb,
                    "tool_result",
                    run_id,
                    ident,
                    result_content(item),
                    item_failed(item),
                )
                # end workspace Task 1
                name = self.open_tools.pop(ident, UNKNOWN_TOOL)
                await _tell(cb, "tool_state", run_id, ident, "closed", name)
        elif method == TURN_COMPLETED:
            left, self.open_tools = self.open_tools, {}
            for ident, name in left.items():
                await _tell(cb, "tool_state", run_id, ident, "closed", name)
        elif method == TOKEN_USAGE:
            await self._usage(cb, run_id, params, thread_id)

    async def _usage(
        self, cb: RuntimeCallbacks, run_id: str, params: dict[str, Any], thread_id: str
    ) -> None:
        usage = read_usage(params)
        if isinstance(usage, Unparsed):
            if not self.unparsed_told:
                self.unparsed_told = True
                log.warning(
                    "Codex token usage for %s is in an unknown shape (%s)",
                    run_id,
                    usage.problem,
                )
                data: dict[str, Any] = {
                    "method": TOKEN_USAGE,
                    "problem": usage.problem,
                    "keys": usage.keys,
                }
                await _tell(cb, "record_runtime_event", run_id, USAGE_UNPARSED, data)
            return
        # A sub-agent's thread keeps its own running total: its own segment.
        segment = params.get(THREAD_KEY)
        if not isinstance(segment, str) or not 0 < len(segment) <= MAX_SEGMENT_CHARS:
            segment = thread_id
        seq = self.seqs.get(segment, 0) + 1
        self.seqs[segment] = seq
        await _tell(cb, "usage", run_id, sample(usage, segment, seq))
        # 030: the main thread's window only; a sub-agent's thread has its own
        main = params.get(THREAD_KEY) in (None, thread_id)
        if main and (use := context_use(usage)) is not None:
            await _tell(cb, "context_use", run_id, use)
        # end 030
