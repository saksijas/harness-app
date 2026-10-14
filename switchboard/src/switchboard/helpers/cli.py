"""`switchboard helpers [--task <id>]` (P2c Task 7): one line per helper
request, newest last. Reads rows only (the daemon owns every write), through
the same state-dir checks as `switchboard pr`. Never prints the brief or the
result: both are text an agent wrote.

    h_1a2b3c4d5e6f  review    done  task t_x  child t_y  sha abc1234  2026-10-14 09:30
    h_7a8b9c0d1e2f  research  refused (limit)  task t_x  no child  2026-10-14 09:41
"""

import argparse
import sys

from switchboard.config import Config, add_config_argument
from switchboard.core.service import Core, NotFound
from switchboard.core.store import checkpoint_passive
from switchboard.helpers import store
from switchboard.prwatch.cli import _core


def add_parsers(sub: argparse._SubParsersAction) -> None:
    top = sub.add_parser("helpers", help="the helper agents requested by tasks")
    top.add_argument("--task", default=None, help="only this parent task's requests")
    add_config_argument(top)


def line(row: store.HelperRow) -> str:
    state = f"{row.state} ({row.reason})" if row.reason else row.state
    child = f"child {row.child_task_id}" if row.child_task_id else "no child"
    sha = f"  sha {row.seen_sha[:7]}" if row.seen_sha else ""
    when = row.created_at[:16].replace("T", " ")
    return (
        f"{row.id}  {row.kind:<9} {state:<24} task {row.parent_task_id}  "
        f"{child}{sha}  {when}"
    )


def run(args: argparse.Namespace, config: Config) -> int:
    core = _core(config)
    if isinstance(core, str):
        return _refuse(core)
    try:
        return _run(args, core)
    finally:
        core.conn.close()


def _run(args: argparse.Namespace, core: Core) -> int:
    if args.task is not None:
        try:
            core.get_task(args.task)
        except NotFound:
            return _refuse(f"there is no task {args.task}")
        rows = store.for_parent(core.conn, args.task)
    else:
        rows = [
            store.HelperRow.from_row(r)
            for r in core.conn.execute(
                "SELECT * FROM helper_requests ORDER BY created_at, rowid"
            )
        ]
    if not rows:
        print("no helper requests")
    for row in rows:
        print(line(row))
    checkpoint_passive(core.conn)
    return 0


def _refuse(reason: str) -> int:
    print(f"error: {' '.join(reason.split())}", file=sys.stderr)
    return 2
