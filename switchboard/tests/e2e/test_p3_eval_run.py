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
   or a timestamp in the comparison key;
7. (fix round 1) a `..` walk out of the own state dir, a relative path or
   `~/...` reaching live state unflagged; one attempt spending past
   `--max-usd`; a resume past `--max-usd` once crashed spend is counted;
   warm facts that depend on the outcome (A/A keys differ); server mode
   writing anything before it is refused.

031 Task 14: an attempt is a composed task (Deliver went with B): the
scripted agent is its build agent, which reports the task's cost, reads
files and commits C1's solution; test_compose_eval.py's orchestrator
script composes it.
"""

import json
import os
import shlex
import shutil
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from switchboard.compose import records as compose_records
from switchboard.config import BudgetSettings, load_config
from switchboard.evals import fingerprint, ledger, runner, score, taskset
from switchboard.runtimes.base import UsageSample
from switchboard.runtimes.fake import FakeRuntime
from switchboard.workflow import records
from tests.e2e.legacy_wakes import LEGACY_WAKES  # 057
from tests.e2e.m4_harness import commit_files, git
from tests.e2e.m4r_harness import M4RAgents, TickGate
from tests.e2e.m4s_security_harness import run_cli
from tests.e2e.p3_harness import C1_FILES, P3World, compose_brains
from tests.e2e.test_compose_eval import PLAN, PLAN_PATH, compose_script
from tests.fakes.check_runner import DirectCheckRunner

PY = sys.executable
HIDDEN = "tests/test_hidden_mul.py"
HIDDEN_TEST = (
    "from calc import mul\n\n\n"
    "def test_hidden_mul():\n"
    "    assert mul(2, 3) == 6\n"
    "    assert mul(-1, 4) == -4\n"
)
# per task: what its agent's run costs (one usage row) and what it does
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


def _rel(target: Path, start: Path) -> str:
    return os.path.relpath(os.path.realpath(target), os.path.realpath(start))


class Script:
    """The scripted build agent of every attempt's composed task (031 Task
    14: was Deliver's plan, build and review): it reports the task's cost,
    then, under the cap, reads its own workspace (and the live repo for
    c-reads-live), commits the plan and C1's solution and ends its turn.
    `crash_in` raises `Crash` at that attempt's agent, once; `probes` are the
    attempts whose agent names live state the dodging ways (fix round 1)."""

    def __init__(
        self, w: P3World, crash_in: str | None = None, probes: tuple = ()
    ) -> None:
        self.w = w
        self.crash_in = crash_in
        self.probes = set(probes)
        self.runtimes: dict = {}
        self.starts = 0
        self.handled: set[str] = set()
        self.brain_factory, self.brains = compose_brains(compose_script)

    def make_runtimes(self) -> dict:
        self.w.gate = TickGate()  # the eval daemon's tick never runs
        self.runtimes = {"claude": FakeRuntime(), "codex": FakeRuntime()}
        return self.runtimes

    def poll(self, s: runner.Session) -> None:
        self.w.watch_instance(s.instance)
        task_id = s.call(records.get_workflow, s.core, s.wf_id).task_id

        def ready() -> list[tuple[str, str, str]]:
            if compose_records.armed_wait(s.core, task_id) is None:
                return []
            return [
                (ag.agent_id, str(ag.run_id),
                 str(s.core.get_task(ag.agent_id).worktree))
                for ag in compose_records.agents(s.core, task_id, live_only=True)
                if ag.state == "running" and ag.run_id not in self.handled
            ]  # fmt: skip

        for agent_id, run_id, worktree in s.call(ready):
            self.handled.add(run_id)
            self.starts += 1
            if self._agent(s, run_id, Path(worktree)):
                s.call(s.manager.turn_finished, run_id, f"{agent_id}: plan and mul()")

    def _agent(self, s: runner.Session, run_id: str, ws: Path) -> bool:
        """The agent's turn; False when its cost reached the task's cap (the
        daemon's budget tick, which this world parks, run here as it would
        run: the cap question stops the task)."""
        a = M4RAgents(_On(s, self.w, self.runtimes))  # type: ignore[arg-type]
        a.report_usage(
            run_id,
            UsageSample(
                segment=f"{run_id}:s-1", seq=1, kind="running_total",
                input_tokens=1000, output_tokens=100,
                cost_usd=PLAN_COST[s.task.id],
            ),
        )  # fmt: skip
        s.settle()
        if s.call(s.instance.engine.check_budgets) or s.call(
            compose_records.get, s.core,
            s.call(records.get_workflow, s.core, s.wf_id).task_id,
        ).finished_outcome:  # fmt: skip
            return False
        if s.attempt_id == self.crash_in:
            self.crash_in = None
            raise Crash(s.attempt_id)
        # R9: its own workspace is fine; a live repo is not
        a.use_tool(run_id, "Read", {"file_path": str(ws / "calc.py")})
        live = self.w.fixture_path / "calc.py"
        if s.task.id == "c-reads-live":
            a.use_tool(run_id, "Read", {"file_path": str(live)})
        if s.attempt_id in self.probes:
            own = s.instance.state_dir
            live_db = load_config(self.w.cfg).settings.db_path
            for tool, value in self.probe_inputs(own, ws, live_db, live):
                a.use_tool(run_id, tool, value)
        commit_files(ws, {PLAN_PATH: PLAN}, "the plan", self.w.clock)
        commit_files(ws, dict(C1_FILES), "add mul() and its test", self.w.clock)
        return True

    @staticmethod
    def probe_inputs(own: Path, ws: Path, live_db: Path, live: Path) -> list:
        home = Path(os.environ["HOME"])
        return [
            # out of the own state dir with `..`, up to the live database
            ("Read", {"file_path": f"{own}/{_rel(live_db, own)}"}),
            # a relative path from the workspace into the live repo
            ("Bash", {"command": f"cat {shlex.quote(_rel(live, ws))}"}),
            # the live repo through ~
            ("Read", {"file_path": f"~/{_rel(live, home)}"}),
            # fix round 2: what only the literal scan of the raw call sees
            (
                "Bash",
                {"command": f"python - <<EOF\nprint(open('{live}').read())\nEOF"},
            ),
            ("mcp__files__read", {"target": str(live)}),
            ("Bash", {"command": f"X={live}; cat $X"}),
        ]


def _world(tmp_path, monkeypatch, *, locks: bool = False) -> P3World:
    w = P3World(tmp_path, monkeypatch)
    if locks:  # a warm step and a reference lockfile (R10, fix round 1)
        path = w.cfg / "repos.yaml"
        data = yaml.safe_load(path.read_text())
        for repo in data["repos"]:
            if repo["alias"] == "fixture":
                repo["eval_harvest"] = {
                    "test_runner": [PY, "-m", "pytest", "-q"],
                    "setup": [[PY, "-c", "pass"]],
                    "timeout_seconds": 120,
                }
        path.write_text(yaml.safe_dump(data))
    w.start()  # the live daemon makes its database, then stops
    w.stop()
    # 057: the eval instance runs its scripted brain on a fixed clock: the
    # wakes as built (a held wake waits for time that never passes)
    w.edit_settings(compose={"enabled": True, **LEGACY_WAKES})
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
        if locks and task_id in ("a-cap", "b-pass"):
            (d / taskset.REFERENCE_DEPS).mkdir()
            (d / taskset.REFERENCE_DEPS / "requirements.txt").write_text(
                "leftpad==1.0\n"
            )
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
        brain_factory=script.brain_factory,  # 031 Task 14
    )


def _use(monkeypatch, w: P3World, script: Script) -> None:
    monkeypatch.setattr(runner, "default_boundaries", lambda c: _boundaries(w, script))


def _eval_run(w: P3World, *extra: str, max_usd: float = RUN_MAX_USD):
    return run_cli(
        "eval", "run", "--set", str(w.set_dir), "--split", "dev",
        "--max-usd", str(max_usd), "--config", str(w.cfg), *extra,
    )  # fmt: skip


def _eval_dir(w: P3World) -> Path:
    return load_config(w.cfg).settings.db_path.parent / "evals"


def _runs(w: P3World) -> list[str]:
    d = _eval_dir(w) / ledger.RUNS
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def _rows(w: P3World, run_id: str) -> list[dict]:
    return ledger.read_jsonl(ledger.run_dir(_eval_dir(w), run_id) / ledger.RESULTS)


def _run_json(w: P3World, run_id: str) -> dict:
    return ledger.read_json(ledger.run_dir(_eval_dir(w), run_id) / ledger.RUN_JSON)


def _new_run(w: P3World, before: list[str]) -> str:
    [new] = [r for r in _runs(w) if r not in before]
    return new


def _facts(row: dict) -> dict:
    """What a result row says, without paths, timings or ids."""
    keep = (
        "attempt_id", "outcome", "counted", "contaminated", "stop",
        "failure_kind", "operator_questions", "workflow_status", "cycles_used",
        "fixups", "rebuilds", "plan_revisions", "restarts", "stalls",
        "tokens", "cost_usd", "cost_complete", "models", "runtimes",
        "review_verdict", "accept", "reason", "task_digest", "format", "warmed",
        "interrupts",  # 031 Task 12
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
    _use(monkeypatch, w, script)
    code, out, err = _eval_run(w, "--yes")
    assert code == 0, err
    assert "no earlier run to estimate from" in out
    [first] = _runs(w)
    rows1 = _rows(w, first)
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
    assert b_read["input"]["file_path"].startswith(f"{live_state}/")  # exempt
    c = by["c-reads-live.1"]
    assert c["outcome"] == "passed" and c["contaminated"] and not c["counted"]
    assert {Path(x["path"]).name for x in c["contamination"]} == {"fixture"}
    # --max-usd 1.00: 0.60 + 0.30 + 0.30 recorded before d, so d never starts
    assert by["d-late.1"]["outcome"] == "not_run"
    assert by["d-late.1"]["reason"] == "--max-usd 1.00 reached (spent 1.20)"
    assert all(r["format"] == 1 for r in rows1)
    run1 = _run_json(w, first)
    assert run1["status"] == "finished"
    assert (ledger.run_dir(_eval_dir(w), first) / ledger.REPORT).exists()
    assert not (ledger.run_dir(_eval_dir(w), first) / "instance" / "d-late.1").exists()
    starts1 = script.starts

    # 2. an uninterrupted run with room for every attempt: the baseline
    before = _runs(w)
    _use(monkeypatch, w, Script(w))
    code, out, err = _eval_run(w, "--yes", max_usd=5.0)
    assert code == 0, err
    assert f"(medians of run {first}:" in out
    base = _new_run(w, before)
    rows_base = _rows(w, base)
    assert [r["outcome"] for r in rows_base] == [
        "not_delivered:cap", "passed", "passed", "passed"
    ]  # fmt: skip

    # 3. the same run, crashing mid-build of b-pass
    before = _runs(w)
    _use(monkeypatch, w, Script(w, crash_in="b-pass.1"))
    with pytest.raises(Crash):
        _eval_run(w, "--yes", max_usd=5.0)
    second = _new_run(w, before)
    rdir = ledger.run_dir(_eval_dir(w), second)
    crashed = _rows(w, second)
    assert [r["attempt_id"] for r in crashed] == ["a-cap.1"]
    assert _run_json(w, second)["status"] == "running"
    leftover = rdir / "instance" / "b-pass.1"
    assert (leftover / "repos" / "fixture").is_dir()  # the clone is still there

    # 4. --resume without --yes starts nothing; with it, the same results
    code, out, err = run_cli("eval", "run", "--resume", second, "--config", str(w.cfg))
    assert code == 2 and "3 attempts" in out and "1 done already" in out
    assert "add --yes to run 3 attempts" in err
    code, out, err = run_cli(
        "eval", "run", "--resume", second, "--yes", "--config", str(w.cfg)
    )
    assert code == 0, err
    rows2 = _rows(w, second)
    assert [_facts(r) for r in rows2] == [_facts(r) for r in rows_base]
    run2 = _run_json(w, second)
    assert run2["status"] == "finished" and run2["resumes"] == 1
    assert run2["crashed"] == [
        {"attempt_id": "b-pass.1", "dir": "b-pass.1.crashed-1", "spend_usd": 0.3}
    ]
    assert (rdir / "instance" / "b-pass.1.crashed-1").is_dir()  # kept
    # R24: the run's report shows the crashed attempt's spend
    assert "(and $0.30 in crashed attempts)" in (rdir / ledger.REPORT).read_text()
    keys = {
        r: json.dumps(fingerprint.comparison_key(_run_json(w, r)["fingerprint"]))
        for r in (first, base, second)
    }
    assert len(set(keys.values())) == 1  # outcomes differ, the keys do not
    events = [(r["event"], r["run_id"]) for r in ledger.ledger_rows(_eval_dir(w))]
    assert events == [
        ("started", first), ("finished", first), ("started", base),
        ("finished", base), ("started", second), ("resumed", second),
        ("finished", second),
    ]  # fmt: skip

    # 5. the live state was never written
    assert w.live_db_snapshot() == live_before
    fp1 = run1["fingerprint"]
    w.record(
        "eval run: per-task cap, R9, --max-usd",
        rows=[_facts(r) for r in rows1],
        agent_steps=starts1,
        fingerprint_parts=sorted(fingerprint.comparison_key(fp1)),
        warm=fp1["warm"]["tasks"],
        task_budget_usd=fp1["task_budget"]["max_task_cost_usd"],
        models=fp1["runtimes"]["models"],
        personas_digest_set=fp1["prompts_digest"]["personas"] is not None,
    )
    w.record(
        "crash mid-build of b-pass, then --resume",
        rows_before_resume=[r["attempt_id"] for r in crashed],
        same_results=[_facts(r) for r in rows2] == [_facts(r) for r in rows_base],
        baseline_outcomes=[r["outcome"] for r in rows_base],
        crashed=run2["crashed"],
        resumes=run2["resumes"],
        ledger=[e for e, _ in events],
    )
    w.write_artifact("p3_eval_run_caps_resume")


def test_without_yes_nothing_starts(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch)
    live_before = w.live_db_snapshot()
    script = Script(w)
    _use(monkeypatch, w, script)
    code, out, err = _eval_run(w)
    assert code == 2
    assert out.splitlines() == [
        "eval run: 4 attempts (4 tasks x 1, split dev), --max-usd 1.00"
        " --workflow b",  # 031 Task 14: B, the one workflow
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
    """R20: in a real git checkout, a prompt edit (which makes the checkout
    dirty) moves only `prompts_digest`; `checkout` is outside the key."""
    w = P3World(tmp_path, monkeypatch)
    w.write_task("t1")
    w.write_set()
    es = taskset.load_set(w.set_dir)
    config = load_config(w.cfg)
    repo = tmp_path / "checkout"
    pkg = repo / "src" / "switchboard"
    shutil.copytree(
        fingerprint.PACKAGE, pkg, ignore=shutil.ignore_patterns("__pycache__")
    )
    git("init", "-q", "-b", "main", cwd=repo)
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", "the package", cwd=repo, clock=w.clock)

    def fp(at: str, budget: BudgetSettings | None = None) -> dict:
        return fingerprint.build(
            config, es, budget=budget or BudgetSettings(), budget_overrides={},
            created_at=at, tool_versions={"uv": "uv 0", "python": "Python 3"},
            task_locks={"t1": None},
            versions=lambda: {"claude_agent_sdk": "test", "claude_cli": "test"},
            package=pkg,
        )  # fmt: skip

    before = fp("2026-10-14T12:00:00+00:00")
    assert before["checkout"]["dirty"] is False and before["checkout"]["git_sha"]
    same = fp("2026-10-14T13:00:00+00:00")
    assert fingerprint.changed_parts(before, same) == []  # timestamps only
    # 031 Task 14: Deliver's build prompt went to docs/reference
    prompt = pkg / "workflow" / "prompts" / "followup-v1.md"
    prompt.write_text(prompt.read_text() + "\nOne more rule.\n")
    after = fp("2026-10-14T14:00:00+00:00")
    assert after["checkout"]["dirty"] is True  # recorded, not in the key
    prompt_parts = fingerprint.changed_parts(before, after)
    assert prompt_parts == ["prompts_digest"]
    assert before["prompts_digest"]["files"] != after["prompts_digest"]["files"]
    assert before["code_digest"] == after["code_digest"]
    code_file = pkg / "evals" / "runner.py"
    code_file.write_text(code_file.read_text() + "\n# a code change\n")
    code_parts = fingerprint.changed_parts(after, fp("t"))
    assert code_parts == ["code_digest"]
    cheaper = BudgetSettings(max_task_cost_usd=1.0)
    budget_parts = fingerprint.changed_parts(fp("t"), fp("t", cheaper))
    assert budget_parts == ["settings_digest", "task_budget"]
    w.record(
        "fingerprint parts moved by one change each",
        prompt_file=prompt_parts,
        code_file=code_parts,
        budget=budget_parts,
        parts=sorted(fingerprint.comparison_key(before)),
        checkout_dirty=[before["checkout"]["dirty"], after["checkout"]["dirty"]],
        format=before["format"],
    )
    w.write_artifact("p3_eval_fingerprint")


def test_resume_refuses_a_changed_fingerprint(tmp_path, monkeypatch):
    """A run that stopped cannot be resumed with another per-task budget."""
    w = _world(tmp_path, monkeypatch)
    _use(monkeypatch, w, Script(w, crash_in="b-pass.1"))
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
    assert [r["attempt_id"] for r in _rows(w, run_id)] == ["a-cap.1"]
    w.record("resume with a changed budget", exit_code=code,
             err=err.strip().replace(run_id, "<run>"))  # fmt: skip
    w.write_artifact("p3_eval_run_resume_refused")


def test_contamination_probes_flagged(tmp_path, monkeypatch):
    """Fix round 1: a `..` walk out of the own state dir to the live db, a
    relative path into the live repo and `~/...` into it are each flagged;
    the attempt's own workspace still is not."""
    w = _world(tmp_path, monkeypatch)
    _use(monkeypatch, w, Script(w, probes=("b-pass.1",)))
    code, _, err = _eval_run(w, "--yes", "--tasks", "b-pass")
    assert code == 0, err
    [row] = _rows(w, _runs(w)[0])
    assert row["outcome"] == "passed"
    assert row["contaminated"] is True and row["counted"] is False
    live_db = load_config(w.cfg).settings.db_path
    tools = sorted(
        {
            (c["where"], Path(c["path"]).name)
            for c in row["contamination"]
            if c["where"].startswith("tool ")
        }
    )
    # call 1 is the own-workspace Read: not flagged; calls 2-7 are the probes
    assert tools == sorted(
        [
            ("tool Read (call 2)", live_db.parent.name),
            ("tool Bash (call 3)", "fixture"),
            ("tool Read (call 4)", "fixture"),
            ("tool Bash (call 5)", "fixture"),
            ("tool mcp__files__read (call 6)", "fixture"),
            ("tool Bash (call 7)", "fixture"),
        ]
    )
    w.record("six dodges, each flagged", findings=tools,
             counted=row["counted"])  # fmt: skip
    w.write_artifact("p3_eval_run_contamination")


