"""Limits, crashes, stalls and restart for every run (Pair Task 11, rulings
S4 and S5): Deliver step runs and manual runs alike.

- A usage limit with another account free moves the run there by itself
  (P1 Task 6's `_auto_move`) and records a quiet `run.account_moved` item;
  the moved session is told to continue where it left off.
- A usage limit with no other account and a known reset closes the session
  and waits quietly (`capacity.waiting`, Unread): the run stays `running`
  with no session, its wait recorded (`run.limit_wait`, with the reset), and
  `tick` resumes its session at the reset, or moves it as soon as another
  account frees. An unknown reset asks the failure question, as before.
- A crash is retried once per (task, step) by Task 14's path; a first crash
  counts only for `CRASH_WINDOW`, so a manual task retries again later. A
  crash while the run's account is over its usage limit waits for the reset
  instead (`run.limit_wait` with `cause: crash_over_limit`): a retry then
  could only hit the limit again.
- A stall goes to the existing policies (a step run's workflow, Task 10's
  manual-run policy): the first restarts quietly (`stall.first`), the second
  is one interrupt (`stall.second`).
- At startup a run waiting for a reset is re-armed, never resumed at once on
  its limited account and never forgotten; nothing is notified.

The heartbeat leaves a waiting run alone (no session by design)."""

import json
import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from switchboard.core import account_state as st

if TYPE_CHECKING:
    from switchboard.core.cooldowns import Limit
    from switchboard.core.heartbeat import Verdict
    from switchboard.core.models import Run
    from switchboard.core.runs import RunManager
    from switchboard.core.service import Core

log = logging.getLogger(__name__)

CRASH_WINDOW = timedelta(minutes=30)
CONTINUE = "continue where you left off"
RESET_PROMPT = (
    f"{CONTINUE}: the account's usage limit has reset. Check the state of the "
    "worktree first, then continue the task."
)
WAIT_EVENT = "run.limit_wait"
WAIT_ENDED = "run.limit_wait_ended"
_LIVE = ("starting", "running")


def crash_key(run: "Run") -> tuple[str, str | None]:
    """(task_id, step_id); a manual run's step is None."""
    return (run.task_id, run.step_id)


NEVER_STARTED = "never_started"


def second_crash(
    core: "Core", run: "Run", now: datetime, detail: str | None = None
) -> bool:
    """A `crash.first` of the same `crash_key` at most `CRASH_WINDOW` before
    `now` (Task 14's count, windowed: exactly 30 min is still the second).
    A `never_started` crash after a `never_started` first one is the second
    whatever the time (fix round 1: a restart that waited in the queue
    starts its own clock late, so the window alone would restart it for
    ever)."""
    rows = core.conn.execute(
        "SELECT at, data_json FROM events WHERE subject_type = 'task'"
        " AND subject_id = ? AND kind = 'crash.first' ORDER BY id DESC",
        (run.task_id,),
    ).fetchall()
    for r in rows:
        data = json.loads(r["data_json"])
        if data.get("step_id") != run.step_id:
            continue
        if detail == NEVER_STARTED and data.get("detail") == NEVER_STARTED:
            return True
        if now - datetime.fromisoformat(r["at"]) <= CRASH_WINDOW:
            return True
    return False


# --- failures -----------------------------------------------------------------


async def on_failed(
    manager: "RunManager",
    run: "Run",
    error_kind: str,
    detail: str,
    *,
    limit: "Limit | None" = None,
    until: datetime | None = None,
) -> bool:
    """True: handled (moved, waiting, or a crash retried); False: the caller
    asks the failure question as before. `limit` and `until` are the limit
    `failed()` read and the account's effective cooldown end."""
    # gate: a refused account move reports itself as a "crash" only to reach
    # the failure question (M3c Task 7): it is never retried quietly, which
    # would resume the run on the account it was leaving (a limit, say)
    if run.id in manager._refused_kind:
        return False
    if error_kind == "rate_limit" and limit is not None:
        others = manager._other_accounts(run, "rate_limit")
        if others and manager.config.settings.auto_move_on_limit:
            await move(manager, run, others[0])
            return True
        if not others and limit.until is not None and until is not None:
            return await _wait(manager, run, until)
        return False
    if error_kind == "crash" and manager.config.settings.auto_retry_crash:
        # usage-limit recovery Task 2: a crash on a cooling account (the
        # read after a limit closed the session, say) waits for the reset;
        # resuming now would only hit the limit again. A never_started run
        # has no session to resume: its restart already queues for a free
        # account (Pair Task 18, fix round 1's count), so it keeps that path.
        reset = None
        if run.account and detail != NEVER_STARTED:
            reset = over_limit(manager.core, run.account)
        if reset is not None:
            return await _wait(manager, run, reset, cause="crash_over_limit")
        # end usage-limit recovery Task 2
        return await manager._crash_retry(run, detail)
    return False


