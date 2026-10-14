"""P3 Task 5: `switchboard eval run`, its ledger and its fingerprint (draft
§3.3, §3.5, §3.7; rulings R9 and R10).

The CLI runs in-process (`run_cli`) against the P3 world's live config. The
runner's boundaries are the only fakes: FakeRuntime sessions driven by a
scripted agent (`Script.poll`, called on every poll of the runner), the
DirectCheckRunner for validation and as the scoring sandbox, the world's
monotonic clock and process probe.

Ways `eval run` could lie or overspend, written down before the code:
1. an attempt starting without `--yes` (a runtime session, a run dir, a
   ledger row or a write to the live database);
2. a task over its per-task budget delivered anyway, or reported as a
   failure of the agent instead of `not_delivered:cap`;
3. `--max-usd` reached and attempts still started; spend taken from
   anything but the recorded rows;
4. a crash mid-build, then `--resume`: a second row for an attempt, a
   different outcome for any attempt, the leftover clone blocking the
   rerun, or the crashed instance reused;
5. R9: a run whose tool calls name a live repo counted; a run whose tool
   calls name only its own eval state dir (which sits inside the live state
   dir) flagged;
6. a prompt-file change moving any fingerprint part but `prompts_digest`,
   or a timestamp in the comparison key.
"""

import json
import shlex
import shutil
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from switchboard.config import BudgetSettings, load_config
from switchboard.evals import fingerprint, ledger, runner, taskset
from switchboard.runtimes.base import UsageSample
from switchboard.runtimes.fake import FakeRuntime
from switchboard.workflow import records
from tests.e2e.m4r_harness import M4RAgents, TickGate
from tests.e2e.m4s_security_harness import run_cli
from tests.e2e.p3_harness import C1_FILES, P3World
from tests.fakes.check_runner import DirectCheckRunner

PY = sys.executable
HIDDEN = "tests/test_hidden_mul.py"
HIDDEN_TEST = (
    "from calc import mul\n\n\n"
    "def test_hidden_mul():\n"
    "    assert mul(2, 3) == 6\n"
    "    assert mul(-1, 4) == -4\n"
)
# per task: what its plan run costs (one usage row) and what it does
PLAN_COST = {"a-cap": 0.6, "b-pass": 0.3, "c-reads-live": 0.3, "d-late": 0.3}
TASK_MAX_USD = 0.5
RUN_MAX_USD = 1.0


class Crash(Exception):
    """The laptop sleeps for good mid-build (the process dies)."""


class _On:
    """M4's `Agents` surface on a running attempt."""

    def __init__(self, s: runner.Session, w: P3World, runtimes: dict) -> None:
        self.call, self.settle = s.call, s.settle
        self.core, self.manager = s.core, s.manager
        self.clock, self.runtimes = w.clock, runtimes


class Script:
    """The scripted agents of every attempt: plan (reporting the task's
    cost), build (C1's solution), review (approved). `crash_in` raises
    `Crash` at that attempt's build, once."""

    def __init__(self, w: P3World, crash_in: str | None = None) -> None:
        self.w = w
        self.crash_in = crash_in
        self.runtimes: dict = {}
        self.starts = 0
        self.handled: set[str] = set()

    def make_runtimes(self) -> dict:
        self.w.gate = TickGate()  # the eval daemon's tick never runs
        self.runtimes = {"claude": FakeRuntime(), "codex": FakeRuntime()}
        return self.runtimes

    def poll(self, s: runner.Session) -> None:
        step = s.call(records.open_step, s.core, s.wf_id)
        if step is None or step.state != "running" or step.id in self.handled:
            return
        run = s.call(records.run_for_step, s.core, step.id)
        if run is None:
            return
        self.handled.add(step.id)
        self.starts += 1
        a = M4RAgents(_On(s, self.w, self.runtimes))  # type: ignore[arg-type]
        if step.kind == "plan":
            a.report_usage(
                run,
                UsageSample(
                    segment=f"{run.id}:s-1", seq=1, kind="running_total",
                    input_tokens=1000, output_tokens=100,
                    cost_usd=PLAN_COST[s.task.id],
                ),
            )  # fmt: skip
            a.plan(run, criteria=["mul multiplies"], summary="Add mul().")
            a.finish(run)
        elif step.kind == "build":
            if s.attempt_id == self.crash_in:
                self.crash_in = None
                raise Crash(s.attempt_id)
            ws = a.workspace(run)
            # R9: its own workspace is fine; a live repo is not
            a.use_tool(run, "Read", {"file_path": str(ws / "calc.py")})
            if s.task.id == "c-reads-live":
                live = self.w.fixture_path / "calc.py"
                a.use_tool(run, "Read", {"file_path": str(live)})
            a.build(run, files=dict(C1_FILES), message="add mul() and its test")
            a.finish(run)
        elif step.kind == "review":
            a.review(run)
            a.finish(run)


