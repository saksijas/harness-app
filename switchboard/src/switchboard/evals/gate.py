"""The gate B must pass before it replaces Deliver (031 Task 12; B-R23,
F24): `switchboard eval gate B_RUN --against DELIVER_RUN`.

Both runs are finished delivery runs of one set (the same set digest, split
and `--repeat`), B's with `--workflow b` and Deliver's without. Attempts
pair by (task id, repeat) when both rows are counted (an infra, contaminated
or not-run attempt is neither a pass nor a fail, R14) and their task digests
match. Over the paired attempts, B passes when:

- its success rate (passed / paired) is at least Deliver's;
- its median cost per attempt is at most Deliver's x COST_BAND (1.10),
  compared at micro-dollar precision, so B at exactly the band passes;
- its mean interrupts per attempt are at most Deliver's.

It refuses (GateError, nothing judged) when the runs do not pair: another
set digest, split or repeat count, a run that has not finished, a run of
the other workflow or kind, fewer than MIN_PAIRED tasks, more than
`compare.MAX_INFRA_SHARE` (20%) of the tasks both runs have ending `infra`
on either side (an attempt the answer policy could not finish is `infra`,
so B's own breakage would otherwise drop out of the pairing), or a paired
row without `interrupts` (a run from before the metric: it is never read
as 0; run that workflow again). Notes under the verdict, which never change
it: a B attempt whose publish the operator's message allowed
(`operator_ask_publishes`, B-R25) skipped the plan approval, so had one
interrupt fewer; a paired attempt whose cost is incomplete.

Known limits, read with the verdict (the render says them): B's cost is its
agents' runs (`usage.budget`, children rolled up); the orchestrator's own
turns are not recorded as any task's spend yet. Deliver's eval runs with
no orchestrator, so its routine questions reach the eval operator and count
as interrupts; B's agents never ask (F11).
"""

import statistics
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from switchboard.evals import compare

COST_BAND = 1.10
MIN_PAIRED = compare.MIN_PAIRED  # 10
PRECISION = 6  # dollars, as the rows' cost_usd


LIMITS = (
    "B's cost is its agents' runs; the orchestrator's own turns are not counted yet"
)


class GateError(ValueError):
    """The runs cannot be gated (one line for the CLI)."""


@dataclass(frozen=True)
class GateResult:
    passed: bool
    success: tuple[float, float]  # (B, Deliver): passed / paired attempts
    median_cost: tuple[float, float]
    interrupts: tuple[float, float]  # mean per paired attempt
    paired_tasks: int
    reasons: list[str]  # why it failed, one per metric
    runs: tuple[str, str] = ("", "")
    attempts: int = 0
    notes: list[str] = field(default_factory=list)


def _workflow(run: compare.Run) -> str:
    return (run.run.get("options") or {}).get("workflow") or "deliver"


def _load(eval_dir: Path, run_id: str, workflow: str) -> compare.Run:
    try:
        run = compare.load_run(eval_dir, run_id)
    except compare.CompareError as exc:
        raise GateError(str(exc)) from None
    if run.run.get("status") != "finished":
        raise GateError(f"eval run {run_id} has not finished; finish it first")
    if compare.run_kind(run.run) != "delivery":
        raise GateError(f"eval run {run_id} is a {compare.run_kind(run.run)} run")
    if (got := _workflow(run)) != workflow:
        raise GateError(
            f"eval run {run_id} ran workflow {got}, not {workflow} "
            "(B_RUN is an `eval run --workflow b`, --against a Deliver run)"
        )
    return run


def _same(b: compare.Run, d: compare.Run) -> None:
    fb, fd = b.fingerprint.get("set") or {}, d.fingerprint.get("set") or {}
    if fb.get("digest") != fd.get("digest"):
        raise GateError(
            f"the runs measured another set (digest {fb.get('digest')} against "
            f"{fd.get('digest')})"
        )
    ob, od = b.run.get("options") or {}, d.run.get("options") or {}
    for key, what in (("split", "split"), ("repeat", "repeat count")):
        if ob.get(key) != od.get(key):
            raise GateError(
                f"the runs differ in {what} ({ob.get(key)} against {od.get(key)})"
            )


def _attempts(run: compare.Run) -> dict[tuple[str, int], dict[str, Any]]:
    return {
        (r["task_id"], int(r.get("repeat") or 1)): r
        for r in compare.delivery_rows(run.rows)
        if r.get("counted")
    }


def _infra_share(b: compare.Run, d: compare.Run) -> None:
    """GateError when more than MAX_INFRA_SHARE of the tasks both runs
    have (equal digests) ended `infra` in either run (compare's rule)."""
    rb, rd = compare._task_results(b.rows), compare._task_results(d.rows)
    both = [t for t in rb.keys() & rd.keys() if rb[t].digest == rd[t].digest]
    for run, res in ((b, rb), (d, rd)):
        infra = sum(1 for t in both if res[t].status == "infra")
        if both and infra / len(both) > compare.MAX_INFRA_SHARE:
            raise GateError(
                f"eval run {run.run_id}: {infra} of {len(both)} tasks ended infra "
                f"(more than {compare.MAX_INFRA_SHARE:.0%}); fix the cause and "
                "run it again"
            )


