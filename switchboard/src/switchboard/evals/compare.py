"""Comparing two eval runs (P3 Task 6, draft §3.6; rulings R14, R20).

`compare_runs(eval_dir, run, against)` reads two finished runs and says
whether `run` (A, the candidate) is better or worse than `against` (B, the
baseline).

- **Pairing.** Delivery rows are grouped by task. A task pairs when both runs
  have it, its task digests are equal and both have at least one counted
  attempt. Every other task is dropped, with its reason in `dropped`: `infra`
  (R14: an infra attempt is the platform's fault, not the agent's, so it is
  neither a pass nor a fail), `contaminated` (the attempt read what it must
  not have), `not run`, `task changed` (the digests differ) or `not in the
  run`. Several attempts of a task (`--repeat`) pass the task when more than
  half of the counted ones pass.
- **Flips.** `gains` (+a): tasks A passes and B does not. `losses` (minus b): tasks
  B passes and A does not. The sign test is the exact two-sided binomial on
  gains + losses at p = 0.5.
- **Label.** `insufficient evidence` under 10 paired tasks or when more than
  20% of the tasks present in both runs (digest equal) are infra. Otherwise
  `better` / `worse` when the sign test gives p < 0.05 and the flips lean that
  way, else `no clear change`. `better` also requires the pass rate not to
  have dropped, so a cheaper run that passes less is never better; that case
  gets a `cost_note`.
- **Noise floor.** The latest pair of finished runs that share the baseline's
  comparison key, set digest and split (an A/A pair: nothing changed between
  them) and are not the pair being compared: how many tasks flipped by chance.
- **Budgets.** `--max-usd` enters the comparison key only through the
  clamped `task_budget` (Task 5); `budget_differs` says when A and B were
  measured under different task budgets.

Ways a comparison could lie, written down before the code: see
`tests/e2e/test_p3_eval_compare.py`.
"""

import statistics
from dataclasses import dataclass, field
from math import comb
from pathlib import Path
from typing import Any

from switchboard.evals import fingerprint, ledger

BETTER = "better"
WORSE = "worse"
NO_CHANGE = "no clear change"
INSUFFICIENT = "insufficient evidence"
MINUS = "\u2212"
MIN_PAIRED = 10
MAX_INFRA_SHARE = 0.2
ALPHA = 0.05
METRICS = ("cycles_used", "agent_minutes", "cost_usd")


class CompareError(ValueError):
    """A run that cannot be read or compared (one line for the CLI)."""


@dataclass
class Run:
    run_id: str
    run: dict[str, Any]
    rows: list[dict[str, Any]]

    @property
    def fingerprint(self) -> dict[str, Any]:
        return self.run["fingerprint"]


def load_run(eval_dir: Path, run_id: str) -> Run:
    d = ledger.run_dir(eval_dir, run_id)
    try:
        run = ledger.read_json(d / ledger.RUN_JSON)
        rows = ledger.read_jsonl(d / ledger.RESULTS)
    except FileNotFoundError:
        raise CompareError(f"no eval run {run_id}") from None
    except ledger.FormatError as exc:
        raise CompareError(str(exc)) from None
    except ValueError as exc:
        raise CompareError(f"eval run {run_id} cannot be read: {exc}") from None
    return Run(run_id, run, rows)


def finished_runs(eval_dir: Path) -> list[str]:
    """Finished run ids in the ledger's order, each once."""
    seen: list[str] = []
    for row in ledger.ledger_rows(eval_dir):
        rid = row.get("run_id")
        if row.get("event") == "finished" and rid not in seen:
            seen.append(rid)
    return seen


def run_kind(run_json: dict[str, Any]) -> str:
    """The run's kind: `options.kind`, `delivery` for runs that predate it."""
    return (run_json.get("options") or {}).get("kind") or "delivery"


def delivery_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [r for r in rows if r.get("kind", "delivery") == "delivery"]


@dataclass
class TaskResult:
    """One run's attempts at one task."""

    task_id: str
    digest: str | None
    status: str  # counted | infra | contaminated | not run
    passed: bool
    attempts: int
    passes: int
    values: dict[str, float]