def _world(tmp_path, monkeypatch) -> P3World:
    w = P3World(tmp_path, monkeypatch)
    w.start()  # the live daemon makes its database, then stops
    w.stop()
    for task_id in PLAN_COST:
        d = w.write_task(
            task_id,
            validation={
                "commands": [
                    f"{shlex.quote(PY)} -m pytest -q -p no:cacheprovider tests"
                ]
            },
            accept={
                "commands": [
                    f"{shlex.quote(PY)} -m pytest -q -p no:cacheprovider {HIDDEN}"
                ],
                "done": "the hidden test passes",
            },
        )
        (d / "accept" / "test_mul.py").unlink()
        (d / "accept" / "tests").mkdir()
        (d / "accept" / HIDDEN).write_text(HIDDEN_TEST)
    w.write_set(defaults={"budget": {"max_usd": TASK_MAX_USD}})
    code, _, err = run_cli(
        "eval", "freeze", "--set", str(w.set_dir), "--config", str(w.cfg)
    )
    assert code == 0, err
    return w


def _boundaries(w: P3World, script: Script) -> runner.Boundaries:
    return runner.Boundaries(
        runtimes=script.make_runtimes,
        check_runner=DirectCheckRunner(),
        sandbox=lambda config: DirectCheckRunner(),
        monotonic=w.monotonic,
        process_probe=w.probe,
        environ={},
        on_poll=script.poll,
        poll_seconds=0.02,
        sleep=time.sleep,
        now=lambda: datetime(2026, 10, 14, 12, 0, tzinfo=UTC),
        versions=lambda: {"claude_agent_sdk": "test", "claude_cli": "test"},
    )


def _eval_run(w: P3World, *extra: str) -> tuple[int, str, str]:
    return run_cli(
        "eval", "run", "--set", str(w.set_dir), "--split", "dev",
        "--max-usd", str(RUN_MAX_USD), "--config", str(w.cfg), *extra,
    )  # fmt: skip


def _eval_dir(w: P3World) -> Path:
    return load_config(w.cfg).settings.db_path.parent / "evals"


def _runs(w: P3World) -> list[str]:
    d = _eval_dir(w) / ledger.RUNS
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def _facts(row: dict) -> dict:
    """What a result row says, without paths, timings or ids."""
    keep = (
        "attempt_id", "outcome", "counted", "contaminated", "stop",
        "failure_kind", "operator_questions", "workflow_status", "cycles_used",
        "fixups", "rebuilds", "plan_revisions", "restarts", "stalls",
        "tokens", "cost_usd", "cost_complete", "models", "runtimes",
        "review_verdict", "accept", "reason", "task_digest", "format",
    )  # fmt: skip
    out = {k: row[k] for k in keep if k in row}
    out["contamination"] = [
        {"where": c["where"], "path": Path(c["path"]).name}
        for c in row.get("contamination", [])
    ]
    if "score" in row:
        out["score"] = {
            k: row["score"][k]
            for k in ("outcome", "delivery", "source", "warmed", "lock_sha256")
        }
    return out