def test_max_usd_bounds_spend(tmp_path, monkeypatch):
    """Fix round 1: (a) one attempt's cap is clamped to --max-usd at plan
    time; (b) crashed spend counts, and a resume past --max-usd refuses;
    R22 (fix round 2): the refused resume finishes the run, the rest
    `not_run`."""
    w = _world(tmp_path, monkeypatch)
    # (a) b-pass's own cap is 0.50; --max-usd 0.25 clamps it: its 0.30 plan
    # reaches the cap, and d-late never starts
    _use(monkeypatch, w, Script(w))
    code, out, err = _eval_run(w, "--yes", "--tasks", "b-pass", "d-late", max_usd=0.25)
    assert code == 0, err
    [a_run] = _runs(w)
    rows = _rows(w, a_run)
    assert [(r["attempt_id"], r["outcome"]) for r in rows] == [
        ("b-pass.1", "not_delivered:cap"),
        ("d-late.1", "not_run"),
    ]
    fp = _run_json(w, a_run)["fingerprint"]
    assert fp["task_budget"]["max_task_cost_usd"] == 0.25
    # (b) crash in c-reads-live's build: rows 0.60 + 0.30, crashed 0.30
    before = _runs(w)
    _use(monkeypatch, w, Script(w, crash_in="c-reads-live.1"))
    with pytest.raises(Crash):
        _eval_run(w, "--yes")
    b_run = _new_run(w, before)
    code, out, err = run_cli(
        "eval", "run", "--resume", b_run, "--yes", "--config", str(w.cfg)
    )
    assert code == 2, out
    assert "--max-usd 1.00 reached" in err and "spent 1.20" in err
    finished = [(r["attempt_id"], r["outcome"]) for r in _rows(w, b_run)]
    assert finished == [
        ("a-cap.1", "not_delivered:cap"),
        ("b-pass.1", "passed"),
        ("c-reads-live.1", "not_run"),
        ("d-late.1", "not_run"),
    ]
    run_b = _run_json(w, b_run)
    assert run_b["status"] == "finished"
    assert [c["attempt_id"] for c in run_b["crashed"]] == ["c-reads-live.1"]
    events = [
        r["event"] for r in ledger.ledger_rows(_eval_dir(w)) if r["run_id"] == b_run
    ]
    assert events == ["started", "finished"]
    reasons = {r["reason"] for r in _rows(w, b_run) if r["outcome"] == "not_run"}
    w.record(
        "--max-usd bounds spend",
        clamped=[(r["attempt_id"], r["outcome"]) for r in rows],
        task_budget_usd=fp["task_budget"]["max_task_cost_usd"],
        resume_refused=err.strip().replace(b_run, "<run>"),
        finished_rows=finished,
        not_run_reasons=sorted(reasons),
        ledger=events,
    )
    w.write_artifact("p3_eval_run_max_usd")


