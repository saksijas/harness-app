"""`switchboard eval check [--set PATH]` (P3 Task 1)."""

import argparse
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any  # 031 Task 12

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
    # P3 Task 2: harvest candidates from merged PRs; accept them into the set
    hv = cmds.add_parser("harvest", help="make candidate tasks from merged PRs")
    hv.add_argument("--repo", required=True, help="the repo alias")
    hv.add_argument("--since", default="180d", help="merged within (default 180d)")
    hv.add_argument("--limit", type=int, default=60, help="PRs listed (default 60)")
    hv.add_argument(
        "--kinds", default="delivery,review", help="delivery,review (default both)"
    )
    hv.add_argument(
        "--set", dest="set_path", type=Path, default=DEFAULT_SET,
        help="the set directory (default: ./evals)",
    )  # fmt: skip
    ac = cmds.add_parser("accept", help="move harvested candidates into the set")
    ac.add_argument("ids", nargs="+", help="candidate ids")
    ac.add_argument(
        "--set", dest="set_path", type=Path, default=DEFAULT_SET,
        help="the set directory (default: ./evals)",
    )  # fmt: skip
    # end P3 Task 2
    # P3 Task 5: eval run (spends agent quota: needs --yes)
    rn = cmds.add_parser("run", help="run the set's delivery tasks (spends quota)")
    rn.add_argument(
        "--set", dest="set_path", type=Path, default=DEFAULT_SET,
        help="the set directory (default: ./evals)",
    )  # fmt: skip
    rn.add_argument("--split", choices=["dev", "held_out", "all"], default="dev")
    rn.add_argument("--tasks", nargs="+", help="only these task ids")
    rn.add_argument("--repeat", type=int, default=1, help="attempts per task")
    rn.add_argument("--parallel", type=int, default=1)
    rn.add_argument(
        "--max-usd", dest="max_usd", type=float, default=20.0,
        help="stop starting attempts once this much is spent (default 20.00)",
    )  # fmt: skip
    rn.add_argument(
        "--exclusive", action="store_true",
        help="refuse while the live daemon has active runs",
    )  # fmt: skip
    rn.add_argument("--yes", action="store_true", help="spend the quota")
    rn.add_argument("--resume", metavar="RUN", help="finish a run that stopped")
    # end P3 Task 5
    # P3 Task 7 (031 Task 14: review evals were retired with Deliver)
    rn.add_argument(
        "--kind", choices=["delivery", "review"], default="delivery",
        help="which tasks to run: delivery (review evals were retired with "
        "Deliver, 031 Task 14)",
    )  # fmt: skip
    # end P3 Task 7
    # P3 Task 6: eval report | list | cite
    rp = cmds.add_parser("report", help="compare a run with an earlier one")
    rp.add_argument("run")
    rp.add_argument(
        "--against", metavar="RUN|last", default="last",
        help="the baseline run (default: the last finished run on the same split)",
    )  # fmt: skip
    ls = cmds.add_parser("list", help="the finished eval runs of one kind")
    ls.add_argument("--kind", choices=("delivery", "review"), default="delivery")
    ct = cmds.add_parser("cite", help="print the Eval delta block for a PR")
    ct.add_argument("run")
    ct.add_argument("--against", metavar="RUN|last", default="last")
    # end P3 Task 6
    # 031 Task 12: B's runs, and the gate B must pass against Deliver
    # 031 Task 14: b is the only workflow (Deliver was replaced by it)
    rn.add_argument(
        "--workflow", choices=["b"], default=None,
        help="b (the default): composed tasks, the orchestrator driving; "
        "Deliver was replaced by them (031 Task 14)",
    )  # fmt: skip
    gt = cmds.add_parser(
        "gate", help="whether a --workflow b run passes against a Deliver run"
    )
    gt.add_argument("run", metavar="B_RUN")
    gt.add_argument("--against", metavar="DELIVER_RUN", required=True)
    # end 031 Task 12
    for p in cmds.choices.values():
        add_config_argument(p)


