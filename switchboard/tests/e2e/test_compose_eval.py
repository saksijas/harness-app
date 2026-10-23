"""031 Task 12: the eval set and the gate against Deliver (B-R23, F21, F24).

`switchboard eval run --workflow b` runs a set's delivery tasks as composed
tasks: the eval instance's orchestrator (ComposeBrain here, the real
ClaudeBrain live) composes each one from one user wake, the eval operator
tends its questions, and Core's publishes land in the instance's capture
(`compose.publish.ComposeCapture`) instead of on GitHub. `interrupts`
counts both workflows' interrupts without `pr.ready` and `pr.merged`, and
`switchboard eval gate B --against D` says whether B may replace Deliver.

Ways this could lie, written down before the code:
1. B reaches GitHub from an eval (a protection read, a push, a PR list or
   create, verify_pr): every gh call of the instance but the login check
   is recorded and must be none, and the capture holds the pushed `sb/`
   head;
2. the capture seam weakens the floor: a push before the plan approval from
   a worker wake, a secret in the range (even on the operator's message), a
   CI file without the operator's answer, or a push that is not a
   fast-forward of the last capture is captured anyway;
3. the metric counts different things per workflow (B's `pr.ready`
   counted, or Deliver's plan approval not), so the gate compares unlike
   numbers;
4. the score reads another head than the captured one;
5. a Deliver run changes: `workflow` appears in its run.json or its
   fingerprint, or its comparison key moves;
6. the B instance's orchestrator writes outside its state dir (its cwd,
   attachments, mockups) or talks to the world (connectors, Telegram,
   Linear);
7. the gate passes on unpaired runs, another set, split or repeat, an
   unfinished run, too few tasks, the wrong workflow, or an old Deliver run
   whose rows have no `interrupts` (read as 0);
8. the committed set is not frozen, has fewer than 10 held-out tasks, or its
   gate paths miss a prompt module.
"""

import io
import json
import shlex
import sqlite3
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from switchboard.compose import records as compose_records
from switchboard.config import load_config
from switchboard.evals import (
    answers,
    fingerprint,
    freeze,
    gate,
    ledger,
    runner,
    taskset,
)
from switchboard.evals import capture as capture_mod
from switchboard.evals import cli as eval_cli
from switchboard.orchestrator.policy import TASK_WAKE
from switchboard.runtimes.fake import FakeRuntime
from switchboard.workflow import records
from tests.e2e.compose_harness import Rule
from tests.e2e.m4_harness import commit_files, git
from tests.e2e.m4r_harness import M4RAgents, TickGate
from tests.e2e.m4s_security_harness import run_cli
from tests.e2e.p3_harness import (
    C1_FILES,
    EvalDriver,
    P3World,
    compose_brains,
)
from tests.fakes.check_runner import DirectCheckRunner

PY = sys.executable
REPO = Path(__file__).resolve().parents[3]
PROMPTS = {
    "switchboard/src/switchboard/orchestrator/prompt.py",
    "switchboard/src/switchboard/compose/prompt.py",
}
HIDDEN = "tests/test_hidden_mul.py"
HIDDEN_TEST = (
    "from calc import mul\n\n\n"
    "def test_hidden_mul():\n"
    "    assert mul(2, 3) == 6\n"
    "    assert mul(-1, 4) == -4\n"
)
PLAN_PATH = "docs/plans/mul.md"
PLAN = "# Add mul\n\nmul(a, b) in calc.py, with its test.\n"
FAKE_AWS_KEY = "AWS_SECRET_ACCESS_KEY=AKIAQ3XJ5V7N2K8M4P6R\n"  # compose_publish's
CI_FILE = ".github/workflows/ci.yml"
CI_TEXT = "on: push\njobs: {}\n"
TASK = "b-pass"


# --- the world and the scripted agents and orchestrator -----------------------------


def _world(tmp_path, monkeypatch, answers: dict | None = None) -> P3World:
    w = P3World(tmp_path, monkeypatch)
    w.start()  # the live daemon makes its database, then stops
    w.stop()
    d = w.write_task(
        TASK,
        validation={
            "commands": [f"{shlex.quote(PY)} -m pytest -q -p no:cacheprovider tests"]
        },
        accept={
            "commands": [
                f"{shlex.quote(PY)} -m pytest -q -p no:cacheprovider {HIDDEN}"
            ],
            "done": "the hidden test passes",
        },
        answers=answers,
    )
    (d / "accept" / "test_mul.py").unlink()
    (d / "accept" / "tests").mkdir()
    (d / "accept" / HIDDEN).write_text(HIDDEN_TEST)
    w.write_set(defaults={"budget": {"max_usd": 0.5}})
    code, _, err = run_cli(
        "eval", "freeze", "--set", str(w.set_dir), "--config", str(w.cfg)
    )
    assert code == 0, err
    return w


