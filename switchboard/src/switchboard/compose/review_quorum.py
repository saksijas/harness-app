"""074: a composed review that answers "unavailable" is asked again, and a
round moves on without it when the other reviewers are clean (spec
2026-11-10-074).

- `unavailable`: a `crash` text that says overloaded, unavailable or timed
  out, never one about a limit or quota (the account logic owns those).
- `on_failed` (RunManager.failed, before the crash retry): the review's run
  fails, the agent waits (`waiting`, so no wait of the orchestrator is met)
  with a `compose.reviewer_unavailable` event due RETRY_AFTER later; after
  RETRIES retries of its chain, `compose.reviewer_skipped` when every other
  reviewer of the commit approved, else the usual failure wake.
- `tick` (each daemon tick): a due waiting review gets a new review agent of
  the same brief, runtime and commit (`compose.reviewer_retry`), spawned
  before the old one ends.
- `card_line`: the situation card's line for a waiting or skipped review."""

import logging
import re
from datetime import datetime, timedelta
from typing import Any

from switchboard.compose import admission_check, notebook, publish, records
from switchboard.core.service import Core

log = logging.getLogger(__name__)

RETRIES = 3
RETRY_AFTER = timedelta(minutes=5)
UNAVAILABLE_EVENT = "compose.reviewer_unavailable"  # on the waiting agent
RETRY_EVENT = "compose.reviewer_retry"  # on the new agent
SKIPPED_EVENT = "compose.reviewer_skipped"  # on the skipped agent

_REASONS = (
    ("overloaded", re.compile(r"\boverload(ed)?\b|\b529\b|overloaded_error", re.I)),
    ("timed out", re.compile(r"\btimed?[ -]?out\b|\btimeout\b", re.I)),
    (
        "unavailable",
        re.compile(r"\bunavailable\b|\b50[234]\b|\bbad gateway\b", re.I),
    ),
)
_QUOTA = re.compile(r"\blimit\b|\bquota\b|\busage\b|\b429\b|rate[ _-]?limit", re.I)


def unavailable(error_kind: str, detail: str) -> str | None:
    """The reason ("overloaded", "timed out", "unavailable") when a failure
    reads as the provider being unavailable, else None (D1)."""
    if error_kind != "crash" or not detail or _QUOTA.search(detail):
        return None
    for reason, pattern in _REASONS:
        if pattern.search(detail):
            return reason
    return None


def _hhmm(at: datetime) -> str:
    from datetime import UTC

    return at.astimezone(UTC).strftime("%H:%M UTC")


def _latest(core: Core, agent_id: str, kind: str) -> dict[str, Any] | None:
    for event in reversed(core.events_for("task", agent_id)):
        if event["kind"] == kind:
            return event
    return None


def _retry_of(core: Core, agent: records.Agent) -> tuple[int, str]:
    """(retries before this agent, its chain's origin) (D5)."""
    ev = _latest(core, agent.agent_id, RETRY_EVENT)
    if ev is None:
        return 0, agent.agent_id
    return int(ev.get("retry") or 0), str(ev.get("origin") or agent.agent_id)


def _chain(core: Core, origin: str) -> set[str]:
    rows = core.conn.execute(
        "SELECT subject_id FROM events WHERE subject_type = 'task' AND kind = ?"
        " AND json_extract(data_json, '$.origin') = ?",
        (RETRY_EVENT, origin),
    ).fetchall()
    return {origin, *(r["subject_id"] for r in rows)}


def _replaced(core: Core, task_id: str) -> set[str]:
    """The task's review agents Core asked again in place of (a retry's
    `from_agent`): only the latest agent of each chain is in a round."""
    rows = core.conn.execute(
        "SELECT json_extract(data_json, '$.from_agent') AS a FROM events"
        " WHERE subject_type = 'task' AND kind = ?"
        " AND json_extract(data_json, '$.task_id') = ?",
        (RETRY_EVENT, task_id),
    ).fetchall()
    return {r["a"] for r in rows if r["a"]}


