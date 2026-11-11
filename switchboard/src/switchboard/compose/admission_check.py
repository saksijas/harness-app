"""029: Core's response to a pass that admits a failure (spec
2026-11-04-029 D3-D9).

- A composed review agent's `verdict(approve)` whose text admits a failure
  (core/admissions.scan) is not accepted: the tool's answer, in the same
  live turn, asks once for a finding or an explanation (`on_verdict`). The
  next verdict is the answer and is never bounced; one that still admits a
  failure is flagged "admits" (the notebook, the situation card, 055's
  GitHub body), never a clean approve. A reviewer that ends its turn
  without answering leaves its held approval flagged (`on_review_idle`).
- A composed build agent whose turn summary says the tests pass and admits
  a failure gets one Core message in the same session, CC8's way
  (`maybe_bounce_builder`).

At most 2 bounces of each role per composed task; never an orchestrator
wake (057). Bounces and outcomes are events (`BOUNCED`, `OUTCOME`), the
measure the review-outcome learning item reads."""

import contextlib
import json
import logging
from dataclasses import dataclass, field
from typing import Any

from switchboard.compose import notebook
from switchboard.compose import records as compose_records
from switchboard.core import admissions
from switchboard.core.admissions import Admission, Inherited

log = logging.getLogger(__name__)

BOUNCED = "admission.bounced"
OUTCOME = "admission.outcome"
CAP_PER_TASK = 2  # per role
FLAGGED = ("flagged", "unanswered")
BOUNCE_REVIEW = (
    "Core did not accept this approval: your verdict admits a possible failure: "
    '"{line}". Call verdict again, once: either list it as a finding (kind '
    "changes, with findings) or approve with text that explains why it is not a "
    "failure. Core accepts the next verdict as it is; an approval that still "
    'admits a failure is shown to the operator flagged "admits".'
)
BOUNCE_BUILD = (
    'Your summary says the tests pass but also admits a failure: "{line}". Fix '
    "it, or say plainly which failure remains and why."
)
HELD_MAX = 4000
FLAGGED_NOTE = (
    ' Recorded flagged "admits": the operator sees it is not a clean approval.'
)


@dataclass(frozen=True)
class Gate:
    """What Core does with a verdict: `bounce` (the tool's answer; nothing
    else is recorded), or accept it, flagged with `admits` lines when any."""

    bounce: str | None = None
    admits: list[str] = field(default_factory=list)


def on(config: Any) -> bool:
    return bool(config.settings.review.admission_check)


def inherited(core: Any, task_id: str) -> Inherited:
    """028's inherited failures of the composed task (D3): the check names
    and shared failing ids of its own and its agents' `test` requests."""
    rows = core.conn.execute(
        "SELECT c.name, c.shared_ids_json FROM check_classes c"
        " JOIN helper_requests h ON h.id = c.helper_id"
        " WHERE c.class = 'inherited' AND (h.parent_task_id = ?"
        " OR h.parent_task_id IN (SELECT agent_id FROM compose_agents"
        " WHERE task_id = ?))",
        (task_id, task_id),
    ).fetchall()
    names, ids = set(), set()
    for r in rows:
        names.add(r["name"])
        with contextlib.suppress(ValueError):
            ids.update(str(x) for x in json.loads(r["shared_ids_json"] or "[]"))
    return Inherited(frozenset(n for n in names if n), frozenset(i for i in ids if i))


def _newest(core: Any, agent_id: str, kind: str) -> tuple[int, dict[str, Any]]:
    row = core.conn.execute(
        "SELECT id, data_json FROM events WHERE subject_type = 'task'"
        " AND subject_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
        (agent_id, kind),
    ).fetchone()
    if row is None:
        return 0, {}
    return int(row["id"]), json.loads(row["data_json"])


def _pending(core: Any, agent_id: str, *, after: int = 0) -> dict[str, Any] | None:
    """The agent's newest bounce, while no outcome (and no event `after`)
    is newer."""
    b_id, bounce = _newest(core, agent_id, BOUNCED)
    o_id, _ = _newest(core, agent_id, OUTCOME)
    return bounce if b_id and b_id > max(o_id, after) else None


# CC4 Task 5: the review pipeline leaves 029's answer to 029
def bounce_pending(core: Any, agent_id: str) -> bool:
    """The agent's newest bounce is still waiting for its answer."""
    return _pending(core, agent_id) is not None


# end CC4 Task 5


