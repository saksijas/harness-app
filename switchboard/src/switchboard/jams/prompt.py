"""A jam run's first prompt (047 Task 2; spec §4, plan D3).

Core's role text, the repository and the commit the agent reads, the recap
of the jam's earlier runs (when there were any), then each message no run
got yet, in order. The operator's words go in as theirs; the agent's earlier
replies come back fenced as data (`jam_recap`).

The recap is built from the jam's own rows, never from earlier first
prompts (each would carry the recap before it): per earlier run, its
transcript in order (the operator's messages and the agent's replies);
the last RECAP_ENTRIES, at most RECAP_MAX_BYTES counted from the newest.
"""

from switchboard.core.service import Core
from switchboard.jams.store import Jam, JamMessage
from switchboard.workflow.prompting import fence

RECAP_ENTRIES = 40
RECAP_MAX_BYTES = 60 * 1024
RECAP_LABEL = "jam_recap"
DRAFT_LABEL = "jam_draft"
DRAFTS_MAX = 3  # the latest drafts a fresh session is seeded with
# operator 2026-11-03: the transcript's one dim line when a jam goes on in a
# fresh session, and a resumed session's turn when nothing was waiting
CONTINUED = "continued in a new session"
REOPENED = "(The operator reopened this jam.)"
ROLE_TEXT = (
    "You are the operator's thinking partner in a Switchboard jam about one "
    "repository. The current directory is a read-only checkout of it. Read the "
    "code to ground what you say, say when you have not checked something, and "
    "offer alternatives with their trade-offs. You cannot change files, run "
    "anything that writes, push, or start other agents, and you never claim to "
    "have changed anything. When Switchboard asks you for a draft, reply with "
    "exactly the format it asks for."
)


def _lines(core: Core, jam: Jam, exclude_run: str | None) -> list[str]:
    """The jam's earlier turns, oldest first: per earlier run (in creation
    order) its transcript in order, the operator's messages and the agent's
    replies (Core's own turns are left out). Every message a jam run is
    given is in its transcript (RunManager._jam_open, `send`)."""
    lines: list[str] = []
    runs = core.conn.execute(
        "SELECT id FROM runs WHERE task_id = ? ORDER BY created_at, rowid",
        (jam.task_id,),
    ).fetchall()
    for (run_id,) in runs:
        if run_id == exclude_run:
            continue
        for r in core.conn.execute(
            "SELECT kind, source, body FROM run_transcript WHERE run_id = ?"
            " AND kind IN ('user', 'assistant') ORDER BY seq",
            (run_id,),
        ):
            if r["kind"] == "assistant":
                lines.append(f"You: {r['body']}")
            elif r["source"] == "operator":
                lines.append(f"Operator: {r['body']}")
    return lines


def recap(core: Core, jam: Jam, exclude_run: str | None = None) -> str | None:
    """The fenced recap of the jam's earlier turns (not `exclude_run`'s, the
    run being opened); None when there are none."""
    lines = _lines(core, jam, exclude_run)[-RECAP_ENTRIES:]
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


def moved_line(jam: Jam) -> str:
    """Core's line to a resumed session whose checkout moved (Refresh)."""
    return (
        f"(Switchboard: the checkout of {jam.repo} is now at {jam.base_sha}, the "
        "latest default branch. Files may have changed since you last read them.)"
    )


def drafts(core: Core, jam: Jam) -> list[str]:
    """The latest version of the jam's newest DRAFTS_MAX outputs, fenced."""
    from switchboard.jams import store

    latest = store.outputs(core, jam.jam_id)[-DRAFTS_MAX:]
    return [
        fence(DRAFT_LABEL, f"{o.kind} v{o.version}: {o.title}\n\n{o.markdown}")
        for o in latest
    ]


def first_prompt(
    core: Core, jam: Jam, messages: list[JamMessage], exclude_run: str | None = None
) -> str:
    """Role, repo and commit, the recap, the latest drafts, then the
    messages (operator 2026-11-03: a fresh session is seeded with what is
    stored)."""
    parts = [ROLE_TEXT, f"Repository {jam.repo} at {jam.base_sha}."]
    earlier = recap(core, jam, exclude_run)
    if earlier is not None:
        parts.append("What was said earlier in this jam:")
        parts.append(earlier)
    if seeds := drafts(core, jam):
        parts.append("The drafts written so far:")
        parts.extend(seeds)
    parts.extend(m.text for m in messages)
    return "\n\n".join(parts)
