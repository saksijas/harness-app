"""Prompt-cache TTL check (P1 Task 8, roadmap CC10).

Claude Code gives the main thread a 1h prompt-cache TTL on a subscription;
subagents get 5 min. A subagent that waits longer than 5 min loses its cache
and writes the whole prefix again. A 1h subagent TTL saves those re-writes but
prices every cache write at 2x base input instead of 1.25x. `analyze` measures
which side wins on the operator's own transcripts.

The method follows the public description in kuzyakiev/agents
(`claude/skills/1h_subagent_check/SKILL.md`). That repository states no
licence, so this is a fresh implementation of the method, not a port.

Method, per transcript file (streamed line by line, never loaded whole):
- one assistant record is one call (repeats of a message id are skipped);
- input-side cost = input + 5m writes (1.25x) + 1h writes (2x) + reads (per
  model), at list price: a share of a usage limit, not a bill;
- an expiry is a call that follows a gap of more than 300 s with a rewrite of
  at least 2,000 tokens that exceeds its cache read;
  gaps of 5-60 min are what a 1h TTL saves,
  longer gaps nothing saves;
- counterfactual (`usd_cf`): subagent writes cost 2x and each saved expiry's
  saved tokens (min of the write, the previous prompt and the 5m write)
  cost a read instead of a write; the main thread is as is;
- a subagent's first call has no earlier call to expire after; its prefix is
  shared with the main thread, so it is never counted as an expiry.
"""

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

# (base input, cache-read multiplier) in USD per million tokens, list price.
# Matched by the longest key that prefixes the model name; unknown models price
# like claude-opus-5-5 with a read multiplier of 0.1.
PRICES: dict[str, tuple[float, float]] = {
    "claude-opus-5-5": (4.0, 0.05),
    "claude-sonnet-5-5": (2.0, 0.1),
    "claude-fable-5-1": (10.0, 0.025),
    "claude-fable-5": (10.0, 0.1),
    "claude-haiku-5-5": (0.10, 0.1),
    "claude-haiku-4-5-20251001": (1.0, 0.1),
}
UNKNOWN_PRICE = (4.0, 0.1)
HAIKU_5_5_LONG = 0.50  # base input when the call's prompt exceeds the limit
HAIKU_5_5_LONG_PROMPT = 100_000
DEFAULT_MODEL = "claude-opus-5-5"
WRITE_5M = 1.25
WRITE_1H = 2.0
EXPIRY_GAP = timedelta(seconds=300)
LONG_GAP = timedelta(minutes=60)
EXPIRY_MIN_TOKENS = 2000
MIN_SAVING = 0.05
MAIN, SUB, TOTAL = "main", "subagent", "total"


def price(model: str, prompt_tokens: int = 0) -> tuple[float, float]:
    """(base input, cache read) USD per million tokens for one call."""
    keys = [k for k in PRICES if model.startswith(k)]
    base, mult = PRICES[max(keys, key=len)] if keys else UNKNOWN_PRICE
    long_haiku = keys and max(keys, key=len) == "claude-haiku-5-5"
    if long_haiku and prompt_tokens > HAIKU_5_5_LONG_PROMPT:
        base = HAIKU_5_5_LONG
    return base, base * mult


@dataclass
class GroupCost:
    calls: int = 0
    usd_cur: float = 0.0
    usd_cf: float = 0.0
    ev_5_60: int = 0  # expiries after a 5-60 min gap (a 1h TTL saves them)
    ev_5_60_tok: int = 0  # the tokens they wrote again
    e1: int = 0  # tokens written to the 1h cache now

    def add(self, other: "GroupCost") -> None:
        self.calls += other.calls
        self.usd_cur += other.usd_cur
        self.usd_cf += other.usd_cf
        self.ev_5_60 += other.ev_5_60
        self.ev_5_60_tok += other.ev_5_60_tok
        self.e1 += other.e1


@dataclass
class TtlReport:
    calls: int = 0
    files: dict[str, int] = field(default_factory=lambda: {MAIN: 0, SUB: 0})
    groups: dict[str, GroupCost] = field(default_factory=dict)

    def to_json(self, ndigits: int = 4) -> dict[str, Any]:
        out = asdict(self)
        for g in out["groups"].values():
            g["usd_cur"] = round(g["usd_cur"], ndigits)
            g["usd_cf"] = round(g["usd_cf"], ndigits)
        out["groups"] = dict(sorted(out["groups"].items()))
        return out


def is_subagent(path: Path) -> bool:
    return "subagents" in path.parts or path.name.startswith("agent-")


# P5a Task 3: `stamp`, `call_cost` and `input_cost` are public for the Miner;
# the old private names stay as aliases.
def stamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else None


