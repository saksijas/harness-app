"""`switchboard workflow executor <wf_id> python` (M5 Task 18, spec §7.4).

The operator's one-way repair for a LangGraph workflow whose executor is
unavailable: it moves the workflow to the Python executor and writes
`workflow.executor_changed` (by: operator). The graph thread row stays (never
delete anything). It opens Core through `store.connect`, so it must run as the
state dir's owner: a root-run open of a WAL database would leave root-owned
`-wal`/`-shm` files the daemon cannot write (S4). The daemon's tick re-kicks a
workflow parked on an executor problem once its executor changed
(`DeliveryEngine.rekick_executor_waits`), so the repair is picked up within
one tick.

Every refusal is one line on stderr and exit 2, and writes nothing.
"""

import argparse
import os
import pwd
import re
import sqlite3
import sys

from switchboard.config import Config, add_config_argument
from switchboard.core.service import Core, NotFound
from switchboard.core.store import (  # M5 final fix A: checkpoint_passive
    checkpoint_passive,
    connect,
)
from switchboard.workflow import records, transitions

# Untrusted text (an operator-typed id) echoed to a terminal: C0 controls
# except \t and \n, DEL, C1 controls and the bidirectional marks/overrides.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f‎‏؜‪-‮⁦-⁩]")

EXECUTOR_HELP = (
    "move a LangGraph workflow to the python executor (one way; run as the "
    "daemon user, e.g. sudo -u switchboard switchboard workflow executor "
    "<wf_id> python)"
)


def add_parsers(sub: argparse._SubParsersAction) -> None:
    workflow = sub.add_parser("workflow", help="workflow repair commands")
    workflow = workflow.add_subparsers(dest="workflow_command", required=True)
    executor = workflow.add_parser(
        "executor", help=EXECUTOR_HELP, description=EXECUTOR_HELP
    )
    executor.add_argument("wf_id", help="the workflow's id (wf_...)")
    # Not `choices=`: argparse would print its usage block; a wrong target is
    # one line (spec §7.4), checked in run().
    executor.add_argument("target", help="the executor to move to: python")
    add_config_argument(executor)


def _plain(text: str) -> str:
    return " ".join(_CONTROL.sub("", text).split())


def _refuse(reason: str) -> int:
    print(f"error: {_plain(reason)}", file=sys.stderr)
    return 2


def _owner_name(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def run(args: argparse.Namespace, config: Config) -> int:
    wf_id: str = args.wf_id
    if args.target != "python":
        return _refuse(
            f"a workflow can only be moved to the python executor, not {args.target!r}"
        )
    db_path = config.settings.db_path
    state_dir = db_path.parent
    try:
        owner = os.stat(state_dir).st_uid
    except OSError:
        return _refuse(f"the state dir {state_dir} does not exist; nothing to repair")
    if os.geteuid() != owner:
        user = _owner_name(owner)
        return _refuse(
            f"the state dir {state_dir} belongs to {user}; run it as the daemon "
            f"user: sudo -u {user} switchboard workflow executor {wf_id} python"
        )
    if not db_path.exists():
        # Opening would create an empty database; there is no workflow to move.
        return _refuse(f"there is no database at {db_path}; no workflow {wf_id}")
    try:
        core = Core(connect(db_path))
    except (sqlite3.Error, PermissionError) as exc:
        return _refuse(
            f"cannot use the database {db_path}: {exc}; run it as the daemon user"
        )
    try:
        try:
            wf = records.get_workflow(core, wf_id)
        except NotFound:
            return _refuse(f"no workflow {wf_id}")
        if (wf.executor or "python") == "python":
            return _refuse(f"workflow {wf_id} is already on the python executor")
        try:
            transitions.set_executor(core, wf_id, to="python", by="operator")
        except transitions.Conflict:
            return _refuse(f"workflow {wf_id} is not on the langgraph executor")
        except sqlite3.Error as exc:
            return _refuse(f"cannot use the database {db_path}: {exc}; try again")
        # M5 final fix A (P2-1): doctor reads the file, not the WAL; the
        # running daemon holds the database open, so closing this connection
        # does not merge the write.
        checkpoint_passive(core.conn)
        # end M5 final fix A
    finally:
        core.conn.close()
    print(
        f"workflow {_plain(wf_id)} now runs on the python executor; "
        "the daemon picks it up within 10 s"
    )
    return 0
