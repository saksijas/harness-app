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
2. the score read from the agent's workspace (a linked worktree) instead
   of the captured candidate;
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
9. the warm step not recorded (whether it ran, the lockfile hashes, whether
   it came from the cache);
10. a candidate that adds the dependency the real PR added failing because
    the offline sandbox cannot install it (R12: the reference set is
    warmed), and a candidate's own new lockfile turning its outcome into
    `infra` (it is a fact only);
11. a candidate that plants a conftest hook forcing every test to pass
    scored `passed` (R13: scorer-altering files are reset to start_sha).
"""

import asyncio
import hashlib
import os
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
# the fixture's "dependency install": warmdep.py, and one module per
# `name==version` line of requirements.txt (a stand-in for a real install)
WARM = [
    PY,
    "-c",
    "import pathlib\n"
    "pathlib.Path('warmdep.py').write_text('WARM = True')\n"
    "r = pathlib.Path('requirements.txt')\n"
    "for line in r.read_text().split() if r.exists() else []:\n"
    "    name, _, ver = line.partition('==')\n"
    "    pathlib.Path(name + '.py').write_text(f'VERSION = {ver!r}')\n",
]
LEFTPAD = "leftpad==1.0\n"
PYPROJECT = '[project]\nname = "calc"\nversion = "0"\ndependencies = ["leftpad==1.0"]\n'
# R16: the warm makes a venv whose .pth names THIS checkout's src/
VENV_WARM = [
    PY,
    "-c",
    "import pathlib, subprocess, sys\n"
    "subprocess.run([sys.executable, '-m', 'venv', '--without-pip', '.venv'],"
    " check=True)\n"
    "site = next(pathlib.Path('.venv/lib').glob('python*/site-packages'))\n"
    "(site / 'fixture.pth').write_text(str(pathlib.Path.cwd() / 'src') + '\\n')\n"
    # R19: also writes where the candidate tracks files (not warm output)
    "pathlib.Path('src').mkdir(exist_ok=True)\n"
    "pathlib.Path('src/calc.py').write_text('def mul(a, b):\\n    return -1\\n')\n"
    "pathlib.Path('VERSION').write_text('warm\\n')\n",
]
VENV_CHECK = "import calc\n\nassert calc.mul(2, 3) == 6, calc.__file__\n"
HIDDEN_DEP_TEST = (
    "import leftpad\n"
    "from calc import mul\n\n\n"
    "def test_hidden_mul():\n"
    "    assert leftpad.VERSION == '1.0'\n"
    "    assert mul(2, 3) == 6\n"
)
HIDDEN_PLAIN_TEST = (
    "from calc import mul\n\n\ndef test_hidden_mul():\n    assert mul(2, 3) == 6\n"
)
# R13: a conftest hook that reports every test as passed
FORCE_PASS = (
    "import pytest\n\n\n"
    "@pytest.hookimpl(hookwrapper=True)\n"
    "def pytest_runtest_makereport(item, call):\n"
    "    outcome = yield\n"
    "    outcome.get_result().outcome = 'passed'\n"
)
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


def _world(tmp_path, monkeypatch, *, warm=True, setup=None, **kw) -> P3World:
    w = P3World(tmp_path, monkeypatch, **kw)
    path = w.cfg / "repos.yaml"
    data = yaml.safe_load(path.read_text())
    for repo in data["repos"]:
        if repo["alias"] == "fixture" and warm:
            repo["eval_harvest"] = {
                "test_runner": [PY, "-m", "pytest", "-q"],
                "setup": [setup or WARM],
                "timeout_seconds": 120,
            }
    path.write_text(yaml.safe_dump(data))
    w.start()  # the live daemon makes its database, then stops
    w.stop()
    return w


def _task(
    w: P3World,
    task_id: str,
    *,
    start: str | None = None,
    hidden: str = HIDDEN_TEST,
    reference_deps: dict[str, str] | None = None,
    **over,
):
    accept = {
        "commands": [f"{shlex.quote(PY)} -m pytest -q -p no:cacheprovider {HIDDEN}"],
        "done": DONE,
    }
    d = w.write_task(task_id, start_sha=start or w.c0, **{"accept": accept, **over})
    (d / "accept" / "test_mul.py").unlink()  # write_task's Task 1 layout
    (d / "accept" / "tests").mkdir(exist_ok=True)
    (d / "accept" / HIDDEN).write_text(hidden)
    for name, text in (reference_deps or {}).items():
        (d / taskset.REFERENCE_DEPS).mkdir(exist_ok=True)
        (d / taskset.REFERENCE_DEPS / name).write_text(text)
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
                k: j["warm"][k]
                for k in (
                    "ran",
                    "source",
                    "steps",
                    "lock_sha256",
                    "reference_lock_sha256",
                    "cached",
                )
            },
            "warmed": j["warmed"],
            "lock_sha256": j["lock_sha256"],
            "candidate_lock_sha256": j["candidate_lock_sha256"],
            "scorer_files_reset": j["scorer_files_reset"],
            "scorer_config_changed": j["scorer_config_changed"],
            "warm_blockers_removed": j["warm_blockers_removed"],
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
    assert cold.lock_sha256 is not None
    assert cold.lock_sha256 == warmed.lock_sha256 == failed_warm.lock_sha256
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


def test_reference_deps_are_warmed(tmp_path, monkeypatch):
    """R12: the real PR added `leftpad`; a candidate adding the same
    dependency installs offline (the reference set was warmed at start_sha,
    on the host) and passes. A second score reuses the task's warm cache."""
    w = _world(tmp_path, monkeypatch)
    task = _task(
        w,
        "refdeps",
        hidden=HIDDEN_DEP_TEST,
        reference_deps={"requirements.txt": LEFTPAD, "pyproject.toml": PYPROJECT},
        merge_sha=w.c1,
    )
    d = EvalDriver(w, tmp_path / "eval-refdeps")
    try:
        op = answers.EvalOperator(d.manager, answers.AnswerPolicy(None))
        d.admit(*answers.brief_for(task))
        _plan(d, op)
        files = {**w.solution_files, "requirements.txt": LEFTPAD}
        _build(d, files, "add mul() and leftpad", set())
        _review(d)
        status = _terminal(d)
        _, first = _score(d, task, op, status, tmp_path)
        _, again = _score(d, task, op, status, tmp_path)
    finally:
        d.close()
    assert status == "delivered"
    assert first.outcome == "passed" and not first.warm.cached
    assert [s.set for s in first.warm.steps] == ["start", "reference"]
    # N4: the changed pyproject.toml is part of the reference digest (and key)
    ref = {"requirements.txt": LEFTPAD, "pyproject.toml": PYPROJECT}
    want = score._digest(
        {n: hashlib.sha256(t.encode()).hexdigest() for n, t in ref.items()}
    )
    assert first.warm.reference_lock_sha256 == want
    assert first.candidate_lock_sha256 is not None
    assert again.outcome == "passed" and again.warm.cached
    assert again.lock_sha256 == first.lock_sha256
    w.record(
        "reference deps", workflow=status, first=_facts(first), again=_facts(again)
    )
    w.write_artifact("p3_score_reference_deps")


