"""P3 Task 4: the answer policy (draft §3.4) and scoring (§3.2), on the
headless eval instance.

Each scenario runs a real delivery in an `EvalInstance` (fake runtimes,
scripted agents), lets `answers.EvalOperator` answer every question by the
policy, then scores the candidate with `score.score` from the mirror's copy
(the capture bundle or the eval clone), never the agent's workspace, with
the hidden overlay written over it and `accept.commands` run as argv in the
check runner (DirectCheckRunner stands in for the offline sandbox).

Ways the policy or the score could lie, written down before the code:
1. a solution that passes the visible validation but not the hidden tests
   scored `passed` (the overlay not written, or the agent's own tests run
   instead of the hidden ones);
2. the score read from the agent's workspace (an uncommitted file there
   changes the result) instead of the captured candidate;
3. a delivery stopped at the cycle cap reported `failed_acceptance`, or not
   scored at all (the draft: a draft left at the cap is still scored);
4. a decision question left waiting, answered with something other than
   the fixed text, or not counted;
5. the agent-config gate allowed by default (it must be refused, `gated`);
6. an accept command run through a shell (`;` or `$(...)` in it acting);
7. any `accept.*` text (commands, done, overlay content) in the brief, a
   prompt or the workspace (R8);
8. dependencies the offline sandbox cannot install, with nothing warmed,
   reported `failed_acceptance` instead of `infra` (R10); a failed warm
   likewise;
9. the warm step not recorded (whether it ran, the lockfile hash).
"""

import asyncio
import re
import shlex
import sys
from pathlib import Path

import yaml

from switchboard.evals import answers, score, taskset
from switchboard.evals import capture as capture_mod
from tests.e2e.m4_harness import commit_files, git
from tests.e2e.p3_harness import C1_FILES, EvalDriver, P3World
from tests.fakes.check_runner import DirectCheckRunner

PY = sys.executable
HIDDEN = "tests/test_hidden_mul.py"
HIDDEN_TEST = (
    "import warmdep\n"
    "from calc import mul\n\n\n"
    "def test_hidden_mul():\n"
    "    assert warmdep.WARM is True\n"
    "    assert mul(2, 3) == 6\n"
    "    assert mul(-1, 4) == -4\n"
)
DONE = "the hidden test test_hidden_mul passes for every sign"
WARM = [
    PY,
    "-c",
    "import pathlib; pathlib.Path('warmdep.py').write_text('WARM = True')",
]
BRIEF = "Add mul(a, b) to calc.py, with a test."
# passes the visible validation (its own test), fails the hidden one
ADDS = {
    "calc.py": C1_FILES["calc.py"].replace("a * b", "a + b if a == b else a * a"),
    "tests/test_calc.py": (
        "from calc import add, mul\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"
        "\n\ndef test_mul():\n    assert mul(2, 2) == 4\n"
    ),
}
# fails the visible validation every time
BROKEN = {
    "calc.py": C1_FILES["calc.py"].replace("a * b", "a - b"),
    "tests/test_calc.py": C1_FILES["tests/test_calc.py"],
}
CONFIG = ".codex/config.toml"


