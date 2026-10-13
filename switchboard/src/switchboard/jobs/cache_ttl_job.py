"""The `cache_ttl` job (P1 Task 8, roadmap CC10): once a month, measure what
a 1h subagent prompt-cache TTL would save and tell the operator in a note of
at most three lines. It changes no setting; the note says what to set."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any

from switchboard.core.service import Core
from switchboard.tools import cache_ttl

EVERY = timedelta(days=30)


def note(report: cache_ttl.TtlReport) -> str:
    sub = report.groups.get(cache_ttl.SUB, cache_ttl.GroupCost())
    total = report.groups[cache_ttl.TOTAL]
    return "\n".join(
        [
            f"Prompt-cache TTL check: {report.calls} calls, subagent expiries"
            f" of 5-60 min: {sub.ev_5_60} ({sub.ev_5_60_tok} tok).",
            f"Input cost with a 1h subagent TTL: "
            f"{cache_ttl._pct(total.usd_cur, total.usd_cf)} (list price).",
            cache_ttl.recommend(report)[1],
        ]
    )


async def run(
    core: Core,
    now: datetime,
    *,
    notify: Callable[[str], Awaitable[None]],
    config: Any,
) -> None:
    roots = cache_ttl.default_roots(config)
    report = await asyncio.to_thread(cache_ttl.analyze, roots, now)
    if report.calls:  # nothing measured, nothing to report
        await notify(note(report))
