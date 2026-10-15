"""`switchboard eval report | list | cite` (P3 Task 6, draft §3.6, §3.8)."""

import argparse
import sys
from pathlib import Path

from switchboard.evals import compare, ledger, report

# P3 Task 7: registers the review section with report.register_section
from switchboard.evals.review import replay as _review  # noqa: F401

# end P3 Task 7


def _refuse(text: str) -> int:
    print(f"error: {' '.join(text.split())}", file=sys.stderr)
    return 2


def _resolve(eval_dir: Path, run: compare.Run, against: str) -> str | None:
    if against == "last":
        return compare.default_against(eval_dir, run)
    return against


def _context(eval_dir: Path, run_id: str, against: str) -> report.Context:
    run = compare.load_run(eval_dir, run_id)
    base_id = _resolve(eval_dir, run, against)
    if base_id is None:
        return report.Context(run=run.run, rows=run.rows, comparison=None)
    base = compare.load_run(eval_dir, base_id)
    return report.Context(
        run=run.run,
        rows=run.rows,
        comparison=compare.compare_runs(eval_dir, run_id, base_id),
        against=base.run,
    )


def _report(args: argparse.Namespace, eval_dir: Path) -> int:
    try:
        ctx = _context(eval_dir, args.run, args.against)
    except compare.CompareError as exc:
        return _refuse(str(exc))
    text = report.render(ctx)
    (ledger.run_dir(eval_dir, args.run) / ledger.REPORT).write_text(text)
    sys.stdout.write(text)
    return 0


def _list(eval_dir: Path, kind: str = "delivery") -> int:
    print(f"{'run':<24} {'split':<9} {'passed':>9} {'spent':>8}  code")
    for rid in compare.finished_runs(eval_dir):
        try:
            r = compare.load_run(eval_dir, rid)
        except compare.CompareError as exc:
            print(f"{rid:<24} unreadable: {exc}")
            continue
        if compare.run_kind(r.run) != kind:
            continue
        rows = compare.delivery_rows(r.rows)
        counted = [x for x in rows if x.get("counted")]
        passed = sum(1 for x in counted if x.get("outcome") == "passed")
        spent = sum(float(x.get("cost_usd") or 0.0) for x in r.rows)
        co = r.fingerprint.get("checkout") or {}
        sha = (co.get("git_sha") or "-")[:10] + ("*" if co.get("dirty") else "")
        print(
            f"{rid:<24} {r.run['options'].get('split', '-'):<9} "
            f"{f'{passed}/{len(counted)}':>9} {f'${spent:.2f}':>8}  {sha}"
        )
    return 0


def _cite(args: argparse.Namespace, eval_dir: Path) -> int:
    try:
        ctx = _context(eval_dir, args.run, args.against)
    except compare.CompareError as exc:
        return _refuse(str(exc))
    fp = ctx.run["fingerprint"]
    co = fp.get("checkout") or {}
    sha = co.get("git_sha") or "no git checkout"
    if co.get("dirty"):
        sha += " (dirty: the checkout had uncommitted changes)"
    c = ctx.comparison
    print("Eval delta")
    print(f"- run: {args.run}")
    print(f"- against: {c.b if c else 'none (no earlier run)'}")
    print(f"- code SHA: {sha}")
    print(f"- prompt digest: {fp['prompts_digest']['files']}")
    print(f"- set digest: {fp['set']['digest']}")
    print(f"- result: {c.summary if c else 'no comparison'}")
    return 0


def run(args: argparse.Namespace, eval_dir: Path) -> int:
    if args.eval_command == "report":
        return _report(args, eval_dir)
    if args.eval_command == "list":
        return _list(eval_dir, getattr(args, "kind", None) or "delivery")
    return _cite(args, eval_dir)