def compose_script() -> list[Rule]:
    """The orchestrator of a composed eval task, as a real one would act: the
    operator's wake spawns a build agent; once the agent is idle, the plan it
    committed goes to the operator; on the approval, Core pushes the agent's
    branch, opens the task's PR and finishes with it (worker wakes)."""

    def first(v) -> str:
        return v.text.split("\n", 1)[0]

    return [
        Rule(
            lambda v: v.kind == "user_message" and "Compose task" in v.text,
            [
                (
                    "spawn_agent",
                    {
                        "task": "$task",
                        "runtime": "claude",
                        "capability": "build",
                        "brief": f"Commit the plan at {PLAN_PATH}, then build.",
                    },
                )
            ],
        ),
        Rule(
            lambda v: v.kind == TASK_WAKE and "compose.wait_met" in first(v),
            [
                (
                    "request_plan_approval",
                    {"task": "$task", "plan_ref": f"$agent:1:{PLAN_PATH}"},
                )
            ],
        ),
        Rule(
            lambda v: (
                v.kind == TASK_WAKE
                and "the plan approval" in first(v)
                and first(v).endswith(": approve")
            ),
            [
                ("push_branch", {"task": "$task", "agent_id": "$agent:1"}),
                ("open_pr", {"task": "$task", "title": "Add mul", "body": "mul()"}),
                (
                    "finish",
                    {"task": "$task", "outcome": "pr", "pr_url": "eval-capture:$task"},
                ),
            ],
        ),
    ]


class _On:
    """M4's `Agents` surface on a running attempt."""

    def __init__(self, s: runner.Session, w: P3World, runtimes: dict) -> None:
        self.call, self.settle = s.call, s.settle
        self.core, self.manager = s.core, s.manager
        self.clock, self.runtimes = w.clock, runtimes


class Script:
    """Every attempt's scripted agents: Deliver's plan, build (C1's solution)
    and review; a composed task's build agent, which commits PLAN and C1's
    solution (and `extra` files) once Core armed the task's wait (the end
    of the operator's turn), then ends its turn."""

    def __init__(self, w: P3World, extra: dict[str, str] | None = None) -> None:
        self.w = w
        self.extra = dict(extra or {})
        self.runtimes: dict = {}
        self.handled: set[str] = set()
        self.brain_factory, self.brains = compose_brains(compose_script)

    def make_runtimes(self) -> dict:
        self.w.gate = TickGate()  # the eval daemon's tick never runs
        self.runtimes = {"claude": FakeRuntime(), "codex": FakeRuntime()}
        return self.runtimes

    def poll(self, s: runner.Session) -> None:
        self.w.watch_instance(s.instance)
        wf = s.call(records.get_workflow, s.core, s.wf_id)
        if wf.kind == "composed":
            self._compose(s, wf.task_id)
            return
        step = s.call(records.open_step, s.core, s.wf_id)
        if step is None or step.state != "running" or step.id in self.handled:
            return
        run = s.call(records.run_for_step, s.core, step.id)
        if run is None:
            return
        self.handled.add(step.id)
        a = M4RAgents(_On(s, self.w, self.runtimes))  # type: ignore[arg-type]
        if step.kind == "plan":
            a.plan(run, criteria=["mul multiplies"], summary="Add mul().")
        elif step.kind == "build":
            a.build(run, files=dict(C1_FILES), message="add mul() and its test")
        elif step.kind == "review":
            a.review(run)
        a.finish(run)

    def _compose(self, s: runner.Session, task_id: str) -> None:
        def ready() -> list[tuple[str, str, str]]:
            if compose_records.armed_wait(s.core, task_id) is None:
                return []
            return [
                (
                    ag.agent_id,
                    str(ag.run_id),
                    str(s.core.get_task(ag.agent_id).worktree),
                )
                for ag in compose_records.agents(s.core, task_id, live_only=True)
                if ag.state == "running" and ag.run_id not in self.handled
            ]

        for agent_id, run_id, worktree in s.call(ready):
            self.handled.add(run_id)
            commit_files(Path(worktree), {PLAN_PATH: PLAN}, "the plan", self.w.clock)
            files = {**C1_FILES, **self.extra}
            commit_files(Path(worktree), files, "add mul()", self.w.clock)
            s.call(s.manager.turn_finished, run_id, f"{agent_id}: plan and mul()")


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
        now=lambda: datetime(2026, 10, 23, 12, 0, tzinfo=UTC),
        versions=lambda: {"claude_agent_sdk": "test", "claude_cli": "test"},
        brain_factory=script.brain_factory,
    )


def _use(monkeypatch, w: P3World, script: Script) -> None:
    monkeypatch.setattr(runner, "default_boundaries", lambda c: _boundaries(w, script))


