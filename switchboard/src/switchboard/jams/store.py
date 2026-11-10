"""The jam rows (migration 30; 047 Task 1). Every `*_tx` writer needs
`core.tx()`; reads take the connection. Nothing here starts a run.

- `jams`: one per jam, bound to one task (its runs are the jam's sessions);
- `jam_messages`: what the operator and Core sent the jam, and the run that
  got it (`run_id` NULL: waiting for the next run's first prompt, plan D2);
- `jam_outputs`: every version of every draft; a revision is a new row;
- `jam_distils`: a distil or revise turn waiting for the agent's reply; at
  most one open (`requested`) per jam.
"""

import sqlite3
from dataclasses import dataclass, fields
from typing import Any, Literal

from switchboard.core.service import Core, NotFound
from switchboard.core.store import iso, new_id

MessageKind = Literal["operator", "distil", "revise", "retry"]
OutputKind = Literal["spec", "note", "roadmap"]
OUTPUT_KINDS: tuple[str, ...] = ("spec", "note", "roadmap")


def _in_tx(core: Core, who: str) -> None:
    if not core.conn.in_transaction:
        raise AssertionError(f"{who} needs core.tx()")


def _now(core: Core) -> str:
    return iso(core.clock())


class _Row:
    @classmethod
    def from_row(cls, row: sqlite3.Row) -> Any:
        return cls(**{f.name: row[f.name] for f in fields(cls)})  # type: ignore[arg-type]


@dataclass(frozen=True)
class Jam(_Row):
    jam_id: str
    task_id: str
    repo: str
    title: str
    base_sha: str
    created_at: str
    last_active_at: str
    archived_at: str | None


@dataclass(frozen=True)
class JamMessage(_Row):
    id: str
    jam_id: str
    kind: str
    text: str
    created_at: str
    run_id: str | None


@dataclass(frozen=True)
class JamOutput(_Row):
    output_id: str
    jam_id: str
    kind: str
    version: int
    title: str
    slug: str
    markdown: str
    status: str
    unformatted: int
    pr_url: str | None
    branch: str | None
    path: str | None
    created_at: str


@dataclass(frozen=True)
class JamDistil(_Row):
    id: str
    jam_id: str
    kind: str
    output_id: str | None
    message_id: str | None
    state: str
    attempts: int
    created_at: str


# --- jams ------------------------------------------------------------------------


def insert_jam_tx(
    core: Core,
    *,
    jam_id: str | None,
    task_id: str,
    repo: str,
    title: str,
    base_sha: str,
) -> Jam:
    _in_tx(core, "insert_jam_tx")
    jam_id = jam_id or new_id("j")
    now = _now(core)
    core.conn.execute(
        "INSERT INTO jams (jam_id, task_id, repo, title, base_sha, created_at,"
        " last_active_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (jam_id, task_id, repo, title, base_sha, now, now),
    )
    return get(core, jam_id)


def get(core: Core, jam_id: str) -> Jam:
    row = core.conn.execute("SELECT * FROM jams WHERE jam_id = ?", (jam_id,)).fetchone()
    if row is None:
        raise NotFound(jam_id)
    return Jam.from_row(row)


def for_task(core: Core, task_id: str) -> Jam | None:
    row = core.conn.execute(
        "SELECT * FROM jams WHERE task_id = ?", (task_id,)
    ).fetchone()
    return Jam.from_row(row) if row is not None else None


def list_jams(
    core: Core, *, repo: str | None = None, archived: bool = False
) -> list[Jam]:
    """Newest activity first; archived ones only when `archived`."""
    sql = "SELECT * FROM jams WHERE archived_at IS " + (
        "NOT NULL" if archived else "NULL"
    )
    args: tuple[Any, ...] = ()
    if repo is not None:
        sql += " AND repo = ?"
        args = (repo,)
    sql += " ORDER BY last_active_at DESC, rowid DESC"
    return [Jam.from_row(r) for r in core.conn.execute(sql, args)]


def set_base_tx(core: Core, jam_id: str, base_sha: str) -> None:
    _in_tx(core, "set_base_tx")
    core.conn.execute(
        "UPDATE jams SET base_sha = ? WHERE jam_id = ?", (base_sha, jam_id)
    )


def touch_tx(core: Core, jam_id: str) -> None:
    _in_tx(core, "touch_tx")
    core.conn.execute(
        "UPDATE jams SET last_active_at = ? WHERE jam_id = ?", (_now(core), jam_id)
    )


def archive_tx(core: Core, jam_id: str) -> None:
    _in_tx(core, "archive_tx")
    core.conn.execute(
        "UPDATE jams SET archived_at = ? WHERE jam_id = ? AND archived_at IS NULL",
        (_now(core), jam_id),
    )


def unarchive_tx(core: Core, jam_id: str) -> None:
    _in_tx(core, "unarchive_tx")
    core.conn.execute("UPDATE jams SET archived_at = NULL WHERE jam_id = ?", (jam_id,))


# --- messages ----------------------------------------------------------------------


def add_message_tx(core: Core, jam_id: str, kind: MessageKind, text: str) -> JamMessage:
    _in_tx(core, "add_message_tx")
    mid = new_id("m")
    core.conn.execute(
        "INSERT INTO jam_messages (id, jam_id, kind, text, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        (mid, jam_id, kind, text, _now(core)),
    )
    row = core.conn.execute(
        "SELECT * FROM jam_messages WHERE id = ?", (mid,)
    ).fetchone()
    return JamMessage.from_row(row)


