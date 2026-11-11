"""038: a composed review's fallback when its runtime's accounts are out
(spec 2026-11-04-038).

`decide` reads capacity only: a queued, unpinned review agent on a runtime
other than Claude moves to Claude when Claude can run now under the usage
limit and (D3) its own runtime's only free accounts are `shared`, or every
one of them is out (switched off, cooling down, over the limit), or it has
waited `review.fallback_after_min` for a busy one. `apply_tx` rewrites the
queued agent in place (it has no run yet). `move_waiting` replaces a running
review that waits for a limit's reset with a new review agent on Claude.

Every review prefers an account no build agent of its task ran on
(`author_accounts`, passed to `capacity.choose_account` as `avoid`). Each
fallback is marked MARK: the child task's title, a `compose.review_fallback`
event on it, one notebook line; 055's GitHub body and the situation card
read the event (`mark`)."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from switchboard.compose import notebook, records
from switchboard.config import Config
from switchboard.core import capacity
from switchboard.core.service import Core

log = logging.getLogger(__name__)

MARK = "same-vendor review"
EVENT = "compose.review_fallback"  # on the agent (its child task)
FALLBACK = "claude"
WAIT_LINE = "Agent {id} (review) waits: no reviewer account can run now ({why})"
CAUSE_WORDS = {
    "out": "every {rt} account is out",
    "shared": "{rt}'s free account is shared",
    "waited": "it waited {min} min for {rt}",
    "limit": "it waited {min} min for {rt}'s usage limit",
}


@dataclass(frozen=True)
class Route:
    move: bool
    cause: str | None = None  # out | shared | waited
    why: str = ""


STAY = Route(False)


def author_accounts(core: Core, task_id: str) -> set[str]:
    """Every account a build agent of the composed task `task_id` ran on."""
    rows = core.conn.execute(
        "SELECT DISTINCT r.account FROM runs r JOIN compose_agents a"
        " ON a.agent_id = r.task_id WHERE a.task_id = ? AND a.capability = 'build'",
        (task_id,),
    ).fetchall()
    return {r["account"] for r in rows if r["account"]}


def shared_aliases(config: Config, provider: str | None = None) -> set[str]:
    return {
        a.alias
        for a in config.accounts
        if a.shared and (provider is None or a.provider == provider)
    }


def _why(refusals: Any) -> str:
    return "; ".join(f"{r.alias}: {r.reason}" for r in refusals)


def _parse(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        at = datetime.fromisoformat(text)
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def eligible(agent: records.Agent, config: Config) -> bool:
    """A review this fallback may move: unpinned, not on Claude already,
    with the fallback on and a Claude account configured."""
    return (
        config.settings.review.fallback == FALLBACK
        and agent.capability == "review"
        and agent.runtime != FALLBACK
        and agent.account is None
        and any(a.provider == FALLBACK for a in config.accounts)
    )


def claude_ready(core: Core, config: Config, task_id: str) -> capacity.Choice | None:
    """Claude's choice for a review of `task_id` when it can run now under the
    usage limit (an author's account only when no other is free), else
    None."""
    choice = capacity.choose_account(
        core,
        (FALLBACK,),
        skip_percent=config.settings.usage_skip_percent,
        avoid=author_accounts(core, task_id),
    )
    sel = choice.selection
    return choice if sel.alias is not None and not sel.over_limit else None


def decide(core: Core, config: Config, agent: records.Agent, *, now: datetime) -> Route:
    """Whether the queued review `agent` moves to Claude now (spec D3)."""
    if not eligible(agent, config) or agent.run_id is not None:
        return STAY
    if agent.state != "queued":
        return STAY
    if claude_ready(core, config, agent.task_id) is None:
        return STAY
    rt, skip = agent.runtime, config.settings.usage_skip_percent
    shared = shared_aliases(config, rt)
    own = capacity.select_account(core, rt, skip_percent=skip, exclude=shared)
    if own.alias is not None and not own.over_limit:
        return STAY
    full = capacity.select_account(core, rt, skip_percent=skip)
    if full.alias is not None and not full.over_limit:
        labels = {a.alias: a.shared_label for a in config.accounts}
        free = [a for a in full.eligible if a in shared]
        return Route(True, "shared", "; ".join(f"{a}: {labels[a]}" for a in free))
    why = _why((*full.refusals, *full.over_limit))
    if not any(r.reason.startswith("busy ") for r in full.refusals):
        return Route(True, "out", why)
    since = _parse(agent.created_at)
    after = timedelta(minutes=config.settings.review.fallback_after_min)
    if since is not None and now - since >= after:
        return Route(True, "waited", why)
    return STAY


def _cause_text(cause: str, runtime: str, minutes: int) -> str:
    return CAUSE_WORDS[cause].format(rt=runtime, min=minutes)


def apply_tx(
    core: Core, config: Config, agent: records.Agent, route: Route
) -> None:
    """Inside core.tx(): the queued agent becomes a Claude review, marked."""
    minutes = config.settings.review.fallback_after_min
    core.conn.execute(
        "UPDATE compose_agents SET runtime = ? WHERE agent_id = ?",
        (FALLBACK, agent.agent_id),
    )
    _mark_tx(core, agent, agent.runtime, route, minutes)
    words = _cause_text(route.cause or "out", agent.runtime, minutes)
    why = f": {route.why}" if route.why else ""
    notebook.core_line_tx(
        core,
        agent.task_id,
        f"Agent {agent.agent_id} (review) runs on Claude, a {MARK}: {words}{why}",
    )


def _mark_tx(
    core: Core, agent: records.Agent, from_rt: str, route: Route, minutes: int
) -> None:
    core.conn.execute(
        "UPDATE tasks SET default_runtime = ?, title = title || ? WHERE id = ?",
        (FALLBACK, f" ({MARK})", agent.agent_id),
    )
    core._event(
        "task", agent.agent_id, EVENT, from_runtime=from_rt, runtime=FALLBACK,
        cause=route.cause, why=route.why,
        words=_cause_text(route.cause or "out", from_rt, minutes),
    )  # fmt: skip


def mark(core: Core, agent_id: str) -> dict[str, Any] | None:
    """The agent's fallback record (`compose.review_fallback`), or None."""
    for event in reversed(core.events_for("task", agent_id)):
        if event["kind"] == EVENT:
            return event
    return None


def note(core: Core, agent_id: str) -> str | None:
    """D8: the review's same-vendor line (055's GitHub body, the situation
    card), or None when it is not a fallback."""
    m = mark(core, agent_id)
    if m is None:
        return None
    run = core.conn.execute(
        "SELECT account FROM runs WHERE task_id = ? ORDER BY rowid DESC LIMIT 1",
        (agent_id,),
    ).fetchone()
    on = f" ({run['account']})" if run is not None and run["account"] else ""
    return f"{MARK}: reviewed on Claude{on}; {m.get('words') or m.get('cause')}"


def wait_line(
    core: Core, config: Config, agent: records.Agent, selection: Any
) -> str:
    """D7: the one line a review that cannot start writes per distinct wait:
    its runtime's refusals, then Claude's when it could fall back."""
    parts = [_why((*selection.refusals, *selection.over_limit))]
    if eligible(agent, config):
        claude = capacity.select_account(
            core, FALLBACK, skip_percent=config.settings.usage_skip_percent
        )
        parts.append(_why((*claude.refusals, *claude.over_limit)))
    why = "; ".join(p for p in parts if p) or "no account free"
    return WAIT_LINE.format(id=agent.agent_id, why=why)


# --- D6: a running review waiting for a limit's reset ----------------------


def _wait_started(core: Core, run_id: str) -> datetime | None:
    row = core.conn.execute(
        "SELECT at FROM events WHERE subject_type = 'run' AND subject_id = ?"
        " AND kind = 'run.limit_wait' ORDER BY id DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    return _parse(row["at"]) if row is not None else None


def due_waiting(core: Core, config: Config, run: Any) -> records.Agent | None:
    """The review agent of `run` when its limit wait is due to move (D6)."""
    agent = records.agent_for_run(core, run.id)
    if agent is None or agent.state in records.ENDED_STATES:
        return None
    if not eligible(agent, config):
        return None
    # a paused or finished task starts no agent: the wait stays as it is
    from switchboard.compose import publish
    from switchboard.workflow import control

    c = records.get(core, agent.task_id)
    if c.finished_outcome or core.get_task(agent.task_id).status in publish.CLOSED:
        return None
    if c.workflow_id is not None and control.is_paused(core, c.workflow_id):
        return None
    since = _wait_started(core, run.id)
    after = timedelta(minutes=config.settings.review.fallback_after_min)
    if since is None or core.clock() - since < after:
        return None
    if claude_ready(core, config, agent.task_id) is None:
        return None
    return agent


async def move_waiting(manager: Any, agent: records.Agent, run: Any) -> records.Agent:
    """End the waiting review `agent` and spawn its review again on Claude:
    same brief (with Core's note), same commit, marked."""
    from switchboard.compose import agents as compose_agents

    core, config = manager.core, manager.config
    minutes = config.settings.review.fallback_after_min
    words = _cause_text("limit", agent.runtime, minutes)
    brief = (core.get_task(agent.agent_id).body or "").strip()
    note = (
        f"[Core] The previous review agent ({agent.agent_id}) waited on "
        f"{run.account}'s usage limit; this review runs on "
        f"Claude ({MARK})."
    )
    brief = f"{brief[: compose_agents.BRIEF_MAX - len(note) - 2]}\n\n{note}"
    await compose_agents._end(
        manager, core, config, agent,
        f"moved to the review fallback on Claude ({words})",
    )  # fmt: skip
    try:
        new = await compose_agents.spawn(
            manager, core, config, agent.task_id, brief=brief, runtime=FALLBACK,
            capability="review", account=None, checkout_ref=agent.checkout_ref,
        )  # fmt: skip
    except ValueError as exc:
        # the old review has ended: the orchestrator decides (a real wake)
        log.warning("review fallback of %s did not spawn: %s", agent.agent_id, exc)
        if (waker := getattr(manager, "compose_waker", None)) is not None:
            waker.invariant(
                agent.task_id, "compose.agent_failed",
                f"Agent {agent.agent_id} (review) {words}; its Claude review "
                f"could not start ({exc}): spawn another",
            )  # fmt: skip
        raise
    route = Route(True, "limit", f"{run.account}: usage limit")
    with core.tx():
        _mark_tx(core, new, agent.runtime, route, minutes)
        notebook.core_line_tx(
            core,
            agent.task_id,
            f"Agent {agent.agent_id} (review) {words}; its review moved to "
            f"{new.agent_id} on Claude, a {MARK}",
        )
    return records.agent(core, new.agent_id)
