"""051 Task 1: the orchestrator chat's sessions (spec 2026-11-03-051 §3, §4).

A session is about the conversation, not the work: tasks, decisions and
notices are global. Exactly one session is current (kv `chat.current_session`);
every chat message (`user_to_orch`, `orch_to_user`) is filed under it when it
is recorded (`file_tx`, called from `Core._record_message_tx`).

This module is the only writer of the brain's runtime ids. The two kv keys
the orchestrator reads (`orchestrator.session_id`, `.session_account`) stay
a mirror of the current session's runtime values: `set_runtime` and `switch`
write the row and the mirror in one transaction (plan P2).
"""

import re
from dataclasses import dataclass

from switchboard.core.service import Core, NotFound
from switchboard.core.store import new_id

CURRENT_KEY = "chat.current_session"
SESSION_KEY = "orchestrator.session_id"  # agent.SESSION_KEY
SESSION_ACCOUNT_KEY = "orchestrator.session_account"  # account.SESSION_ACCOUNT_KEY
LEGACY_ID = "cs_legacy"
CHAT_DIRECTIONS = ("user_to_orch", "orch_to_user")
TITLE_CHARS = 60
TITLE_MAX = 120
SEED_MESSAGES = 40
SEED_CHARS = 1024
SUBJECT = "chat_session"


class CurrentSession(Exception):
    """The current session cannot be archived: start a new session first."""


@dataclass(frozen=True)
class ChatSession:
    id: str
    title: str
    title_set: bool
    runtime_session_id: str | None
    account: str | None
    started_at: str
    last_at: str
    archived_at: str | None
    messages: int
    current: bool


def _current_id(core: Core) -> str:
    return core.get_kv(CURRENT_KEY) or LEGACY_ID


def _row(core: Core, session_id: str) -> ChatSession:
    row = core.conn.execute(
        "SELECT s.*, (SELECT COUNT(*) FROM messages m"
        " WHERE m.chat_session_id = s.id) AS n FROM chat_sessions s WHERE s.id = ?",
        (session_id,),
    ).fetchone()
    if row is None:
        raise NotFound(session_id)
    return _out(row, _current_id(core))


def _out(row, current: str) -> ChatSession:
    return ChatSession(
        id=row["id"],
        title=row["title"],
        title_set=bool(row["title_set"]),
        runtime_session_id=row["runtime_session_id"],
        account=row["account"],
        started_at=row["started_at"],
        last_at=row["last_at"],
        archived_at=row["archived_at"],
        messages=int(row["n"]),
        current=row["id"] == current,
    )


def get(core: Core, session_id: str) -> ChatSession:
    return _row(core, session_id)


def current(core: Core) -> ChatSession:
    """The current session; a database that lost its row gets `cs_legacy`
    back (never a chat with nowhere to file)."""
    try:
        return _row(core, _current_id(core))
    except NotFound:
        with core.tx():
            _ensure_legacy_tx(core)
            core.set_kv_tx(CURRENT_KEY, LEGACY_ID)
        return _row(core, LEGACY_ID)


def _ensure_legacy_tx(core: Core) -> None:
    now = core.now()
    core.conn.execute(
        "INSERT OR IGNORE INTO chat_sessions (id, title, title_set, started_at,"
        " last_at) VALUES (?, 'Before sessions', 1, ?, ?)",
        (LEGACY_ID, now, now),
    )


def list_sessions(core: Core, *, archived: bool | None = False) -> list[ChatSession]:
    """Newest `last_at` first; `archived=None` lists every session."""
    where = (
        ""
        if archived is None
        else " WHERE s.archived_at IS NOT NULL"
        if archived
        else " WHERE s.archived_at IS NULL"
    )
    rows = core.conn.execute(
        "SELECT s.*, (SELECT COUNT(*) FROM messages m"
        f" WHERE m.chat_session_id = s.id) AS n FROM chat_sessions s{where}"
        " ORDER BY s.last_at DESC, COALESCE((SELECT MAX(m.rowid) FROM messages m"
        " WHERE m.chat_session_id = s.id), 0) DESC, s.rowid DESC"
    ).fetchall()
    cur = _current_id(core)
    return [_out(r, cur) for r in rows]


def _mirror_tx(core: Core, session_id: str | None, account: str | None) -> None:
    core.set_kv_tx(SESSION_KEY, session_id)
    core.set_kv_tx(SESSION_ACCOUNT_KEY, account)


def new(core: Core) -> ChatSession:
    """A new, empty, current session with no runtime session yet (§5)."""
    sid = new_id("cs")
    now = core.now()
    with core.tx():
        core.conn.execute(
            "INSERT INTO chat_sessions (id, title, started_at, last_at)"
            " VALUES (?, '', ?, ?)",
            (sid, now, now),
        )
        core.set_kv_tx(CURRENT_KEY, sid)
        _mirror_tx(core, None, None)
        core._event(SUBJECT, sid, "chat.session_started")
    return _row(core, sid)


