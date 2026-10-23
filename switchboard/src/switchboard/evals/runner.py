"""`switchboard eval run`: the delivery tasks of a set, each attempt in its
own headless eval instance, scored and written down (P3 Task 5; draft §3.3,
§3.5, §3.7; rulings R9 and R10).

One attempt (a task, one repeat):
1. a fresh state dir `runs/<id>/instance/<attempt>`: the mirror and clone at
   the task's `start_sha` (`mirror.prepare_repo`, the task's
   `validation.commands` as the repo's validation), and an `EvalInstance`
   with the task's budget (the live budget, then the set's
   `defaults.budget`, then the task's `budget`);
2. the brief admitted (`answers.brief_for`: the brief only, R8); until the
   workflow is terminal, `EvalOperator` answers by the policy;
3. the metrics (draft §3.3, `metrics.py`) read from the eval database's
   rows, never from agent text; R9 contamination (`contamination.py`) from
   the instance's tool-call log (resolved paths) and its run events
   (literal);
4. the instance closed, then `score.score` from the capture (or the clone)
   in the offline sandbox; the row appended to `results.jsonl`.

Attempts run one at a time in this process: `intake.register_source` is
process-global, so two eval instances never share a process. `--parallel N`
is accepted and recorded, and says so. A lock file (`<eval_dir>/run.lock`)
keeps a second `eval run` process out while one runs, so concurrent evals
never lease from one `eval_port_range` at once.

Caps: the per-task budget is the eval daemon's own budget, so a task over
it stops at the cap question, which the policy cancels:
`not_delivered:cap`. At plan time each task's cost cap is clamped to
`--max-usd` (default 20.00), so one attempt alone cannot spend past it.
The clamp is static (the whole `--max-usd`, not what is left of it), so
every attempt runs under the same budget and the fingerprint's budget part
never moves during a run. The cost of that choice, the worst case: an
attempt starts with spend just under `--max-usd` and spends up to its whole
clamped cap, so a run can end at about 2x `--max-usd` (plus what one cap
check lets a turn finish).
`--max-usd` is checked before each attempt against the spend recorded so
far: the rows' `cost_usd` and what crashed attempts' databases recorded
(both from `task_budgets` rows). Once reached, every remaining attempt gets
a `not_run` row and the run ends. A `--resume` of a run already there
(crashed spend counted) refuses, and (R22) finishes it: the remaining
attempts get `not_run` rows and the ledger its `finished` event.

Server mode is refused before anything is printed or written (R5), and so
is an `eval_dir` whose state dirs `state_dir_problem` refuses. An eval
instance that fails to start gives an `infra` row, not a crash.

Contamination (R9), the choice: the eval state dir stays under `eval_dir`
(by default inside the live state dir), and the attempt's **own state dir
is exempted explicitly**, after the forbidden test, on resolved paths (see
`contamination.py`). Anything else under the live state dir (another run's
results, the live db) is still forbidden. A contaminated attempt keeps its
row with `counted: false`.

`--resume RUN` finishes a run that stopped (a crash, a closed laptop): the
attempts with a row are kept; an attempt whose state dir exists without a
row crashed, so its dir is moved aside to `<attempt>.crashed-<n>` (kept,
its recorded spend counted) and the attempt runs again from scratch; an
attempt that crashed twice is recorded `infra` instead of a third try. The
options come from `run.json`; the fingerprint must still match (else it
refuses).

Ways a run could lie or overspend, written down before the code:
1. an attempt starting without `--yes`: the plan is printed and nothing is
   written before the check;
2. spend read from agent text or estimated: only `task_budgets` rows of the
   eval databases;
3. `--resume` writing a second row for an attempt, or reusing a used clone
   (its candidate branches would leak into the rerun): done ids are read
   first; a crashed attempt's dir is moved aside, never reused;
4. a resumed run measured with other code or config than it started with:
   the fingerprint's static parts must match;
5. a contaminated attempt counted;
6. a review task run as a delivery: only `kind: delivery` tasks are run
   (review evals are Task 7's);
7. an attempt that never ends (a question kind the policy has no answer
   for): the policy raises, and the attempt is recorded `infra` with the
   reason instead of hanging;
8. one attempt spending past `--max-usd` (a per-task cap above it): the cap
   is clamped at plan time;
9. a crash loop spending without bound: crashed spend counts, and a second
   crash of one attempt ends it as `infra`.

031 Task 12: `--workflow b` runs each attempt as a composed task (B-R23):
`_compose` admits it (started by the operator, the eval source's brief),
sends the instance's orchestrator one operator message ("Compose task <id>:
<brief>"), then `EvalOperator.tend_composed` answers its questions,
between the orchestrator's turns (`EvalInstance.orchestrator_busy`), until
its workflow ends or the wall clock runs out. A denied CI question ends the
task (`gated`), as Deliver's refused agent-config gate does. Its metrics
are `metrics_composed`'s; its head is the capture's (`ComposeCapture`, the
task branch's captured head), scored like Deliver's; its row carries
`workflow: "b"`. A Deliver attempt and its row are unchanged but for the
`interrupts` metric both carry.
"""

import asyncio
import contextlib
import dataclasses  # 031 Task 12
import fcntl
import json
import os
import secrets
import shlex
import sqlite3
import statistics
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from switchboard.config import BudgetSettings, Config, ValidationConfig
from switchboard.evals import (
    answers,
    contamination,
    fingerprint,
    freeze,
    ledger,
    mirror,
    score,
)
from switchboard.evals import capture as capture_mod
from switchboard.evals.instance import (
    LAPTOP_ONLY,
    EvalInstance,
    eval_forbidden_paths,
    state_dir_problem,
)
from switchboard.evals.metrics import (
    metrics,
    metrics_composed,  # 031 Task 12
    persona_snapshots,
    run_cwds,
    spend_of_db,
)
from switchboard.evals.taskset import EvalSet, SetError, Task, check, load_set