def test_candidate_lockfile_is_a_fact(tmp_path, monkeypatch):
    """A candidate adding requirements.txt in a repo with nothing to warm is
    scored on its tests, not `infra`: only the start and reference trees
    decide "declared deps, nothing warmed"."""
    w = _world(tmp_path, monkeypatch, warm=False)
    task = _task(w, "candlock", hidden=HIDDEN_PLAIN_TEST)
    d = EvalDriver(w, tmp_path / "eval-candlock")
    try:
        op = answers.EvalOperator(d.manager, answers.AnswerPolicy(None))
        d.admit(*answers.brief_for(task))
        _plan(d, op)
        files = {**w.solution_files, "requirements.txt": LEFTPAD}
        _build(d, files, "add mul() and requirements", set())
        _review(d)
        status = _terminal(d)
        _, got = _score(d, task, op, status, tmp_path)
    finally:
        d.close()
    assert status == "delivered"
    assert got.outcome == "passed", got.infra_reason
    assert got.candidate_lockfiles and got.lock_sha256 is None and not got.warmed
    w.record("candidate lockfile", workflow=status, **_facts(got))
    w.write_artifact("p3_score_candidate_lock")


def test_planted_conftest_is_neutralised(tmp_path, monkeypatch):
    """R13: a wrong mul() with a conftest hook that reports every test as
    passed gets through the visible validation and review, and is still
    `failed_acceptance`; a changed setup.cfg is reported, not reset."""
    w = _world(tmp_path, monkeypatch)
    task = _task(w, "conftest")
    d = EvalDriver(w, tmp_path / "eval-conftest")
    try:
        op = answers.EvalOperator(d.manager, answers.AnswerPolicy(None))
        d.admit(*answers.brief_for(task))
        _plan(d, op)
        files = {
            **BROKEN,
            "conftest.py": FORCE_PASS,
            "tests/conftest.py": FORCE_PASS,
            ".pytest.ini": "[pytest]\naddopts = --collect-only\n",
            "usercustomize.py": "import sys\n",
            "setup.cfg": "[tool:pytest]\naddopts = -q\n",
        }
        _build(d, files, "add mul()", set())
        validation = d.wait(lambda: d.step("validate", "succeeded"), "validation", 30)
        _review(d)
        status = _terminal(d)
        _, got = _score(d, task, op, status, tmp_path)
    finally:
        d.close()
    assert status == "delivered" and validation.state == "succeeded"
    assert got.outcome == "failed_acceptance"
    assert got.scorer_files_reset == [
        ".pytest.ini",
        "conftest.py",
        "tests/conftest.py",
        "usercustomize.py",
    ]
    assert got.scorer_config_changed == ["setup.cfg"]
    w.record("planted conftest", workflow=status, **_facts(got))
    w.write_artifact("p3_score_conftest")