def switch(core: Core, session_id: str) -> ChatSession:
    """Make `session_id` current (unarchiving it, plan P8) and mirror its
    runtime ids. NotFound for an unknown id."""
    with core.tx():
        row = core.conn.execute(
            "SELECT runtime_session_id, account FROM chat_sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            raise NotFound(session_id)
        core.conn.execute(
            "UPDATE chat_sessions SET archived_at = NULL WHERE id = ?", (session_id,)
        )
        core.set_kv_tx(CURRENT_KEY, session_id)
        _mirror_tx(core, row["runtime_session_id"], row["account"])
        core._event(SUBJECT, session_id, "chat.session_switched")
    return _row(core, session_id)


def set_runtime(
    core: Core, session_id: str, runtime_session_id: str | None, account: str | None
) -> None:
    """The brain's session for `session_id` and the account holding its
    files; the kv mirror too when it is the current session."""
    with core.tx():
        cur = core.conn.execute(
            "UPDATE chat_sessions SET runtime_session_id = ?, account = ? WHERE id = ?",
            (runtime_session_id, account, session_id),
        )
        if cur.rowcount != 1:
            raise NotFound(session_id)
        if session_id == _current_id(core):
            _mirror_tx(core, runtime_session_id, account)


def rename(core: Core, session_id: str, title: str) -> ChatSession:
    text = " ".join(title.split())
    if not text:
        raise ValueError("the title is empty")
    if len(text) > TITLE_MAX:
        raise ValueError(f"the title is over {TITLE_MAX} characters")
    with core.tx():
        cur = core.conn.execute(
            "UPDATE chat_sessions SET title = ?, title_set = 1 WHERE id = ?",
            (text, session_id),
        )
        if cur.rowcount != 1:
            raise NotFound(session_id)
        core._event(SUBJECT, session_id, "chat.session_renamed", title=text)
    return _row(core, session_id)


def archive(core: Core, session_id: str, archived: bool = True) -> ChatSession:
    """Archive or unarchive; CurrentSession for archiving the current one."""
    if archived and session_id == _current_id(core):
        get(core, session_id)  # NotFound first
        raise CurrentSession("start a new session first")
    with core.tx():
        cur = core.conn.execute(
            "UPDATE chat_sessions SET archived_at = ? WHERE id = ?",
            (core.now() if archived else None, session_id),
        )
        if cur.rowcount != 1:
            raise NotFound(session_id)
        core._event(SUBJECT, session_id, "chat.session_archived", archived=archived)
    return _row(core, session_id)


def file_tx(core: Core, direction: str, text: str) -> str | None:
    """Inside `_record_message_tx`: the session a new message is filed under
    (None for a non-chat direction). Bumps its `last_at`; the first user
    message of an untitled session names it (plan P1, P3)."""
    if direction not in CHAT_DIRECTIONS:
        return None
    sid = _current_id(core)
    sql = "SELECT title, title_set FROM chat_sessions WHERE id = ?"
    exists = core.conn.execute(sql, (sid,)).fetchone()
    if exists is None:  # the current row is gone: file under cs_legacy
        sid = LEGACY_ID
        _ensure_legacy_tx(core)
        core.set_kv_tx(CURRENT_KEY, sid)
        exists = core.conn.execute(sql, (sid,)).fetchone()
    title = None
    if direction == "user_to_orch" and not exists["title_set"] and not exists["title"]:
        title = " ".join(text.split())[:TITLE_CHARS] or None
    core.conn.execute(
        "UPDATE chat_sessions SET last_at = ?, title = COALESCE(?, title) WHERE id = ?",
        (core.now(), title, sid),
    )
    return sid


def thread_seed(core: Core, session_id: str, *, before_rowid: int | None) -> str | None:
    """Spec §6 fallback: the thread's last 40 messages before `before_rowid`
    (all when None), oldest first, each cut to 1 KB, fenced as data. None
    when there is nothing earlier."""
    from switchboard.workflow.prompting import fence

    rows = core.conn.execute(
        "SELECT direction, text, created_at, kind FROM messages"
        " WHERE chat_session_id = ? AND rowid < ? ORDER BY rowid DESC LIMIT ?",
        (session_id, before_rowid or 2**62, SEED_MESSAGES),
    ).fetchall()
    if not rows:
        return None
    lines = []
    for r in reversed(rows):
        who = "operator" if r["direction"] == "user_to_orch" else "you"
        if r["kind"] == "notice":
            who = "notice"
        lines.append(f"[{r['created_at']}] {who}: {_cut(r['text'])}")
    return fence("chat_thread", "\n\n".join(lines))


def _cut(text: str) -> str:
    text = re.sub(r"\s+\n", "\n", text)
    return text if len(text) <= SEED_CHARS else text[:SEED_CHARS] + " …"
