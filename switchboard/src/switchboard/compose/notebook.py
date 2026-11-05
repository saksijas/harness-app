"""A composed task's notebook (B-R12, B-R17): what Core, the orchestrator and
its agents wrote about the task, rendered into one text of at most
`NOTEBOOK_MAX_BYTES` that a fresh orchestrator turn reads instead of a
transcript.

Writers (`_tx`, under `core.tx()`): Core's own lines (`core_line_tx`), the
orchestrator's decisions (`note_tx`, refused over `NOTE_MAX_CHARS`, never
cut), open points (`open_point_tx`, `close_point_tx`) and agents' summaries
(`summary_tx`, fenced in the render). Every writer folds (`fold_tx`).

Folding is deterministic (B-R17): while the render is over the limit, the
oldest unfolded decision or Core line folds into the history paragraph. The
goal, the plan line, live agents, open points and the last
`LAST_SUMMARIES` summaries never fold; when those alone are over the limit
the render is returned whole, with a warning (the operator's ruling).
"""

import logging
from collections.abc import Iterable, Sequence

from switchboard.compose import records
from switchboard.compose.admit import _UNSAFE
from switchboard.compose.records import Agent, ComposedTask, Entry
from switchboard.core.service import Core, NotFound
from switchboard.core.store import new_id
from switchboard.workflow.prompting import _neutral, fence

log = logging.getLogger(__name__)

NOTEBOOK_MAX_BYTES = 8 * 1024
NOTE_MAX_CHARS = 300
SUMMARY_MAX_CHARS = 1000
LAST_SUMMARIES = 3
HISTORY_MAX_CHARS = 1000
NOTE_TOO_LONG = "a note is at most 300 characters; say the decision and one reason"
CORE_LINE_MAX_CHARS = NOTE_MAX_CHARS
OPEN_POINT_MAX_CHARS = 2000  # the operator-comment bound Task 3 validates
FIRST_DECISION_CHARS = 120  # of each of the oldest 3 folded decisions (B-R17)
FOLDABLE = ("decision", "core")
SUMMARY_LABEL = "agent_summary"


def _clean(text: str) -> str:
    """admit.clean_goal's cleaning, without its cut."""
    return _UNSAFE.sub("", text.replace("\r\n", "\n").replace("\r", "\n")).strip()


def _one_line(text: str) -> str:
    """A stored text as one unfenced line: no line of it can pose as a
    section header, and no `<<<`/`>>>` as a fence marker."""
    return _neutral(text.replace("\n", " "))


def _entries(core: Core, task_id: str) -> list[Entry]:
    rows = core.conn.execute(
        "SELECT * FROM notebook_entries WHERE task_id = ? ORDER BY seq", (task_id,)
    )
    return [Entry.from_row(r) for r in rows]


def _insert_tx(
    core: Core,
    task_id: str,
    kind: str,
    author: str,
    text: str,
    agent_id: str | None = None,
) -> Entry:
    records._need_tx(core, f"notebook {kind}")
    records.get(core, task_id)  # NotFound: not a composed task
    seq = core.conn.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM notebook_entries WHERE task_id = ?",
        (task_id,),
    ).fetchone()["n"]
    entry_id = new_id("n")
    core.conn.execute(
        "INSERT INTO notebook_entries (id, task_id, seq, kind, author, agent_id,"
        " text, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (entry_id, task_id, seq, kind, author, agent_id, text, core.now()),
    )
    return _entry(core, entry_id)


def _entry(core: Core, entry_id: str) -> Entry:
    row = core.conn.execute(
        "SELECT * FROM notebook_entries WHERE id = ?", (entry_id,)
    ).fetchone()
    return Entry.from_row(row)


# --- writers ---------------------------------------------------------------------


def core_line_tx(core: Core, task_id: str, text: str) -> Entry:
    """One of Core's own lines about the task: cleaned and cut to 300
    characters (Core wrote it, so it is never refused for length)."""
    cleaned = _clean(text)[:CORE_LINE_MAX_CHARS]
    entry = _insert_tx(core, task_id, "core", "core", cleaned)
    fold_tx(core, task_id)
    return _entry(core, entry.id)


