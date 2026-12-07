"""056 Task 4: notes and caps on spend (spec 2026-11-03-056 D9-D11).

The `spend_watch` job (every minute) calls `check`:
- **Unusually expensive** (`expensive`): a top-level task whose known cost
  passes MULTIPLE x the median of the other tasks of its kind (workflow and
  mode) created in the last PEER_DAYS days gets one quiet Unread note
  (`spend.expensive`, key `spend_expensive:<task>`); fewer than MIN_PEERS
  priced peers: no note.
- **Caps** (`check_caps`): `budget.daily_usd` / `budget.weekly_usd` (0 is
  off) against the known dollars of the UTC day / week (`spend.period_usd`).
  Crossing one, unless it already holds or the operator lifted it for this
  period: with crew on, Core drains crew; with crew off or crew refusing,
  Core holds new starts itself (`hold_text`, read by RunManager where a
  drain is). The operator is told once (Unread `spend.cap`). Nothing in
  flight is stopped. `lift` (Home) clears the hold, undrains what Core
  drained, and keeps that cap from tripping again in the same period.
"""

from __future__ import annotations

import json
import logging
import statistics
from datetime import datetime, timedelta
from typing import Any

from switchboard.core import spend
from switchboard.core.service import Core

log = logging.getLogger(__name__)

EVERY = timedelta(minutes=1)
MULTIPLE = 3.0
MIN_PEERS = 5
PEER_DAYS = 30
EXPENSIVE_KIND = "spend.expensive"
CAP_KIND = "spend.cap"
STATE_KEY = "spend.cap.state"  # {kind, period, used, cap, at, drained}
LIFTED_KEY = "spend.cap.lifted.{}"  # the period the operator lifted it for
EXPENSIVE_TEXT = (
    "{title} has cost ${cost:.2f}, {times:.1f}x the median ${median:.2f} of"
    " its kind ({kind}). Nothing was stopped."
)
CAP_TEXT = "{label} spend cap ${cap:.2f} reached (${used:.2f} spent). {what}"
DRAINED = (
    "crew is drained: nothing new starts; work in flight goes on. Lift it on Home."
)
HELD = "Nothing new starts; work in flight goes on. Lift it on Home."
HOLD_TEXT = "{label} spend cap ${cap:.2f} reached: nothing new starts (lift it on Home)"
LABELS = {"daily": "Daily", "weekly": "Weekly"}


def _once(core: Core, kind: str, key: str, text: str, task_id: str | None) -> bool:
    from switchboard.helpers.check_notices import _once as once

    return once(core, kind, key, text, task_id)


# --- unusually expensive ------------------------------------------------------


def kind_of(row: Any) -> str:
    return f"{row['workflow']}/{row['mode']}"


def expensive(core: Core) -> list[str]:
    """Note each newly expensive task once; the ids noted now."""
    since = (core.clock() - timedelta(days=PEER_DAYS)).isoformat(timespec="seconds")
    tasks = core.conn.execute(
        "SELECT id, title, workflow, mode FROM tasks WHERE parent_id IS NULL"
        " AND created_at >= ?",
        (since,),
    ).fetchall()
    # One batched read per chunk, not one per task: this runs every minute
    # on the event loop over every top task of the last PEER_DAYS days.
    by_id: dict[str, float | None] = {}
    ids = [t["id"] for t in tasks]
    for i in range(0, len(ids), spend._CHUNK):
        by_id.update(spend.task_costs(core, ids[i : i + spend._CHUNK]))
    costs: dict[str, list[tuple[Any, float]]] = {}
    for t in tasks:
        cost = by_id.get(t["id"])
        if cost is not None:
            costs.setdefault(kind_of(t), []).append((t, cost))
    from switchboard import attention_store

    noted = []
    for kind, rows in costs.items():
        for t, cost in rows:
            peers = [c for other, c in rows if other["id"] != t["id"]]
            if len(peers) < MIN_PEERS:
                continue
            median = statistics.median(peers)
            if median <= 0 or cost <= MULTIPLE * median:
                continue
            key = f"spend_expensive:{t['id']}"
            if attention_store.item_for_key(core, key) is not None:
                continue
            text = EXPENSIVE_TEXT.format(
                title=t["title"], cost=cost, times=cost / median, median=median,
                kind=kind,
            )  # fmt: skip
            if _once(core, EXPENSIVE_KIND, key, text, t["id"]):
                noted.append(t["id"])
    return noted


