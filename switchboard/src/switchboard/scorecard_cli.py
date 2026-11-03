"""054 Task 1: `switchboard scorecard [--day YYYY-MM-DD] [--json]` prints one
UTC day's scorecard (spec 2026-11-03-054 §1), from Core's rows only. With
`--json`: the scorecard's fields and the metrics crew would be sent.
Read-only; opens Core like `switchboard gate`."""

import argparse
import json
import sys
from dataclasses import asdict
from datetime import date

from switchboard.config import Config, add_config_argument


def add_parsers(sub: argparse._SubParsersAction) -> None:
    top = sub.add_parser("scorecard", help="the 054 scorecard of one UTC day")
    top.add_argument("--day", help="YYYY-MM-DD, UTC (default: today)")
    top.add_argument("--json", action="store_true")
    add_config_argument(top)


def run(args: argparse.Namespace, config: Config) -> int:
    from switchboard.core import scorecard
    from switchboard.grants_cli import _core, _refuse

    day = None
    if args.day:
        try:
            day = date.fromisoformat(args.day)
        except ValueError:
            print(f"error: --day must be YYYY-MM-DD, not {args.day!r}", file=sys.stderr)
            return 2
    core = _core(config)
    if isinstance(core, str):
        return _refuse(core)
    try:
        card = scorecard.compute(core, day)
        if args.json:
            doc = asdict(card) | {"metrics": scorecard.metrics(card)}
            print(json.dumps(doc, indent=2, sort_keys=True))
        else:
            print(scorecard.text(card))
        return 0
    finally:
        core.conn.close()