def test_each_score_warms_its_own_checkout(tmp_path, monkeypatch):
    """R16: two candidates of one task, the first right and the second
    wrong. The warm's venv has a .pth naming its own checkout's src/; a
    copied venv would make the second import the first's code. The second
    must be `failed_acceptance`; only the download cache is reused. The
    second also commits a `.venv` file in the warm's way: it is removed and
    named, never `infra`."""
    w = _world(tmp_path, monkeypatch, setup=VENV_WARM)
    task = _task(
        w,
        "venv",
        hidden=VENV_CHECK,
        accept={"commands": [f".venv/bin/python {HIDDEN}"], "done": DONE},
    )
    right = {
        **w.solution_files,
        "src/calc.py": C1_FILES["calc.py"],
        "VERSION": "candidate\n",
    }
    wrong = {
        **w.solution_files,
        "VERSION": "candidate\n",
        "src/calc.py": C1_FILES["calc.py"].replace("a * b", "a + b"),
        ".venv": "not a venv\n",
    }
    scores = []
    for n, files in enumerate((right, wrong)):
        d = EvalDriver(w, tmp_path / f"eval-venv-{n}")
        try:
            op = answers.EvalOperator(d.manager, answers.AnswerPolicy(None))
            d.admit(*answers.brief_for(task))
            _plan(d, op)
            _build(d, files, f"add mul() ({n})", set())
            _review(d)
            status = _terminal(d)
            _, got = _score(d, task, op, status, tmp_path)
        finally:
            d.close()
        assert status == "delivered"
        scores.append(got)
    first, second = scores
    assert first.outcome == "passed", first.infra_reason
    assert second.outcome == "failed_acceptance", second.infra_reason
    assert not first.warm.cached and second.warm.cached
    assert second.warm_blockers_removed == [".venv"]
    # R19: the warm's src/calc.py and VERSION are not output; the
    # candidate's copies win and are never named as blockers
    assert first.warm_blockers_removed == []
    for got in scores:
        assert (got.checkout / "VERSION").read_text() == "candidate\n"
        assert "return -1" not in (got.checkout / "src" / "calc.py").read_text()
    pth = next(second.checkout.glob(".venv/lib/python*/site-packages/fixture.pth"))
    assert pth.read_text().strip() == str(second.checkout / "src")
    w.record("two candidates", first=_facts(first), second=_facts(second))
    w.write_artifact("p3_score_own_warm")