def note_tx(core: Core, task_id: str, text: str) -> Entry:
    """The orchestrator's decision. ValueError, with nothing written, when it
    is empty or over NOTE_MAX_CHARS once cleaned: a note is never cut."""
    cleaned = _clean(text)
    if not cleaned:
        raise ValueError("a note is empty")
    if len(cleaned) > NOTE_MAX_CHARS:
        raise ValueError(NOTE_TOO_LONG)
    entry = _insert_tx(core, task_id, "decision", "orchestrator", cleaned)
    fold_tx(core, task_id)
    return _entry(core, entry.id)


def open_point_tx(core: Core, task_id: str, text: str) -> Entry:
    """A point still to settle (never folded until it is closed)."""
    cleaned = _clean(text)[:OPEN_POINT_MAX_CHARS]
    if not cleaned:
        raise ValueError("an open point is empty")
    entry = _insert_tx(core, task_id, "open_point", "orchestrator", cleaned)
    fold_tx(core, task_id)
    return _entry(core, entry.id)


def close_point_tx(core: Core, task_id: str, entry_id: str) -> None:
    """NotFound unless `entry_id` is an open point of this task."""
    records._need_tx(core, "close_point_tx")
    cur = core.conn.execute(
        "UPDATE notebook_entries SET closed = 1"
        " WHERE id = ? AND task_id = ? AND kind = 'open_point'",
        (entry_id, task_id),
    )
    if cur.rowcount != 1:
        raise NotFound(f"no open point {entry_id} on task {task_id}")
    fold_tx(core, task_id)


def summary_tx(core: Core, task_id: str, agent_id: str, text: str) -> Entry:
    """An agent's summary: cleaned and cut to SUMMARY_MAX_CHARS; every older
    summary but the newest LAST_SUMMARIES folds (newer ones replace them)."""
    cleaned = _clean(text)[:SUMMARY_MAX_CHARS]
    entry = _insert_tx(core, task_id, "summary", "core", cleaned, agent_id)
    core.conn.execute(
        "UPDATE notebook_entries SET folded = 1 WHERE task_id = ?"
        " AND kind = 'summary' AND folded = 0 AND seq NOT IN ("
        " SELECT seq FROM notebook_entries WHERE task_id = ? AND kind = 'summary'"
        " ORDER BY seq DESC LIMIT ?)",
        (task_id, task_id, LAST_SUMMARIES),
    )
    fold_tx(core, task_id)
    return _entry(core, entry.id)


def fold_tx(core: Core, task_id: str) -> int:
    """B-R17: mark what the layout folds and store its history paragraph;
    returns how many entries it folded now."""
    records._need_tx(core, "fold_tx")
    ct = records.get(core, task_id)
    entries = _entries(core, task_id)
    _, folded, history = _layout(ct, records.agents(core, task_id), entries)
    new = [e.id for e in entries if e.id in folded and not e.folded]
    for entry_id in new:
        core.conn.execute(
            "UPDATE notebook_entries SET folded = 1 WHERE id = ?", (entry_id,)
        )
    if history != ct.history:
        records.update_tx(core, task_id, history=history)
    return len(new)


# --- reading ---------------------------------------------------------------------


def render(core: Core, task_id: str) -> str:
    """The task's notebook (see the module docstring); "" for a task that is
    not composed. Read-only: a render after an agent row changed, with no
    notebook write since, is still folded to the limit."""
    try:
        ct = records.get(core, task_id)
    except NotFound:
        return ""
    text, _, _ = _layout(ct, records.agents(core, task_id), _entries(core, task_id))
    if len(text.encode()) > NOTEBOOK_MAX_BYTES:
        log.warning(
            "the notebook of task %s is %d bytes, over %d: its never-folded "
            "sections alone are over the limit",
            task_id,
            len(text.encode()),
            NOTEBOOK_MAX_BYTES,
        )
    return text


def notebooks(core: Core, task_ids: Iterable[str]) -> str:
    """Each named composed task's render under `## Task <id> (<title>)`, in
    order; any other id is skipped. Nothing else of any task."""
    parts = []
    for task_id in task_ids:
        text = render(core, task_id)
        if text:
            title = _one_line(core.get_task(task_id).title)
            parts.append(f"## Task {task_id} ({title})\n{text}")
    return "\n\n".join(parts)