def _verdict_line(core: Core, task_id: str, agent_id: str) -> str | None:
    """The agent's latest verdict line in the notebook (029's review_line)."""
    prefix = f"{agent_id} review: "
    row = core.conn.execute(
        "SELECT text FROM notebook_entries WHERE task_id = ? AND kind = 'core'"
        " AND substr(text, 1, ?) = ? ORDER BY seq DESC LIMIT 1",
        (task_id, len(prefix), prefix),
    ).fetchone()
    return row["text"] if row is not None else None


def _clean_round(core: Core, agent: records.Agent, chain: set[str]) -> list[str] | None:
    """The other reviewers of `agent`'s commit (the latest agent of each
    retry chain) when there is one and every one approved cleanly, else
    None (D6)."""
    replaced = _replaced(core, agent.task_id)
    others = [
        a for a in records.agents(core, agent.task_id)
        if a.capability == "review" and a.agent_id not in chain
        and a.agent_id not in replaced
        and a.checkout_ref == agent.checkout_ref
        and _latest(core, a.agent_id, SKIPPED_EVENT) is None
    ]  # fmt: skip
    if not others:
        return None
    clean = admission_check.review_line
    for a in others:
        if _verdict_line(core, a.task_id, a.agent_id) != clean(
            a.agent_id, "approve", []
        ):
            return None
    return [a.agent_id for a in others]


async def _close_session(manager: Any, run: Any) -> None:
    """The failed session closes; the run's `failed` is written with the
    agent's next state, in one transaction (`_set_run_status_tx`)."""
    await manager.runtimes[run.runtime].close(run.id)


async def _crew_stop(manager: Any, run: Any) -> None:
    if manager.crew is not None:  # 052 Task 3: the failure's crew stop
        await manager.crew.stopped(run.id)


async def on_failed(manager: Any, run: Any, error_kind: str, detail: str) -> bool:
    """A composed review's failure: True when it was unavailable and is
    handled here (asked again later, skipped, or ended with the failure
    wake); False: the caller goes on as before. Never raises."""
    core = manager.core
    try:
        reason = unavailable(error_kind, detail)
        agent = records.agent_for_run(core, run.id)
        if reason is None or agent is None or agent.capability != "review":
            return False
        if agent.state in records.ENDED_STATES:
            return False
        done, origin = _retry_of(core, agent)
        if done < RETRIES:
            await _close_session(manager, run)
            due = core.clock() + RETRY_AFTER
            with core.tx():
                core._set_run_status_tx(run.id, "failed", error_kind="crash")
                records.set_agent_state_tx(core, agent.agent_id, "waiting")
                core._event(
                    "task", agent.agent_id, UNAVAILABLE_EVENT, reason=reason,
                    retry=done + 1, due=due.isoformat(), origin=origin,
                    task_id=agent.task_id,
                )  # fmt: skip
                notebook.core_line_tx(
                    core, agent.task_id,
                    f'Agent {agent.agent_id} (review) answered "{reason}": Core '
                    f"asks again at {_hhmm(due)} (retry {done + 1} of {RETRIES})",
                )  # fmt: skip
            await _crew_stop(manager, run)
            return True
        chain = _chain(core, origin)
        clean = _clean_round(core, agent, chain)
        if clean is None:
            assert manager.compose is not None
            return await manager.compose.on_failed(
                run, error_kind, f'"{reason}" after {RETRIES} retries: {detail}'
            )
        await _close_session(manager, run)
        with core.tx():
            core._set_run_status_tx(run.id, "failed", error_kind="crash")
            core._event(
                "task", agent.agent_id, SKIPPED_EVENT, reason=reason,
                retries=RETRIES, origin=origin, checkout_ref=agent.checkout_ref,
                clean=clean, task_id=agent.task_id,
            )  # fmt: skip
        await _crew_stop(manager, run)
        from switchboard.compose import agents as compose_agents

        sha = (agent.checkout_ref or "")[:8]
        await compose_agents._end(
            manager, core, manager.config, agent,
            f'(review) skipped: "{reason}" after {RETRIES} retries; the other '
            f"reviewers of {sha} approved ({', '.join(clean)})",
        )  # fmt: skip
        return True
    except Exception:
        log.exception("the unavailable review of run %s was not routed", run.id)
        return False