def _task_results(rows: list[dict[str, Any]]) -> dict[str, TaskResult]:
    by_task: dict[str, list[dict[str, Any]]] = {}
    for r in delivery_rows(rows):
        by_task.setdefault(r["task_id"], []).append(r)
    out = {}
    for tid, rs in by_task.items():
        counted = [r for r in rs if r.get("counted")]
        if counted:
            status = "counted"
        elif any(r.get("outcome") == "infra" for r in rs):
            status = "infra"
        elif any(r.get("contaminated") for r in rs):
            status = "contaminated"
        else:
            status = "not run"
        passes = sum(1 for r in counted if r.get("outcome") == "passed")
        values = {
            m: statistics.median(float(r.get(m) or 0.0) for r in counted)
            for m in METRICS
        } if counted else {}  # fmt: skip
        out[tid] = TaskResult(
            tid, rs[0].get("task_digest"), status, passes * 2 > len(counted),
            len(counted), passes, values,
        )  # fmt: skip
    return out


def sign_test(gains: int, losses: int) -> float:
    """Exact two-sided binomial p-value at 0.5 over the flipped tasks."""
    n = gains + losses
    if n == 0:
        return 1.0
    tail = sum(comb(n, i) for i in range(min(gains, losses) + 1)) / 2**n
    return min(1.0, 2 * tail)


@dataclass
class PairedTask:
    task_id: str
    a: TaskResult
    b: TaskResult

    @property
    def flip(self) -> int:
        return int(self.a.passed) - int(self.b.passed)


@dataclass
class Comparison:
    a: str
    b: str
    pairs: list[PairedTask]
    dropped: dict[str, str]
    infra: int
    gains: int
    losses: int
    p_value: float
    pass_a: int
    pass_b: int
    label: str
    why: str
    median_delta: dict[str, float]
    total_cost: tuple[float, float]
    cost_note: str | None
    changed_parts: list[str]
    budget_differs: bool
    noise: dict[str, Any] | None = None
    scorer_notes: list[dict[str, Any]] = field(default_factory=list)

    @property
    def paired(self) -> int:
        return len(self.pairs)

    @property
    def summary(self) -> str:
        return (
            f"{self.label}: pass {self.pass_a}/{self.paired} against "
            f"{self.pass_b}/{self.paired}, flips +{self.gains}/{MINUS}{self.losses} "
            f"(sign test p={self.p_value:.3f}), {self.paired} paired tasks"
            + (f", {self.why}" if self.why else "")
        )


def _changed(a: Run, b: Run) -> list[str]:
    """Top-level key parts that differ; a dict part names its sub-keys."""
    ka, kb = (
        fingerprint.comparison_key(a.fingerprint),
        fingerprint.comparison_key(b.fingerprint),
    )
    out = []
    for part in fingerprint.changed_parts(a.fingerprint, b.fingerprint):
        va, vb = ka.get(part), kb.get(part)
        if isinstance(va, dict) and isinstance(vb, dict):
            subs = sorted(k for k in set(va) | set(vb) if va.get(k) != vb.get(k))
            if subs and part in ("prompts_digest", "runtimes", "set"):
                part = f"{part} ({', '.join(subs)})"
        out.append(part)
    return out


def _label(c: Comparison, infra_share: float) -> tuple[str, str]:
    if c.paired < MIN_PAIRED:
        return INSUFFICIENT, f"under {MIN_PAIRED} paired tasks"
    if infra_share > MAX_INFRA_SHARE:
        return INSUFFICIENT, f"{c.infra} tasks hit infra errors ({infra_share:.0%})"
    if c.p_value < ALPHA and c.gains > c.losses and c.pass_a >= c.pass_b:
        return BETTER, ""
    if c.p_value < ALPHA and c.losses > c.gains:
        return WORSE, ""
    return NO_CHANGE, ""