# CC4 review fix: a verdict the pipeline held when the reviewer's turn ended
# has no live turn to bounce: its admissions are flagged at once (D6's way).
def held_admissions(manager: Any, core: Any, agent: Any, body: dict[str, Any]) -> list:
    """The admissions of a held approve with no findings ([] with the check
    off, for another verdict, or none found)."""
    if not on(manager.config) or agent.capability != "review":
        return []
    if body.get("kind") != "approve" or body.get("findings"):
        return []
    return admissions.scan(str(body.get("text") or ""), inherited(core, agent.task_id))


def flag_held_tx(core: Any, agent: Any, found: list) -> None:
    """Inside the caller's transaction: the held approve's `flagged` outcome
    (the situation card's "approved, but admits" line reads it)."""
    _outcome_tx(core, agent, "review", "flagged", bounced=False, a=found[0])


# end CC4 review fix


def _bounces(core: Any, task_id: str, role: str) -> int:
    row = core.conn.execute(
        "SELECT COUNT(*) AS n FROM events WHERE kind = ?"
        " AND json_extract(data_json, '$.task_id') = ?"
        " AND json_extract(data_json, '$.role') = ?",
        (BOUNCED, task_id, role),
    ).fetchone()
    return int(row["n"])


def _facts(a: Admission | None) -> dict[str, Any]:
    if a is None:
        return {"family": None, "phrase": None, "line": None}
    return {"family": a.family, "phrase": a.phrase, "line": a.line}


def _bounce_tx(core: Any, agent: Any, role: str, a: Admission, **extra: Any) -> None:
    core._event(
        "task", agent.agent_id, BOUNCED, role=role, task_id=agent.task_id,
        version=admissions.VERSION, **_facts(a), **extra,
    )  # fmt: skip


def _outcome_tx(
    core: Any, agent: Any, role: str, outcome: str, *, bounced: bool,
    a: Admission | None, line: str | None = None,
) -> None:  # fmt: skip
    facts = _facts(a)
    if line is not None and facts["line"] is None:
        facts["line"] = line
    core._event(
        "task", agent.agent_id, OUTCOME, role=role, task_id=agent.task_id,
        outcome=outcome, bounced=bounced, **facts,
    )  # fmt: skip


def review_line(agent_id: str, kind: str, admits: list[str]) -> str:
    """The notebook's verdict line, flagged when it admits a failure."""
    line = f"{agent_id} review: {kind}"
    return f'{line}, admits: "{admits[0]}"' if admits else line


# --- the reviewer (D4-D6) ---------------------------------------------------------


def on_verdict(manager: Any, core: Any, agent: Any, body: dict[str, Any]) -> Gate:
    """Core's gate on a review agent's verdict call. Never raises."""
    if not on(manager.config) or agent.capability != "review":
        return Gate()
    try:
        return _gate(core, agent, body)
    except Exception:
        log.exception("the admission check of %s failed", agent.agent_id)
        return Gate()


def _gate(core: Any, agent: Any, body: dict[str, Any]) -> Gate:
    approve = body.get("kind") == "approve" and not body.get("findings")
    text = str(body.get("text") or "")
    found = admissions.scan(text, inherited(core, agent.task_id)) if approve else []
    lines = [a.line for a in found]
    first = found[0] if found else None
    pend = _pending(core, agent.agent_id)
    if pend is not None:  # this verdict answers the bounce: never bounced again
        outcome = "finding" if not approve else "flagged" if found else "explained"
        with core.tx():
            _outcome_tx(core, agent, "review", outcome, bounced=True, a=first,
                        line=pend.get("line"))  # fmt: skip
        return Gate(admits=lines if outcome == "flagged" else [])
    if first is None:
        o_id, last = _newest(core, agent.agent_id, OUTCOME)
        if o_id and last.get("outcome") in FLAGGED:  # a clean verdict clears it
            with core.tx():
                _outcome_tx(core, agent, "review", "clean", bounced=False, a=None)
        return Gate()
    if _bounces(core, agent.task_id, "review") >= CAP_PER_TASK:
        with core.tx():
            _outcome_tx(core, agent, "review", "flagged", bounced=False, a=first)
        return Gate(admits=lines)
    with core.tx():
        _bounce_tx(core, agent, "review", first, held_text=text[:HELD_MAX])
        notebook.core_line_tx(
            core, agent.task_id,
            f'{agent.agent_id} review: approve held: it admits "{first.line}"',
        )  # fmt: skip
    return Gate(bounce=BOUNCE_REVIEW.format(line=first.line))