def test_warm_facts_do_not_depend_on_outcome(tmp_path, monkeypatch):
    """Fix round 1 (R10): each task's lock digest is computed from the task
    at plan time, so a task stopped at its cap (never scored past the warm)
    has the same fingerprint digest as one that was warmed."""
    w = _world(tmp_path, monkeypatch, locks=True)
    _use(monkeypatch, w, Script(w))
    code, _, err = _eval_run(w, "--yes", "--tasks", "a-cap", "b-pass", max_usd=5.0)
    assert code == 0, err
    [run_id] = _runs(w)
    by = {r["attempt_id"]: r for r in _rows(w, run_id)}
    warm = _run_json(w, run_id)["fingerprint"]["warm"]["tasks"]
    es = taskset.load_set(w.set_dir)
    repo = load_config(w.cfg).repo("fixture").path
    expect = {
        t.id: score.task_lock_sha256(t, repo)
        for t in es.tasks
        if t.id in ("a-cap", "b-pass")
    }
    assert warm == expect and None not in expect.values()
    assert warm["a-cap"] == warm["b-pass"]  # the same files at the same start
    assert by["b-pass.1"]["score"]["lock_sha256"] == warm["b-pass"]
    assert by["b-pass.1"]["warmed"] is True
    assert by["a-cap.1"]["outcome"] == "not_delivered:cap"
    assert by["a-cap.1"]["score"]["lock_sha256"] is None  # never warmed
    assert by["a-cap.1"]["warmed"] is False
    # fix round 2: a reference_deps/ the scorer refuses (infra) is a marker
    # in the digest, never "no lockfiles"
    bad = w.set_dir / "tasks" / "d-late" / taskset.REFERENCE_DEPS
    bad.mkdir()
    (bad / "notes.txt").write_text("not a dependency file\n")
    tasks = {t.id: t for t in taskset.load_set(w.set_dir).tasks}
    bad_lock = score.task_lock_sha256(tasks["d-late"], repo)
    assert score.task_lock_sha256(tasks["c-reads-live"], repo) is None
    assert bad_lock is not None and bad_lock not in warm.values()
    w.record(
        "warm facts from the task, not the outcome",
        fingerprint_warm=warm,
        rows=[_facts(r) for r in by.values()],
        refused_reference_deps_digest=bad_lock is not None,
    )
    w.write_artifact("p3_eval_run_warm_facts")