def _eval_run(w: P3World, *extra: str):
    return run_cli(
        "eval", "run", "--set", str(w.set_dir), "--split", "dev",
        "--max-usd", "1.0", "--config", str(w.cfg), *extra,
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
        "failure_kind", "operator_questions", "workflow", "workflow_status",
        "interrupts", "operator_ask_publishes", "cycles_used", "fixups",
        "rebuilds", "plan_revisions", "restarts", "stalls", "tokens",
        "cost_usd", "cost_complete", "runtimes", "review_verdict", "accept",
        "task_digest", "format",
    )  # fmt: skip
    out = {k: row[k] for k in keep if k in row}
    out["score"] = {k: row["score"][k] for k in ("outcome", "delivery", "source")}
    return out


def _inside(path: Path, root: Path) -> bool:
    path, root = path.resolve(), root.resolve()
    return path == root or root in path.parents


# --- the synthetic runs of the gate ------------------------------------------------

SET = {"name": "gate-set", "version": 1, "digest": "sha256:set",
       "held_out_digest": "sha256:held"}  # fmt: skip
TASKS = [f"t{n:02d}" for n in range(1, 11)]


def _row(run_id: str, task: str, repeat: int, workflow: str, **over) -> dict:
    row = {
        "run_id": run_id, "attempt_id": f"{task}.{repeat}", "task_id": task,
        "repeat": repeat, "kind": "delivery", "task_digest": f"sha256:{task}",
        "split": "held_out", "outcome": "passed", "counted": True,
        "contaminated": False, "cost_usd": 1.0, "interrupts": 1,
    }  # fmt: skip
    if workflow == "b":
        row.update(workflow="b", operator_ask_publishes=0)
    row.update(over)
    return {k: v for k, v in row.items() if v is not None}


def write_run(
    eval_dir: Path,
    run_id: str,
    workflow: str,
    rows: list[dict] | None = None,
    *,
    status: str = "finished",
    split: str = "held_out",
    repeat: int = 1,
    set_digest: str = "sha256:set",
    tasks: list[str] = TASKS,
    **over,
) -> str:
    """A finished run of `workflow` on SET: every task passes at $1.00 with
    one interrupt, unless `rows` or `over` (applied to every row) say
    otherwise."""
    options = {"set_path": "/sets/gate", "split": split, "tasks": None,
               "repeat": repeat, "parallel": 1, "max_usd": 50.0,
               "exclusive": False, "kind": "delivery"}  # fmt: skip
    fp = {"set": {**SET, "digest": set_digest}}
    if workflow == "b":
        options["workflow"] = "b"
        fp["workflow"] = "b"
    d = ledger.run_dir(eval_dir, run_id)
    record = {"run_id": run_id, "status": status, "options": options}
    ledger.write_json(d / ledger.RUN_JSON, {**record, "fingerprint": fp})
    if rows is None:
        rows = [
            _row(run_id, t, n, workflow, **over)
            for n in range(1, repeat + 1)
            for t in tasks
        ]
    for r in rows:
        ledger.append_jsonl(d / ledger.RESULTS, r)
    return run_id


def _pair(tmp_path: Path, name: str, b: dict, d: dict | None = None) -> Path:
    eval_dir = tmp_path / name
    write_run(eval_dir, "b", "b", **b)
    write_run(eval_dir, "d", "deliver", **(d or {}))
    return eval_dir


def _gate_cli(eval_dir: Path) -> tuple[int, str, str]:
    """`switchboard eval gate b --against d`'s printing and exit code."""
    out, err = io.StringIO(), io.StringIO()
    code = eval_cli.gate_main(eval_dir, "b", "d", out, err)
    return code, out.getvalue(), err.getvalue()


def _with(run_id: str, workflow: str, per_task: dict[str, dict]) -> list[dict]:
    return [_row(run_id, t, 1, workflow, **per_task.get(t, {})) for t in TASKS]


OK_B: dict = {}
DELIVER: dict = {}
# B fails one more task than Deliver
WORSE_SUCCESS = {"rows": _with("b", "b", {"t01": {"outcome": "failed"}})}
# B's median cost is Deliver's x 1.11, and x 1.09
COST_PLUS_11PCT = {"cost_usd": 1.11}
COST_PLUS_9PCT = {"cost_usd": 1.09}
# B interrupts twice on one task
MORE_INTERRUPTS = {"rows": _with("b", "b", {"t03": {"interrupts": 2}})}


# --- the scenarios ------------------------------------------------------------------