def _due(core: Core) -> list[tuple[records.Agent, dict[str, Any]]]:
    rows = core.conn.execute(
        "SELECT a.agent_id FROM compose_agents a JOIN runs r ON r.id = a.run_id"
        " WHERE a.state = 'waiting' AND a.capability = 'review'"
        " AND r.status = 'failed' ORDER BY a.rowid",
    ).fetchall()
    now = core.clock()
    out = []
    for r in rows:
        ev = _latest(core, r["agent_id"], UNAVAILABLE_EVENT)
        if ev is None or datetime.fromisoformat(str(ev["due"])) > now:
            continue
        out.append((records.agent(core, r["agent_id"]), ev))
    return out


async def tick(manager: Any) -> None:
    """Each tick: every due waiting review is asked again (D4). Never
    raises (logged; the next tick tries again)."""
    try:
        due = _due(manager.core)
    except Exception:
        log.exception("the unavailable reviews were not read")
        return
    for agent, ev in due:
        try:
            await _retry(manager, agent, ev)
        except Exception:
            log.exception("the retry of review %s failed", agent.agent_id)


async def _retry(manager: Any, agent: records.Agent, ev: dict[str, Any]) -> None:
    from switchboard.compose import agents as compose_agents
    from switchboard.workflow import control

    core, config = manager.core, manager.config
    c = records.get(core, agent.task_id)
    if c.finished_outcome or core.get_task(agent.task_id).status in publish.CLOSED:
        await compose_agents._end(
            manager, core, config, agent, "(review) ended: the task is finished"
        )
        return
    if c.workflow_id is not None and control.is_paused(core, c.workflow_id):
        return  # a paused task starts no agent: asked again once resumed
    n, reason = int(ev["retry"]), str(ev["reason"])
    note = compose_agents.RESPAWN_NOTE.format(
        id=agent.agent_id, why=f'answered "{reason}"; retry {n} of {RETRIES}'
    )
    room = compose_agents.BRIEF_MAX - len(note) - 2
    brief = (core.get_task(agent.agent_id).body or "")[:room].rstrip()
    brief = f"{brief}\n\n{note}" if brief else note
    account = agent.account
    if account and compose_agents._limited(core, account):
        account = None
    try:
        new = await compose_agents.spawn(
            manager, core, config, agent.task_id, brief=brief,
            runtime=agent.runtime, capability="review", account=account,
            checkout_ref=agent.checkout_ref,
        )  # fmt: skip
    except ValueError as exc:
        await compose_agents._end(
            manager, core, config, agent,
            f'(review) answered "{reason}"; it could not be asked again ({exc})',
        )  # fmt: skip
        if (waker := getattr(manager, "compose_waker", None)) is not None:
            waker.invariant(
                agent.task_id, "compose.agent_failed",
                f'Agent {agent.agent_id} (review) answered "{reason}" and its '
                f"retry could not start ({exc}): spawn another",
            )  # fmt: skip
        return
    with core.tx():
        core._event(
            "task", new.agent_id, RETRY_EVENT, retry=n, origin=ev["origin"],
            from_agent=agent.agent_id, reason=reason, task_id=agent.task_id,
        )  # fmt: skip
    await compose_agents._end(
        manager, core, config, agent,
        f"(review) asked again as {new.agent_id} (retry {n} of {RETRIES})",
    )  # fmt: skip


def card_line(core: Core, agent: records.Agent) -> str | None:
    """D7: the situation card's line for a review waiting to be asked again
    or skipped, else None."""
    if agent.capability != "review":
        return None
    if (ev := _latest(core, agent.agent_id, SKIPPED_EVENT)) is not None:
        return (
            f'Agent {agent.agent_id} (review): skipped: "{ev["reason"]}" after '
            f"{ev['retries']} retries; the other reviewers approved"
        )
    if agent.state != "waiting":
        return None
    ev = _latest(core, agent.agent_id, UNAVAILABLE_EVENT)
    if ev is None:
        return None
    due = _hhmm(datetime.fromisoformat(str(ev["due"])))
    return (
        f'Agent {agent.agent_id} (review): answered "{ev["reason"]}"; Core asks '
        f"again at {due} (retry {ev['retry']} of {RETRIES})"
    )
