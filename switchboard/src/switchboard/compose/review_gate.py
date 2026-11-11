"""076: a PR opens only on a reviewed head (spec
2026-11-11-076-review-before-pr-design).

Every verdict Core records for a composed review agent writes EVENT on the
agent, in the verdict's own transaction (`record_tx`): its kind, the head it
reviewed (`review_gh.flow.reviewed_head`) and whether it passes (D3: an
approve 029 did not flag, or a `changes` 070 passes as process demands
only). With the repo's `review.required_before_pr` on, `publish.open_pr`
asks `refusal` at the head's GitHub tip: it passes when the task's review
agents not in a turn have a latest verdict at that SHA and every such one
passes (D4). Each PR of a stack is asked at its own head (D6).

076b: with the repo's `review.per_plan_task` on, 013's `plan_run` asks it
too, before each plan task's PR, with `agents` (that task's own review
agents), so one plan task's verdict never passes another's head.
"""

import json
import re
from typing import Any

from switchboard.compose import records

EVENT = "review_gate.verdict"
SETTING = "repos.yaml review.required_before_pr"
_HEX40 = re.compile(r"^[0-9a-f]{40}$")
_IN_TURN = ("queued", "running")


def on(repo: Any) -> bool:
    return bool(repo.review.required_before_pr)


def per_plan_task(repo: Any) -> bool:
    """076b: Core reviews each plan task's head before its PR."""
    return bool(repo.review.per_plan_task)


def passes(kind: Any, *, flagged: bool, process: bool) -> bool:
    """D3: a clean approve, or changes-resolved (070's process pass)."""
    if kind == "approve":
        return not flagged
    return kind == "changes" and process


def record_tx(core: Any, agent: Any, kind: Any, head: Any, ok: bool) -> None:
    """EVENT, inside the verdict's own transaction. A head that is not a
    commit is recorded as null (it never matches)."""
    sha = str(head or "")
    core._event(
        "task", agent.agent_id, EVENT, task_id=agent.task_id, kind=str(kind or ""),
        head=sha if _HEX40.fullmatch(sha) else None, passes=bool(ok),
    )  # fmt: skip


def head_of(core: Any, config: Any, agent: Any) -> str | None:
    """The head the verdict reviews (069's shared helper)."""
    from switchboard.compose import plan_graph
    from switchboard.review_gh import flow as review_flow

    # 076b: a plan task's reviewer reviews its own checkout, never the
    # task's (bottom) PR's recheck head
    if plan_graph.of_reviewer(core, agent.agent_id) is not None:
        return agent.checkout_ref
    return review_flow.reviewed_head(core, config, agent)


def _latest(
    core: Any, task_id: str, agents: set[str] | None = None
) -> list[tuple[str, dict[str, Any]]]:
    """(agent, its latest EVENT) for the task's review agents not in a turn
    (076b: only `agents`, when given), oldest verdict first."""
    idle = {
        a.agent_id for a in records.agents(core, task_id)
        if a.capability == "review" and a.state not in _IN_TURN
        and (agents is None or a.agent_id in agents)
    }  # fmt: skip
    rows = core.conn.execute(
        "SELECT subject_id, data_json FROM events WHERE subject_type = 'task'"
        " AND kind = ? AND json_extract(data_json, '$.task_id') = ? ORDER BY id",
        (EVENT, task_id),
    ).fetchall()
    last: dict[str, dict[str, Any]] = {}
    for r in rows:
        if r["subject_id"] in idle:
            last.pop(r["subject_id"], None)
            last[r["subject_id"]] = json.loads(r["data_json"])
    return list(last.items())


def at_head(
    core: Any, task_id: str, sha: str, agents: set[str] | None = None
) -> list[tuple[str, dict[str, Any]]]:
    """076b: the latest verdicts at `sha` (of `agents`, when given)."""
    return [
        (a, ev) for a, ev in _latest(core, task_id, agents) if ev.get("head") == sha
    ]


def refusal(
    core: Any, task_id: str, branch: str, sha: str, *, agents: set[str] | None = None
) -> str | None:
    """None when a review passed `sha` (D4); else the refusal, naming the
    SHA and what clears it. SQLite only; writes nothing. 076b: `agents`
    counts only those review agents (a plan task's own)."""
    latest = _latest(core, task_id, agents)
    at = [(a, ev) for a, ev in latest if ev.get("head") == sha]
    where = f"no PR opened: {branch} at {sha[:12]}"
    for agent_id, ev in at:
        if not ev.get("passes"):
            if ev.get("kind") == "changes":
                said = " asked for changes; fix them, push, and review the new head"
            else:
                said = (
                    f"'s {ev.get('kind') or 'verdict'} does not pass (an escalate, "
                    "or an approve that admits a failure); review the head again"
                )
            return f"{where}: {agent_id}{said} ({SETTING})"
    if at:
        return None
    older = [str(ev["head"]) for _, ev in latest if ev.get("head")]
    if older:
        return (
            f"{where} was reviewed only at {older[-1][:12]}: review the new head "
            f"(spawn a review agent with checkout_ref {sha}) ({SETTING})"
        )
    return (
        f"{where} has no review ({SETTING}): spawn a review agent with "
        f"checkout_ref {sha} and open the PR once it approves"
    )