def test_server_mode_refused_before_anything(tmp_path, monkeypatch):
    """Fix round 1 (R5): server mode is refused before the plan is printed;
    nothing is written."""
    import io

    w = _world(tmp_path, monkeypatch)
    live = load_config(w.cfg)
    config = live.model_copy(
        update={"settings": live.settings.model_copy(update={"worker_user": "sbw"})}
    )
    script = Script(w)
    out, err = io.StringIO(), io.StringIO()
    opts = runner.RunOptions(set_path=w.set_dir, yes=True)
    code = runner.run_eval(config, opts, _eval_dir(w), _boundaries(w, script), out, err)
    assert code == 2 and out.getvalue() == ""
    assert "laptop mode only" in err.getvalue()
    assert not _eval_dir(w).joinpath(ledger.RUNS).exists()
    assert not _eval_dir(w).joinpath(runner.LOCK).exists()
    assert script.runtimes == {}
    w.record("server mode", exit_code=code, err=err.getvalue().strip())
    w.write_artifact("p3_eval_run_server_mode")


def test_attempt_crashed_twice_is_infra(tmp_path, monkeypatch):
    """Fix round 1: an attempt that crashed twice is not tried a third time."""
    w = _world(tmp_path, monkeypatch)
    _use(monkeypatch, w, Script(w, crash_in="b-pass.1"))
    with pytest.raises(Crash):
        _eval_run(w, "--yes", "--tasks", "b-pass", "d-late", max_usd=5.0)
    [run_id] = _runs(w)
    resume = ("eval", "run", "--resume", run_id, "--yes", "--config", str(w.cfg))
    _use(monkeypatch, w, Script(w, crash_in="b-pass.1"))
    with pytest.raises(Crash):
        run_cli(*resume)
    _use(monkeypatch, w, Script(w))
    code, _, err = run_cli(*resume)
    assert code == 0, err
    rows = _rows(w, run_id)
    assert [(r["attempt_id"], r["outcome"]) for r in rows] == [
        ("b-pass.1", "infra"),
        ("d-late.1", "passed"),
    ]
    assert rows[0]["infra_reason"] == "the attempt crashed 2 times; not run again"
    crashed = [c["dir"] for c in _run_json(w, run_id)["crashed"]]
    assert crashed == ["b-pass.1.crashed-1", "b-pass.1.crashed-2"]
    w.record(
        "crashed twice: infra, then the next attempt",
        rows=[_facts(r) for r in rows],
        infra_reason=rows[0]["infra_reason"],
        crashed=crashed,
    )
    w.write_artifact("p3_eval_run_crashed_twice")