def run(args: argparse.Namespace, config: Config) -> int:
    if args.eval_command == "check":
        return _check(args, config)
    if args.eval_command in ("freeze", "refreeze"):
        return _refreeze(args, config)
    if args.eval_command == "outcomes":  # P3 Task 8
        return _outcomes(args, config)
    # P3 Task 2
    if args.eval_command == "harvest":
        return _harvest(args, config)
    if args.eval_command == "accept":
        return _accept(args)
    # end P3 Task 2
    if args.eval_command == "run":  # P3 Task 5
        return _run(args, config)
    if args.eval_command == "gate":  # 031 Task 12
        return gate_main(eval_dir(config), args.run, args.against)
    if args.eval_command in ("report", "list", "cite"):  # P3 Task 6
        from switchboard.evals import compare_cli

        return compare_cli.run(args, eval_dir(config))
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
    # a typo in `answers` fails here, not in the middle of a run
    from switchboard.evals.answers import AnswerPolicy

    for t in es.tasks:
        try:
            AnswerPolicy(t.spec.answers)
        except ValueError as exc:
            problems.append(taskset.Problem(t.id, "answers", str(exc)))
        if t.spec.personas is not None:
            # chosen: reject, not honour (no run path reads it)
            problems.append(
                taskset.Problem(
                    t.id, "personas",
                    "personas is not supported: every eval uses the seeded persona set",
                )
            )  # fmt: skip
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
# P3 Task 2
def _harvest(args: argparse.Namespace, config: Config) -> int:
    from switchboard.evals import harvest

    try:
        since = harvest.parse_since(args.since)
        kinds = tuple(k.strip() for k in args.kinds.split(",") if k.strip())
        if not kinds or any(k not in harvest.KINDS for k in kinds):
            raise ValueError("--kinds is a comma list of delivery, review")
        if not 1 <= args.limit <= 1000:
            raise ValueError("--limit must be 1..1000")
        report = harvest.run_harvest(
            config, args.repo, set_path=args.set_path, eval_dir=eval_dir(config),
            since=since, limit=args.limit, kinds=kinds,
        )  # fmt: skip
    except (ValueError, harvest.HarvestError) as exc:
        return _refuse(str(exc))
    rejected = len(report.rows) - len(report.kept)
    print(f"harvest: {len(report.kept)} candidates, {rejected} rejected; see "
          f"{report.candidates_dir / harvest.REPORT_MD}")  # fmt: skip
    return 0


def _accept(args: argparse.Namespace) -> int:
    from switchboard.evals import harvest

    try:
        moved = harvest.accept(args.set_path, args.ids)
    except harvest.AcceptError as exc:
        return _refuse(str(exc))
    print(f"accepted: {', '.join(moved)}")
    return 0


# end P3 Task 2


# P3 Task 5
def _run(args: argparse.Namespace, config: Config) -> int:
    from switchboard.evals import runner

    opts = runner.RunOptions(
        set_path=args.set_path, split=args.split, tasks=args.tasks,
        repeat=args.repeat, parallel=args.parallel, max_usd=args.max_usd,
        exclusive=args.exclusive, yes=args.yes, resume=args.resume,
        kind=args.kind,  # P3 Task 7
        workflow=args.workflow,  # 031 Task 12
    )  # fmt: skip
    b = runner.default_boundaries(config)
    try:
        return runner.run_eval(
            config, opts, eval_dir(config), b, sys.stdout, sys.stderr
        )
    except KeyboardInterrupt:
        print(
            "interrupted: finish it with eval run --resume "
            f"{args.resume or '<run id>'} --yes",
            file=sys.stderr,
        )
        return 130


# end P3 Task 5


# 031 Task 12
def gate_main(
    eval_dir: Path, b_run: str, deliver_run: str, out: Any = None, err: Any = None
) -> int:
    """`eval gate`: the three rows and PASS (0) or FAIL (1); 2 when the runs
    cannot be gated."""
    from switchboard.evals import gate

    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    try:
        result = gate.gate_b(eval_dir, b_run, deliver_run)
    except gate.GateError as exc:
        print(f"error: {' '.join(str(exc).split())}", file=err)
        return 2
    for line in gate.render(result):
        print(line, file=out)
    return 0 if result.passed else 1


# end 031 Task 12
