"""056 Task 5: `switchboard spend [--day|--week] [--json]` prints who burned
what in the UTC day (the default) or week (spec 2026-11-03-056 D8), from
Core's usage rows only. Read-only; opens Core like `switchboard scorecard`."""

import argparse
import json

from switchboard.config import Config, add_config_argument


def add_parsers(sub: argparse._SubParsersAction) -> None:
    top = sub.add_parser("spend", help="056: token spend by agent, role, account")
    which = top.add_mutually_exclusive_group()
    which.add_argument("--day", action="store_true", help="today, UTC (default)")
    which.add_argument("--week", action="store_true", help="this week, from Monday")
    top.add_argument("--json", action="store_true")
    add_config_argument(top)


def run(args: argparse.Namespace, config: Config) -> int:
    from switchboard.core import spend
    from switchboard.grants_cli import _core, _refuse

    core = _core(config)
    if isinstance(core, str):
        return _refuse(core)
    try:
        got = spend.summary(core, "week" if args.week else "day", core.clock())
        print(
            json.dumps(got, indent=2, sort_keys=True) if args.json else spend.text(got)
        )
        return 0
    finally:
        core.conn.close()
