"""The eval report (`runs/<id>/report.md`; P3 Task 6, draft §3.6), laid out
like `ledger.md`: a header, then sections.

A section is a function `Context -> list[str]` (lines). `SECTIONS` holds the
delivery ones; another kind of eval adds its own with `register_section`
(Task 7's review section) and never touches this file. A section returns `[]`
when it has nothing to say.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from switchboard.evals.compare import MINUS, Comparison, delivery_rows


@dataclass
class Context:
    run: dict[str, Any]
    rows: list[dict[str, Any]]
    comparison: Comparison | None
    against: dict[str, Any] | None = None


Section = Callable[[Context], list[str]]
SECTIONS: list[Section] = []


def register_section(fn: Section) -> Section:
    """Add a section after the existing ones (once per function)."""
    if fn not in SECTIONS:
        SECTIONS.append(fn)
    return fn


def _sha(fp: dict[str, Any]) -> str:
    co = fp.get("checkout") or {}
    sha = co.get("git_sha") or "no git checkout"
    return f"{sha} (dirty)" if co.get("dirty") else sha


def _header(ctx: Context) -> list[str]:
    run, fp = ctx.run, ctx.run["fingerprint"]
    rows = delivery_rows(ctx.rows)
    counted = [r for r in rows if r.get("counted")]
    passed = sum(1 for r in counted if r.get("outcome") == "passed")
    title = f"# Eval report {run['run_id']}"
    if ctx.comparison:
        title += f" against {ctx.comparison.b}"
    spent = sum(float(r.get("cost_usd") or 0.0) for r in ctx.rows)
    crashed = sum(  # P3 Task 7 (R24)
        float(c.get("spend_usd") or 0.0) for c in run.get("crashed") or []
    )
    cal = float(run.get("review_calibration_spent_usd") or 0.0)
    lines = [
        title,
        "",
        f"- Set: {fp['set']['name']} v{fp['set']['version']} ({fp['set']['digest']})",
        f"- Split: {run['options'].get('split')}",
        f"- Code: {_sha(fp)}",
        f"- Prompts: {fp['prompts_digest']['files']}",
        f"- Passed: {passed}/{len(counted)} counted delivery attempts"
        f" ({len(rows)} in all)",
        f"- Spent: ${spent:.2f} of --max-usd {run['options'].get('max_usd', 0):.2f}"
        # P3 Task 7 (ruling R24): crashed attempts' spend is never hidden
        + (f" (and ${crashed:.2f} in crashed attempts)" if crashed else "")
        + (f" (and ${cal:.2f} in review judge calibration)" if cal else ""),
        # end P3 Task 7
    ]
    return lines


def _verdict(ctx: Context) -> list[str]:
    c = ctx.comparison
    if c is None:
        return ["", "No earlier run on this split to compare with."]
    lines = ["", f"## Verdict: {c.label}", "", c.summary]
    if c.cost_note:
        lines += ["", f"- Note: {c.cost_note}"]
    lines += [
        "",
        f"- Flips: +{c.gains}/{MINUS}{c.losses} (sign test p={c.p_value:.3f})",
        f"- Pass rate: {c.pass_a}/{c.paired} against {c.pass_b}/{c.paired}",
        f"- Median delta per task: cycles {c.median_delta['cycles_used']:+g}, "
        f"agent minutes {c.median_delta['agent_minutes']:+g}, "
        f"cost ${c.median_delta['cost_usd']:+.2f}",
        f"- Total cost of the paired tasks: ${c.total_cost[0]:.2f} against "
        f"${c.total_cost[1]:.2f}",
        "- Changed fingerprint parts: "
        + (", ".join(c.changed_parts) if c.changed_parts else "none (an A/A pair)"),
        f"- Code: {_sha(ctx.run['fingerprint'])} against "
        f"{_sha((ctx.against or {}).get('fingerprint') or {})}",
    ]
    if c.budget_differs:
        lines.append(
            "- Task budgets differ between the runs. `--max-usd` enters the "
            "comparison only through the clamped task_budget, so a run with a "
            "lower `--max-usd` than a task's cap was measured under a smaller "
            "budget."
        )
    if c.noise:
        n = c.noise
        lines.append(
            f"- Noise floor: {n['flips']} of {n['paired']} paired tasks flipped "
            f"between the A/A runs {n['runs'][0]} and {n['runs'][1]}"
        )
    else:
        lines.append("- Noise floor: no A/A pair for this set yet")
    return lines


def _tasks(ctx: Context) -> list[str]:
    c = ctx.comparison
    if c is None:
        rows = delivery_rows(ctx.rows)
        if not rows:
            return []
        lines = ["", "## Attempts", "",
                 "| Attempt | Outcome | Counted | Cycles | Agent min | Cost |",
                 "|---|---|---|---|---|---|"]  # fmt: skip
        for r in rows:
            lines.append(
                f"| {r['attempt_id']} | {r['outcome']} | "
                f"{'yes' if r.get('counted') else 'no'} | {r.get('cycles_used', '')}"
                f" | {r.get('agent_minutes', '')} | "
                f"{float(r.get('cost_usd') or 0):.2f} |"
            )
        return lines
    lines = [
        "", "## Tasks", "",
        "| Task | This run | Baseline | Cycles | Agent min | Cost |",
        "|---|---|---|---|---|---|",
    ]  # fmt: skip
    for p in c.pairs:
        flip = {1: " (+)", -1: f" ({MINUS})", 0: ""}[p.flip]

        def cell(m: str, fmt: str, p=p) -> str:
            return f"{p.a.values[m]:{fmt}} / {p.b.values[m]:{fmt}} ({p.a.values[m] - p.b.values[m]:+{fmt}})"  # noqa: E501

        lines.append(
            f"| {p.task_id} | {'passed' if p.a.passed else 'failed'}{flip} | "
            f"{'passed' if p.b.passed else 'failed'} | {cell('cycles_used', 'g')} | "
            f"{cell('agent_minutes', '.1f')} | {cell('cost_usd', '.2f')} |"
        )
    if c.dropped:
        lines += ["", "Dropped from the pairs (not counted as failures):", ""]
        lines += [f"- {t}: {why}" for t, why in sorted(c.dropped.items())]
    return lines


def _scorer(ctx: Context) -> list[str]:
    c = ctx.comparison
    if c is not None:
        notes = c.scorer_notes
    else:
        from switchboard.evals.compare import Run, scorer_notes

        notes = scorer_notes(Run(ctx.run["run_id"], ctx.run, ctx.rows))
    if not notes:
        return []
    lines = [
        "",
        "## Scorer files touched",
        "",
        "A candidate that changed pytest or tox config can steer its own "
        "acceptance run; read these passes with that in mind.",
        "",
    ]
    for n in notes:
        parts = []
        if n["config_changed"]:
            parts.append("config changed (kept): " + ", ".join(n["config_changed"]))
        if n["reset"]:
            parts.append("reset to start_sha: " + ", ".join(n["reset"]))
        lines.append(f"- {n['run']} {n['attempt']}: " + "; ".join(parts))
    return lines


SECTIONS.extend([_header, _verdict, _tasks, _scorer])


def render(ctx: Context) -> str:
    lines: list[str] = []
    for section in SECTIONS:
        lines += section(ctx)
    return "\n".join(lines).rstrip("\n") + "\n"