def test_eval_run_with_workflow_b_records_interrupts(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch)
    live_before = w.live_db_snapshot()
    script = Script(w)
    _use(monkeypatch, w, script)
    code, out, err = _eval_run(w, "--workflow", "b", "--yes")
    assert code == 0, err
    [run_id] = _runs(w)
    [row] = _rows(w, run_id)
    assert row["workflow"] == "b", row
    assert row["outcome"] == "passed" and row["counted"], row
    assert row["interrupts"] == 1 and row["operator_ask_publishes"] == 0
    assert row["workflow_status"] == "delivered"
    run = _run_json(w, run_id)
    assert run["options"]["workflow"] == "b"
    assert run["fingerprint"]["workflow"] == "b"
    # F21: nothing reached GitHub; the capture holds the task's sb/ head
    assert w.github_calls() == []
    pushes = w.captured_pushes()
    assert pushes and pushes[-1]["branch"].startswith("sb/")
    [inst] = w.eval_instances
    cap = capture_mod.read_capture(inst.capture_dir, row_task(inst))
    assert cap is not None and cap["head_sha"] == pushes[-1]["head_sha"]
    assert row["score"]["candidate_sha"] == cap["head_sha"]
    assert cap["pr"]["head_sha"] == cap["head_sha"] and cap["pr"]["draft"] is False
    # B's pr.ready exists but is not counted (as Deliver's is not)
    kinds = interrupt_kinds(inst)
    assert kinds == ["compose.plan_ready", "pr.ready"], kinds
    # P-6: compose on, intake off, no connectors, every orchestrator path in
    # the instance's state dir; Telegram and Linear off
    s = inst.config.settings
    assert s.orchestrator_on and s.compose.enabled and not s.compose.intake
    assert s.connectors.claude == [] and s.connectors.codex == []
    assert s.telegram_chat_id is None and s.linear_config_dir is None
    for path in (s.orchestrator_dir, s.attachments_dir, s.mockups_dir):
        assert _inside(path, inst.state_dir), path
    assert w.live_db_snapshot() == live_before
    # the brain's calls, all through the real tools
    [brain] = script.brains
    calls = [(c["tool"], c["is_error"]) for c in brain.brain_calls]
    assert calls == [
        ("spawn_agent", False), ("request_plan_approval", False),
        ("push_branch", False), ("open_pr", False), ("finish", False),
    ]  # fmt: skip
    plan_lines = out.splitlines()[:2]
    assert plan_lines[0].endswith("--workflow b"), plan_lines

    # the gate on a synthetic pair in the live eval dir: B within the band
    write_run(_eval_dir(w), "gate-b", "b", **COST_PLUS_9PCT)
    write_run(_eval_dir(w), "gate-d", "deliver")
    gcode, gout, gerr = run_cli(
        "eval", "gate", "gate-b", "--against", "gate-d", "--config", str(w.cfg)
    )
    assert gcode == 0, gerr
    w.record("eval run --workflow b: the plan", lines=plan_lines)
    w.record(
        "the B row",
        row=_facts(row),
        brain_calls=calls,
        interrupt_items=kinds,
        github_calls=w.github_calls(),
    )
    w.record(
        "the capture",
        pushes=[
            {k: p[k] for k in ("branch", "head_sha", "source_task")} for p in pushes
        ],
        head=cap["head_sha"],
        branch=cap["branch"],
        pr={k: cap["pr"][k] for k in ("title", "draft", "head_sha", "url")},
        scored=row["score"]["candidate_sha"],
    )
    w.record("eval gate b --against d", exit_code=gcode, out=gout.splitlines())
    w.write_artifact("compose_eval")