async def on_review_idle(manager: Any, core: Any, agent: Any) -> None:
    """D6: the reviewer's turn ended with its bounce unanswered: the held
    approval is recorded flagged. Never raises."""
    if not on(manager.config) or agent.capability != "review":
        return
    try:
        pend = _pending(core, agent.agent_id)
        if pend is None:
            return
        line = str(pend.get("line") or "")
        from switchboard.compose import review_gate  # 076 Task 2

        reviewed = review_gate.head_of(core, manager.config, agent)
        with core.tx():
            _outcome_tx(core, agent, "review", "unanswered", bounced=True, a=None,
                        line=line)  # fmt: skip
            notebook.core_line_tx(
                core, agent.task_id, review_line(agent.agent_id, "approve", [line])
            )
            # 076 Task 2: a flagged approve is recorded, never passing
            review_gate.record_tx(core, agent, "approve", reviewed, False)
        from switchboard.review_gh import flow as review_flow

        held = {"kind": "approve", "text": str(pend.get("held_text") or "")}
        await review_flow.on_verdict(core, agent, held, admits=[line])
    except Exception:
        log.exception("the unanswered bounce of %s was not recorded", agent.agent_id)


# --- the builder (D7) ---------------------------------------------------------------


def _idle_id(core: Any, run_id: str) -> int:
    row = core.conn.execute(
        "SELECT MAX(id) AS last FROM events WHERE subject_type = 'run'"
        " AND subject_id = ? AND kind = 'run.status'"
        " AND json_extract(data_json, '$.status') = 'idle'",
        (run_id,),
    ).fetchone()
    return int(row["last"] or 0)


def _build_flag_line(agent_id: str, line: str) -> str:
    return f'Agent {agent_id} (build) says the tests pass but admits: "{line}"'


async def maybe_bounce_builder(manager: Any, run_id: str, summary: str) -> bool:
    """D7: True when Core sent the builder its one message (the turn goes
    on, do not idle). Never raises."""
    core = manager.core
    if not on(manager.config):
        return False
    try:
        run = core.get_run(run_id)
        if run.status != "running" or run_id in manager._moving:
            return False
        crew = manager.crew
        if crew is not None and crew.stop_all_on:
            return False
        agent = compose_records.agent_for_run(core, run_id)
        if (
            agent is None
            or agent.capability != "build"
            or agent.run_id != run_id
            or agent.state in compose_records.ENDED_STATES
        ):
            return False
        found: list[Admission] = []
        if admissions.claims_pass(summary):
            found = admissions.scan(summary, inherited(core, agent.task_id))
        first = found[0] if found else None
        pend = _pending(core, agent.agent_id, after=_idle_id(core, run_id))
        if pend is not None:  # the turn the bounce started ended
            with core.tx():
                _outcome_tx(core, agent, "build", "flagged" if first else "fixed",
                            bounced=True, a=first, line=pend.get("line"))  # fmt: skip
                if first is not None:
                    line = _build_flag_line(agent.agent_id, first.line)
                    notebook.core_line_tx(core, agent.task_id, line)
            return False
        if first is None or core.pending_question_for(run_id) is not None:
            return False
        if _bounces(core, agent.task_id, "build") >= CAP_PER_TASK:
            with core.tx():
                _outcome_tx(core, agent, "build", "flagged", bounced=False, a=first)
                line = _build_flag_line(agent.agent_id, first.line)
                notebook.core_line_tx(core, agent.task_id, line)
            return False
        text = BOUNCE_BUILD.format(line=first.line)
        with core.tx():
            _bounce_tx(core, agent, "build", first, run_id=run_id)
    except Exception:
        log.exception("the admission check of run %s failed", run_id)
        return False
    await manager._deliver(run, text, "queue")
    core.record_run_message(run_id, f"[core] {text}")
    manager._transcribe(run_id, "user", text, source="core")
    return True


# --- the situation card (D5) -----------------------------------------------------


def flag_line(core: Any, agent: Any) -> str | None:
    """The agent's "admits" line while its newest outcome is flagged."""
    o_id, last = _newest(core, agent.agent_id, OUTCOME)
    if not o_id or last.get("outcome") not in FLAGGED:
        return None
    line = last.get("line") or ""
    if last.get("role") == "build":
        return _build_flag_line(agent.agent_id, line)
    return f'Agent {agent.agent_id} (review) approved, but admits: "{line}"'