# --- the layout (pure) -------------------------------------------------------------


def _history(folded: Sequence[Entry]) -> str:
    """B-R17's paragraph over the folded decisions and Core lines ("" when
    nothing is folded)."""
    if not folded:
        return ""
    decisions = [e for e in folded if e.kind == "decision"]
    events = sum(1 for e in folded if e.kind == "core")
    first = "; ".join(
        e.text.replace("\n", " ")[:FIRST_DECISION_CHARS] for e in decisions[:3]
    )
    text = (
        f"Earlier: {len(decisions)} decisions, {events} events. "
        f"First decisions: {first or 'none'}."
    )
    return text[:HISTORY_MAX_CHARS]


def _plan_line(ct: ComposedTask) -> str:
    if ct.plan_approved_by == "operator_message" and ct.plan_approved_at:
        return f"waived on the operator's message at {ct.plan_approved_at}"  # direct
    if ct.plan_ref is None:
        return "none yet"
    at = f"{ct.plan_ref} at {(ct.plan_commit or '-')[:12]}"
    if ct.plan_approved_at is None:
        return f"{at}, waiting for approval"
    return f"{at}, approved by {ct.plan_approved_by or '-'} at {ct.plan_approved_at}"


def _agent_line(a: Agent) -> str:
    """One unfenced line, neutralised whole (its runtime and account are
    free text in compose_agents)."""
    return _one_line(
        f"{a.agent_id} {a.capability} {a.runtime} {a.account or '-'} {a.state}"
    )


def _text(
    ct: ComposedTask,
    agents: Sequence[Agent],
    entries: Sequence[Entry],
    folded: set[str],
    history: str,
    collapse_ended: bool,
) -> str:
    if collapse_ended:
        live = [a for a in agents if a.state not in records.ENDED_STATES]
        ended = len(agents) - len(live)
        agent_lines = [_agent_line(a) for a in live]
        agent_lines += [f"ended: {ended}"] if ended else []
    else:
        agent_lines = [_agent_line(a) for a in agents]
    decisions = [
        f"- {'Core: ' if e.kind == 'core' else ''}{_one_line(e.text)}"
        for e in entries
        if e.kind in FOLDABLE and e.id not in folded
    ]
    points = [
        f"- [{e.id}] {_one_line(e.text)}"
        for e in entries
        if e.kind == "open_point" and not e.closed
    ]
    summaries = [e for e in entries if e.kind == "summary" and not e.folded]
    summary_lines = [
        f"{_one_line(e.agent_id or '-')}:\n{fence(SUMMARY_LABEL, e.text)}"
        for e in summaries[-LAST_SUMMARIES:]
    ]
    sections = (
        ("Goal", [_neutral(ct.goal)]),
        ("Plan", [_neutral(_plan_line(ct))]),
        ("Agents", agent_lines),
        ("Decisions", decisions),
        ("Open points", points),
        ("Recent agent summaries", summary_lines),
        ("History", [_neutral(history)] if history else []),
    )
    return "\n".join(
        f"### {name}\n" + ("\n".join(lines) if lines else "(none)")
        for name, lines in sections
    )


def _layout(
    ct: ComposedTask, agents: Sequence[Agent], entries: Sequence[Entry]
) -> tuple[str, set[str], str]:
    """(text, folded entry ids, history): B-R17's folding from the stored
    flags, ordered by `seq` and `ordinal` only, so it is deterministic."""
    folded = {e.id for e in entries if e.folded}
    foldable = [e for e in entries if e.kind in FOLDABLE]
    collapse = False

    def build() -> tuple[str, str]:
        history = _history([e for e in foldable if e.id in folded])
        return _text(ct, agents, entries, folded, history, collapse), history

    text, history = build()
    left = iter([e for e in foldable if e.id not in folded])
    while len(text.encode()) > NOTEBOOK_MAX_BYTES:
        oldest = next(left, None)
        if oldest is None:
            break
        folded.add(oldest.id)
        text, history = build()
    if len(text.encode()) > NOTEBOOK_MAX_BYTES:
        collapse = True  # only live agents are never folded
        text, history = build()
    return text, folded, history