def _db(inst, sql: str) -> list[sqlite3.Row]:
    """Rows of a closed eval instance's database (read-only)."""
    conn = sqlite3.connect(f"file:{inst.state_dir / 'sb.db'}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def row_task(inst) -> str:
    """The one composed task of an eval instance."""
    [r] = _db(inst, "SELECT task_id FROM composed_tasks")
    return r["task_id"]


def interrupt_kinds(inst) -> list[str]:
    """Every interrupt item of the instance and the kind of every question
    it asked (the gate's item is written when a channel posts it; the eval
    instance has none)."""
    items = _db(
        inst,
        "SELECT event_kind FROM attention_items WHERE decision = 'interrupt'"
        " ORDER BY created_at, rowid",
    )
    plans = _db(
        inst,
        "SELECT json_extract(body_json, '$.compose') AS compose,"
        " json_extract(body_json, '$.gate') AS gate FROM workflow_questions"
        " ORDER BY created_at, rowid",
    )
    asked = [
        "compose.plan_ready" if p["compose"] == "plan" else "deliver.plan_approval"
        for p in plans
        if p["compose"] == "plan" or p["gate"] == "plan"
    ]
    return sorted(asked + [r["event_kind"] for r in items])


def test_deliver_and_b_count_the_same_kinds(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch)
    script = Script(w)
    _use(monkeypatch, w, script)
    code, _, err = _eval_run(w, "--yes")
    assert code == 0, err
    [d_run] = _runs(w)
    [d_row] = _rows(w, d_run)
    code, _, err = _eval_run(w, "--workflow", "b", "--yes")
    assert code == 0, err
    [b_run] = [r for r in _runs(w) if r != d_run]
    [b_row] = _rows(w, b_run)
    assert d_row["outcome"] == b_row["outcome"] == "passed"
    assert d_row["interrupts"] == b_row["interrupts"] == 1
    assert "workflow" not in d_row and b_row["workflow"] == "b"
    d_inst, b_inst = w.eval_instances
    d_kinds, b_kinds = interrupt_kinds(d_inst), interrupt_kinds(b_inst)
    assert "deliver.plan_approval" in d_kinds and "compose.plan_ready" in b_kinds
    assert "pr.ready" in b_kinds  # there, and not counted
    w.record(
        "the same kinds counted",
        deliver=(d_row["interrupts"], d_kinds),
        b=(b_row["interrupts"], b_kinds),
    )


def test_b_capture_keeps_the_floor(tmp_path, monkeypatch):
    """Inside an eval instance every check of a live B push runs; only the
    protection read, the push and the PR lookup become the capture."""
    w = _world(tmp_path, monkeypatch)
    factory, _ = compose_brains(list)
    d = EvalDriver(w, tmp_path / "eval-state", workflow="b", brain_factory=factory)
    try:
        t = d.admit_composed("Add mul", "Add mul(a, b) to calc.py, with a test.")
        [spawned] = d.brain_wake(
            "user_message", t,
            [("spawn_agent", {"task": t, "runtime": "claude", "capability": "build",
                              "brief": "build it"})],
        )  # fmt: skip
        assert not spawned["is_error"], spawned
        agent = json.loads(spawned["result"])["agent_id"]
        wt = Path(d.call(d.core.get_task, agent).worktree)
        commit_files(wt, {PLAN_PATH: PLAN}, "the plan", w.clock)
        commit_files(wt, dict(C1_FILES), "add mul()", w.clock)
        push = ("push_branch", {"task": t, "agent_id": agent})

        # 1. a worker wake, before the plan approval: refused, nothing captured
        [early] = d.brain_wake(TASK_WAKE, t, [push])
        assert early["is_error"] and "plan" in early["result"], early
        assert d.captured(t) is None
        # 2. a secret in the range: refused even on the operator's message
        good = git("rev-parse", "HEAD", cwd=wt)
        commit_files(wt, {"settings.env": FAKE_AWS_KEY}, "settings", w.clock)
        [secret] = d.brain_wake("user_message", t, [push])
        assert secret["is_error"] and "secret" in secret["result"], secret
        assert d.captured(t) is None
        git("reset", "-q", "--hard", good, cwd=wt)
        # 3. the plan approved by the eval operator, then a CI file: the CI
        # question, allowed by default, and the capture holds that SHA
        ask = {"task": t, "plan_ref": f"{agent}:{PLAN_PATH}"}
        [asked] = d.brain_wake(TASK_WAKE, t, [("request_plan_approval", ask)])
        assert not asked["is_error"], asked
        op = answers.EvalOperator(
            d.manager, answers.AnswerPolicy(None), runner=d.instance.gh
        )
        [approved] = d.call(op.tend_composed, t)
        assert approved["kind"] == "plan_gate" and approved["action"] == "approve"
        d.settle()
        commit_files(wt, {CI_FILE: CI_TEXT}, "ci", w.clock)
        ci_sha = git("rev-parse", "HEAD", cwd=wt)
        [ci] = d.brain_wake(TASK_WAKE, t, [push])
        assert not ci["is_error"] and json.loads(ci["result"])["status"] == "asked", ci
        assert d.captured(t) is None
        [allowed] = d.call(op.tend_composed, t)
        assert allowed["kind"] == "ci_question" and allowed["action"] == "allow"
        assert op.stop is None
        cap = d.captured(t)
        assert cap is not None and cap["head_sha"] == ci_sha
        # one PR per task, as live: a second open_pr is refused
        pr = ("open_pr", {"task": t, "title": "Add mul", "body": "mul()"})
        first, second = d.brain_wake(TASK_WAKE, t, [pr, pr])
        assert not first["is_error"], first
        assert second["is_error"] and "no second PR" in second["result"], second
        # 4. the task says `ci_question: deny`: a new CI commit is not captured
        commit_files(wt, {CI_FILE: CI_TEXT + "# again\n"}, "ci again", w.clock)
        [again] = d.brain_wake(TASK_WAKE, t, [push])
        assert json.loads(again["result"])["status"] == "asked", again
        deny = answers.EvalOperator(
            d.manager,
            answers.AnswerPolicy({"ci_question": "deny"}),
            runner=d.instance.gh,
        )
        [denied] = d.call(deny.tend_composed, t)
        assert denied["kind"] == "ci_question" and denied["action"] == "deny"
        assert deny.stop == "gated"
        assert d.captured(t)["head_sha"] == ci_sha
        # 5. not a fast-forward of the last capture: refused
        git("reset", "-q", "--hard", good, cwd=wt)
        commit_files(wt, {"calc.py": C1_FILES["calc.py"] + "\n# other\n"}, "x", w.clock)
        [forked] = d.brain_wake(TASK_WAKE, t, [push])
        assert forked["is_error"] and "not a fast-forward" in forked["result"], forked
        assert d.captured(t)["head_sha"] == ci_sha
        assert d.github_calls() == []
        w.record(
            "the floor inside an eval instance",
            early=early["result"][:80],
            secret=secret["result"][:60],
            ci_allowed=allowed,
            ci_denied=denied,
            forked=forked["result"][:60],
            pushes=len(d.captured(t)["pushes"]),
        )
    finally:
        d.close()


def test_set_yaml_is_frozen_with_ten_held_out_tasks_and_gate_paths(tmp_path):
    es = taskset.load_set(REPO / "switchboard" / "evals")
    held = [t for t in es.tasks if t.spec.split == "held_out"]
    assert len(held) >= 10, len(held)
    assert es.spec.held_out_digest == es.held_out_digest()
    assert es.spec.split_frozen_at
    freeze.freeze(es, tmp_path, "031 gate")
    assert freeze.check_freeze(es, tmp_path) == []
    assert taskset.check(es, {"harness-app": REPO}) == []
    assert set(es.spec.gate_paths) >= PROMPTS


def test_gate_passes_and_fails_on_each_metric(tmp_path):
    """`gate_b` over a paired B and Deliver run (isolated). Ways it could
    fail, written before the code:
    1. a B that passes fewer tasks than Deliver passes;
    2. the cost band read wrong: B at exactly Deliver x 1.10 fails, or at
       x 1.11 passes (float rounding either way);
    3. more interrupts per task than Deliver's pass;
    4. a Deliver median cost of 0 divides, or lets any B cost pass;
    5. infra or contaminated rows counted as a pass or a fail;
    6. a B row that took the operator's-ask path (no plan approval) changes
       PASS or FAIL instead of being noted;
    7. the CLI exits 0 on FAIL."""
    for name, b, want in [
        ("ok", OK_B, True),
        ("worse", WORSE_SUCCESS, False),
        ("cost11", COST_PLUS_11PCT, False),
        ("cost9", COST_PLUS_9PCT, True),
        ("more", MORE_INTERRUPTS, False),
    ]:
        got = gate.gate_b(_pair(tmp_path, name, b, DELIVER), "b", "d")
        assert got.passed is want, (name, got)
    at_band = gate.gate_b(_pair(tmp_path, "band", {"cost_usd": 1.1}), "b", "d")
    assert at_band.passed and at_band.median_cost == (1.1, 1.0)
    zero = _pair(tmp_path, "zero", {"cost_usd": 0.01}, {"cost_usd": 0.0})
    assert not gate.gate_b(zero, "b", "d").passed
    free = _pair(tmp_path, "free", {"cost_usd": 0.0}, {"cost_usd": 0.0})
    assert gate.gate_b(free, "b", "d").passed
    # an infra and a contaminated B attempt are not counted (nor their task)
    extra = _with("b", "b", {"t01": {"outcome": "infra", "counted": False},
                             "t02": {"outcome": "passed", "contaminated": True,
                                     "counted": False}})  # fmt: skip
    twelve = [*TASKS, "t11", "t12"]
    more = [_row("b", t, 1, "b") for t in ("t11", "t12")]
    skipped = tmp_path / "skipped"
    write_run(skipped, "b", "b", extra + more, tasks=twelve)
    write_run(skipped, "d", "deliver", tasks=twelve)
    got = gate.gate_b(skipped, "b", "d")
    assert got.paired_tasks == 10 and got.passed, got
    # an operator's-ask publish is noted, never decides
    asked = _pair(
        tmp_path,
        "asked",
        {"rows": _with("b", "b", {"t04": {"operator_ask_publishes": 1}})},
    )
    noted = gate.gate_b(asked, "b", "d")
    assert noted.passed and noted.notes and "t04" in noted.notes[0]
    # the CLI: three rows and the verdict; 1 on FAIL
    code, out, err = _gate_cli(tmp_path / "worse")
    assert code == 1, (out, err)
    lines = out.splitlines()
    assert [ln.split()[0] for ln in lines[1:4]] == ["success", "median", "interrupts"]
    assert lines[-1] == "FAIL"
    code, out, _ = _gate_cli(tmp_path / "ok")
    assert code == 0 and out.splitlines()[-1] == "PASS"


def test_gate_refuses_unpaired_or_mismatched_runs(tmp_path):
    """`gate_b` refuses (GateError, CLI exit 2) rather than judge. Ways it
    could judge what it must not, written before the code:
    1. another set digest, split or repeat count on either side;
    2. a run that has not finished;
    3. fewer than 10 paired tasks;
    4. B named as Deliver or Deliver as B;
    5. an old Deliver row without `interrupts` read as 0;
    6. a run id that does not exist;
    7. more than 20% of the tasks ending infra on one side (B's breakage
       dropped from the pairing)."""
    cases = {
        "set": ({}, {"set_digest": "sha256:other"}, "set"),
        "split": ({}, {"split": "dev"}, "split"),
        "repeat": ({"repeat": 2}, {}, "repeat"),
        "unfinished": ({"status": "running"}, {}, "finished"),
        "few": ({"tasks": TASKS[:9]}, {"tasks": TASKS[:9]}, "10 paired"),
        "interrupts": ({}, {"interrupts": None}, "interrupts"),
    }
    for name, (b, d, word) in cases.items():
        eval_dir = _pair(tmp_path, name, b, d)
        with pytest.raises(gate.GateError, match=word):
            gate.gate_b(eval_dir, "b", "d")
    swapped = _pair(tmp_path, "swapped", {}, {})
    with pytest.raises(gate.GateError, match="workflow"):
        gate.gate_b(swapped, "d", "b")
    with pytest.raises(gate.GateError, match="workflow"):
        gate.gate_b(swapped, "b", "b")
    with pytest.raises(gate.GateError, match="no eval run"):
        gate.gate_b(swapped, "b", "nope")
    # 3 of 13 tasks infra in B (23%): refused, though 10 still pair
    thirteen = [*TASKS, "t11", "t12", "t13"]
    infra = {"outcome": "infra", "counted": False}
    broken = tmp_path / "broken"
    b_rows = [
        _row("b", t, 1, "b", **(infra if t in ("t11", "t12", "t13") else {}))
        for t in thirteen
    ]
    write_run(broken, "b", "b", b_rows, tasks=thirteen)
    write_run(broken, "d", "deliver", tasks=thirteen)
    with pytest.raises(gate.GateError, match="ended infra"):
        gate.gate_b(broken, "b", "d")
    code, out, err = _gate_cli(tmp_path / "set")
    assert code == 2 and out == "" and err.startswith("error: "), (out, err)


def test_deliver_eval_is_unchanged(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch)
    script = Script(w)
    _use(monkeypatch, w, script)
    code, out, err = _eval_run(w, "--yes")
    assert code == 0, err
    [run_id] = _runs(w)
    run = _run_json(w, run_id)
    assert "workflow" not in run["options"] and "workflow" not in run["fingerprint"]
    assert not out.splitlines()[0].endswith("--workflow b")
    [row] = _rows(w, run_id)
    assert "workflow" not in row and "operator_ask_publishes" not in row
    assert row["interrupts"] == 1
    # the comparison key is the one built before `workflow` existed
    es = taskset.load_set(w.set_dir)
    config = load_config(w.cfg)
    kw = dict(
        budget=config.settings.budget, budget_overrides={}, created_at="t",
        tool_versions={}, task_locks={},
        versions=lambda: {"claude_agent_sdk": "test", "claude_cli": "test"},
    )  # fmt: skip
    old = fingerprint.build(config, es, **kw)
    assert fingerprint.build(config, es, workflow="deliver", **kw) == old
    b = fingerprint.build(config, es, workflow="b", **kw)
    assert fingerprint.changed_parts(old, b) == ["workflow"]


def _stop(w: P3World, run_id: str) -> bytes:
    """The run made to look stopped (a crash): `running`; its run.json's
    bytes."""
    path = ledger.run_dir(_eval_dir(w), run_id) / ledger.RUN_JSON
    run = ledger.read_json(path)
    run.pop("format", None)
    ledger.write_json(path, dict(run, status="running"))
    return path.read_bytes()


def test_resume_keeps_its_workflow(tmp_path, monkeypatch):
    """P-4: `--resume` with another `--workflow` refuses and writes nothing;
    without `--workflow` it resumes the run's own workflow."""
    w = _world(tmp_path, monkeypatch)
    _use(monkeypatch, w, Script(w))
    code, _, err = _eval_run(w, "--yes")
    assert code == 0, err
    [d_run] = _runs(w)
    code, _, err = _eval_run(w, "--workflow", "b", "--yes")
    assert code == 0, err
    [b_run] = [r for r in _runs(w) if r != d_run]
    run_json = {
        r: ledger.run_dir(_eval_dir(w), r) / ledger.RUN_JSON for r in (d_run, b_run)
    }
    ledger_before = (_eval_dir(w) / ledger.LEDGER).read_bytes()
    refusals = {}
    for run_id, other in ((d_run, "b"), (b_run, "deliver")):
        before = _stop(w, run_id)
        code, out, err = run_cli(
            "eval", "run", "--resume", run_id, "--workflow", other, "--yes",
            "--config", str(w.cfg),
        )  # fmt: skip
        assert code == 2 and out == "", (out, err)
        assert err.count("\n") == 1 and f"not {other}" in err, err
        assert run_json[run_id].read_bytes() == before
        refusals[other] = err.strip().replace(run_id, "<run>")
    assert (_eval_dir(w) / ledger.LEDGER).read_bytes() == ledger_before
    # without --workflow: each resumes as itself (nothing left to run)
    for run_id, line_end in ((d_run, "--max-usd 1.00"), (b_run, "--workflow b")):
        code, out, err = run_cli(
            "eval", "run", "--resume", run_id, "--config", str(w.cfg)
        )
        assert code == 2 and "add --yes" in err, (out, err)
        assert out.splitlines()[0].endswith(line_end), out
    w.record("resume keeps its workflow", refusals=refusals)
    w.write_artifact("compose_eval_resume")


def test_ci_question_denied_ends_b_gated(tmp_path, monkeypatch):
    """The task says `ci_question: deny` and its agent commits a CI file: the
    push asks, the eval operator denies, and the attempt ends `gated` through
    finish(cancelled), with nothing captured and no GitHub call."""
    w = _world(tmp_path, monkeypatch, answers={"ci_question": "deny"})
    script = Script(w, extra={CI_FILE: CI_TEXT})
    _use(monkeypatch, w, script)
    started = time.monotonic()
    code, _, err = _eval_run(w, "--workflow", "b", "--yes")
    assert code == 0, err
    assert time.monotonic() - started < 120  # never the wall clock
    [run_id] = _runs(w)
    [row] = _rows(w, run_id)
    assert row["stop"] == "gated" and row["outcome"] == "not_delivered:gated", row
    assert row["counted"] is True and row["workflow_status"] == "cancelled"
    assert row["score"]["delivery"] == "gated"
    [inst] = w.eval_instances
    [task] = _db(inst, "SELECT t.status FROM tasks t JOIN composed_tasks c"
                       " ON c.task_id = t.id")  # fmt: skip
    assert task["status"] == "cancelled"
    [ended] = _db(inst, "SELECT finished_outcome FROM composed_tasks")
    assert ended["finished_outcome"] == "cancelled"
    agents = _db(inst, "SELECT a.state, t.status FROM compose_agents a"
                       " JOIN tasks t ON t.id = a.agent_id")  # fmt: skip
    assert [(a["state"], a["status"]) for a in agents] == [("stopped", "cancelled")]
    asked = _db(inst, "SELECT json_extract(data_json, '$.choice') AS c FROM events"
                      " WHERE kind = 'push_ci.answered'")  # fmt: skip
    assert [a["c"] for a in asked] == ["deny"]
    assert w.captured_pushes() == [] and w.github_calls() == []
    [brain] = script.brains
    w.record(
        "ci_question deny: gated",
        row=_facts(row),
        brain_calls=[(c["tool"], c["is_error"]) for c in brain.brain_calls],
        agents=[(a["state"], a["status"]) for a in agents],
    )
    w.write_artifact("compose_eval_gated")


def test_review_kind_with_workflow_b_refused(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch)
    code, _, err = _eval_run(w, "--workflow", "b", "--kind", "review", "--yes")
    assert code == 2 and "--workflow b" in err, err


def test_answers_ci_question_is_checked(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="ci_question"):
        answers.AnswerPolicy({"ci_question": "maybe"})
    assert answers.AnswerPolicy({"ci_question": "deny"}).allow_ci_question is False
    assert answers.AnswerPolicy(None).allow_ci_question is True
    assert answers.AnswerPolicy({"ci_question": "approve"}).allow_ci_question is True
    w = _world(tmp_path, monkeypatch)
    task_yaml = w.set_dir / "tasks" / TASK / "task.yaml"
    data = yaml.safe_load(task_yaml.read_text())
    data["answers"] = {"ci_question": "maybe"}
    task_yaml.write_text(yaml.safe_dump(data, sort_keys=False))
    code, _, err = run_cli("eval", "check", "--set", str(w.set_dir),
                           "--config", str(w.cfg))  # fmt: skip
    assert code == 2 and "ci_question" in err, err
