"""The spare-quota backlog (P1 Task 7, roadmap CC2): the operator's list of
prompts that run on quota that would otherwise expire. This module is the
list (Core is the only writer) and its CLI; `spare_quota.py` starts items.

Items run in `position` order, one at a time. `task_id` is set when an item
is started and `finished_at` when its task closes (or could not be started).
"""

import argparse
import sqlite3
import sys
from dataclasses import dataclass
from typing import Any

from switchboard.config import Config, add_config_argument
from switchboard.core import persona_store
from switchboard.core.service import Core
from switchboard.core.store import connect, new_id

DEFAULT_PERSONA = "default"  # no persona: the mode's default is chosen at start
TELEGRAM_ROWS_MAX = 20
PROMPT_SHOWN = 60


class BacklogError(Exception):
    """A refusal; its message is the whole explanation (one line)."""


@dataclass(frozen=True)
class Item:
    id: str
    position: int
    repo: str
    persona: str
    prompt: str
    created_at: str
    task_id: str | None
    finished_at: str | None

    @property
    def state(self) -> str:
        if self.finished_at is not None:
            return "finished"
        return "started" if self.task_id is not None else "waiting"


def _item(row: sqlite3.Row) -> Item:
    return Item(**dict(row))


def items(core: Core) -> list[Item]:
    rows = core.conn.execute("SELECT * FROM backlog ORDER BY position, id")
    return [_item(r) for r in rows]


def _get(core: Core, item_id: str) -> Item:
    row = core.conn.execute("SELECT * FROM backlog WHERE id = ?", (item_id,)).fetchone()
    if row is None:
        raise BacklogError(f"no backlog item {item_id}")
    return _item(row)


def add(core: Core, repo: str, persona: str, prompt: str) -> Item:
    with core.tx():
        item_id = add_in_tx(core, repo, persona, prompt)
    return _get(core, item_id)


# P5a Task 2: `add` inside a transaction the caller owns (the bucket list
# writes the item and its kv mapping together).
def add_in_tx(core: Core, repo: str, persona: str, prompt: str) -> str:
    prompt = prompt.strip()
    if not prompt:
        raise BacklogError("the prompt is empty")
    item_id = new_id("bl")
    row = core.conn.execute("SELECT MAX(position) AS p FROM backlog").fetchone()
    position = (row["p"] or 0) + 1
    core.conn.execute(
        "INSERT INTO backlog (id, position, repo, persona, prompt, created_at)"
        " VALUES (?,?,?,?,?,?)",
        (item_id, position, repo, persona, prompt, core.now()),
    )
    core._event("backlog", item_id, "backlog.added", repo=repo, persona=persona)
    return item_id


# end P5a Task 2


def move(core: Core, item_id: str, position: int) -> list[Item]:
    """Put the item at 1-based `position` (clamped); the others keep their
    order and every position is renumbered 1..n."""
    with core.tx():
        order = [i.id for i in items(core)]
        if item_id not in order:
            raise BacklogError(f"no backlog item {item_id}")
        order.remove(item_id)
        order.insert(max(0, min(position - 1, len(order))), item_id)
        for n, other in enumerate(order, start=1):
            core.conn.execute(
                "UPDATE backlog SET position = ? WHERE id = ?", (n, other)
            )
    return items(core)


def remove(core: Core, item_id: str) -> None:
    item = _get(core, item_id)
    if item.state == "started":
        raise BacklogError(
            f"{item_id} is running as task {item.task_id}; stop that task first"
        )
    with core.tx():
        if item.task_id is not None:
            core.conn.execute("DELETE FROM kv WHERE key = ?", (PIN_KEY + item.task_id,))
        core.conn.execute("DELETE FROM backlog WHERE id = ?", (item_id,))
        core._event("backlog", item_id, "backlog.removed")


PIN_KEY = "backlog.pin."  # kv: PIN_KEY + task_id -> the pinned account


def pinned_account(core: Core, task_id: str) -> str | None:
    """The account a backlog task is pinned to (it never runs or moves
    elsewhere: only spare weekly quota is meant to be spent on it)."""
    return core.get_kv(PIN_KEY + task_id)