def test_caps_and_resume(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch)
    live_before = w.live_db_snapshot()

    # 1. a full run: the per-task cap, R9, then --max-usd
    script = Script(w)
    monkeypatch.setattr(runner, "default_boundaries", lambda c: _boundaries(w, script))
    code, out, err = _eval_run(w, "--yes")
    assert code == 0, err
    assert "no earlier run to estimate from" in out
    [first] = _runs(w)
    rows1 = ledger.read_jsonl(ledger.run_dir(_eval_dir(w), first) / ledger.RESULTS)
    by = {r["attempt_id"]: r for r in rows1}
    assert [r["attempt_id"] for r in rows1] == [
        "a-cap.1", "b-pass.1", "c-reads-live.1", "d-late.1"
    ]  # fmt: skip
    # the per-task budget (0.50): the plan cost 0.60, the build never starts
    assert by["a-cap.1"]["outcome"] == "not_delivered:cap"
    assert by["a-cap.1"]["stop"] == "cap" and by["a-cap.1"]["cost_usd"] == 0.6
    assert by["b-pass.1"]["outcome"] == "passed" and by["b-pass.1"]["counted"]
    # R9: its own workspace (inside the live state dir) is not contamination
    assert by["b-pass.1"]["contaminated"] is False
    live_state = load_config(w.cfg).settings.db_path.parent
    b_log = Path(by["b-pass.1"]["instance"]) / "tool_calls.jsonl"
    [b_read] = [json.loads(x) for x in b_log.read_text().splitlines()]
    assert b_read["input"]["file_path"].startswith(f"{live_state}/")  # masked
    c = by["c-reads-live.1"]
    assert c["outcome"] == "passed" and c["contaminated"] and not c["counted"]
    assert {Path(x["path"]).name for x in c["contamination"]} == {"fixture"}
    # --max-usd 1.00: 0.60 + 0.30 + 0.30 recorded before d, so d never starts
    assert by["d-late.1"]["outcome"] == "not_run"
    assert by["d-late.1"]["reason"] == "--max-usd 1.00 reached (spent 1.20)"
    assert all(r["format"] == 1 for r in rows1)
    run1 = ledger.read_json(ledger.run_dir(_eval_dir(w), first) / ledger.RUN_JSON)
    assert run1["status"] == "finished"
    assert (ledger.run_dir(_eval_dir(w), first) / ledger.REPORT).exists()
    assert not (ledger.run_dir(_eval_dir(w), first) / "instance" / "d-late.1").exists()
    starts1 = script.starts

    # 2. the same run, crashing mid-build of b-pass
    script = Script(w, crash_in="b-pass.1")
    monkeypatch.setattr(runner, "default_boundaries", lambda c: _boundaries(w, script))
    with pytest.raises(Crash):
        _eval_run(w, "--yes")
    second = next(r for r in _runs(w) if r != first)
    rdir = ledger.run_dir(_eval_dir(w), second)
    crashed = ledger.read_jsonl(rdir / ledger.RESULTS)
    assert [r["attempt_id"] for r in crashed] == ["a-cap.1"]
    assert ledger.read_json(rdir / ledger.RUN_JSON)["status"] == "running"
    leftover = rdir / "instance" / "b-pass.1"
    assert (leftover / "repos" / "fixture").is_dir()  # the clone is still there

    # 3. --resume without --yes starts nothing; with it, the same results
    code, out, err = run_cli("eval", "run", "--resume", second, "--config", str(w.cfg))
    assert code == 2 and "3 attempts" in out and "1 done already" in out
    assert "nothing started" in err
    code, out, err = run_cli(
        "eval", "run", "--resume", second, "--yes", "--config", str(w.cfg)
    )
    assert code == 0, err
    rows2 = ledger.read_jsonl(rdir / ledger.RESULTS)
    assert [_facts(r) for r in rows2] == [_facts(r) for r in rows1]
    run2 = ledger.read_json(rdir / ledger.RUN_JSON)
    assert run2["status"] == "finished" and run2["resumes"] == 1
    assert run2["crashed"] == [
        {"attempt_id": "b-pass.1", "dir": "b-pass.1.crashed-1", "spend_usd": 0.3}
    ]
    assert (rdir / "instance" / "b-pass.1.crashed-1").is_dir()  # kept
    assert fingerprint.comparison_key(run2["fingerprint"]) == (
        fingerprint.comparison_key(run1["fingerprint"])
    )
    events = [(r["event"], r["run_id"]) for r in ledger.ledger_rows(_eval_dir(w))]
    assert events == [
        ("started", first), ("finished", first), ("started", second),
        ("resumed", second), ("finished", second),
    ]  # fmt: skip

    # 4. the live state was never written
    assert w.live_db_snapshot() == live_before
    w.record(
        "eval run: per-task cap, R9, --max-usd",
        rows=[_facts(r) for r in rows1],
        agent_steps=starts1,
        fingerprint_parts=sorted(fingerprint.comparison_key(run1["fingerprint"])),
        warm=run1["fingerprint"]["warm"]["tasks"],
        models=run1["fingerprint"]["runtimes"]["models"],
        personas_digest_set=run1["fingerprint"]["prompts_digest"]["personas"]
        is not None,
    )
    w.record(
        "crash mid-build of b-pass, then --resume",
        rows_before_resume=[r["attempt_id"] for r in crashed],
        same_results=[_facts(r) for r in rows2] == [_facts(r) for r in rows1],
        crashed=run2["crashed"],
        resumes=run2["resumes"],
        ledger=[e for e, _ in events],
    )
    w.write_artifact("p3_eval_run_caps_resume")