def gate_b(eval_dir: Path, b_run: str, deliver_run: str) -> GateResult:
    """B-R23's gate (see the module docstring). GateError when the runs
    cannot be gated."""
    b = _load(eval_dir, b_run, "b")
    d = _load(eval_dir, deliver_run, "deliver")
    _same(b, d)
    ab, ad = _attempts(b), _attempts(d)
    keys = sorted(
        k for k in ab.keys() & ad.keys()
        if ab[k].get("task_digest") == ad[k].get("task_digest")
    )  # fmt: skip
    tasks = {t for t, _ in keys}
    if len(tasks) < MIN_PAIRED:
        raise GateError(
            f"{len(tasks)} paired tasks: the gate needs at least {MIN_PAIRED} "
            "paired tasks (counted attempts of the same task and repeat in both)"
        )
    _infra_share(b, d)
    for run, rows in ((b, ab), (d, ad)):
        old = [k for k in keys if "interrupts" not in rows[k]]
        if old:
            t, n = old[0]
            raise GateError(
                f"eval run {run.run_id} has no interrupts metric ({t}.{n} and "
                f"{len(old) - 1} more): it predates it; run it again"
            )

    def rate(rows: dict) -> float:
        return round(
            sum(rows[k].get("outcome") == "passed" for k in keys) / len(keys), 4
        )

    def median(rows: dict) -> float:
        return round(
            statistics.median(float(rows[k].get("cost_usd") or 0.0) for k in keys),
            PRECISION,
        )

    def mean(rows: dict) -> float:
        return round(statistics.fmean(int(rows[k]["interrupts"]) for k in keys), 4)

    success = (rate(ab), rate(ad))
    cost = (median(ab), median(ad))
    inter = (mean(ab), mean(ad))
    reasons = []
    if success[0] < success[1]:
        reasons.append(
            f"success rate {success[0]:.2f} is below Deliver's {success[1]:.2f}"
        )
    band = round(cost[1] * COST_BAND, PRECISION)
    if cost[0] > band:
        reasons.append(
            f"median cost ${cost[0]:.2f} is above Deliver's ${cost[1]:.2f} x "
            f"{COST_BAND:.2f} = ${band:.2f}"
        )
    if inter[0] > inter[1]:
        reasons.append(
            f"interrupts {inter[0]:.2f} per attempt are above Deliver's {inter[1]:.2f}"
        )
    asked = sorted(
        f"{t}.{n}" for t, n in keys
        if int(ab[(t, n)].get("operator_ask_publishes") or 0)
    )  # fmt: skip
    notes = []
    partial = sorted(
        f"{t}.{n}" for t, n in keys
        if ab[(t, n)].get("cost_complete") is False
        or ad[(t, n)].get("cost_complete") is False
    )  # fmt: skip
    if partial:
        notes.append(
            f"{len(partial)} paired attempts have an incomplete cost "
            f"({', '.join(partial)})"
        )
    if asked:
        notes.append(
            f"{len(asked)} B attempts published on the operator's message, "
            f"skipping the plan approval ({', '.join(asked)}); the verdict "
            "does not change"
        )
    return GateResult(
        passed=not reasons, success=success, median_cost=cost, interrupts=inter,
        paired_tasks=len(tasks), reasons=reasons, runs=(b_run, deliver_run),
        attempts=len(keys), notes=notes,
    )  # fmt: skip


def render(result: GateResult) -> list[str]:
    """The CLI's lines: the pairing, the three rows, the notes, PASS or
    FAIL."""
    b, d = result.runs
    s, c, i = result.success, result.median_cost, result.interrupts

    def ok(good: bool) -> str:
        return "ok" if good else "FAIL"

    band = round(c[1] * COST_BAND, PRECISION)
    return [
        f"gate: B {b} against Deliver {d}, {result.paired_tasks} paired tasks "
        f"({result.attempts} attempts)",
        f"success rate  B {s[0]:.2f}  Deliver {s[1]:.2f}  "
        f"(B >= Deliver)  {ok(s[0] >= s[1])}",
        f"median cost   B ${c[0]:.2f}  Deliver ${c[1]:.2f}  "
        f"(B <= Deliver x {COST_BAND:.2f} = ${band:.2f})  {ok(c[0] <= band)}",
        f"interrupts    B {i[0]:.2f}  Deliver {i[1]:.2f}  "
        f"(B <= Deliver, per attempt)  {ok(i[0] <= i[1])}",
        *(f"note: {n}" for n in result.notes),
        f"note: {LIMITS}",
        "PASS" if result.passed else "FAIL",
    ]
