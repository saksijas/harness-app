"""`switchboard grants list|add|revoke` (yolo mode, core/grants.py).

Opens Core through `store.connect` like `workflow executor`, so it runs as
the state dir's owner (the daemon user on a server). A grant added here is
picked up by the daemon's tick within about 10 seconds: that is when the
permission questions already waiting that it covers are answered.

Every refusal is one line on stderr and exit 2, and writes nothing.
"""

import argparse
import json
import os
import sqlite3
import sys
from datetime import UTC, datetime, timedelta

from switchboard.config import Config, add_config_argument
from switchboard.core import grants
from switchboard.core.service import Core
from switchboard.core.store import checkpoint_passive, connect


def add_parsers(sub: argparse._SubParsersAction) -> None:
    top = sub.add_parser(
        "grants", help="permission grants: requests that run without asking"
    )
    cmds = top.add_subparsers(dest="grants_command", required=True)
    ls = cmds.add_parser("list", help="the grants in force and waiting proposals")
    ls.add_argument("--json", action="store_true")
    add_config_argument(ls)
    add = cmds.add_parser(
        "add",
        help="let requests run without asking (never web tools, changed skills, "
        "edits outside the worktree, Codex approvals or Switchboard's gates)",
    )
    add.add_argument("--repo", required=True, help="a repo alias or *")
    add.add_argument(
        "--roles", default="*",
        help=f"* or a comma list of {', '.join(grants.ROLES)}",
    )  # fmt: skip
    add.add_argument(
        "--kinds", default="*",
        help=f"* or a comma list of {', '.join(grants.KINDS)}",
    )  # fmt: skip
    add.add_argument("--minutes", type=int, default=None, help="expire after N min")
    add.add_argument("--reason", default="")
    add_config_argument(add)
    rv = cmds.add_parser("revoke", help="revoke a grant (its id from list)")
    rv.add_argument("grant_id")
    add_config_argument(rv)


def _refuse(reason: str) -> int:
    print(f"error: {' '.join(reason.split())}", file=sys.stderr)
    return 2


def _core(config: Config) -> Core | str:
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
            "the daemon user (sudo -u switchboard switchboard grants ...)"
        )
    try:
        return Core(connect(db_path))
    except (sqlite3.Error, PermissionError) as exc:
        return f"cannot use the database {db_path}: {exc}"


def run(args: argparse.Namespace, config: Config) -> int:
    core = _core(config)
    if isinstance(core, str):
        return _refuse(core)
    try:
        return _run(args, config, core)
    finally:
        core.conn.close()


def _run(args: argparse.Namespace, config: Config, core: Core) -> int:
    cmd = args.grants_command
    if cmd == "list":
        active = grants.active(core, config)
        waiting = grants.proposals(core)
        if args.json:
            print(json.dumps({
                "active": [g.to_json() for g in active],
                "proposed": [g.to_json() for g in waiting],
            }, indent=2, sort_keys=True))  # fmt: skip
            return 0
        if not active and not waiting:
            print("no permission grants: every request asks you")
        for g in active:
            until = f" until {g.expires_at}" if g.expires_at else ""
            print(f"{g.id}  {g.describe()}{until}")
        for g in waiting:
            print(f"{g.id}  proposed: {g.question()}")
        return 0
    if cmd == "add":
        expires = None
        if args.minutes is not None:
            if args.minutes <= 0:
                return _refuse("--minutes must be positive")
            expires = datetime.now(UTC) + timedelta(minutes=args.minutes)
        try:
            g = grants.create(
                core, repo=args.repo, roles=args.roles, kinds=args.kinds,
                expires_at=expires, reason=args.reason, by="cli",
                repos=tuple(r.alias for r in config.repos),
            )  # fmt: skip
        except grants.GrantError as exc:
            return _refuse(str(exc))
        checkpoint_passive(core.conn)
        print(
            f"{g.id}: {g.describe()} now runs without asking; the daemon "
            "answers matching waiting requests within about 10 s"
        )
        return 0
    try:
        g = grants.revoke(core, args.grant_id, by="cli")
    except grants.GrantError as exc:
        return _refuse(str(exc))
    checkpoint_passive(core.conn)
    print(f"revoked {g.id}: {g.describe()} asks again")
    return 0