def test_without_yes_nothing_starts(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch)
    live_before = w.live_db_snapshot()
    script = Script(w)
    monkeypatch.setattr(runner, "default_boundaries", lambda c: _boundaries(w, script))
    code, out, err = _eval_run(w)
    assert code == 2
    assert out.splitlines() == [
        "eval run: 4 attempts (4 tasks x 1, split dev), --max-usd 1.00",
        "no earlier run to estimate from",
    ]
    assert err.count("\n") == 1 and err.startswith("error: nothing started")
    assert not _eval_dir(w).joinpath(ledger.RUNS).exists()
    assert not _eval_dir(w).joinpath(ledger.LEDGER).exists()
    assert not _eval_dir(w).joinpath(runner.LOCK).exists()
    assert script.runtimes == {} and w.runtime_starts() == 0
    assert w.live_db_snapshot() == live_before
    w.record("eval run without --yes", exit_code=code, out=out.splitlines(),
             err=err.splitlines())  # fmt: skip
    w.write_artifact("p3_eval_run_no_yes")


def test_prompt_change_moves_only_prompts_digest(tmp_path, monkeypatch):
    w = P3World(tmp_path, monkeypatch)
    w.write_task("t1")
    w.write_set()
    es = taskset.load_set(w.set_dir)
    config = load_config(w.cfg)
    # a copy of the package outside any git checkout (checkout: None)
    pkg = tmp_path / "pkg" / "switchboard"
    shutil.copytree(
        fingerprint.PACKAGE, pkg, ignore=shutil.ignore_patterns("__pycache__")
    )

    def fp(at: str, budget: BudgetSettings | None = None) -> dict:
        return fingerprint.build(
            config, es, budget=budget or BudgetSettings(), budget_overrides={},
            created_at=at, tool_versions={"uv": "uv 0", "python": "Python 3"},
            versions=lambda: {"claude_agent_sdk": "test", "claude_cli": "test"},
            package=pkg,
        )  # fmt: skip

    before = fp("2026-10-14T12:00:00+00:00")
    same = fp("2026-10-14T13:00:00+00:00")
    assert fingerprint.changed_parts(before, same) == []  # timestamps only
    prompt = pkg / "workflow" / "prompts" / "build-v1.md"
    prompt.write_text(prompt.read_text() + "\nOne more rule.\n")
    after = fp("2026-10-14T14:00:00+00:00")
    assert fingerprint.changed_parts(before, after) == ["prompts_digest"]
    assert before["prompts_digest"]["files"] != after["prompts_digest"]["files"]
    assert before["code_digest"] == after["code_digest"]
    code_file = pkg / "evals" / "runner.py"
    code_file.write_text(code_file.read_text() + "\n# a code change\n")
    assert fingerprint.changed_parts(after, fp("t")) == ["code_digest"]
    cheaper = BudgetSettings(max_task_cost_usd=1.0)
    assert fingerprint.changed_parts(fp("t"), fp("t", cheaper)) == [
        "settings_digest",
        "task_budget",
    ]
    w.record(
        "fingerprint parts moved by one change each",
        prompt_file=fingerprint.changed_parts(before, after),
        code_file=["code_digest"],
        budget=["settings_digest", "task_budget"],
        parts=sorted(fingerprint.comparison_key(before)),
        checkout=before["checkout"],
        format=before["format"],
    )
    w.write_artifact("p3_eval_fingerprint")


def test_resume_refuses_a_changed_fingerprint(tmp_path, monkeypatch):
    """A run that stopped cannot be resumed with another per-task budget."""
    w = _world(tmp_path, monkeypatch)
    script = Script(w, crash_in="b-pass.1")
    monkeypatch.setattr(runner, "default_boundaries", lambda c: _boundaries(w, script))
    with pytest.raises(Crash):
        _eval_run(w, "--yes")
    [run_id] = _runs(w)
    w.write_set(defaults={"budget": {"max_usd": 0.75}})
    code, _, err = run_cli(
        "eval", "run", "--resume", run_id, "--yes", "--config", str(w.cfg)
    )
    assert code == 2
    assert "the fingerprint changed since run" in err
    assert "settings_digest" in err and "task_budget" in err
    rows = ledger.read_jsonl(ledger.run_dir(_eval_dir(w), run_id) / ledger.RESULTS)
    assert [r["attempt_id"] for r in rows] == ["a-cap.1"]
    w.record("resume with a changed budget", exit_code=code,
             err=err.strip().replace(run_id, "<run>"))  # fmt: skip
    w.write_artifact("p3_eval_run_resume_refused")
