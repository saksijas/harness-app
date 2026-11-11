"""The `spare_quota` job (P1 Task 7, roadmap CC2): start the top backlog item
on an account whose weekly quota is about to reset with room to spare.

Nothing here may delay real work. It starts an item only when: a weekly
window is open (`window_open`), no delivery step waits and no task is queued,
a global run slot is free, and no earlier backlog task is still running.
"""

import logging
from datetime import datetime, timedelta
from typing import Any

from switchboard.core import account_state, capacity, persona_resolve, persona_store
from switchboard.core.service import Core
from switchboard.jobs import backlog

log = logging.getLogger(__name__)

EVERY = timedelta(minutes=10)
TITLE_MAX = 80
DONE_TASK = ("done", "cancelled")
# `failed` has ended; `idle` waits for input and has not.
DONE_RUN = ("done", "stopped", "failed")


def window_open(
    now: datetime,
    reset_at: datetime | None,
    used_pct: float | None,
    data_age: timedelta | None,
    *,
    lead: timedelta = timedelta(hours=24),
    max_used: float = 85.0,
    max_age: timedelta = timedelta(hours=6),
) -> bool:
    """Whether the quota is about to expire unused: the reading is fresh, the
    reset is at most `lead` away (and not past), and at most `max_used` percent
    is spent. Any missing input is False: unknown never counts as spare."""
    if reset_at is None or used_pct is None or data_age is None:
        return False
    if data_age > max_age or used_pct > max_used:
        return False
    return timedelta(0) <= reset_at - now <= lead


def _task_closed(core: Core, task_id: str) -> bool:
    """A closed task, or one whose runs have all ended (a manual task whose
    agent finished or was stopped stays open until the operator closes it)."""
    row = core.conn.execute(
        "SELECT status FROM tasks WHERE id = ?", (task_id,)
    ).fetchone()
    if row is None or row["status"] in DONE_TASK:
        return True
    runs = core.conn.execute(
        "SELECT status FROM runs WHERE task_id = ?", (task_id,)
    ).fetchall()
    return bool(runs) and all(r["status"] in DONE_RUN for r in runs)


def _sync_finished(core: Core) -> bool:
    """Stamp `finished_at` on started items whose task closed; whether a
    backlog task is still running."""
    running = False
    for item in backlog.items(core):
        if item.state != "started":
            continue
        assert item.task_id is not None
        if _task_closed(core, item.task_id):
            backlog.mark_finished(core, item.id)
        else:
            running = True
    return running


def _delivery_waiting(core: Core) -> bool:
    """A queued task, or a delivery step waiting for a start or for capacity."""
    queued = core.conn.execute("SELECT 1 FROM tasks WHERE status = 'queued'").fetchone()
    waiting = core.conn.execute(
        "SELECT 1 FROM workflow_steps WHERE state IN ('pending','waiting_capacity')"
    ).fetchone()
    return queued is not None or waiting is not None


# P5a Task 6: the UX reviewer's gate asks the same question.
delivery_waiting = _delivery_waiting
# end P5a Task 6


def _persona(core: Core, name: str) -> Any:
    if name == backlog.DEFAULT_PERSONA:
        return None
    return next((p for p in persona_store.list_personas(core) if p.name == name), None)


def open_account(
    core: Core, now: datetime, provider: str, skip_percent: int
) -> str | None:
    """An account of `provider` that the weekly window favors and that a run
    could start on right now."""
    # 056 Task 3: the budget mode sizes the window (frugal: closed)
    from switchboard.core import spend

    limits = spend.window_limits(spend.mode(core))
    if limits is None:
        return None
    lead, max_used = limits
    # end 056 Task 3
    states = account_state.list_states(core)
    for state in states:
        if state.provider != provider:
            continue
        # P1 Task 6: the weekly window's own age; a fresh session reading
        # must not make an old weekly one pass.
        age = account_state.window_age(core, state.alias, "weekly", now)
        weekly = next((w for w in state.usage if w.kind == "weekly"), None)
        if weekly is None or not window_open(
            now, weekly.resets_at, weekly.used_percent, age,
            lead=lead, max_used=max_used,  # 056 Task 3
        ):  # fmt: skip
            continue
        # end P1 Task 6
        others = [s.alias for s in states if s.alias != state.alias]
        pick = capacity.select_account(
            core, provider, skip_percent=skip_percent, exclude=others
        )
        if pick.alias == state.alias:
            return state.alias
    return None


async def run(core: Core, now: datetime, *, manager: Any, config: Any) -> None:
    running = _sync_finished(core)
    # P5a Task 2: tick the bucket-list line of every item that finished.
    from switchboard.improve import bucket

    bucket.tick_finished(core, config)
    # end P5a Task 2
    if running or _delivery_waiting(core):
        return
    # gate (carry 10): lent slots count; 016 salvage: background work
    if not manager.global_slot_free(background=True):
        return
    item = next((i for i in backlog.items(core) if i.state == "waiting"), None)
    if item is None:
        return
    persona = _persona(core, item.persona)
    try:
        persona, runtime = persona_resolve.choose_for_new_task(
            core,
            mode="code",
            persona_id=persona.id if persona else None,
            runtime=None,
            available={a.provider for a in config.accounts},
        )
    except persona_resolve.PersonaMismatch as exc:
        log.warning("backlog %s: %s", item.id, exc)
        return
    account = open_account(core, now, runtime, config.settings.usage_skip_percent)
    if account is None:
        return
    title = " ".join(item.prompt.split())[:TITLE_MAX]
    task = core.create_task(
        title,
        item.repo,
        body=item.prompt,
        runtime=runtime,
        persona_id=persona.id if persona else None,
    )
    backlog.mark_started(core, item.id, task.id, account)
    try:
        await manager.start_task(task.id, account=account)
    except Exception:
        # The item is spent either way: a retry would make another task.
        log.exception("backlog %s: starting task %s failed", item.id, task.id)
        backlog.mark_finished(core, item.id)
