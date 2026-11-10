"""Review-outcome learning Task 3: `switchboard review learn [--week YYYY-Www]
[--json] [--out PATH]` prints the week's review-learning brief (spec
2026-11-04-review-outcome-learning D7) from Core's rows only. `--out` also
writes the Markdown there (e.g. docs/protocol/learning/<week>.md in a
checkout, for the operator to commit). Read-only on Core."""

import argparse
import json
import sys
from pathlib import Path

from switchboard.config import Config, add_config_argument


def add_parsers(sub: argparse._SubParsersAction) -> None:
    top = sub.add_parser("review", help="review-outcome learning")
    inner = top.add_subparsers(dest="review_command", required=True)
    learn = inner.add_parser("learn", help="the week's review-learning brief")
    learn.add_argument("--week", help="YYYY-Www, ISO week, UTC (default: this week)")
    learn.add_argument("--json", action="store_true")
    learn.add_argument("--out", type=Path, help="also write the Markdown here")
    add_config_argument(learn)


def parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="switchboard")
    add_parsers(parser.add_subparsers(dest="command"))
    return parser.parse_args(["review", *argv])


def run(args: argparse.Namespace, config: Config) -> int:
    from switchboard.grants_cli import _core, _refuse
    from switchboard.review_gh import brief

    core = _core(config)
    if isinstance(core, str):
        return _refuse(core)
    try:
        try:
            got = brief.build(core, args.week)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        text = brief.markdown(got)
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text)
        print(json.dumps(got, indent=2, sort_keys=True) if args.json else text)
        return 0
    finally:
        core.conn.close()