# usage-limit recovery Task 2
def over_limit(core: "Core", alias: str) -> datetime | None:
    """The account's `cooldown_until` while it is still in the future (it is
    over its usage limit until then), else None (an unknown account too)."""
    try:
        until = st.get_state(core, alias).cooldown_until
    except KeyError:
        return None
    if not until or until <= st.utc_iso(core.clock()):
        return None
    return datetime.fromisoformat(until)


# end usage-limit recovery Task 2


async def move(manager: "RunManager", run: "Run", target: str) -> None:
    """P1 Task 6's move, quiet: a `run.account_moved` item (Unread) once the
    run is on `target`; the moved session continues where it left off."""
    manager._core_moves.add(run.id)
    try:
        await manager._auto_move(run, target)
    finally:
        manager._core_moves.discard(run.id)
    after = manager.core.get_run(run.id)
    if after.account != target:
        return  # refused: the failure question is the operator's item
    n = _count(manager.core, run.id, "run.account_switched")
    manager._gate("run.account_moved", f"account_moved:{run.id}:{n}", run.task_id)


async def _wait(
    manager: "RunManager", run: "Run", until: datetime, *, cause: str = "limit"
) -> bool:
    """Close the session and wait for `until` quietly (Unread). `cause` is
    why the run waits, recorded on its `run.limit_wait` event: `limit` (a
    usage limit with a known reset) or `crash_over_limit` (a crash while the
    account was over its limit). False (a helper child): nothing written."""
    from switchboard.helpers import start as helper_start

    core = manager.core
    if helper_start.child_row(core, run.id) is not None:
        return False  # a helper child ends its request instead (P2c)
    if (pending := core.pending_question_for(run.id)) is not None:
        core.cancel_question(pending.id)
        waiter = manager._waiters.get(pending.id)
        if waiter is not None and not waiter.done():
            waiter.cancel()
    await manager.runtimes[run.runtime].close(run.id)
    if core.get_run(run.id).status != "running":
        core.set_run_status(run.id, "running", reason="limit_wait")
    core.record_event(
        "run",
        run.id,
        WAIT_EVENT,
        until=st.utc_iso(until),
        account=run.account,
        cause=cause,  # usage-limit recovery Task 2
    )
    manager._limit_waits[run.id] = until
    manager.heartbeat.forget(run.id)
    n = _count(core, run.id, WAIT_EVENT)
    manager._gate("capacity.waiting", f"limit_wait:{run.id}:{n}", run.task_id)
    return True


def _count(core: "Core", run_id: str, kind: str) -> int:
    return int(
        core.conn.execute(
            "SELECT COUNT(*) FROM events WHERE subject_type = 'run'"
            " AND subject_id = ? AND kind = ?",
            (run_id, kind),
        ).fetchone()[0]
    )


def waiting(manager: "RunManager", run_id: str) -> bool:
    """The run waits for a limit's reset (the heartbeat leaves it alone)."""
    return run_id in manager._limit_waits


def lent(manager: "RunManager") -> int:
    """The global run slots the waits lend: one per waiting run still
    `running` (fix round 2: a stopped one no longer counts)."""
    ids = list(manager._limit_waits)
    if not ids:
        return 0
    marks = ",".join("?" for _ in ids)
    row = manager.core.conn.execute(
        f"SELECT COUNT(*) FROM runs WHERE id IN ({marks}) AND status = 'running'",
        ids,
    ).fetchone()
    return int(row[0])


def _slot_free(manager: "RunManager") -> bool:
    """Fix round 2: a waiting run takes its session back only when a global
    slot is free. The active count includes every wait (this one too), and
    each lends its slot, so this is live runs < max_concurrent_runs."""
    return manager.global_slot_free()  # gate (carry 10): the shared rule


def _end(manager: "RunManager", run_id: str, how: str) -> None:
    manager._limit_waits.pop(run_id, None)
    manager.core.record_event("run", run_id, WAIT_ENDED, how=how)


async def tick(manager: "RunManager") -> None:
    """Every tick: a wait whose run changed ends; one whose reset passed
    resumes its session; one another account can take now moves there.
    Never raises (logged; the next tick tries again)."""
    for run_id in list(manager._limit_waits):
        try:
            await _tick_one(manager, run_id)
        except Exception:
            log.exception("the limit wait of run %s failed", run_id)


