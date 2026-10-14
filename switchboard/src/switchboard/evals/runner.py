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
3. the metrics (draft §3.3) read from the eval database's rows, never from
   agent text; R9 contamination from its run events and the instance's
   tool-call log;
4. the instance closed, then `score.score` from the capture (or the clone)
   in the offline sandbox; the row appended to `results.jsonl`.

Attempts run one at a time in this process: `intake.register_source` is
process-global, so two eval instances never share a process. `--parallel N`
is accepted and recorded, and says so. A lock file (`<eval_dir>/run.lock`)
keeps a second `eval run` process out while one runs, so concurrent evals
never lease from one `eval_port_range` at once.

Caps: the per-task budget is the eval daemon's own budget, so a task over
it stops at the cap question, which the policy cancels:
`not_delivered:cap`. `--max-usd` (default 20.00) is checked before each
attempt against the spend recorded so far (the rows' `cost_usd`, which the
eval databases' `task_budgets` recorded); once reached, every remaining
attempt gets a `not_run` row and the run ends. A crashed attempt's recorded
spend is kept in `run.json` and reported, but not counted toward
`--max-usd`, so `--resume` gives the results an uninterrupted run gives (a
crash costs at most one more per-task budget).

Contamination (R9), the choice: the eval state dir stays under `eval_dir`
(by default inside the live state dir), and the match **excludes the
attempt's own state dir prefix explicitly**: a reference to it is masked
before the `eval_forbidden_paths` entries are matched. Anything else under
the live state dir (another run's results, the live db) still matches. A
contaminated attempt keeps its row with `counted: false`.

`--resume RUN` finishes a run that stopped (a crash, a closed laptop): the
attempts with a row are kept; an attempt whose state dir exists without a
row crashed, so its dir is moved aside to `<attempt>.crashed-<n>` (kept,
its recorded spend reported) and the attempt runs again from scratch.
The options come from `run.json`; the fingerprint must still match (else
it refuses).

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
   reason instead of hanging.
"""

import asyncio
import contextlib
import fcntl
import json
import os
import re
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
from switchboard.evals import answers, fingerprint, freeze, ledger, mirror, score
from switchboard.evals import capture as capture_mod
from switchboard.evals.instance import EvalInstance, eval_forbidden_paths
from switchboard.evals.taskset import EvalSet, SetError, Task, check, load_set

SPLITS = ("dev", "held_out", "all")
DEFAULT_MAX_USD = 20.0
POLL_SECONDS = 2.0
LOCK = "run.lock"
OWN = "<eval-state>"
BUDGET_KEYS = {
    "max_usd": "max_task_cost_usd",
    "max_minutes": "max_task_minutes",
    "max_tokens": "max_task_tokens",
}
ROLE_MODES = {"plan": "plan", "build": "code", "review": "review"}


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
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    versions: Callable[[], dict[str, str | None]] = fingerprint.runtime_versions
    package: Path = fingerprint.PACKAGE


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

    def stored(self) -> dict[str, Any]:
        return {
            "set_path": str(Path(self.set_path).resolve()),
            "split": self.split,
            "tasks": self.tasks,
            "repeat": self.repeat,
            "parallel": self.parallel,
            "max_usd": self.max_usd,
            "exclusive": self.exclusive,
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
    budgets: dict[str, BudgetSettings]
    default_budget: BudgetSettings
    options: RunOptions
    run_id: str | None  # set when resuming
    lines: list[str]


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


def _select(es: EvalSet, opts: RunOptions) -> list[Task]:
    tasks = [t for t in es.tasks if t.spec.kind == "delivery"]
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
        raise RunRefused(f"no delivery tasks in split {opts.split!r} to run")
    return sorted(tasks, key=lambda t: t.id)


def _attempts(tasks: list[Task], repeat: int) -> list[Attempt]:
    """Repeat-major: every task once, then again, so `--max-usd` cuts the
    repeats evenly."""
    return [Attempt(f"{t.id}.{n}", t, n) for n in range(1, repeat + 1) for t in tasks]


def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def estimate(eval_dir: Path, n: int) -> str:
    """`n` times the last finished run's medians (cost, wall minutes)."""
    last = ledger.last_finished_run(eval_dir)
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


def plan_run(config: Config, opts: RunOptions, eval_dir: Path) -> Plan:
    """What `eval run` would do, and the lines it prints first. Writes
    nothing."""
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
        opts = RunOptions(
            set_path=Path(o["set_path"]), split=o["split"], tasks=o["tasks"],
            repeat=o["repeat"], parallel=o["parallel"], max_usd=o["max_usd"],
            exclusive=o["exclusive"], yes=opts.yes, resume=run_id,
        )  # fmt: skip
    if opts.split not in SPLITS:
        raise RunRefused(f"--split must be one of {', '.join(SPLITS)}")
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
    default = _budget(config.settings.budget, es.spec.defaults.get("budget"))
    budgets = {
        t.id: _budget(default, t.spec.budget) if t.spec.budget else default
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
    reviews = sum(1 for t in es.tasks if t.spec.kind == "review")
    lines = [
        f"eval run{' --resume ' + run_id if run_id else ''}: {len(left)} attempts "
        f"({len(tasks)} tasks x {opts.repeat}, split {opts.split}"
        + (f", {len(done)} done already" if done else "")
        + f"), --max-usd {opts.max_usd:.2f}",
        estimate(eval_dir, len(left)),
    ]
    if reviews:
        lines.append(f"note: {reviews} review tasks are not run by eval run")
    if opts.parallel > 1:
        lines.append(
            f"note: --parallel {opts.parallel}: attempts run one at a time "
            "(one eval instance per process)"
        )
    return Plan(eval_dir, es, attempts, budgets, default, opts, run_id, lines)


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


# --- contamination (R9) ----------------------------------------------------------


def _path_pattern(path: str) -> re.Pattern[str]:
    return re.compile(r"(?<![\w.-])" + re.escape(path.rstrip("/")) + r"(?![\w.-])")


def contamination(
    texts: list[tuple[str, str]], forbidden: list[Path], own: list[Path]
) -> list[dict[str, str]]:
    """Each (where, forbidden path) a text names, once. References to the
    attempt's own state dir (`own`) are masked first."""
    masks = [_path_pattern(str(p)) for p in sorted(own, key=lambda p: -len(str(p)))]
    pats = [(str(p), _path_pattern(str(p))) for p in forbidden]
    found: dict[tuple[str, str], None] = {}
    for where, text in texts:
        for m in masks:
            text = m.sub(OWN, text)
        for path, pat in pats:
            if pat.search(text):
                found[(where, path)] = None
    return [{"where": w, "path": p} for w, p in found]


class ToolLog:
    """The runtimes' callbacks with every tool call also appended, whole, to
    `path` (the run event keeps only a bounded summary)."""

    def __init__(self, inner: Any, path: Path) -> None:
        self._inner = inner
        self._path = path

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def tool_use(self, run_id: str, tool: str, tool_input: dict) -> None:
        line = json.dumps(
            {"run_id": run_id, "tool": tool, "input": tool_input},
            sort_keys=True,
            default=str,
        )
        with open(self._path, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        await self._inner.tool_use(run_id, tool, tool_input)


# --- metrics (draft §3.3), from the eval database's rows ------------------------------


def _iso(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _minutes(a: str, b: str) -> float:
    return round((_iso(b) - _iso(a)).total_seconds() / 60, 2)


def _rows(core: Any, sql: str, *args: Any) -> list[sqlite3.Row]:
    return core.conn.execute(sql, args).fetchall()


def metrics(core: Any, wf_id: str, budget: BudgetSettings) -> dict[str, Any]:
    from switchboard.core import usage
    from switchboard.workflow import records

    wf = records.get_workflow(core, wf_id)
    steps = records.steps_of(core, wf_id)
    purposes = [(s.kind, s.purpose) for s in steps]
    runs = _rows(
        core,
        "SELECT * FROM runs WHERE task_id = ? ORDER BY created_at, rowid",
        wf.task_id,
    )
    models = set()
    for r in runs:
        try:
            snap = json.loads(r["persona_json"] or "{}")
        except ValueError:
            snap = {}
        models.add(snap.get("model") or "default")
    verdicts = _rows(
        core,
        "SELECT v.verdict, v.status FROM verdicts v JOIN candidates c"
        " ON c.id = v.candidate_id WHERE c.workflow_id = ?"
        " ORDER BY v.created_at, v.rowid",
        wf_id,
    )
    waits = 0.0
    opened: dict[str, str] = {}
    for e in _rows(
        core,
        "SELECT data_json, at FROM events WHERE subject_type = 'workflow'"
        " AND subject_id = ? AND kind = 'step.state' ORDER BY id",
        wf_id,
    ):
        data = json.loads(e["data_json"] or "{}")
        sid = data.get("step_id")
        if sid in opened:
            waits += _minutes(opened.pop(sid), e["at"])
        if data.get("to") == "waiting_capacity":
            opened[sid] = e["at"]
    stalls = _rows(core, "SELECT count(*) FROM stalls WHERE task_id = ?", wf.task_id)
    b = usage.budget(core, wf.task_id, budget)
    return {
        "workflow_id": wf_id,
        "workflow_status": wf.status,
        "review_verdict": (
            {"verdict": verdicts[-1]["verdict"], "status": verdicts[-1]["status"]}
            if verdicts
            else None
        ),
        "cycles_used": wf.cycles_used,
        "fixups": sum(1 for _, p in purposes if p == "fixup"),
        "rebuilds": wf.rebuilds_used,
        "plan_revisions": sum(
            1 for k, p in purposes if k == "plan" and p == "revision"
        ),
        "restarts": sum(1 for _, p in purposes if p == "restart"),
        "stalls": int(stalls[0][0]),
        "agent_minutes": round(b.minutes, 2),
        "wall_minutes": _minutes(wf.created_at, wf.updated_at),
        "capacity_wait_minutes": round(waits, 2),
        "tokens": b.tokens,
        "cost_usd": round(b.cost_usd, 6),
        "cost_complete": b.cost_complete,
        "models": sorted(models),
        "runtimes": sorted({r["runtime"] for r in runs}),
        "accounts": sorted({r["account"] for r in runs if r["account"]}),
    }


def _persona_snapshots(core: Any, manager: Any) -> dict[str, str]:
    from switchboard.core import persona_resolve
    from switchboard.workflow import intake

    ids, _ = intake.resolve_personas(core, manager, intake.DeliveryPersonas())
    return {
        role: persona_resolve.snapshot_for_persona(core, ids[role], mode).to_json()
        for role, mode in ROLE_MODES.items()
    }


def _spend_of_db(db: Path) -> float:
    """What a crashed attempt's database recorded as spent."""
    if not db.exists():
        return 0.0
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) FROM task_budgets"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return 0.0
    return float(row[0])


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
            versions=self.b.versions,
            package=self.b.package,
        )

    @staticmethod
    def _static(fp: dict[str, Any]) -> dict[str, Any]:
        key = fingerprint.comparison_key(fp)
        key["prompts_digest"] = {**key["prompts_digest"], "personas": None}
        key["runtimes"] = {**key["runtimes"], "models": {}}
        key["warm"] = {**key["warm"], "tasks": {}}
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
    def spent(rows: list[dict[str, Any]]) -> float:
        """What the attempts' rows recorded (their eval databases'
        `task_budgets`): what `--max-usd` is checked against."""
        return round(sum(float(r.get("cost_usd") or 0.0) for r in rows), 6)

    def crashed_spent(self) -> float:
        """What crashed attempts' databases recorded: reported, never
        counted toward `--max-usd` (a resumed run must give the results an
        uninterrupted one gives)."""
        return round(
            sum(float(c.get("spend_usd") or 0.0) for c in self.run["crashed"]), 6
        )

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

    def _not_run(self, a: Attempt, spent: float, max_usd: float) -> dict[str, Any]:
        return {
            "run_id": self.run_id, "attempt_id": a.id, "task_id": a.task.id,
            "repeat": a.repeat, "kind": "delivery", "task_digest": a.task.digest,
            "split": a.task.spec.split, "outcome": "not_run", "counted": False,
            "reason": f"--max-usd {max_usd:.2f} reached (spent {spent:.2f})",
            "cost_usd": 0.0,
        }  # fmt: skip

    def _move_aside(self, state: Path, attempt: Attempt) -> None:
        n = 1
        while (dest := state.with_name(f"{state.name}.crashed-{n}")).exists():
            n += 1
        spend = _spend_of_db(state / "sb.db")
        os.rename(state, dest)
        self.run["crashed"].append(
            {"attempt_id": attempt.id, "dir": dest.name, "spend_usd": round(spend, 6)}
        )
        self._save()

    def _attempt(self, a: Attempt) -> dict[str, Any]:
        from anyio.from_thread import start_blocking_portal

        state = self.dir / ledger.INSTANCE / a.id
        if state.exists():
            self._move_aside(state, a)
        task, live = a.task, self.config.repo(a.task.spec.repo)
        budget = self.plan.budgets[task.id]
        base = {
            "run_id": self.run_id, "attempt_id": a.id, "task_id": task.id,
            "repeat": a.repeat, "kind": "delivery", "task_digest": task.digest,
            "split": task.spec.split, "instance": str(state),
        }  # fmt: skip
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
            accept_dirs=[task.dir / "accept"],
            runtimes=self.b.runtimes() if self.b.runtimes else None,
            check_runner=self.b.check_runner,
            monotonic=self.b.monotonic,
            process_probe=self.b.process_probe,
            environ=self.b.environ,
        )
        tool_log = state / "tool_calls.jsonl"
        facts: dict[str, Any] = {}
        with (
            start_blocking_portal() as portal,
            portal.wrap_async_context_manager(inst),
        ):
            facts = self._deliver(Session(inst, portal, task, a.id), budget, tool_log)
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
        snaps = s.call(_persona_snapshots, inst.core, inst.manager)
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
        while True:
            if self.b.on_poll is not None:
                self.b.on_poll(s)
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
        facts["contamination"] = contamination(
            self._texts(s, got.task.id, tool_log),
            eval_forbidden_paths(inst),
            [inst.state_dir, inst.state_dir.resolve()],
        )
        return facts

    @staticmethod
    def _texts(s: Session, task_id: str, tool_log: Path) -> list[tuple[str, str]]:
        def read() -> list[tuple[str, str]]:
            rows = s.core.conn.execute(
                "SELECT e.kind, e.data_json FROM events e JOIN runs r"
                " ON e.subject_type = 'run' AND e.subject_id = r.id"
                " WHERE r.task_id = ? ORDER BY e.id",
                (task_id,),
            ).fetchall()
            return [(f"event {r['kind']}", r["data_json"] or "") for r in rows]

        texts = s.call(read)
        if tool_log.exists():
            for line in tool_log.read_text(encoding="utf-8").splitlines():
                tool = json.loads(line).get("tool", "?")
                texts.append((f"tool {tool}", line))
        return texts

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
        eval database's, after R9) and the task's warm facts (R10). Two
        attempts that disagree are kept as a sorted list."""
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
        warm = {"lock_sha256": sc.lock_sha256, "warmed": sc.warmed}
        put(fp["warm"]["tasks"], task.id, warm)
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
                "spent_usd": self.spent(rows),
                "crashed_spent_usd": self.crashed_spent(),
            },
        )  # fmt: skip


def report_md(run: dict[str, Any], rows: list[dict[str, Any]]) -> str:
    """The run's own summary (the comparison report is `eval report`)."""
    fp = run["fingerprint"]
    counted = [r for r in rows if r.get("counted")]
    passed = sum(1 for r in counted if r["outcome"] == "passed")
    spent = sum(float(r.get("cost_usd") or 0.0) for r in rows)
    crashed = sum(float(c.get("spend_usd") or 0.0) for c in run.get("crashed", []))
    lines = [
        f"# Eval run {run['run_id']}",
        "",
        f"- Set: {fp['set']['name']} v{fp['set']['version']} ({fp['set']['digest']})",
        f"- Code: {fp['checkout']['git_sha']} (dirty: {fp['checkout']['dirty']})",
        f"- Prompts: {fp['prompts_digest']['files']}",
        f"- Passed: {passed}/{len(counted)} counted attempts ({len(rows)} in all)",
        f"- Spent: ${spent:.2f} of --max-usd {run['options']['max_usd']:.2f}"
        + (f" (and ${crashed:.2f} in crashed attempts)" if crashed else ""),
        "",
        "| Attempt | Outcome | Counted | Cycles | Agent min | Cost |",
        "|---|---|---|---|---|---|",
    ]
    for r in rows:
        yes = "yes" if r.get("counted") else "no"
        lines.append(
            f"| {r['attempt_id']} | {r['outcome']} | {yes}"
            f" | {r.get('cycles_used', '')} | {r.get('agent_minutes', '')}"
            f" | {float(r.get('cost_usd') or 0.0):.2f} |"
        )
    return "\n".join(lines) + "\n"


def run_eval(
    config: Config, opts: RunOptions, eval_dir: Path, b: Boundaries, out: Any, err: Any
) -> int:
    """The CLI's `eval run`: print the plan, refuse without `--yes`, then
    run. Exit 0, or 2 on any refusal (one line)."""
    try:
        plan = plan_run(config, opts, eval_dir)
        for line in plan.lines:
            print(line, file=out)
        if not opts.yes:
            raise RunRefused(
                f"nothing started: eval run spends agent quota; add --yes to run "
                f"{len([a for a in plan.attempts])} attempts"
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
            rows = er.execute()
    except RunRefused as exc:
        print(f"error: {' '.join(str(exc).split())}", file=err)
        return 2
    counted = [r for r in rows if r.get("counted")]
    passed = sum(1 for r in counted if r["outcome"] == "passed")
    not_run = sum(1 for r in rows if r["outcome"] == "not_run")
    print(
        f"finished {er.run_id}: {passed}/{len(counted)} counted attempts passed, "
        f"{not_run} not run, spent ${er.spent(rows):.2f}"
        + (f" (+${er.crashed_spent():.2f} crashed)" if er.crashed_spent() else ""),
        file=out,
    )
    return 0