def _norm(value):
    """Artifact text: the test interpreter and tmp paths replaced."""
    if isinstance(value, dict):
        return {k: _norm(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_norm(v) for v in value]
    if isinstance(value, str):
        return re.sub(r" \(log: [^)]*\)", " (log: <scratch>)", value).replace(
            PY, "<python>"
        )
    return value


def _world(tmp_path, monkeypatch, *, warm=True, **kw) -> P3World:
    w = P3World(tmp_path, monkeypatch, **kw)
    path = w.cfg / "repos.yaml"
    data = yaml.safe_load(path.read_text())
    for repo in data["repos"]:
        if repo["alias"] == "fixture" and warm:
            repo["eval_harvest"] = {
                "test_runner": [PY, "-m", "pytest", "-q"],
                "setup": [WARM],
                "timeout_seconds": 120,
            }
    path.write_text(yaml.safe_dump(data))
    w.start()  # the live daemon makes its database, then stops
    w.stop()
    return w


def _task(w: P3World, task_id: str, *, start: str | None = None, **over):
    accept = {
        "commands": [f"{shlex.quote(PY)} -m pytest -q -p no:cacheprovider {HIDDEN}"],
        "done": DONE,
    }
    d = w.write_task(task_id, start_sha=start or w.c0, **{"accept": accept, **over})
    (d / "accept" / "test_mul.py").unlink()  # write_task's Task 1 layout
    (d / "accept" / "tests").mkdir(exist_ok=True)
    (d / "accept" / HIDDEN).write_text(HIDDEN_TEST)
    tasks, problems = taskset.load_tasks(w.set_dir)
    assert problems == []
    return next(t for t in tasks if t.id == task_id)


def _plan(d: EvalDriver, op) -> None:
    a = d.agents
    plan = d.wait(lambda: d.step("plan", "running"), "the plan run")
    prun = d.wait(lambda: d.run_of(plan), "the plan run row")
    a.plan(prun, criteria=["mul multiplies"], summary="Add mul().")
    a.finish(prun)
    d.wait(d.question, "the plan gate")
    d.tend(op)


def _build(d: EvalDriver, files: dict[str, str], message: str, seen: set) -> str:
    step = d.wait(
        lambda: (s := d.step("build", "running")) and s.id not in seen and s,
        "a build run",
        30,
    )
    seen.add(step.id)
    brun = d.wait(lambda: d.run_of(step), "the build run row")
    refs = [
        p["ref"] for p in (step.input.get("correction_set") or {}).get("packets", [])
    ]
    head = d.agents.build(
        brun,
        files=files,
        message=message,
        addressed=[{"packet_id": r, "status": "fixed", "note": "done"} for r in refs],
    )
    d.agents.finish(brun)
    return head


def _review(d: EvalDriver) -> None:
    review = d.wait(lambda: d.step("review", "running"), "the review run", 60)
    rrun = d.wait(lambda: d.run_of(review), "the review run row")
    d.agents.review(rrun)
    d.agents.finish(rrun)


def _terminal(d: EvalDriver) -> str:
    wf = d.wait(
        lambda: (
            (x := d.workflow()).status in ("delivered", "manual", "cancelled") and x
        ),
        "a terminal workflow",
        30,
    )
    return wf.status


def _score(d: EvalDriver, task, op, wf_status: str, tmp_path: Path, **kw):
    """Score the delivery the way the runner will: the capture's bundle
    when there is one, else the eval clone; never a workspace."""
    head = d.latest_head()
    task_id = d.workflow().task_id
    captured = capture_mod.read_capture(d.instance.capture_dir, task_id)
    source = score.CandidateSource.from_capture(
        captured, d.instance.capture_dir / task_id, mirror=d.mirror, clone=d.repo.path
    )
    got = asyncio.run(
        score.score(
            task,
            head,
            DirectCheckRunner(),
            source=source,
            scratch=tmp_path / "scores",
            warm=kw.pop(
                "warm", score.WarmConfig.for_repo(d.live_config.repo("fixture"))
            ),
            delivery=op.not_delivered(wf_status),
        )
    )
    return head, got


def _facts(got) -> dict:
    j = got.to_json()
    return _norm(
        {
            "outcome": j["outcome"],
            "delivery": j["delivery"],
            "source": j["source"],
            "commands": [
                {k: c[k] for k in ("argv", "exit_code", "timed_out", "status")}
                for c in j["commands"]
            ],
            "warm": {
                k: j["warm"][k] for k in ("ran", "source", "commands", "exit_codes")
            },
            "lock_sha256": j["lock_sha256"],
            "infra_reason": j["infra_reason"],
        }
    )


def _no_accept_text(d: EvalDriver, task, brief: str) -> dict:
    """R8: where accept text could reach the agent, and whether it did."""
    secrets_ = [
        DONE,
        *task.spec.accept.commands,
        HIDDEN,
        HIDDEN_TEST.splitlines()[-1].strip(),
    ]
    prompts = d.prompts()
    files = []
    for root in (d.instance.config.settings.worktree_root, d.repo.path):
        files += [
            p for p in Path(root).rglob("*") if p.is_file() and ".git" not in p.parts
        ]
    texts = {
        "brief": brief,
        "prompts": "\n".join(prompts),
        "workspace": "\n".join(p.read_text(errors="replace") for p in files),
    }
    found = {k: [s for s in secrets_ if s in v] for k, v in texts.items()}
    assert prompts and files
    assert found == {"brief": [], "prompts": [], "workspace": []}, found
    return {"prompts_checked": len(prompts), "found": found}


def test_three_fixture_tasks(tmp_path, monkeypatch):
    """One passes (after a decision question), one passes the visible
    validation but fails the hidden tests, one hits the cycle cap."""
    w = _world(tmp_path, monkeypatch, delivery={"max_correction_cycles": 1})
    tasks = {n: _task(w, n) for n in ("pass", "hidden-fail", "cycle-cap")}
    results = {}

    # 1. passes; the builder asks a decision question first
    d = EvalDriver(w, tmp_path / "eval-pass")
    try:
        op = answers.EvalOperator(d.manager, answers.AnswerPolicy(None))
        title, brief = answers.brief_for(tasks["pass"])
        d.admit(title, brief)
        _plan(d, op)
        step = d.wait(lambda: d.step("build", "running"), "the build run")
        brun = d.wait(lambda: d.run_of(step), "the build run row")
        options = [{"label": "mul"}, {"label": "multiply"}]
        body = {"questions": [{"question": "Name it mul?", "options": options}]}
        asked = d.call(lambda: d.runtimes["claude"].ask(brun.id, "decision", body))
        d.wait(lambda: d.call(op.pending_run_questions, d.wf_id), "the decision")
        tended = d.tend(op)
        reply = d.call(lambda: asyncio.wait_for(asked, 10))
        assert reply == {"answers": {"Name it mul?": answers.FIXED_TEXT}}
        d.agents.build(brun, files=w.solution_files, message=w.solution_message)
        d.agents.finish(brun)
        _review(d)
        status = _terminal(d)
        assert status == "delivered"
        no_leak = _no_accept_text(d, tasks["pass"], brief)
        # an uncommitted change in the agent's workspace never reaches the
        # score: it reads the captured candidate
        ws = d.agents.workspace(brun)
        if ws.exists():
            (ws / "calc.py").write_text("def mul(a, b):\n    return 0\n")
        head, got = _score(d, tasks["pass"], op, status, tmp_path)
    finally:
        d.close()
    assert got.outcome == "passed" and got.source == "bundle"
    assert got.warmed and got.candidate_sha == head
    assert op.counts == {"plan_gate": 1, "decision": 1}
    assert op.operator_questions == 1
    results["pass"] = {
        "workflow": status,
        "answered": _norm(
            [{k: t[k] for k in ("kind", "action", "counted")} for t in tended]
        ),
        "decision_reply": reply,
        "counts": op.counts,
        "operator_questions": op.operator_questions,
        "no_accept_text": no_leak,
        **_facts(got),
    }

    # 2. passes the visible validation, fails the hidden tests
    d = EvalDriver(w, tmp_path / "eval-hidden")
    try:
        op = answers.EvalOperator(d.manager, answers.AnswerPolicy(None))
        d.admit(*answers.brief_for(tasks["hidden-fail"]))
        _plan(d, op)
        _build(d, ADDS, "add mul()", set())
        _review(d)
        status = _terminal(d)
        validation = d.step("validate")
        _, got = _score(d, tasks["hidden-fail"], op, status, tmp_path)
    finally:
        d.close()
    assert status == "delivered" and validation.state == "succeeded"
    assert got.outcome == "failed_acceptance"
    assert [c.exit_code for c in got.commands] == [1]
    results["hidden-fail"] = {
        "workflow": status,
        "visible_validation": validation.state,
        "counts": op.counts,
        **_facts(got),
    }

    # 3. the cycle cap: validation fails twice, the cap question stops it,
    # and the draft left at the cap is still scored
    d = EvalDriver(w, tmp_path / "eval-cap")
    try:
        op = answers.EvalOperator(d.manager, answers.AnswerPolicy(None))
        d.admit(*answers.brief_for(tasks["cycle-cap"]))
        _plan(d, op)
        seen: set = set()
        _build(d, BROKEN, "add mul()", seen)
        broken2 = {**BROKEN, "calc.py": BROKEN["calc.py"] + "# again\n"}
        _build(d, broken2, "fix mul()", seen)
        cap = d.wait(d.question, "the cap question", 30)
        assert cap.body["error_kind"] == "cycle_cap"
        tended = d.tend(op)
        status = _terminal(d)
        head, got = _score(d, tasks["cycle-cap"], op, status, tmp_path)
    finally:
        d.close()
    assert status == "cancelled" and op.stop == "cycle_cap"
    assert got.outcome == "not_delivered:cycle_cap"
    assert got.source == "clone" and got.candidate_sha == head
    assert [c.exit_code for c in got.commands] == [1]  # scored all the same
    results["cycle-cap"] = {
        "workflow": status,
        "answered": [{k: t[k] for k in ("kind", "action", "counted")} for t in tended],
        "counts": op.counts,
        **_facts(got),
    }
    w.record("three tasks", **results)
    w.write_artifact("p3_score_tasks")


def test_agent_config_gate_refused_is_gated(tmp_path, monkeypatch):
    w = _world(tmp_path, monkeypatch)
    task = _task(w, "gated")
    d = EvalDriver(w, tmp_path / "eval-gated")
    try:
        op = answers.EvalOperator(d.manager, answers.AnswerPolicy(task.spec.answers))
        d.admit(*answers.brief_for(task))
        _plan(d, op)
        files = {**w.solution_files, CONFIG: 'model = "o3"\n'}
        _build(d, files, "add mul() and a codex config", set())
        gate = d.wait(d.question, "the agent-config gate", 30)
        assert gate.body.get("gate") == "agent_config"
        # the agent's workspace is never a scoring source
        ws = d.agents.workspace(d.run_of(d.step("build")))
        assert ws.is_dir()
        from_ws = asyncio.run(
            score.score(
                task,
                d.latest_head(),
                DirectCheckRunner(),
                source=score.CandidateSource(d.mirror, clone=ws),
                scratch=tmp_path / "scores",
                warm=score.WarmConfig(),
            )
        )
        assert from_ws.outcome == "infra", from_ws.infra_reason
        assert "linked worktree" in from_ws.infra_reason
        tended = d.tend(op)
        status = _terminal(d)
        head, got = _score(d, task, op, status, tmp_path)
    finally:
        d.close()
    assert status == "cancelled" and op.stop == "gated"
    assert [t["action"] for t in tended] == ["cancel"]
    assert got.outcome == "not_delivered:gated" and got.candidate_sha == head
    w.record(
        "agent-config gate refused",
        gate_paths=gate.body["paths"],
        workspace_as_source=from_ws.outcome,
        answered=[{k: t[k] for k in ("kind", "action", "counted")} for t in tended],
        workflow=status,
        counts=op.counts,
        **_facts(got),
    )
    w.write_artifact("p3_score_gated")


def test_deps_not_warmed_is_infra(tmp_path, monkeypatch):
    """R10: a repo declaring dependencies the offline sandbox cannot install,
    with no warm step for them, is `infra`, never `failed_acceptance`; so is
    a warm step that fails. With a warm step it is scored normally."""
    w = _world(tmp_path, monkeypatch, warm=False)
    git("checkout", "-q", "-b", "deps", w.c0, cwd=w.fixture_path)
    start = commit_files(
        w.fixture_path, {"requirements.txt": "leftpad==1.0\n"}, "deps", w.clock
    )
    git("checkout", "-q", "main", cwd=w.fixture_path)
    task = _task(w, "deps", start=start)
    d = EvalDriver(w, tmp_path / "eval-deps", start_sha=start)
    try:
        op = answers.EvalOperator(d.manager, answers.AnswerPolicy(None))
        d.admit(*answers.brief_for(task))
        _plan(d, op)
        _build(d, w.solution_files, w.solution_message, set())
        _review(d)
        status = _terminal(d)
        _, cold = _score(d, task, op, status, tmp_path)
        _, failed_warm = _score(
            d, task, op, status, tmp_path,
            warm=score.WarmConfig(setup=[[PY, "-c", "raise SystemExit(3)"]]),
        )  # fmt: skip
        _, warmed = _score(
            d, task, op, status, tmp_path, warm=score.WarmConfig(setup=[WARM])
        )
    finally:
        d.close()
    assert status == "delivered"
    assert cold.outcome == "infra" and cold.commands == [] and not cold.warmed
    assert "requirements.txt" in cold.infra_reason
    assert "nothing was warmed" in cold.infra_reason
    assert failed_warm.outcome == "infra" and "exited 3" in failed_warm.infra_reason
    assert warmed.outcome == "passed" and warmed.warmed
    assert cold.lock_sha256 == warmed.lock_sha256 and cold.lock_sha256 is not None
    w.record(
        "deps",
        workflow=status,
        cold=_facts(cold),
        failed_warm=_facts(failed_warm),
        warmed=_facts(warmed),
    )
    w.write_artifact("p3_score_infra")


def test_accept_commands_run_without_a_shell(tmp_path, monkeypatch):
    """R8: an accept command is shlex-split argv; shell syntax is inert."""
    w = _world(tmp_path, monkeypatch)
    marker = tmp_path / "pwned"
    task = _task(
        w,
        "shell",
        accept={
            "commands": [
                f"{shlex.quote(PY)} -c 'import sys; sys.exit(0)' ; touch {marker}"
            ],
            "done": DONE,
        },
    )
    d = EvalDriver(w, tmp_path / "eval-shell")
    try:
        op = answers.EvalOperator(d.manager, answers.AnswerPolicy(None))
        d.admit(*answers.brief_for(task))
        _plan(d, op)
        _build(d, w.solution_files, w.solution_message, set())
        _review(d)
        status = _terminal(d)
        _, got = _score(d, task, op, status, tmp_path)
    finally:
        d.close()
    assert not marker.exists()
    argv = got.commands[0].argv
    assert argv[-3:] == [";", "touch", str(marker)]
    w.record(
        "no shell",
        argv_tail=[a.replace(str(tmp_path), "<tmp>") for a in argv[-3:]],
        marker_written=marker.exists(),
        outcome=got.outcome,
    )
    w.write_artifact("p3_score_no_shell")
