"""058 Task 1: `switchboard appdb ...`, the app databases of a repo's build
worktrees (core/app_db.py, spec 2026-11-11-058 D11). Opens Core like
`switchboard spend`, as the state dir's owner. `refresh` builds a template
from the repo's own migrations and seeds (`app_db.seed`); `--dump FILE` is the
opt-in alternative. A refusal is exit 2 with one
line naming the command that clears it (nothing written); a Postgres failure
is exit 1 with its reason class."""

import argparse
import asyncio
import json
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from switchboard.config import Config, add_config_argument


def add_parsers(sub: argparse._SubParsersAction) -> None:
    top = sub.add_parser("appdb", help="058: a Postgres DB per build worktree")
    cmds = top.add_subparsers(dest="appdb_command", required=True)
    p = cmds.add_parser(
        "refresh",
        help="build a new template from the repo's migrations and seeds",
    )
    p.add_argument("alias")
    p.add_argument(
        "--dump",
        type=Path,
        help="restore this dump file instead of seeding (not the default)",
    )
    p.add_argument("--label", help="a pinned baseline, e.g. v1_4_0")
    p.add_argument("--current", action="store_true", help="make it current")
    add_config_argument(p)
    p = cmds.add_parser("templates", help="the repo's templates")
    p.add_argument("alias")
    p.add_argument("--json", action="store_true")
    add_config_argument(p)
    for name, what in (("create", "the task's DB"), ("reset", "a fresh copy")):
        p = cmds.add_parser(name, help=what)
        p.add_argument("task")
        p.add_argument("--baseline", help="a template label (default: current)")
        p.add_argument("--json", action="store_true")
        add_config_argument(p)
    p = cmds.add_parser("drop", help="drop the task's DB")
    p.add_argument("task")
    add_config_argument(p)
    p = cmds.add_parser("info", help="the task's DB and its URL")
    p.add_argument("task")
    p.add_argument("--json", action="store_true")
    add_config_argument(p)
    p = cmds.add_parser("prune", help="drop unused templates")
    p.add_argument("alias")
    p.add_argument("--label", help="this one, even pinned (never in use)")
    add_config_argument(p)


def _show(args: argparse.Namespace, value: Any) -> None:
    if getattr(args, "json", False):
        print(json.dumps(asdict(value), indent=2, sort_keys=True))
    else:
        print(
            f"{value.db_name} ({value.state}, from {value.template_label}) {value.url}"
        )


async def _go(args: argparse.Namespace, config: Config, core: Any) -> int:
    from switchboard.core import app_db

    cmd = args.appdb_command
    if cmd == "refresh":
        current = True if args.current else None
        t = await app_db.refresh(
            core, config, args.alias, args.dump, label=args.label, current=current
        )
        print(
            f"template {t.label} ready as {t.db_name}"
            + (" (current)" if t.current else "")
        )
    elif cmd == "templates":
        got = app_db.templates(core, args.alias)
        if args.json:
            print(json.dumps([asdict(t) for t in got], indent=2, sort_keys=True))
        for t in [] if args.json else got:
            flags = ",".join(
                f for f, on in (("current", t.current), ("pinned", t.pinned)) if on
            )
            print(
                f"{t.label}\t{t.db_name}\t{t.state}\t{flags or '-'}\t{t.in_use} in"
                f" use\t{t.source} {t.source_ref[:12]}"
            )
    elif cmd in ("create", "reset"):
        fn = app_db.create if cmd == "create" else app_db.reset
        _show(args, await fn(core, config, args.task, baseline=args.baseline))
    elif cmd == "drop":
        had = await app_db.drop(core, config, args.task)
        print("dropped" if had else f"task {args.task} has no DB")
    elif cmd == "info":
        got = app_db.info(core, config, args.task)
        if got is None:
            print(f"task {args.task} has no DB")
            return 1
        _show(args, got)
    elif cmd == "prune":
        for name in await app_db.prune(core, config, args.alias, label=args.label):
            print(f"dropped {name}")
    return 0


def run(args: argparse.Namespace, config: Config) -> int:
    from switchboard.core import app_db
    from switchboard.grants_cli import _core, _refuse

    core = _core(config)
    if isinstance(core, str):
        return _refuse(core)
    try:
        return asyncio.run(_go(args, config, core))
    except app_db.AppDbRefused as exc:
        return _refuse(str(exc))
    except app_db.AppDbError as exc:
        print(f"error: {exc}", file=sys.stderr)
        if exc.log_path is not None:
            print(f"seed output: {exc.log_path}", file=sys.stderr)
        return 1
    finally:
        core.conn.close()