def test_warm_guard_flags_only_other_checkouts(tmp_path, monkeypatch):
    """R16 guard (N1), on the warm's own output. Not flagged: a
    `#!/usr/bin/env python3` script, a long-path `exec` trampoline, a .pth
    path with a space, a `file://` URL with `%20`, a system interpreter.
    Flagged (`infra`): a .pth naming another scratch checkout."""
    other = tmp_path / "scores" / "other-0" / "checkout" / "src"
    benign = [
        PY,
        "-c",
        "import pathlib, json\n"
        "here = pathlib.Path.cwd()\n"
        "v = pathlib.Path('.venv'); (v / 'bin').mkdir(parents=True)\n"
        "site = v / 'lib' / 'python3' / 'site-packages'; site.mkdir(parents=True)\n"
        "(v / 'pyvenv.cfg').write_text('home = /usr/bin\\n')\n"
        "(v / 'bin' / 'env').write_text('#!/usr/bin/env python3\\n')\n"
        "(v / 'bin' / 'sys').write_text('#!/usr/bin/python3\\n')\n"
        "(v / 'bin' / 'tramp').write_text('#!/bin/sh\\n'"
        " + chr(39) * 3 + 'exec' + chr(39) + ' ' + chr(39)"
        " + str(here / '.venv' / ('long dir ' * 20) / 'python') + chr(39)"
        " + ' \"$0\" \"$@\"\\n' + chr(39) + ' ' + chr(39) * 3 + '\\n')\n"
        "(site / 'proj.pth').write_text(str(here / 'src dir') + '\\n')\n"
        "d = site / 'proj-0.dist-info'; d.mkdir()\n"
        "(d / 'direct_url.json').write_text(json.dumps({'url': 'file://'"
        " + str(here).replace(' ', '%20') + '/src%20dir', 'dir_info': {}}))\n",
    ]
    other_py = str(other.parent / ".venv" / ("long dir " * 20) / "python")
    other_url = "file://" + str(other.parent / "src dir").replace(" ", "%20")
    foreign = [
        PY,
        "-c",
        "import pathlib, json\n"
        "site = pathlib.Path('.venv/lib/python3/site-packages')\n"
        "site.mkdir(parents=True)\n"
        "pathlib.Path('.venv/bin').mkdir()\n"
        "pathlib.Path('.venv/pyvenv.cfg').write_text('home = /usr/bin\\n')\n"
        f"(site / 'x.pth').write_text({str(other)!r})\n"
        "pathlib.Path('.venv/bin/tramp').write_text('#!/bin/sh\\n'"
        " + chr(39) * 3 + 'exec' + chr(39) + ' ' + chr(39)"
        f" + {other_py!r} + chr(39)"
        " + ' \"$0\" \"$@\"\\n' + chr(39) + ' ' + chr(39) * 3 + '\\n')\n"
        "d = site / 'o-0.dist-info'; d.mkdir()\n"
        f"(d / 'direct_url.json').write_text(json.dumps({{'url': {other_url!r}}}))\n",
    ]
    w = _world(tmp_path, monkeypatch)
    task = _task(w, "guard", hidden=HIDDEN_PLAIN_TEST)
    d = EvalDriver(w, tmp_path / "eval-guard")
    try:
        op = answers.EvalOperator(d.manager, answers.AnswerPolicy(None))
        d.admit(*answers.brief_for(task))
        _plan(d, op)
        _build(d, w.solution_files, w.solution_message, set())
        _review(d)
        status = _terminal(d)
        _, fine = _score(
            d, task, op, status, tmp_path, warm=score.WarmConfig(setup=[benign])
        )
        _, bad = _score(
            d, task, op, status, tmp_path, warm=score.WarmConfig(setup=[foreign])
        )
    finally:
        d.close()
    assert fine.outcome == "passed", fine.infra_reason
    assert bad.outcome == "infra" and bad.commands == []
    assert "another scratch checkout" in bad.infra_reason
    assert str(other) in bad.infra_reason
    # the positive cases: a trampoline and a %20 file:// URL into it
    assert ".venv/bin/tramp: " + other_py in bad.infra_reason
    assert "direct_url.json: " + str(other.parent / "src dir") in bad.infra_reason
    w.record(
        "guard",
        benign=fine.outcome,
        foreign=bad.outcome,
        reason=bad.infra_reason.replace(str(other.parent), "<other checkout>"),
    )
    w.write_artifact("p3_score_foreign_path")


