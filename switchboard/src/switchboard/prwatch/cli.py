"""`switchboard pr watch|list|stop|rewatch|check` (P2 Task 4).

Opens Core through `store.connect` like `grants`, so it runs as the state
dir's owner. It writes rows only; the daemon's watcher job reads them. So
`check` makes the watch due now and the daemon polls it within a minute (the
API's `check` polls at once). Every refusal is one line on stderr, exit 2,
and writes nothing.
"""

import argparse
import os
import sqlite3
import sys

from switchboard.config import Config, add_config_argument
from switchboard.core.service import Core
from switchboard.core.store import checkpoint_passive, connect
from switchboard.prwatch import actions, store


def add_parsers(sub: argparse._SubParsersAction) -> None:
    top = sub.add_parser("pr", help="watch pull requests until merge or close")
    cmds = top.add_subparsers(dest="pr_command", required=True)
    w = cmds.add_parser("watch", help="watch a PR (a URL or owner/repo#12)")
    w.add_argument("pr")
    ls = cmds.add_parser("list", help="the PRs being watched")
    ls.add_argument("--all", action="store_true", help="include stopped watches")
    for name, text in (
        ("stop", "stop watching a PR"),
        ("rewatch", "watch a paused PR again"),
        ("check", "poll a PR now (the daemon does it within a minute)"),
    ):
        cmds.add_parser(name, help=text).add_argument("watch_id")
    for p in cmds.choices.values():
        add_config_argument(p)


def _refuse(reason: str) -> int:
    print(f"error: {' '.join(reason.split())}", file=sys.stderr)
    return 2


def open_core(config: Config) -> Core | str:
    db_path = config.settings.db_path
    if not db_path.exists():
        return f"there is no database at {db_path}; start the daemon once first"
    try:
        owner = os.stat(db_path.parent).st_uid
    except OSError as exc:
        return f"cannot read {db_path.parent}: {exc}"
    if os.geteuid() != owner:
        return (
            f"the state dir {db_path.parent} belongs to uid {owner}; run it as "
            "the daemon user (sudo -u switchboard switchboard pr ...)"
        )
    try:
        return Core(connect(db_path))
    except (sqlite3.Error, PermissionError) as exc:
        return f"cannot use the database {db_path}: {exc}"


_core = open_core  # the name earlier callers use


def run(args: argparse.Namespace, config: Config) -> int:
    core = open_core(config)
    if isinstance(core, str):
        return _refuse(core)
    try:
        return _run(args, config, core)
    finally:
        core.conn.close()


def _run(args: argparse.Namespace, config: Config, core: Core) -> int:
    cmd = args.pr_command
    try:
        if cmd == "list":
            rows = store.live_watches(core.conn)
            if args.all:
                rows = [
                    store.WatchRow.from_row(r)
                    for r in core.conn.execute(
                        "SELECT * FROM pr_watches ORDER BY created_at, rowid"
                    )
                ]
            if not rows:
                print("no PRs are being watched")
            for w in rows:
                print(actions.line(core, w))
            return 0
        if cmd == "watch":
            w, new = actions.watch(core, config.settings.pr_watch, args.pr)
            print(
                f"{'watching' if new else 'already watching'}: {actions.line(core, w)}"
            )
        elif cmd == "stop":
            print(f"stopped: {actions.line(core, actions.stop(core, args.watch_id))}")
        elif cmd == "rewatch":
            w = actions.rewatch(core, args.watch_id)
            print(f"watching again: {actions.line(core, w)}")
        else:
            w = actions.check_soon(core, args.watch_id)
            print(f"due now; the daemon polls it within a minute: {w.id}")
    except actions.ActionError as exc:
        return _refuse(str(exc))
    checkpoint_passive(core.conn)
    return 0
