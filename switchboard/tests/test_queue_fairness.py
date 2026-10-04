"""Queue fairness across runtimes (M3b final fixes).

The rule: FIFO per runtime. When a queued task cannot start because no
account of ITS runtime is pickable right now (disabled, cooling down, or at
max_runs), the rest of that runtime's queue waits this tick and the other
runtime's tasks keep going. When the global slot limit is the reason, the
whole queue waits in order, as before.

Failure modes, written before the fix:
1. A Codex task whose accounts are all disabled heads the queue: the Claude
   task behind it never starts (the pump breaks on the first None).
2. The same with the Codex account cooling down, or busy at max_runs.
3. Over-correction: with the global limit reached, a task behind the head
   starts anyway (the pump skips instead of waiting).
4. Over-correction: a later task of the blocked runtime starts before an
   earlier one (FIFO within a runtime lost), or the skipped task is parked
   or dequeued instead of staying queued.
"""

import pytest

from switchboard.core import capacity
from tests.test_persona_resolution import duo  # noqa: F401


def queued(core, title: str, runtime: str) -> str:
    return core.create_task(title, "app", runtime=runtime, queued=True).id


async def block_codex(duo, how: str) -> None:  # noqa: F811
    if how == "disabled":
        capacity.mark_unusable(duo.core, "codex-a")
    elif how == "cooling":
        capacity.set_cooldown(duo.core, "codex-a", duo.core.clock().replace(year=2100))
    else:  # busy: codex-a holds its one run (max_runs 1)
        duo.config.settings.max_concurrent_runs = 3
        busy = duo.core.create_task("Busy", "app", runtime="codex")
        assert await duo.manager.start_task(busy.id) is not None


@pytest.mark.parametrize("how", ["disabled", "cooling", "busy"])
async def test_a_blocked_runtime_does_not_hold_back_the_other(duo, how) -> None:  # noqa: F811
    await block_codex(duo, how)
    codex = queued(duo.core, "Codex", "codex")
    claude = queued(duo.core, "Claude", "claude")
    started = await duo.manager.pump_queue()
    assert [r.task_id for r in started] == [claude]
    assert duo.core.get_task(claude).status == "active"
    assert duo.core.get_task(codex).status == "queued"
    assert duo.core.held_reservation(codex) is None
    assert not any(
        e["kind"] == "task.start_failed" for e in duo.core.events_for("task", codex)
    )


async def test_the_global_limit_still_waits_in_order(duo) -> None:  # noqa: F811
    duo.config.settings.max_concurrent_runs = 1
    first = duo.core.create_task("Running", "app", runtime="claude")
    assert await duo.manager.start_task(first.id) is not None
    claude = queued(duo.core, "Claude", "claude")
    codex = queued(duo.core, "Codex", "codex")  # codex-a is free
    assert await duo.manager.pump_queue() == []
    assert duo.core.get_task(claude).status == "queued"
    assert duo.core.get_task(codex).status == "queued"


async def test_fifo_holds_within_each_runtime(duo) -> None:  # noqa: F811
    capacity.mark_unusable(duo.core, "codex-a")
    c1 = queued(duo.core, "C1", "codex")
    l1 = queued(duo.core, "L1", "claude")
    c2 = queued(duo.core, "C2", "codex")
    l2 = queued(duo.core, "L2", "claude")
    started = await duo.manager.pump_queue()
    assert [r.task_id for r in started] == [l1, l2]
    assert [t.id for t in duo.core.list_tasks(("queued",))] == [c1, c2]
    # One codex slot frees: the earlier Codex task gets it, not the later.
    capacity.enable_account(duo.core, "codex-a")
    for run in started:
        await duo.manager.stop(run.id)
    started = await duo.manager.pump_queue()
    assert [r.task_id for r in started] == [c1]
    assert [t.id for t in duo.core.list_tasks(("queued",))] == [c2]