def mark_started(core: Core, item_id: str, task_id: str, account: str) -> None:
    with core.tx():
        # durable pin (final-fix 1), in the same transaction as the row
        core.conn.execute(
            "INSERT INTO kv (key, value, updated_at) VALUES (?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
            " updated_at = excluded.updated_at",
            (PIN_KEY + task_id, account, core.now()),
        )
        core.conn.execute(
            "UPDATE backlog SET task_id = ? WHERE id = ?", (task_id, item_id)
        )
        core._event(
            "backlog",
            item_id,
            "backlog.started",
            id=item_id,
            task_id=task_id,
            account=account,
        )


def mark_finished(core: Core, item_id: str) -> None:
    with core.tx():
        row = core.conn.execute(
            "SELECT task_id FROM backlog WHERE id = ?", (item_id,)
        ).fetchone()
        if row is not None and row["task_id"] is not None:
            core.conn.execute(
                "DELETE FROM kv WHERE key = ?", (PIN_KEY + row["task_id"],)
            )
        core.conn.execute(
            "UPDATE backlog SET finished_at = ? WHERE id = ? AND finished_at IS NULL",
            (core.now(), item_id),
        )


def find_persona(core: Core, name: str) -> str:
    """The stored (canonical) name of the persona `name` (any case)."""
    if name == DEFAULT_PERSONA:
        return name
    wanted = persona_store.name_key(name.strip())
    named = [
        p
        for p in persona_store.list_personas(core, include_archived=True)
        if persona_store.name_key(p.name) == wanted
    ]
    live = [p for p in named if not p.archived]
    if not live:
        raise BacklogError(f"unknown persona: {name}")
    return live[0].name


def shown(item: Item) -> str:
    """One line for the CLI and Telegram: `bl_x  1  app  Builder  waiting  text`."""
    text = " ".join(item.prompt.split())
    if len(text) > PROMPT_SHOWN:
        text = text[: PROMPT_SHOWN - 1] + "…"
    extra = f" (task {item.task_id})" if item.state == "started" else ""
    return (
        f"{item.id}  {item.position}  {item.repo}  {item.persona}  "
        f"{item.state}{extra}  {text}"
    )


# --- the CLI -------------------------------------------------------------


def add_parsers(sub: argparse._SubParsersAction) -> None:
    top = sub.add_parser(
        "backlog", help="prompts that run when an account's weekly quota is spare"
    )
    cmds = top.add_subparsers(dest="backlog_command", required=True)
    add_p = cmds.add_parser("add", help="add a prompt to the end of the backlog")
    add_p.add_argument("--repo", required=True)
    add_p.add_argument(
        "--persona", default=DEFAULT_PERSONA, help="persona name (default: the mode's)"
    )
    add_p.add_argument("prompt")
    add_config_argument(add_p)
    ls = cmds.add_parser("list", help="the backlog, in running order")
    add_config_argument(ls)
    mv = cmds.add_parser("move", help="put an item at a position (1 = next)")
    mv.add_argument("id")
    mv.add_argument("position", type=int)
    add_config_argument(mv)
    rm = cmds.add_parser("rm", help="remove an item that is not running")
    rm.add_argument("id")
    add_config_argument(rm)


def _refuse(reason: str) -> int:
    print(f"error: {reason}", file=sys.stderr)
    return 2


def run(args: argparse.Namespace, config: Config) -> int:
    db_path = config.settings.db_path
    db_path.parent.mkdir(parents=True, exist_ok=True)
    core = Core(connect(db_path))
    try:
        return _run(args, config, core)
    except BacklogError as exc:
        return _refuse(str(exc))
    finally:
        core.conn.close()


def _run(args: Any, config: Config, core: Core) -> int:
    cmd = args.backlog_command
    if cmd == "add":
        try:
            config.repo(args.repo)
        except KeyError:
            return _refuse(f"unknown repo: {args.repo}")
        item = add(core, args.repo, find_persona(core, args.persona), args.prompt)
        print(f"added {item.id} at position {item.position}")
    elif cmd == "move":
        move(core, args.id, args.position)
        print(f"moved {args.id} to position {_get(core, args.id).position}")
    elif cmd == "rm":
        remove(core, args.id)
        print(f"removed {args.id}")
    else:
        rows = items(core)
        if not rows:
            print("the backlog is empty")
        for item in rows:
            print(shown(item))
    return 0