# --- caps ---------------------------------------------------------------------


def period_of(kind: str, now: datetime) -> str:
    start, _ = spend.bounds("day" if kind == "daily" else "week", now)
    if kind == "daily":
        return start.date().isoformat()
    year, week, _ = start.isocalendar()
    return f"{year}-W{week:02d}"


def state(core: Core) -> dict[str, Any] | None:
    raw = core.get_kv(STATE_KEY)
    try:
        got = json.loads(raw) if raw else None
    except ValueError:
        return None
    return got if isinstance(got, dict) else None


def hold_text(core: Core) -> str | None:
    """While a cap holds starts and crew did not take the drain: the
    refusal text (RunManager holds the queue, starts and helpers on it)."""
    s = state(core)
    if s is None or s.get("drained"):
        return None
    return HOLD_TEXT.format(label=LABELS.get(s["kind"], "Spend"), cap=s["cap"])


def _crossed(core: Core, settings: Any, now: datetime) -> dict[str, Any] | None:
    b = settings.budget
    for kind, cap in (("weekly", b.weekly_usd), ("daily", b.daily_usd)):
        if not cap:
            continue
        period = period_of(kind, now)
        if core.get_kv(LIFTED_KEY.format(kind)) == period:
            continue
        used = spend.period_usd(core, "day" if kind == "daily" else "week", now)
        if used >= cap:
            return {"kind": kind, "period": period, "used": round(used, 4),
                    "cap": cap}  # fmt: skip
    return None


async def check_caps(core: Core, settings: Any, manager: Any) -> dict[str, Any] | None:
    """Trip a crossed cap (once); the new state, or None."""
    if state(core) is not None:
        return None
    now = core.clock()
    hit = _crossed(core, settings, now)
    if hit is None:
        return None
    label = LABELS[hit["kind"]]
    reason = f"{label} spend cap ${hit['cap']:.2f} reached"
    drained = False
    crew = getattr(manager, "crew", None)
    if crew is not None:
        from switchboard.core.crew_link import CrewControlError

        try:
            await crew.control("drain", by="switchboard", via="budget", reason=reason)
            drained = True
        except CrewControlError as exc:
            log.warning("spend cap: crew drain failed, holding here: %s", exc)
    hit |= {"at": core.now(), "drained": drained}
    with core.tx():
        core.set_kv_tx(STATE_KEY, json.dumps(hit))
        core._event("spend", "cap", "spend.cap_reached", **hit)
    text = CAP_TEXT.format(label=label, cap=hit["cap"], used=hit["used"],
                           what=DRAINED if drained else HELD)  # fmt: skip
    _once(core, CAP_KIND, f"spend_cap:{hit['kind']}:{hit['period']}", text, None)
    return hit


async def lift(core: Core, manager: Any, *, by: str, via: str) -> str | None:
    """Lift the hold; crew's line when crew was undrained (or why not)."""
    s = state(core)
    if s is None:
        return None
    note = None
    crew = getattr(manager, "crew", None)
    if s.get("drained") and crew is not None:
        from switchboard.core.crew_link import CrewControlError

        try:
            note = await crew.control("undrain", by=by, via=via)
        except CrewControlError as exc:
            note = f"crew was not undrained ({exc}); undrain it under Fleet"
    with core.tx():
        core.set_kv_tx(STATE_KEY, None)
        core.set_kv_tx(LIFTED_KEY.format(s["kind"]), s["period"])
        core._event("spend", "cap", "spend.cap_lifted", by=by, via=via,
                    kind=s["kind"], period=s["period"])  # fmt: skip
    return note


async def check(core: Core, settings: Any, manager: Any) -> None:
    """The job's body: the expensive notes, then the caps."""
    expensive(core)
    await check_caps(core, settings, manager)
