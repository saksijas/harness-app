"""A jam run's first prompt (047 Task 2; spec §4, plan D3).

Core's role text, the repository and the commit the agent reads, the recap
of the jam's earlier runs (when there were any), then each message no run
got yet, in order. The operator's words go in as theirs; the agent's earlier
replies come back fenced as data (`jam_recap`).

The recap is built from the jam's own rows, never from earlier first
prompts (each would carry the recap before it): the operator's delivered
messages and the agent's `assistant` transcript rows of the jam task's
runs, interleaved by time, the last RECAP_ENTRIES, at most RECAP_MAX_BYTES
counted from the newest.
"""

from switchboard.core.service import Core
from switchboard.jams.store import Jam, JamMessage
from switchboard.workflow.prompting import fence

RECAP_ENTRIES = 40
RECAP_MAX_BYTES = 60 * 1024
RECAP_LABEL = "jam_recap"
ROLE_TEXT = (
    "You are the operator's thinking partner in a Switchboard jam about one "
    "repository. The current directory is a read-only checkout of it. Read the "
    "code to ground what you say, say when you have not checked something, and "
    "offer alternatives with their trade-offs. You cannot change files, run "
    "anything that writes, push, or start other agents, and you never claim to "
    "have changed anything. When Switchboard asks you for a draft, reply with "
    "exactly the format it asks for."
)


def _lines(core: Core, jam: Jam) -> list[tuple[str, str]]:
    """(at, line) of the jam's earlier turns, oldest first."""
    rows: list[tuple[str, str]] = []
    for m in core.conn.execute(
        "SELECT created_at, text FROM jam_messages WHERE jam_id = ?"
        " AND kind = 'operator' AND run_id IS NOT NULL",
        (jam.jam_id,),
    ):
        rows.append((m["created_at"], f"Operator: {m['text']}"))
    for r in core.conn.execute(
        "SELECT t.at, t.body FROM run_transcript t JOIN runs r ON r.id = t.run_id"
        " WHERE r.task_id = ? AND t.kind = 'assistant' ORDER BY t.at, t.seq",
        (jam.task_id,),
    ):
        rows.append((r["at"], f"You: {r['body']}"))
    rows.sort(key=lambda row: row[0])
    return rows


def recap(core: Core, jam: Jam) -> str | None:
    """The fenced recap of the jam's earlier turns; None when there are none."""
    lines = [line for _, line in _lines(core, jam)][-RECAP_ENTRIES:]
    kept: list[str] = []
    size = 0
    for line in reversed(lines):
        size += len(line.encode()) + 2
        if size > RECAP_MAX_BYTES:
            break
        kept.append(line)
    if not kept:
        return None
    return fence(RECAP_LABEL, "\n\n".join(reversed(kept)))


def first_prompt(core: Core, jam: Jam, messages: list[JamMessage]) -> str:
    parts = [ROLE_TEXT, f"Repository {jam.repo} at {jam.base_sha}."]
    earlier = recap(core, jam)
    if earlier is not None:
        parts.append("What was said earlier in this jam:")
        parts.append(earlier)
    parts.extend(m.text for m in messages)
    return "\n\n".join(parts)
