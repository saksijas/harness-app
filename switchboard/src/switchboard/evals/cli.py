"""`switchboard eval check [--set PATH]` (P3 Task 1)."""

import argparse
import sys
from pathlib import Path

from switchboard.config import Config, add_config_argument
from switchboard.evals import freeze, taskset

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
    for p in cmds.choices.values():
        add_config_argument(p)


def run(args: argparse.Namespace, config: Config) -> int:
    if args.eval_command == "check":
        return _check(args, config)
    if args.eval_command in ("freeze", "refreeze"):
        return _refreeze(args, config)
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