def _calls(path: Path, since: datetime):
    """The file's assistant calls in file order: (time, model, usage)."""
    seen: set[str] = set()
    with path.open(encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(rec, dict):
                continue
            msg = rec.get("message")
            if rec.get("type") != "assistant" or not isinstance(msg, dict):
                continue
            usage, at = msg.get("usage"), stamp(rec.get("timestamp"))
            if not isinstance(usage, dict) or at is None or at < since:
                continue
            key = msg.get("id")
            if isinstance(key, str):
                if key in seen:
                    continue
                seen.add(key)
            yield at, str(msg.get("model") or DEFAULT_MODEL), usage


def _int(value: Any) -> int:
    return value if isinstance(value, int) and value > 0 else 0


def call_cost(usage: dict[str, Any], model: str) -> tuple[int, int, int, int]:
    """(plain input, 5m writes, 1h writes, reads) of one call."""
    created = _int(usage.get("cache_creation_input_tokens"))
    split = usage.get("cache_creation")
    if isinstance(split, dict):
        w1 = _int(split.get("ephemeral_1h_input_tokens"))
        w5 = _int(split.get("ephemeral_5m_input_tokens"))
    else:
        w1, w5 = 0, created
    return (
        _int(usage.get("input_tokens")),
        w5,
        w1,
        _int(usage.get("cache_read_input_tokens")),
    )


def input_cost(
    usage: dict[str, Any],
    model: str,
    prices: Callable[[str, int], tuple[float, float]] = price,
) -> tuple[int, float]:
    """(input-side tokens, list-price USD) of one call."""
    plain, w5, w1, reads = call_cost(usage, model)
    tokens = plain + w5 + w1 + reads
    base, read = prices(model, tokens)
    usd = (plain * base + w5 * base * WRITE_5M + w1 * base * WRITE_1H
           + reads * read) / 1e6  # fmt: skip
    return tokens, usd


_stamp, _call_cost = stamp, call_cost
# end P5a Task 3


def _read_file(path: Path, since: datetime, sub: bool, groups: dict[str, GroupCost]):
    last: datetime | None = None
    last_prompt = 0
    n = 0
    for at, model, usage in _calls(path, since):
        n += 1
        plain, w5, w1, reads = call_cost(usage, model)
        written = w5 + w1
        prompt = plain + reads + written
        p_in, p_read = price(model, prompt)
        cur = (plain * p_in + w5 * p_in * WRITE_5M + w1 * p_in * WRITE_1H
               + reads * p_read) / 1e6  # fmt: skip
        cost = GroupCost(calls=1, usd_cur=cur, e1=w1)
        cf = cur
        if sub:
            saved = 0
            gap = at - last if last is not None else None
            if (
                gap is not None
                and EXPIRY_GAP < gap <= LONG_GAP
                and written >= EXPIRY_MIN_TOKENS
                and written > reads
            ):
                saved = min(written, last_prompt, w5)
                cost.ev_5_60, cost.ev_5_60_tok = 1, saved
            cf = (
                plain * p_in + (written - saved) * p_in * WRITE_1H
                + saved * p_read + reads * p_read
            ) / 1e6  # fmt: skip
        cost.usd_cf = cf
        last, last_prompt = at, prompt
        for key in ((SUB, f"{SUB}|{model}") if sub else (MAIN,)):
            groups.setdefault(key, GroupCost()).add(cost)
    return n


def analyze(roots: list[Path], now: datetime, days: int = 14) -> TtlReport:
    since = now - timedelta(days=days)
    report = TtlReport()
    for root in sorted(roots):
        for path in sorted(root.rglob("*.jsonl")):
            try:
                if path.stat().st_mtime < since.timestamp():
                    continue  # nothing in it can be newer than its mtime
                sub = is_subagent(path)
                n = _read_file(path, since, sub, report.groups)
            except OSError:
                continue
            if n:
                report.calls += n
                report.files[SUB if sub else MAIN] += 1
    total = GroupCost()
    for key in (MAIN, SUB):
        if key in report.groups:
            total.add(report.groups[key])
    report.groups[TOTAL] = total
    return report


def _pct(cur: float, cf: float) -> str:
    return "n/a" if cur <= 0 else f"{(cf - cur) / cur * 100:+.1f}%"


def recommend(report: TtlReport) -> tuple[bool, str]:
    """Whether to enable the 1h subagent TTL, and the one-line reason."""
    total = report.groups.get(TOTAL, GroupCost())
    sub = report.groups.get(SUB, GroupCost())
    change = _pct(total.usd_cur, total.usd_cf)
    if total.calls == 0:
        return False, "keep 5m: no calls in the window to measure"
    if total.usd_cur > 0 and total.usd_cf <= total.usd_cur * (1 - MIN_SAVING):
        return True, (
            f"1h subagent TTL saves {change[1:]} of input cost "
            f"({sub.ev_5_60} expiries of 5-60 min): set "
            "CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL=1h in ~/.claude/settings.json env"
        )
    return False, (
        f"keep 5m: 1h subagent TTL changes input cost by {change}, "
        f"under the {MIN_SAVING:.0%} saving it needs"
    )


def default_roots(config: Any) -> list[Path]:
    return [
        a.config_dir / "projects" for a in config.accounts if a.provider == "claude"
    ]


def format_report(report: TtlReport) -> str:
    lines = [
        f"calls {report.calls}; files main {report.files[MAIN]}, "
        f"subagent {report.files[SUB]}"
    ]
    for key, g in sorted(report.groups.items()):
        lines.append(
            f"{key}: {g.calls} calls, usd {g.usd_cur:.2f} -> {g.usd_cf:.2f} "
            f"({_pct(g.usd_cur, g.usd_cf)}), ev_5-60 {g.ev_5_60} "
            f"({g.ev_5_60_tok} tok), e1 {g.e1}"
        )
    lines.append(recommend(report)[1])
    return "\n".join(lines)