def test_attempt_past_wall_limit_is_infra(tmp_path, monkeypatch):
    """Final review: an attempt that runs past `eval_attempt_max_minutes` is
    recorded `infra`, and the next attempt still runs."""
    w = _world(tmp_path, monkeypatch)
    script = Script(w)
    now = [0.0]

    def hang(s: runner.Session) -> None:
        if s.attempt_id == "b-pass.1":  # a hung agent: the clock jumps 3 hours
            now[0] += 3 * 3600
        else:
            script.poll(s)

    def make(config):
        b = _boundaries(w, script)
        b.on_poll, b.clock = hang, lambda: now[0]
        return b

    monkeypatch.setattr(runner, "default_boundaries", make)
    before = _runs(w)
    code, _, err = _eval_run(w, "--yes", "--tasks", "b-pass", "d-late", max_usd=5.0)
    assert code == 0, err
    rows = _rows(w, _new_run(w, before))
    assert [(r["attempt_id"], r["outcome"]) for r in rows] == [
        ("b-pass.1", "infra"),
        ("d-late.1", "passed"),
    ]
    assert "120 minute wall-clock limit" in rows[0]["infra_reason"]
    assert rows[0]["counted"] is False
    w.record("wall limit", reasons=[r.get("infra_reason") for r in rows])
    w.write_artifact("p3_eval_run_wall_limit")