async def _tick_one(manager: "RunManager", run_id: str) -> None:
    core = manager.core
    until = manager._limit_waits.get(run_id)
    if until is None:
        return
    run = core.get_run(run_id)
    runtime = manager.runtimes.get(run.runtime)
    if (
        run.status not in _LIVE
        or runtime is None
        or runtime.has_session(run_id)
        or manager._opening.get(run_id)
        or run_id in manager._moving
        or core.pending_question_for(run_id) is not None
    ):
        _end(manager, run_id, "changed")  # stopped, reopened or asked meanwhile
        return
    due = core.clock() >= until
    others: list[str] = []
    if not due and manager.config.settings.auto_move_on_limit:
        others = manager._other_accounts(run, "rate_limit")
    if (due or others) and not _slot_free(manager):
        return  # every slot is taken: still waiting, tried again next tick
    if due:
        _end(manager, run_id, "reset")
        await manager._resume(
            run, RESET_PROMPT, failure_prefix="resuming after the limit failed: "
        )
        return
    if others:
        _end(manager, run_id, "moved")
        await move(manager, run, others[0])


# --- stalls -------------------------------------------------------------------


async def on_stall(manager: "RunManager", run: "Run", verdict: "Verdict") -> bool:
    """A heartbeat verdict on `run`. A step run goes to its workflow (the
    engine's one restart, `stall.first`; then one question, `stall.second`);
    a manual run to Task 10's policy (the first resumes quietly in a fresh
    session, `stall.first`; the second fails it "stalled" with one question,
    `stall.second`). A run waiting for a limit's reset is left alone. True:
    a policy took it."""
    if waiting(manager, run.id):
        return False
    if run.step_id is None:
        await manager._handle_manual_stall(run, verdict)
        return True
    guard = manager.workflow_guard
    if guard is None:
        return False
    await guard.handle_stall(run, verdict)
    return True


# --- restart ------------------------------------------------------------------


def open_wait(core: "Core", run_id: str) -> datetime | None:
    """The reset a running run still waits for: its last `run.limit_wait`
    was not followed by a status change or the wait's end. None: no wait.
    A wait with no readable reset is due now (never forgotten)."""
    row: Any = core.conn.execute(
        "SELECT kind, data_json FROM events WHERE subject_type = 'run'"
        " AND subject_id = ? AND kind IN (?, ?, 'run.status')"
        " ORDER BY id DESC LIMIT 1",
        (run_id, WAIT_EVENT, WAIT_ENDED),
    ).fetchone()
    return _wait_of(core, run_id, row)


def _wait_of(core: "Core", run_id: str, row: Any) -> datetime | None:
    if row is None or row["kind"] != WAIT_EVENT:
        return None
    try:
        return datetime.fromisoformat(json.loads(row["data_json"])["until"])
    except (KeyError, TypeError, ValueError):
        log.warning("run %s has a limit wait with no reset time", run_id)
        return core.clock()


# Pair Task 17 x 11 merge: the board's cards read every wait at once
def waiting_untils(core: "Core", task_ids: list[str]) -> dict[str, str]:
    """`waiting_until` of every running run of `task_ids`, one query per 500
    tasks (one for the board whatever its runs): run id -> UTC ISO, only the
    runs that wait. `open_wait`, batched."""
    out: dict[str, str] = {}
    for i in range(0, max(len(task_ids), 1), 500):
        chunk = task_ids[i : i + 500]
        marks = ",".join("?" for _ in chunk)
        for row in core.conn.execute(
            "SELECT subject_id, kind, data_json FROM (SELECT e.subject_id,"
            " e.kind, e.data_json, ROW_NUMBER() OVER (PARTITION BY e.subject_id"
            " ORDER BY e.id DESC) AS n FROM events e JOIN runs r"
            " ON r.id = e.subject_id WHERE e.subject_type = 'run'"
            f" AND r.status = 'running' AND r.task_id IN ({marks})"
            " AND e.kind IN (?, ?, 'run.status')) WHERE n = 1",
            (*chunk, WAIT_EVENT, WAIT_ENDED),
        ):
            until = _wait_of(core, row["subject_id"], row)
            if until is not None:
                out[row["subject_id"]] = st.utc_iso(until)
    return out


# end Pair Task 17 x 11 merge


def waiting_until(core: "Core", run_id: str, status: str) -> str | None:
    """The card's and the API's `waiting_until` (UTC ISO) for a run."""
    if status != "running":
        return None
    until = open_wait(core, run_id)
    return None if until is None else st.utc_iso(until)


def armed_waits(core: "Core") -> dict[str, datetime]:
    """The running runs still waiting for a reset."""
    out: dict[str, datetime] = {}
    for run in core.list_runs(statuses=("running",)):
        until = open_wait(core, run.id)
        if until is not None:
            out[run.id] = until
    return out


def arm(manager: "RunManager") -> set[str]:
    """Startup, before `RunManager.recover` resumes live runs: load the
    waits (those runs are skipped there). Records nothing."""
    manager._limit_waits.update(armed_waits(manager.core))
    return set(manager._limit_waits)


async def recover(manager: "RunManager") -> None:
    """Startup, after `RunManager.recover`: a reset already past resumes
    now, a future one waits for its tick. It never notifies."""
    await tick(manager)