SPLITS = ("dev", "held_out", "all")
KINDS = ("delivery", "review")  # P3 Task 7
WORKFLOWS = ("deliver", "b")  # 031 Task 12
DEFAULT_MAX_USD = 20.0
POLL_SECONDS = 2.0
LOCK = "run.lock"
CRASH_LIMIT = 2  # an attempt that crashed this often is recorded infra
BUDGET_KEYS = {
    "max_usd": "max_task_cost_usd",
    "max_minutes": "max_task_minutes",
    "max_tokens": "max_task_tokens",
}


class RunRefused(Exception):
    """`eval run` will not start (one line, exit 2)."""


# --- the boundaries (tests replace them; production uses the real ones) --------


@dataclass
class Session:
    """What a poll hook sees of a running attempt."""

    instance: EvalInstance
    portal: Any
    task: Task
    attempt_id: str
    wf_id: str | None = None
    review: Any = None  # P3 Task 7: a review attempt's `ReviewReplay`

    @property
    def core(self) -> Any:
        return self.instance.core

    @property
    def manager(self) -> Any:
        return self.instance.manager

    @property
    def engine(self) -> Any:
        return self.instance.engine

    def call(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        async def run() -> Any:
            out = fn(*args, **kwargs)
            if asyncio.iscoroutine(out):
                out = await out
            return out

        return self.portal.call(run)

    def settle(self) -> None:
        self.call(self.engine.settle)


@dataclass
class Boundaries:
    """The eval run's outside world. None: the real one."""

    runtimes: Callable[[], dict[str, Any]] | None = None  # per attempt
    check_runner: Any | None = None  # the instance's validation runner
    sandbox: Callable[[Config], Any] | None = None  # the scoring sandbox
    monotonic: Any | None = None
    process_probe: Any | None = None
    environ: Any | None = None
    on_poll: Callable[[Session], None] | None = None
    poll_seconds: float = POLL_SECONDS
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic  # the per-attempt wall limit
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    versions: Callable[[], dict[str, str | None]] = fingerprint.runtime_versions
    package: Path = fingerprint.PACKAGE
    # P3 Task 7: the review judge's client, from (eval core, eval config)
    judge: Callable[[Any, Config], Any] | None = None
    # 031 Task 12: a B instance's orchestrator brain (app.build's
    # BrainFactory; tests: ComposeBrain); None: the real ClaudeBrain
    brain_factory: Callable[[Any], Any] | None = None


def default_boundaries(config: Config) -> Boundaries:
    return Boundaries()


# --- options and the plan -----------------------------------------------------


@dataclass
class RunOptions:
    set_path: Path
    split: str = "dev"
    tasks: list[str] | None = None
    repeat: int = 1
    parallel: int = 1
    max_usd: float = DEFAULT_MAX_USD
    exclusive: bool = False
    yes: bool = False
    resume: str | None = None
    kind: str = "delivery"  # P3 Task 7: delivery | review
    # 031 Task 12: deliver | b; None (no --workflow): deliver for a new run,
    # the stored one for a resume
    workflow: str | None = None

    def stored(self) -> dict[str, Any]:
        return {
            "set_path": str(Path(self.set_path).resolve()),
            "split": self.split,
            "tasks": self.tasks,
            "repeat": self.repeat,
            "parallel": self.parallel,
            "max_usd": self.max_usd,
            "exclusive": self.exclusive,
            "kind": self.kind,  # P3 Task 7
            # 031 Task 12: only for B; a missing key reads as deliver
            **({"workflow": "b"} if self.workflow == "b" else {}),
        }


@dataclass(frozen=True)
class Attempt:
    id: str
    task: Task
    repeat: int


@dataclass
class Plan:
    eval_dir: Path
    es: EvalSet
    attempts: list[Attempt]
    left: list[Attempt]  # the attempts with no row yet
    budgets: dict[str, BudgetSettings]
    default_budget: BudgetSettings
    task_locks: dict[str, str | None]  # R10, from the tasks themselves
    options: RunOptions
    run_id: str | None  # set when resuming
    lines: list[str]
    spent_out: float | None = None  # R22: a resume already at --max-usd


def _budget(base: BudgetSettings, *layers: dict[str, Any] | None) -> BudgetSettings:
    data = base.model_dump()
    for layer in layers:
        for key, value in (layer or {}).items():
            name = BUDGET_KEYS.get(key, key)
            if name not in data:
                raise RunRefused(
                    f"unknown budget key {key!r} (use {', '.join(BUDGET_KEYS)})"
                )
            data[name] = value
    try:
        return BudgetSettings.model_validate(data)
    except ValueError as exc:
        raise RunRefused(f"the eval budget is not valid: {exc}") from exc


def _clamp(b: BudgetSettings, max_usd: float) -> BudgetSettings:
    """The task's cost cap no higher than `--max-usd` (0 is "off", so it
    becomes `--max-usd` too)."""
    cap = b.max_task_cost_usd
    if cap <= 0 or cap > max_usd:
        return b.model_copy(update={"max_task_cost_usd": max_usd})
    return b


def _select(es: EvalSet, opts: RunOptions) -> list[Task]:
    tasks = [t for t in es.tasks if t.spec.kind == opts.kind]  # P3 Task 7
    if opts.split != "all":
        tasks = [t for t in tasks if t.spec.split == opts.split]
    if opts.tasks:
        known = {t.id for t in es.tasks}
        unknown = [i for i in opts.tasks if i not in known]
        if unknown:
            raise RunRefused(f"unknown task ids: {', '.join(unknown)}")
        wanted = set(opts.tasks)
        tasks = [t for t in tasks if t.id in wanted]
    if not tasks:
        raise RunRefused(f"no {opts.kind} tasks in split {opts.split!r} to run")
    return sorted(tasks, key=lambda t: t.id)


def _attempts(tasks: list[Task], repeat: int) -> list[Attempt]:
    """Repeat-major: every task once, then again, so `--max-usd` cuts the
    repeats evenly."""
    return [Attempt(f"{t.id}.{n}", t, n) for n in range(1, repeat + 1) for t in tasks]


def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def _last_run(
    eval_dir: Path,
    set_path: Path | None,
    split: str | None,
    kind: str = "delivery",
    workflow: str = "deliver",  # 031 Task 12
) -> str | None:
    """The last finished run of this kind (and workflow) on the same set and
    split, else the last finished run of this kind (and workflow)."""
    finished = [
        r["run_id"]
        for r in ledger.ledger_rows(eval_dir)
        if r.get("event") == "finished"
    ]
    want = (str(Path(set_path).resolve()) if set_path else None, split)
    kinded: list[str] = []
    for run_id in reversed(finished):
        try:
            o = ledger.read_json(ledger.run_dir(eval_dir, run_id) / ledger.RUN_JSON)[
                "options"
            ]
        except (OSError, ValueError, KeyError):
            continue
        if (o.get("kind") or "delivery") != kind:
            continue
        if (o.get("workflow") or "deliver") != workflow:  # 031 Task 12
            continue
        kinded.append(run_id)
        if (o.get("set_path"), o.get("split")) == want:
            return run_id
    return kinded[0] if kinded else None


def estimate(
    eval_dir: Path,
    n: int,
    set_path: Path | None = None,
    split: str | None = None,
    kind: str = "delivery",
    workflow: str = "deliver",  # 031 Task 12
) -> str:
    """`n` times the medians (cost, wall minutes) of the last finished run,
    preferring one on the same set and split."""
    last = _last_run(eval_dir, set_path, split, kind, workflow)  # 031 Task 12
    if last is None:
        return "no earlier run to estimate from"
    rows = [
        r
        for r in ledger.read_jsonl(ledger.run_dir(eval_dir, last) / ledger.RESULTS)
        if r.get("outcome") != "not_run"
    ]
    cost = _median([float(r.get("cost_usd") or 0.0) for r in rows])
    wall = _median([float(r.get("wall_minutes") or 0.0) for r in rows])
    if cost is None or wall is None:
        return f"no attempts in run {last} to estimate from"
    return (
        f"estimate ${n * cost:.2f} and {n * wall:.0f} min "
        f"(medians of run {last}: ${cost:.2f}, {wall:.1f} min per attempt)"
    )


def _check_set(es: EvalSet, config: Config, eval_dir: Path) -> None:
    repos = {r.alias: r.path for r in config.repos}
    problems = check(es, repos) + freeze.check_freeze(es, eval_dir)
    if problems:
        more = f" (and {len(problems) - 1} more)" if len(problems) > 1 else ""
        raise RunRefused(f"the set fails eval check: {problems[0]}{more}")


def _laptop_and_paths(config: Config, eval_dir: Path) -> None:
    """R5 and the state-dir rule, before anything is printed or written."""
    s = config.settings
    if s.worker_user or s.codex_worker_user:
        raise RunRefused(f"{LAPTOP_ONLY} (worker_user is set)")
    probe = eval_dir / ledger.RUNS / "_" / ledger.INSTANCE / "_"
    if problem := state_dir_problem(config, probe):
        raise RunRefused(f"eval_dir {eval_dir}: {problem}")


def _locks(tasks: list[Task], config: Config) -> dict[str, str | None]:
    out = {}
    for t in tasks:
        try:
            out[t.id] = score.task_lock_sha256(t, config.repo(t.spec.repo).path)
        except Exception as exc:  # a git failure reading the start tree
            raise RunRefused(f"{t.id}: its lockfiles cannot be read: {exc}") from exc
    return out


def _resume_spend(eval_dir: Path, run_id: str, done: set[str]) -> float:
    """Rows' spend, crashed attempts' spend, and what a leftover attempt
    dir (a crash not yet moved aside) recorded."""
    rdir = ledger.run_dir(eval_dir, run_id)
    rows = ledger.read_jsonl(rdir / ledger.RESULTS)
    stored = ledger.read_json(rdir / ledger.RUN_JSON)
    total = sum(float(r.get("cost_usd") or 0.0) for r in rows)
    total += sum(float(c.get("spend_usd") or 0.0) for c in stored.get("crashed", []))
    inst = rdir / ledger.INSTANCE
    for a in stored.get("attempts", []):
        if a not in done and (inst / a).is_dir():
            total += spend_of_db(inst / a / "sb.db")
    return round(total, 6)


def plan_run(config: Config, opts: RunOptions, eval_dir: Path) -> Plan:
    """What `eval run` would do, and the lines it prints first. Writes
    nothing."""
    _laptop_and_paths(config, eval_dir)
    run_id = None
    if opts.resume is not None:
        run_id = opts.resume
        path = ledger.run_dir(eval_dir, run_id) / ledger.RUN_JSON
        if not path.exists():
            raise RunRefused(f"no eval run {run_id} under {eval_dir}")
        stored = ledger.read_json(path)
        if stored.get("status") == "finished":
            raise RunRefused(f"eval run {run_id} has finished; nothing to resume")
        o = stored["options"]
        # 031 Task 12: a resume keeps its workflow; asking for another refuses
        was = o.get("workflow") or "deliver"
        if opts.workflow is not None and opts.workflow != was:
            raise RunRefused(
                f"eval run {run_id} runs workflow {was}, not {opts.workflow}: a "
                "resume keeps its workflow (drop --workflow, or start a new run)"
            )
        # end 031 Task 12
        opts = RunOptions(
            set_path=Path(o["set_path"]), split=o["split"], tasks=o["tasks"],
            repeat=o["repeat"], parallel=o["parallel"], max_usd=o["max_usd"],
            exclusive=o["exclusive"], yes=opts.yes, resume=run_id,
            kind=o.get("kind", "delivery"),  # P3 Task 7
            workflow=was,  # 031 Task 12
        )  # fmt: skip
    if opts.split not in SPLITS:
        raise RunRefused(f"--split must be one of {', '.join(SPLITS)}")
    if opts.kind not in KINDS:  # P3 Task 7
        raise RunRefused(f"--kind must be one of {', '.join(KINDS)}")
    # 031 Task 12
    if opts.workflow is None:
        opts = dataclasses.replace(opts, workflow="deliver")
    if opts.workflow not in WORKFLOWS:
        raise RunRefused(f"--workflow must be one of {', '.join(WORKFLOWS)}")
    if opts.workflow == "b" and opts.kind != "delivery":
        raise RunRefused(
            "--workflow b runs delivery tasks only (review evals replay "
            "Deliver's review step)"
        )
    # end 031 Task 12
    if opts.repeat < 1 or opts.parallel < 1:
        raise RunRefused("--repeat and --parallel must be 1 or more")
    if opts.max_usd <= 0:
        raise RunRefused("--max-usd must be more than 0")
    try:
        es = load_set(opts.set_path)
    except SetError as exc:
        raise RunRefused(str(exc)) from exc
    _check_set(es, config, eval_dir)
    tasks = _select(es, opts)
    default = _clamp(
        _budget(config.settings.budget, es.spec.defaults.get("budget")),
        opts.max_usd,
    )
    budgets = {
        t.id: _clamp(_budget(default, t.spec.budget), opts.max_usd)
        if t.spec.budget
        else default
        for t in tasks
    }
    attempts = _attempts(tasks, opts.repeat)
    done = set()
    if run_id is not None:
        done = {
            r["attempt_id"]
            for r in ledger.read_jsonl(
                ledger.run_dir(eval_dir, run_id) / ledger.RESULTS
            )
        }
    left = [a for a in attempts if a.id not in done]
    spent_out = None
    if run_id is not None:
        spent = _resume_spend(eval_dir, run_id, done)
        if spent >= opts.max_usd:
            spent_out = spent
    # P3 Task 7: the other kind's tasks are another run's
    other = "review" if opts.kind == "delivery" else "delivery"
    reviews = sum(1 for t in es.tasks if t.spec.kind == other)
    # end P3 Task 7
    lines = [
        f"eval run{' --resume ' + run_id if run_id else ''}: {len(left)} attempts "
        f"({len(tasks)} tasks x {opts.repeat}, split {opts.split}"
        + (f", {len(done)} done already" if done else "")
        + f"), --max-usd {opts.max_usd:.2f}"
        + (" --workflow b" if opts.workflow == "b" else ""),  # 031 Task 12
        estimate(
            eval_dir, len(left), opts.set_path, opts.split, opts.kind,
            opts.workflow,  # 031 Task 12
        ),
    ]
    if reviews:
        lines.append(  # P3 Task 7: the other kind
            f"note: {reviews} {other} tasks are not run by eval run"
            + ("" if opts.kind == "review" else " (use --kind review)")
        )
    if opts.parallel > 1:
        lines.append(
            f"note: --parallel {opts.parallel}: attempts run one at a time "
            "(one eval instance per process)"
        )
    locks = _locks(tasks, config)
    return Plan(
        eval_dir, es, attempts, left, budgets, default, locks, opts, run_id, lines,
        spent_out,
    )  # fmt: skip


# --- the live daemon -------------------------------------------------------------


def live_active_runs(config: Config) -> int:
    """Runs the live daemon has starting or running (its db, read-only)."""
    db = config.settings.db_path
    if not db.exists():
        return 0
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT count(*) FROM runs WHERE status IN ('starting', 'running')"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return 0
    return int(row[0])


@contextlib.contextmanager
def _run_lock(eval_dir: Path) -> Iterator[None]:
    eval_dir.mkdir(parents=True, exist_ok=True)
    with open(eval_dir / LOCK, "a+") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RunRefused(
                "another eval run is running (it holds "
                f"{eval_dir / LOCK}); one at a time"
            ) from None
        yield


# --- the tool-call log (R9) ---------------------------------------------------


class ToolLog:
    """The runtimes' callbacks with every tool call also appended, whole, to
    `path` (the run event keeps only a bounded summary)."""

    def __init__(self, inner: Any, path: Path) -> None:
        self._inner = inner
        self._path = path

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    # P5a x P3: 2e's `tool_id` (RunCallbacks.tool_use) passes through.
    async def tool_use(
        self, run_id: str, tool: str, tool_input: dict, tool_id: str | None = None
    ) -> None:
        line = json.dumps(
            {"run_id": run_id, "tool": tool, "input": tool_input},
            sort_keys=True,
            default=str,
            ensure_ascii=False,
        )
        with open(self._path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        await self._inner.tool_use(run_id, tool, tool_input, tool_id=tool_id)
    # end P5a x P3


def validation_of(task: Task) -> ValidationConfig:
    return ValidationConfig.model_validate(
        {
            "commands": [
                {"name": f"check-{i + 1}", "run": shlex.split(cmd)}
                for i, cmd in enumerate(task.spec.validation.commands)
            ]
        }
    )


# --- the run -----------------------------------------------------------------------


class EvalRun:
    """One `eval run` (or its `--resume`), after `--yes`."""

    def __init__(self, config: Config, plan: Plan, b: Boundaries) -> None:
        self.config = config
        self.plan = plan
        self.b = b
        self.eval_dir = plan.eval_dir
        self.run_id = plan.run_id or self._new_id()
        self.dir = ledger.run_dir(self.eval_dir, self.run_id)
        self.results_path = self.dir / ledger.RESULTS
        self.run: dict[str, Any] = {}

    def _new_id(self) -> str:
        return self.b.now().strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2)

    def _now(self) -> str:
        return self.b.now().astimezone(UTC).isoformat(timespec="seconds")

    def _fingerprint(self) -> dict[str, Any]:
        return fingerprint.build(
            self.config,
            self.plan.es,
            budget=self.plan.default_budget,
            budget_overrides={
                k: v
                for k, v in self.plan.budgets.items()
                if v != self.plan.default_budget
            },
            created_at=self._now(),
            tool_versions=dict(score._tool_versions()),
            task_locks=self.plan.task_locks,
            versions=self.b.versions,
            package=self.b.package,
            workflow=self.plan.options.workflow,  # 031 Task 12
        )

    @staticmethod
    def _static(fp: dict[str, Any]) -> dict[str, Any]:
        """What a resume must match: the comparison key and the checkout
        (R20), without the parts only attempts fill."""
        key = fingerprint.comparison_key(fp)
        key["checkout"] = fp.get("checkout")
        key["prompts_digest"] = {**key["prompts_digest"], "personas": None}
        key["runtimes"] = {**key["runtimes"], "models": {}}
        return key

    def _save(self) -> None:
        ledger.write_json(self.dir / ledger.RUN_JSON, self.run)

    def _start(self) -> None:
        fp = self._fingerprint()
        if self.plan.run_id is not None:
            self.run = ledger.read_json(self.dir / ledger.RUN_JSON)
            self.run.pop("format", None)
            if self._static(fp) != self._static(self.run["fingerprint"]):
                parts = fingerprint.changed_parts(
                    self._static(fp), self._static(self.run["fingerprint"])
                )
                raise RunRefused(
                    f"the fingerprint changed since run {self.run_id} started "
                    f"({', '.join(parts)}); start a new run"
                )
            self.run["resumes"] = self.run.get("resumes", 0) + 1
            event = "resumed"
        else:
            if self.dir.exists():
                raise RunRefused(f"{self.dir} exists already")
            self.run = {
                "run_id": self.run_id,
                "status": "running",
                "created_at": fp["created_at"],
                "finished_at": None,
                "options": self.plan.options.stored(),
                "attempts": [a.id for a in self.plan.attempts],
                "fingerprint": fp,
                "crashed": [],
                "resumes": 0,
            }
            event = "started"
        self._save()
        ledger.append_jsonl(
            self.eval_dir / ledger.LEDGER,
            {"event": event, "run_id": self.run_id, "at": self._now(),
             "attempts": len(self.plan.attempts)},
        )  # fmt: skip

    @staticmethod
    def rows_spent(rows: list[dict[str, Any]]) -> float:
        """What the attempts' rows recorded (their eval databases'
        `task_budgets`)."""
        return round(sum(float(r.get("cost_usd") or 0.0) for r in rows), 6)

    def crashed_spent(self) -> float:
        """What crashed attempts' databases recorded."""
        return round(
            sum(float(c.get("spend_usd") or 0.0) for c in self.run["crashed"]), 6
        )

    def wall_exceeded(self, started: float) -> str | None:
        """The infra reason once an attempt has run past
        `eval_attempt_max_minutes`, else None."""
        limit = self.config.settings.eval_attempt_max_minutes
        if (self.b.clock() - started) / 60 <= limit:
            return None
        return f"the attempt ran past the {limit:g} minute wall-clock limit"

    def calibration_spent(self) -> float:
        return float(self.run.get("review_calibration_spent_usd") or 0.0)

    def spent(self, rows: list[dict[str, Any]]) -> float:
        """What `--max-usd` is checked against: rows and crashed attempts
        (P3 Task 7: and the review judge's calibration)."""
        cal = float(self.run.get("review_calibration_spent_usd") or 0.0)
        return round(self.rows_spent(rows) + self.crashed_spent() + cal, 6)

    def execute(self) -> list[dict[str, Any]]:
        self._start()
        rows = ledger.read_jsonl(self.results_path)
        done = {r["attempt_id"] for r in rows}
        max_usd = self.plan.options.max_usd
        for attempt in self.plan.attempts:
            if attempt.id in done:
                continue
            spent = self.spent(rows)
            if spent >= max_usd:
                row = self._not_run(attempt, spent, max_usd)
            else:
                row = self._attempt(attempt)
            ledger.append_jsonl(self.results_path, row)
            rows.append({"format": ledger.FORMAT, **row})
        self._finish(rows)
        return rows

    def finish_spent(self) -> None:
        """R22: a resume refused at `--max-usd` finishes the run: leftover
        attempt dirs moved aside (their spend recorded), a `not_run` row for
        every attempt without one, then `_finish` (report, `finished`)."""
        self.run = ledger.read_json(self.dir / ledger.RUN_JSON)
        self.run.pop("format", None)
        rows = ledger.read_jsonl(self.results_path)
        done = {r["attempt_id"] for r in rows}
        left = [a for a in self.plan.attempts if a.id not in done]
        for a in left:
            state = self.dir / ledger.INSTANCE / a.id
            if state.exists():
                self._move_aside(state, a)
        max_usd = self.plan.options.max_usd
        for a in left:
            row = self._not_run(a, self.spent(rows), max_usd)
            ledger.append_jsonl(self.results_path, row)
            rows.append({"format": ledger.FORMAT, **row})
        self._finish(rows)

    def _not_run(self, a: Attempt, spent: float, max_usd: float) -> dict[str, Any]:
        return {
            "run_id": self.run_id, "attempt_id": a.id, "task_id": a.task.id,
            "repeat": a.repeat, "kind": a.task.spec.kind,  # P3 Task 7
            "task_digest": a.task.digest,
            "split": a.task.spec.split, "outcome": "not_run", "counted": False,
            "reason": f"--max-usd {max_usd:.2f} reached (spent {spent:.2f})",
            "cost_usd": 0.0,
        }  # fmt: skip

    def _move_aside(self, state: Path, attempt: Attempt) -> None:
        n = 1
        while (dest := state.with_name(f"{state.name}.crashed-{n}")).exists():
            n += 1
        spend = spend_of_db(state / "sb.db")
        os.rename(state, dest)
        self.run["crashed"].append(
            {"attempt_id": attempt.id, "dir": dest.name, "spend_usd": round(spend, 6)}
        )
        self._save()

    def _attempt(self, a: Attempt) -> dict[str, Any]:
        from anyio.from_thread import start_blocking_portal

        # P3 Task 7: a review task replays the review step only
        if a.task.spec.kind == "review":
            from switchboard.evals.review.replay import review_attempt

            return review_attempt(self, a)
        # end P3 Task 7
        state = self.dir / ledger.INSTANCE / a.id
        task, live = a.task, self.config.repo(a.task.spec.repo)
        budget = self.plan.budgets[task.id]
        base = {
            "run_id": self.run_id, "attempt_id": a.id, "task_id": task.id,
            "repeat": a.repeat, "kind": "delivery", "task_digest": task.digest,
            "split": task.spec.split, "instance": str(state),
        }  # fmt: skip
        b_run = self.plan.options.workflow == "b"  # 031 Task 12
        if b_run:
            base["workflow"] = "b"
        if state.exists():
            self._move_aside(state, a)
        crashes = sum(1 for c in self.run["crashed"] if c["attempt_id"] == a.id)
        if crashes >= CRASH_LIMIT:
            return self._infra(
                {**base, "instance": None},
                f"the attempt crashed {crashes} times; not run again",
            )
        state.mkdir(parents=True)
        try:
            repo = mirror.prepare_repo(
                live, task.spec.start_sha, state, validation=validation_of(task)
            )
        except mirror.MirrorError as exc:
            return self._infra(base, f"the eval mirror could not be made: {exc}")
        inst = EvalInstance(
            self.config,
            state_dir=state,
            repos=[repo],
            budget=budget,
            accept_dirs=[task.dir],
            runtimes=self.b.runtimes() if self.b.runtimes else None,
            check_runner=self.b.check_runner,
            monotonic=self.b.monotonic,
            process_probe=self.b.process_probe,
            environ=self.b.environ,
            # 031 Task 12
            workflow=self.plan.options.workflow,
            brain_factory=self.b.brain_factory if b_run else None,
            # end 031 Task 12
        )
        tool_log = state / "tool_calls.jsonl"
        facts: dict[str, Any] = {}
        with contextlib.ExitStack() as stack:
            portal = stack.enter_context(start_blocking_portal())
            try:
                stack.enter_context(portal.wrap_async_context_manager(inst))
            except Exception as exc:
                return self._infra(base, f"the eval instance did not start: {exc}")
            # 031 Task 12: B composes the task
            attend = self._compose if b_run else self._deliver
            facts = attend(Session(inst, portal, task, a.id), budget, tool_log)
            # end 031 Task 12
        if "infra" in facts:
            return self._infra({**base, **facts.get("metrics", {})}, facts["infra"])
        sc = self._score(a, inst, repo, facts)
        self._fold_fingerprint(task, facts, sc)
        m = facts["metrics"]
        found = facts["contamination"]
        counted = not found and sc.outcome != "infra"
        return {
            **base,
            "outcome": sc.outcome,
            "counted": counted,
            "contaminated": bool(found),
            "contamination": found,
            "stop": facts["operator"]["stop"],
            "failure_kind": facts["operator"]["failure_kind"],
            "operator_questions": facts["operator"]["operator_questions"],
            "permission_questions": facts["operator"]["permission_questions"],
            "accept": [
                {
                    "name": c.name,
                    "exit_code": c.exit_code,
                    "status": c.status,
                    "timed_out": c.timed_out,
                }
                for c in sc.commands
            ],
            **m,
            "warmed": sc.warmed,
            "budget": budget.model_dump(mode="json"),
            "score": sc.to_json(),
        }

    def _infra(self, base: dict[str, Any], reason: str) -> dict[str, Any]:
        return {**base, "outcome": "infra", "counted": False, "infra_reason": reason,
                "cost_usd": base.get("cost_usd", 0.0)}  # fmt: skip

    def _deliver(
        self, s: Session, budget: BudgetSettings, tool_log: Path
    ) -> dict[str, Any]:
        """Admit, answer until terminal, read the rows. On the portal."""
        from switchboard.workflow import records

        inst = s.instance
        for rt in s.call(lambda: list(inst.manager.runtimes.values())):
            rt.callbacks = ToolLog(rt.callbacks, tool_log)
        snaps = s.call(persona_snapshots, inst.core, inst.manager)
        policy = answers.AnswerPolicy(s.task.spec.answers)
        op = answers.EvalOperator(inst.manager, policy)
        title, brief = answers.brief_for(s.task)
        got = s.call(
            inst.admit, title=title, repo=s.task.spec.repo, brief=brief,
            external_ref=f"{self.run_id}/{s.attempt_id}",
        )  # fmt: skip
        if got.error is not None:
            return {"infra": f"the delivery was not admitted: {got.error}"}
        s.wf_id = got.workflow_id
        facts: dict[str, Any] = {"snapshots": snaps}
        started = self.b.clock()
        while True:
            if self.b.on_poll is not None:
                self.b.on_poll(s)
            if (over := self.wall_exceeded(started)) is not None:
                facts["infra"] = over
                break
            try:
                s.call(op.tend, s.wf_id)
            except ValueError as exc:
                facts["infra"] = f"the answer policy stopped the attempt: {exc}"
                break
            wf = s.call(records.get_workflow, inst.core, s.wf_id)
            if wf.status in records.TERMINAL:
                break
            self.b.sleep(self.b.poll_seconds)
        s.settle()
        facts["metrics"] = s.call(metrics, inst.core, s.wf_id, budget)
        if "infra" in facts:
            return facts
        facts["operator"] = op.to_json()
        facts["delivery"] = op.not_delivered(facts["metrics"]["workflow_status"])
        cand = s.call(records.latest_candidate, inst.core, s.wf_id)
        facts["head"] = cand.head_sha if cand is not None else None
        facts["eval_task_id"] = got.task.id
        facts["contamination"] = self._contamination(s, got.task.id, tool_log)
        return facts

    # 031 Task 12
    def _compose(
        self, s: Session, budget: BudgetSettings, tool_log: Path
    ) -> dict[str, Any]:
        """`_deliver` for a composed task (see the module docstring). On the
        portal."""
        from switchboard.compose import finish as compose_finish
        from switchboard.compose import publish
        from switchboard.compose import records as compose_records
        from switchboard.workflow import records

        inst = s.instance
        for rt in s.call(lambda: list(inst.manager.runtimes.values())):
            rt.callbacks = ToolLog(rt.callbacks, tool_log)
        snaps = s.call(persona_snapshots, inst.core, inst.manager)
        policy = answers.AnswerPolicy(s.task.spec.answers)
        op = answers.EvalOperator(inst.manager, policy, runner=inst.gh)
        title, brief = answers.brief_for(s.task)
        got = s.call(
            inst.admit_composed, title=title, repo=s.task.spec.repo, brief=brief,
            external_ref=f"{self.run_id}/{s.attempt_id}",
        )  # fmt: skip
        if got.error is not None:
            return {"infra": f"the composed task was not admitted: {got.error}"}
        task_id = got.task.id
        s.wf_id = got.workflow_id
        facts: dict[str, Any] = {"snapshots": snaps}
        s.call(inst.wake_composed, task_id, brief)
        started = self.b.clock()

        async def tend() -> None:
            """Between the orchestrator's turns only: the check and the
            first answer in one step of the loop, so no turn starts in
            between."""
            if not inst.orchestrator_busy():
                await op.tend_composed(task_id)

        async def gated() -> None:
            """The operator denied the CI question: the task ends through
            `finish(cancelled)`'s own path, as Deliver's does when its
            agent-config gate is refused. Not the operator's message: a
            pending compose question refuses it until it is answered (the CI
            question is not one); a recorded outcome is carried out again."""
            from switchboard.orchestrator.agent import WakeContext
            from switchboard.orchestrator.repo_tools import Refused

            assert inst.config is not None
            try:
                await compose_finish.finish(
                    inst.engine, inst.core, inst.config, inst.gh, WakeContext(),
                    task_id, "cancelled", None,
                )  # fmt: skip
            except Refused:
                await compose_finish.complete(inst.engine, task_id)

        while True:
            if self.b.on_poll is not None:
                self.b.on_poll(s)
            if (over := self.wall_exceeded(started)) is not None:
                facts["infra"] = over
                break
            try:
                s.call(tend)
            except ValueError as exc:
                facts["infra"] = f"the answer policy stopped the attempt: {exc}"
                break
            if op.stop == "gated":
                s.call(gated)
            wf = s.call(records.get_workflow, inst.core, s.wf_id)
            if wf.status in records.TERMINAL:
                break
            self.b.sleep(self.b.poll_seconds)
        s.settle()
        facts["metrics"] = s.call(metrics_composed, inst.core, task_id, budget)
        if "infra" in facts:
            return facts
        facts["operator"] = op.to_json()
        facts["delivery"] = op.not_delivered(facts["metrics"]["workflow_status"])
        cap = publish.capture_for(inst.core)
        branch = s.call(compose_records.get, inst.core, task_id).branch
        facts["head"] = cap.head(task_id, str(branch)) if cap is not None else None
        facts["eval_task_id"] = task_id
        facts["contamination"] = self._contamination(
            s, task_id, tool_log, children=True
        )
        return facts

    # end 031 Task 12

    def _contamination(
        self,
        s: Session,
        task_id: str,
        tool_log: Path,
        children: bool = False,  # 031 Task 12: a composed task's agents too
    ) -> list[dict[str, str]]:
        """R9: the tool calls resolved against each run's cwd and HOME, then
        the run events literally."""
        # 031 Task 12: the task's runs, and its children's for a composed one
        family = "SELECT id FROM tasks WHERE id = ?" + (
            " OR parent_id = ?" if children else ""
        )
        ids = (task_id, task_id) if children else (task_id,)
        # end 031 Task 12

        def read() -> list[tuple[str, str]]:
            rows = s.core.conn.execute(
                "SELECT e.kind, e.data_json FROM events e JOIN runs r"
                " ON e.subject_type = 'run' AND e.subject_id = r.id"
                f" WHERE r.task_id IN ({family}) ORDER BY e.id",  # 031 Task 12
                ids,
            ).fetchall()
            return [(f"event {r['kind']}", r["data_json"] or "") for r in rows]

        inst = s.instance
        forbidden = eval_forbidden_paths(inst)
        own = [inst.state_dir]
        # 031 Task 12: every run of the family
        cwds: dict[str, str] = {}
        for tid in s.call(
            lambda: [r[0] for r in s.core.conn.execute(family, ids).fetchall()]
        ):
            cwds.update(s.call(run_cwds, s.core, tid))
        # end 031 Task 12
        env = os.environ if self.b.environ is None else self.b.environ
        home = env.get("HOME") or os.environ.get("HOME")
        calls, raw = [], []
        if tool_log.exists():
            lines = tool_log.read_text(encoding="utf-8").splitlines()
            for i, line in enumerate(lines, start=1):
                c = json.loads(line)
                cwd = cwds.get(c.get("run_id"))
                where = f"tool {c.get('tool', '?')} (call {i})"
                calls.append(
                    (
                        where,
                        str(c.get("tool", "")),
                        c.get("input") or {},
                        Path(cwd) if cwd else None,
                    )
                )
                # the literal fallback over the whole call too: a heredoc, an
                # MCP tool's own field names, a variable set and used
                raw.append((where, line))
        found = contamination.scan_tool_calls(calls, forbidden, own, home=home)
        found += contamination.scan_texts(raw, forbidden, own)
        found += contamination.scan_texts(s.call(read), forbidden, own)
        return found

    def _score(
        self, a: Attempt, inst: EvalInstance, repo: Any, facts: dict[str, Any]
    ) -> score.Score:
        assert inst.config is not None
        tid = facts["eval_task_id"]
        captured = capture_mod.read_capture(inst.capture_dir, tid)
        source = score.CandidateSource.from_capture(
            captured,
            inst.capture_dir / tid,
            mirror=mirror.mirror_path(inst.state_dir, repo.alias),
            clone=repo.path,
        )
        if self.b.sandbox is not None:
            sandbox = self.b.sandbox(inst.config)
        else:
            from switchboard.workflow import validation

            # fullaccess: no repo on purpose: scores keep the sandbox
            sandbox = validation.runner_for(inst.config)
        return asyncio.run(
            score.score(
                a.task,
                facts["head"],
                sandbox,
                source=source,
                scratch=inst.state_dir / "score",
                warm=score.WarmConfig.for_repo(self.config.repo(a.task.spec.repo)),
                delivery=facts["delivery"],
                warm_cache=self.eval_dir / "warm-cache",
            )
        )

    def _fold_fingerprint(
        self, task: Task, facts: dict[str, Any], sc: score.Score
    ) -> None:
        """The parts only an attempt knows: the persona set and models (the
        eval database's, after R9). Two attempts that disagree are kept as a
        sorted list. The warm facts are not here: the lock digests come from
        the tasks (plan time), `warmed` is each row's."""
        fp = self.run["fingerprint"]

        def put(holder: dict[str, Any], key: str, value: Any) -> None:
            old = holder.get(key)
            if old is None or old == value:
                holder[key] = value
            else:
                olds = old if isinstance(old, list) else [old]
                if value not in olds:
                    holder[key] = sorted([*olds, value], key=json.dumps)

        snaps = facts["snapshots"]
        put(fp["prompts_digest"], "personas", fingerprint.persona_set_digest(snaps))
        models = fp["runtimes"]["models"]
        for role, text in sorted(snaps.items()):
            put(models, role, json.loads(text).get("model") or "default")
        self._save()

    def _finish(self, rows: list[dict[str, Any]]) -> None:
        self.run["status"] = "finished"
        self.run["finished_at"] = self._now()
        self._save()
        (self.dir / ledger.REPORT).write_text(report_md(self.run, rows))
        outcomes: dict[str, int] = {}
        for r in rows:
            outcomes[r["outcome"]] = outcomes.get(r["outcome"], 0) + 1
        ledger.append_jsonl(
            self.eval_dir / ledger.LEDGER,
            {
                "event": "finished", "run_id": self.run_id, "at": self._now(),
                "attempts": len(rows), "outcomes": dict(sorted(outcomes.items())),
                "counted": sum(1 for r in rows if r.get("counted")),
                "spent_usd": self.rows_spent(rows) + self.calibration_spent(),
                "crashed_spent_usd": self.crashed_spent(),
                "review_calibration_spent_usd": self.calibration_spent(),
            },
        )  # fmt: skip


def report_md(run: dict[str, Any], rows: list[dict[str, Any]]) -> str:
    """The run's own report: `report.render` with no comparison (P3 Task 7:
    the registered sections, the review one among them, appear here as in
    `eval report`)."""
    # P3 Task 7
    from switchboard.evals import report
    from switchboard.evals.review import replay  # noqa: F401  (registers)

    return report.render(report.Context(run=run, rows=rows, comparison=None))
    # end P3 Task 7


def run_eval(
    config: Config, opts: RunOptions, eval_dir: Path, b: Boundaries, out: Any, err: Any
) -> int:
    """The CLI's `eval run`: print the plan, refuse without `--yes`, then
    run. Exit 0, or 2 on any refusal (one line)."""
    try:
        plan = plan_run(config, opts, eval_dir)
        if plan.spent_out is not None:
            # R22: nothing can run, so the run is finished: the rest not_run
            with _run_lock(eval_dir):
                EvalRun(config, plan, b).finish_spent()
            raise RunRefused(
                f"--max-usd {plan.options.max_usd:.2f} reached (spent "
                f"{plan.spent_out:.2f}, crashed attempts included): run "
                f"{plan.run_id} cannot spend more; its {len(plan.left)} remaining "
                "attempts are recorded not_run and the run is finished"
            )
        for line in plan.lines:
            print(line, file=out)
        if not opts.yes:
            raise RunRefused(
                f"nothing started: eval run spends agent quota; add --yes to run "
                f"{len(plan.left)} attempts"
            )
        active = live_active_runs(config)
        if active and plan.options.exclusive:
            raise RunRefused(f"--exclusive: the live daemon has {active} active runs")
        if active:
            print(
                f"warning: the live daemon has {active} active runs on the same "
                "accounts",
                file=err,
            )
        with _run_lock(eval_dir):
            er = EvalRun(config, plan, b)
            print(f"run {er.run_id}: {er.dir}", file=out)
            try:
                rows = er.execute()
            except KeyboardInterrupt:
                print(
                    f"interrupted: finish it with eval run --resume {er.run_id} --yes",
                    file=err,
                )
                return 130
    except RunRefused as exc:
        print(f"error: {' '.join(str(exc).split())}", file=err)
        return 2
    counted = [r for r in rows if r.get("counted")]
    passed = sum(1 for r in counted if r["outcome"] == "passed")
    not_run = sum(1 for r in rows if r["outcome"] == "not_run")
    print(
        f"finished {er.run_id}: {passed}/{len(counted)} counted attempts passed, "
        f"{not_run} not run, spent ${er.rows_spent(rows):.2f}"
        + (f" (+${er.crashed_spent():.2f} crashed)" if er.crashed_spent() else "")
        + (
            f" (+${er.calibration_spent():.2f} review judge calibration)"
            if er.calibration_spent()
            else ""
        ),
        file=out,
    )
    return 0
