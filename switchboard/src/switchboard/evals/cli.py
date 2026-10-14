"""`switchboard eval check [--set PATH]` (P3 Task 1)."""

import argparse
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

from switchboard.config import Config, add_config_argument
from switchboard.evals import freeze, outcomes, taskset

DEFAULT_SET = Path("evals")


def add_parsers(sub: argparse._SubParsersAction) -> None:
    top = sub.add_parser("eval", help="private evals of Switchboard itself")
    cmds = top.add_subparsers(dest="eval_command", required=True)
    chk = cmds.add_parser("check", help="validate an eval task set (spends nothing)")
    chk.add_argument(
        "--set", dest="set_path", type=Path, default=DEFAULT_SET,
        help="the set directory (default: ./evals)",
    )  # fmt: skip
    fz = cmds.add_parser(
        "freeze", help="record the held-out split (after split_frozen_at is set)"
    )
    fz.add_argument("--reason", default="initial freeze")
    fz.add_argument(
        "--set", dest="set_path", type=Path, default=DEFAULT_SET,
        help="the set directory (default: ./evals)",
    )  # fmt: skip
    rf = cmds.add_parser(
        "refreeze", help="accept a deliberate change to the held-out tasks"
    )
    rf.add_argument(
        "--set", dest="set_path", type=Path, default=DEFAULT_SET,
        help="the set directory (default: ./evals)",
    )  # fmt: skip
    rf.add_argument("--reason", required=True, help="why the held-out set changed")
    # P3 Task 8: eval outcomes [--since 30d] [--by prompt]
    oc = cmds.add_parser(
        "outcomes", help="review findings posted, fixed and dismissed per prompt"
    )
    oc.add_argument("--since", default="30d", help="how far back (30d, 12h, 2w)")
    oc.add_argument("--by", choices=["prompt"], default="prompt")
    # end P3 Task 8
    for p in cmds.choices.values():
        add_config_argument(p)


def run(args: argparse.Namespace, config: Config) -> int:
    if args.eval_command == "check":
        return _check(args, config)
    if args.eval_command in ("freeze", "refreeze"):
        return _refreeze(args, config)
    if args.eval_command == "outcomes":  # P3 Task 8
        return _outcomes(args, config)
    return 2


def eval_dir(config: Config) -> Path:
    """`settings.eval_dir`, else <db dir>/evals."""
    return config.settings.eval_dir or config.settings.db_path.parent / "evals"


def _refuse(text: str) -> int:
    print(f"error: {' '.join(text.split())}", file=sys.stderr)
    return 2


def _refreeze(args: argparse.Namespace, config: Config) -> int:
    try:
        es = taskset.load_set(args.set_path)
        act = freeze.freeze if args.eval_command == "freeze" else freeze.refreeze
        entry = act(es, eval_dir(config), args.reason)
    except (taskset.SetError, freeze.FreezeError) as exc:
        return _refuse(str(exc))
    print(f"{args.eval_command}: {entry['old']} -> {entry['new']}")
    return 0


def _check(args: argparse.Namespace, config: Config) -> int:
    try:
        es = taskset.load_set(args.set_path)
    except taskset.SetError as exc:
        print(f"error: {' '.join(str(exc).split())}", file=sys.stderr)
        return 2
    repos = {r.alias: r.path for r in config.repos}
    problems = taskset.check(es, repos)
    problems += freeze.check_freeze(es, eval_dir(config))
    if problems:
        for p in problems:
            print(f"error: {p}", file=sys.stderr)
        return 2
    held = sum(1 for t in es.tasks if t.spec.split == "held_out")
    print(f"ok: {es.spec.name} v{es.spec.version}, {len(es.tasks)} tasks "
          f"({held} held out), digest {es.digest()}")  # fmt: skip
    return 0


# P3 Task 8
class _ReadOnly:
    """The one thing `review_outcomes` needs from Core: `conn`."""

    def __init__(self, db: str) -> None:
        self.conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        self.conn.row_factory = sqlite3.Row


def _outcomes(args: argparse.Namespace, config: Config) -> int:
    try:
        since = datetime.now(UTC) - outcomes.parse_since(args.since)
    except ValueError as exc:
        return _refuse(str(exc))
    db = config.settings.db_path
    if not db.exists():
        return _refuse(f"no state database at {db}")
    core = _ReadOnly(str(db))
    try:
        table = outcomes.by_prompt(outcomes.review_outcomes(core, since=since))
    finally:
        core.conn.close()
    if not table:
        print(f"no review findings in the last {args.since}")
        return 0
    print(f"{'prompt digest':<24} {'posted':>6} {'fixed':>6} "
          f"{'dismissed':>9} {'total':>6}")  # fmt: skip
    for r in table:
        print(f"{r['prompt_digest'][:23]:<24} {r['posted']:>6} {r['fixed']:>6} "
              f"{r['dismissed']:>9} {r['total']:>6}")  # fmt: skip
    return 0
# end P3 Task 8