def _pair(a: Run, b: Run) -> Comparison:
    ra, rb = _task_results(a.rows), _task_results(b.rows)
    pairs: list[PairedTask] = []
    dropped: dict[str, str] = {}
    infra = candidates = 0
    for tid in sorted(set(ra) | set(rb)):
        x, y = ra.get(tid), rb.get(tid)
        if x is None or y is None:
            dropped[tid] = "not in the run" if x is None else "not in the baseline"
            continue
        if x.digest != y.digest:
            dropped[tid] = "task changed"
            continue
        candidates += 1
        bad = [s for s in (x.status, y.status) if s != "counted"]
        if bad:
            reason = next((s for s in ("infra", "contaminated") if s in bad), "not run")
            dropped[tid] = reason
            infra += reason == "infra"
            continue
        pairs.append(PairedTask(tid, x, y))
    gains = sum(1 for p in pairs if p.flip > 0)
    losses = sum(1 for p in pairs if p.flip < 0)
    pass_a = sum(1 for p in pairs if p.a.passed)
    pass_b = sum(1 for p in pairs if p.b.passed)
    median = {
        m: round(statistics.median(p.a.values[m] - p.b.values[m] for p in pairs), 4)
        if pairs else 0.0
        for m in METRICS
    }  # fmt: skip
    cost = (
        round(sum(p.a.values["cost_usd"] for p in pairs), 4),
        round(sum(p.b.values["cost_usd"] for p in pairs), 4),
    )
    note = None
    if pairs and cost[0] < cost[1] and pass_a < pass_b:
        note = (
            f"cheaper (${cost[0]:.2f} against ${cost[1]:.2f}) but the pass rate "
            "dropped; lower cost does not make a run better"
        )
    fa, fb = a.fingerprint, b.fingerprint
    c = Comparison(
        a=a.run_id, b=b.run_id, pairs=pairs, dropped=dropped, infra=infra,
        gains=gains, losses=losses, p_value=sign_test(gains, losses),
        pass_a=pass_a, pass_b=pass_b, label=NO_CHANGE, why="", median_delta=median,
        total_cost=cost, cost_note=note, changed_parts=_changed(a, b),
        budget_differs=(
            fa.get("task_budget") != fb.get("task_budget")
            or fa.get("task_budget_overrides") != fb.get("task_budget_overrides")
        ),
    )  # fmt: skip
    c.label, c.why = _label(c, infra / candidates if candidates else 0.0)
    return c


def scorer_notes(*runs: Run) -> list[dict[str, Any]]:
    """Attempts whose scoring touched the scorer's files: candidate files
    reset to `start_sha` (R13) and pytest/tox config the candidate changed
    (kept, since it may be needed, but it can steer the acceptance run)."""
    out = []
    for run in runs:
        for r in delivery_rows(run.rows):
            sc = r.get("score") or {}
            reset = list(sc.get("scorer_files_reset") or [])
            changed = list(sc.get("scorer_config_changed") or [])
            if reset or changed:
                out.append(
                    {"run": run.run_id, "attempt": r.get("attempt_id"),
                     "reset": reset, "config_changed": changed}
                )  # fmt: skip
    return out


def noise_floor(eval_dir: Path, a: Run, b: Run) -> dict[str, Any] | None:
    """The latest A/A pair on the baseline's key, set digest and split that
    is not the pair being compared: its flips and paired tasks."""
    key = fingerprint.comparison_key(b.fingerprint)
    split = b.run["options"].get("split")
    kind = run_kind(b.run)
    same: list[Run] = []
    for rid in finished_runs(eval_dir):
        try:
            other = load_run(eval_dir, rid)
        except CompareError:
            continue
        if (
            fingerprint.comparison_key(other.fingerprint) == key
            and other.run["options"].get("split") == split
            and run_kind(other.run) == kind
        ):
            same.append(other)
    if len(same) < 2:
        return None
    first, second = same[-2], same[-1]
    if {first.run_id, second.run_id} == {a.run_id, b.run_id}:
        return None
    c = _pair(second, first)
    return {"runs": [first.run_id, second.run_id], "flips": c.gains + c.losses,
            "paired": c.paired}  # fmt: skip


def compare_runs(eval_dir: Path, run_id: str, against: str) -> Comparison:
    a, b = load_run(eval_dir, run_id), load_run(eval_dir, against)
    c = _pair(a, b)
    c.noise = noise_floor(eval_dir, a, b)
    c.scorer_notes = scorer_notes(a, b)
    return c


def default_against(eval_dir: Path, run: Run) -> str | None:
    """The last finished run EARLIER than `run` on the same kind, split and
    set."""
    order = finished_runs(eval_dir)
    if run.run_id in order:
        order = order[: order.index(run.run_id)]
    for rid in reversed(order):
        try:
            other = load_run(eval_dir, rid)
        except CompareError:
            continue
        if (
            run_kind(other.run) == run_kind(run.run)
            and other.run["options"].get("split") == run.run["options"].get("split")
            and other.fingerprint["set"]["name"] == run.fingerprint["set"]["name"]
        ):
            return rid
    return None