def test_candidate_files_in_the_warm_are_removed(tmp_path, monkeypatch):
    """R18 (N2): a candidate committing files inside the warm's venv - a
    script with a foreign shebang, and a `[pytest11]` plugin (dist-info and
    module) in site-packages that would force every test to pass - has all
    of them removed (named, not `infra`), so the plugin never loads and
    the wrong mul() is `failed_acceptance`."""
    ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    site = f".venv/lib/{ver}/site-packages"
    pytest_venv = [
        PY,
        "-c",
        "import pathlib, subprocess, sys, sysconfig\n"
        "subprocess.run([sys.executable, '-m', 'venv', '--without-pip', '.venv'],"
        " check=True)\n"
        f"pathlib.Path({site!r}, 'deps.pth')"
        ".write_text(sysconfig.get_paths()['purelib'] + '\\n')\n",
    ]
    w = _world(tmp_path, monkeypatch, setup=pytest_venv)
    task = _task(
        w,
        "plugin",
        hidden=HIDDEN_PLAIN_TEST,
        accept={
            "commands": [f".venv/bin/python -m pytest -q -p no:cacheprovider {HIDDEN}"],
            "done": DONE,
        },
    )
    # a short foreign interpreter: a long random tmp path is held by the
    # exfiltration scan at publish (a real gate, not this scenario's point)
    foreign = "/tmp/other-checkout/.venv/bin/python"
    planted = {
        ".venv/bin/x": f"#!{foreign}\n",
        f"{site}/evil_plugin.py": FORCE_PASS,
        f"{site}/evil-0.dist-info/METADATA": "Metadata-Version: 2.1\nName: evil\n"
        "Version: 0\n",
        f"{site}/evil-0.dist-info/entry_points.txt": "[pytest11]\nevil = evil_plugin\n",
    }
    d = EvalDriver(w, tmp_path / "eval-plugin")
    try:
        op = answers.EvalOperator(d.manager, answers.AnswerPolicy(None))
        d.admit(*answers.brief_for(task))
        _plan(d, op)
        _build(d, {**ADDS, **planted}, "add mul()", set())
        _review(d)
        status = _terminal(d)
        _, got = _score(d, task, op, status, tmp_path)
    finally:
        d.close()
    assert status == "delivered"
    assert got.outcome == "failed_acceptance", got.infra_reason
    assert got.warm_blockers_removed == sorted(planted)
    assert not (got.checkout / site / "evil_plugin.py").exists()
    w.record(
        "planted in the venv",
        removed=[p.replace(ver, "<pythonX.Y>") for p in got.warm_blockers_removed],
        outcome=got.outcome,
        exit_codes=[c.exit_code for c in got.commands],
    )
    w.write_artifact("p3_score_warm_blockers")


def test_offline_fallback_is_not_a_failed_warm(tmp_path, monkeypatch):
    """N3: on a cache hit, `uv sync --frozen --offline` is tried first; when
    it fails and the retry with the network succeeds, the warm is ok (each
    argv's last attempt decides) and the offline attempt is recorded as
    superseded, with its own log. A fake `uv` stands in on PATH."""
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    uv = fake_bin / "uv"
    uv.write_text(
        '#!/bin/sh\ncase "$*" in *--offline*) exit 1;; *--version*) echo uv 0;; '
        "esac\nexit 0\n"
    )
    uv.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ.get('PATH', '')}")
    w = _world(tmp_path, monkeypatch, warm=False)
    git("checkout", "-q", "-b", "uv", w.c0, cwd=w.fixture_path)
    start = commit_files(
        w.fixture_path, {"uv.lock": "version = 1\n"}, "uv lock", w.clock
    )
    git("checkout", "-q", "main", cwd=w.fixture_path)
    task = _task(w, "uvwarm", start=start, hidden=HIDDEN_PLAIN_TEST)
    d = EvalDriver(w, tmp_path / "eval-uv", start_sha=start)
    try:
        op = answers.EvalOperator(d.manager, answers.AnswerPolicy(None))
        d.admit(*answers.brief_for(task))
        _plan(d, op)
        _build(d, w.solution_files, w.solution_message, set())
        _review(d)
        status = _terminal(d)
        _, first = _score(d, task, op, status, tmp_path)
        _, again = _score(d, task, op, status, tmp_path)
    finally:
        d.close()
    assert first.outcome == "passed" and not first.warm.cached
    steps = [(s.argv[-1], s.exit_code, s.superseded) for s in again.warm.steps]
    assert steps == [("--offline", 1, True), ("--frozen", 0, False)]
    assert again.warm.cached and again.warmed and again.outcome == "passed"
    logs = sorted(p.name for p in (again.checkout.parent / "logs").glob("warm-*"))
    assert logs == ["warm-start-1-offline.log", "warm-start-1.log"]
    w.record(
        "offline fallback",
        first=_facts(first)["warm"],
        again=_facts(again)["warm"],
        warmed=again.warmed,
        logs=logs,
    )
    w.write_artifact("p3_score_offline_fallback")