def get_message(core: Core, message_id: str) -> JamMessage:
    row = core.conn.execute(
        "SELECT * FROM jam_messages WHERE id = ?", (message_id,)
    ).fetchone()
    if row is None:
        raise NotFound(message_id)
    return JamMessage.from_row(row)


def undelivered(core: Core, jam_id: str) -> list[JamMessage]:
    """The messages no run got yet, oldest first."""
    rows = core.conn.execute(
        "SELECT * FROM jam_messages WHERE jam_id = ? AND run_id IS NULL"
        " ORDER BY created_at, rowid",
        (jam_id,),
    )
    return [JamMessage.from_row(r) for r in rows]


def deliver_tx(core: Core, ids: list[str], run_id: str) -> None:
    _in_tx(core, "deliver_tx")
    for mid in ids:
        core.conn.execute(
            "UPDATE jam_messages SET run_id = ? WHERE id = ? AND run_id IS NULL",
            (run_id, mid),
        )


# --- outputs -----------------------------------------------------------------------


def add_output_tx(
    core: Core,
    *,
    jam_id: str,
    kind: str,
    title: str,
    slug: str,
    markdown: str,
    unformatted: bool = False,
    output_id: str | None = None,
) -> JamOutput:
    """A new output (version 1), or the next version of `output_id`."""
    _in_tx(core, "add_output_tx")
    version = 1
    if output_id is not None:
        row = core.conn.execute(
            "SELECT MAX(version) FROM jam_outputs WHERE output_id = ?", (output_id,)
        ).fetchone()
        if row[0] is None:
            raise NotFound(output_id)
        version = int(row[0]) + 1
    output_id = output_id or new_id("o")
    core.conn.execute(
        "INSERT INTO jam_outputs (output_id, jam_id, kind, version, title, slug,"
        " markdown, unformatted, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (output_id, jam_id, kind, version, title, slug, markdown, int(unformatted),
         _now(core)),
    )  # fmt: skip
    return version_of(core, output_id, version)


def version_of(core: Core, output_id: str, version: int) -> JamOutput:
    row = core.conn.execute(
        "SELECT * FROM jam_outputs WHERE output_id = ? AND version = ?",
        (output_id, version),
    ).fetchone()
    if row is None:
        raise NotFound(f"{output_id} v{version}")
    return JamOutput.from_row(row)


version = version_of  # the plan's name


def versions(core: Core, output_id: str) -> list[JamOutput]:
    rows = core.conn.execute(
        "SELECT * FROM jam_outputs WHERE output_id = ? ORDER BY version", (output_id,)
    )
    return [JamOutput.from_row(r) for r in rows]


def outputs(core: Core, jam_id: str) -> list[JamOutput]:
    """The latest version of each of the jam's outputs, oldest output first."""
    rows = core.conn.execute(
        "SELECT o.* FROM jam_outputs o JOIN (SELECT output_id, MAX(version) v,"
        " MIN(rowid) first FROM jam_outputs WHERE jam_id = ? GROUP BY output_id) m"
        " ON o.output_id = m.output_id AND o.version = m.v ORDER BY m.first",
        (jam_id,),
    )
    return [JamOutput.from_row(r) for r in rows]


def set_published_tx(
    core: Core, output_id: str, version: int, *, pr_url: str, branch: str, path: str
) -> None:
    _in_tx(core, "set_published_tx")
    core.conn.execute(
        "UPDATE jam_outputs SET status = 'published', pr_url = ?, branch = ?,"
        " path = ? WHERE output_id = ? AND version = ?",
        (pr_url, branch, path, output_id, version),
    )


def set_sent_tx(core: Core, output_id: str, version: int) -> None:
    _in_tx(core, "set_sent_tx")
    core.conn.execute(
        "UPDATE jam_outputs SET status = 'sent' WHERE output_id = ? AND version = ?"
        " AND status = 'draft'",
        (output_id, version),
    )


# --- distils -----------------------------------------------------------------------


def open_distil(core: Core, jam_id: str) -> JamDistil | None:
    row = core.conn.execute(
        "SELECT * FROM jam_distils WHERE jam_id = ? AND state = 'requested'", (jam_id,)
    ).fetchone()
    return JamDistil.from_row(row) if row is not None else None


def add_distil_tx(
    core: Core,
    *,
    jam_id: str,
    kind: str,
    output_id: str | None,
    message_id: str | None = None,
) -> JamDistil:
    """sqlite3.IntegrityError when one is open already."""
    _in_tx(core, "add_distil_tx")
    did = new_id("d")
    core.conn.execute(
        "INSERT INTO jam_distils (id, jam_id, kind, output_id, message_id, state,"
        " attempts, created_at) VALUES (?, ?, ?, ?, ?, 'requested', 0, ?)",
        (did, jam_id, kind, output_id, message_id, _now(core)),
    )
    row = core.conn.execute("SELECT * FROM jam_distils WHERE id = ?", (did,)).fetchone()
    return JamDistil.from_row(row)


def set_distil_tx(core: Core, distil_id: str, state: str, *, attempts: int) -> None:
    _in_tx(core, "set_distil_tx")
    core.conn.execute(
        "UPDATE jam_distils SET state = ?, attempts = ? WHERE id = ?",
        (state, attempts, distil_id),
    )
