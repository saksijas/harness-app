# switchboard/tests/e2e/test_m5_executor_pinning.py (Task 14)
"""Executor pinning at admission and the one-way repair (spec §7, §11.2
scenario 2; B7).

Failure modes: a Python workflow touched by the graph executor after the
setting changed; a LangGraph workflow silently run by Python; a workflow moved
to another graph version; a draft created before the change admitted under the
old executor; admission choosing LangGraph although acceptance failed, or
refusing a delivery because LangGraph is unavailable; a pinned workflow failed,
or a question raised, because its executor is unavailable (it must only wait,
with the reason); a repair to Python that is not picked up within one tick, or
that deletes the graph thread.

Each test is one world (a daemon restarted over one state dir); its transcript
is `worlds.<name>` of `artifacts/m5_executor_pinning.e2e.json` and its graph
companion `artifacts/m5_graph/m5_executor_pinning.<name>.graph.e2e.json`."""

from switchboard.cli import main
from switchboard.workflow import records
from switchboard.workflow.graph import deps
from tests.e2e import m5_harness as m5
from tests.e2e.m4_harness import (
    QUEUE_FILES,
    Agents,
    World,
    admit_to_build,
    gh_calls,
    write_world_artifact,
)
from tests.e2e.test_m4_capacity import _ticks

# One entry per world: python_then_langgraph, langgraph_unavailable.
ARTIFACT_KEYS = ("m5_executor_pinning", ("worlds",))

# Enough accounts for three deliveries at once (the pinning is the subject, not
# capacity).
ACCOUNTS = ("claude-a", "claude-b", "claude-c", "codex-a", "codex-b")
NO_LANGGRAPH = "langgraph: No module named 'langgraph'"


def _body(title: str) -> str:
    return f"Make POST /queue on a runtime-locked task answer 409 ({title})."


def _plan_to_gate(w: World, a: Agents) -> dict:
    """The focused delivery's plan run written and finished: its plan gate."""
    plan = w.wait(lambda: w.step("plan", "running"), "the plan run")
    prun = w.wait(lambda: w.run_of(plan), "the plan run row")
    a.plan(prun, criteria=["POST /queue answers 409 for a locked task"])
    a.finish(prun)
    return w.wait(w.question, "the plan gate")


def _approve(w: World, gate: dict) -> dict:
    """The gate approved: the build step's run, running."""
    r = w.answer(gate["id"], {"action": "approve"})
    assert r.status_code == 200, r.text
    build = w.wait(lambda: w.step("build", "running"), "the build run")
    return w.wait(lambda: w.run_of(build), "the build run row")


def _build_done(w: World, a: Agents, brun: dict, label: str) -> str:
    """The builder commits (a message of its own, so every delivery has its own
    head) and ends its turn."""
    head = a.build(brun, files=QUEUE_FILES, message=f"queue: 409 ({label})")
    a.finish(brun)
    return head


def _review_run(w: World) -> dict:
    review = w.wait(lambda: w.step("review", "running"), "the review run", 60)
    return w.wait(lambda: w.run_of(review), "the review run row")


def _approve_review(w: World, a: Agents, rrun: dict) -> None:
    a.review(rrun, verdict="approved")
    a.finish(rrun)


def _delivered(w: World) -> None:
    w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
    w.settle()


def _executor_api(w: World, task_id: str) -> dict:
    ex = m5.task_detail(w, task_id)["delivery"]["executor"]
    return {k: ex[k] for k in ("name", "version", "reason", "available")}


def _new_admissions(w: World) -> dict:
    r = w.api("GET", "/api/executor")
    assert r.status_code == 200, r.text
    body = r.json()
    return {k: body[k] for k in ("setting", "new_admissions", "reason")}


def _facts(w: World, wf: str, task: str) -> dict:
    """One delivery's executor facts: the pin, why, its thread, its runs."""
    row = w.call(records.get_workflow, w.core, wf)
    thread = m5.thread_row(w, wf)
    return {
        "pinned": [row.executor, row.executor_version],
        "admitted": m5.admitted_event(w, wf),
        "api": _executor_api(w, task),
        "thread": None
        if thread is None
        else [thread["graph"], thread["generation"], thread["diverged"]],
        "runs": m5.runs_per_step(w, wf),
    }


def _graph_events(w: World, wf: str) -> list[str]:
    return [
        e["kind"]
        for e in w.call(w.core.events_for, "workflow", wf)
        if e["kind"].startswith("graph.")
    ]


def _one_pr(w: World, wf: str) -> dict:
    """The workflow's candidate head is on exactly one PR (of the world's)."""
    head = w.call(records.candidates_of, w.core, wf)[-1].head_sha
    hits = [p for p in w.prs() if p["headRefOid"] == head]
    assert len(hits) == 1, (wf, head, w.prs())
    return hits[0]


def test_m5_pinning_python_then_langgraph(tmp_path, monkeypatch):
    """World 1: the setting changes from python to langgraph between restarts.
    A (admitted under python) stays on Python to its PR; B (admitted after the
    change) and C (a draft from before it, started after) run on LangGraph
    deliver/1; one PR each."""
    w = World(tmp_path, monkeypatch, executor="python", accounts=ACCOUNTS)
    w.start()
    try:
        a = Agents(w)
        # 1. python world: A admitted and built up to its build run; C a draft.
        assert _new_admissions(w) == {
            "setting": "python",
            "new_admissions": "python",
            "reason": "setting",
        }
        fa = admit_to_build(w, a, "Alpha")
        wf_a, task_a = w.wf_id, fa["task"]
        assert m5.admitted_event(w, wf_a) == {
            "executor": "python",
            "executor_version": None,
            "executor_reason": "setting",
        }
        task_c, wf_c = m5.admit_draft(w, "Charlie", _body("Charlie"))
        assert w.call(records.get_workflow, w.core, wf_c).status == "draft"
        assert m5.events_of(w, wf_c, "workflow.admitted") == []  # nothing chosen yet
        assert m5.thread_row(w, wf_a) is None and m5.thread_row(w, wf_c) is None
        assert m5.thread_count(w) == 0
        w.record(
            "1 python world: A to its build, C a draft",
            setting=_new_admissions(w),
            a=_facts(w, wf_a, task_a),
            c_draft={
                "status": "draft",
                "admitted_events": 0,
                "thread": None,
            },
            threads=m5.thread_count(w),
        )

        # 2. the operator sets executor: langgraph and restarts: the daemon
        #    accepts LangGraph; A is not touched by it.
        m5.switch_executor(w, "langgraph")
        w.restart()
        accepted = w.engine.executor_status["langgraph"]
        assert accepted.passed, accepted.reason
        assert _new_admissions(w) == {
            "setting": "langgraph",
            "new_admissions": "langgraph",
            "reason": "setting",
        }
        resumed = [(s.run_id, p) for s, p in w.fake("claude").resumed]
        assert resumed == [(fa["build_run"]["id"], w.manager.RESTART_PROMPT)]
        m5.focus(w, wf_a)
        assert w.step("build", "running") is not None
        assert _executor_api(w, task_a)["name"] == "python"
        assert m5.thread_row(w, wf_a) is None and m5.thread_count(w) == 0
        w.record(
            "2 the setting is langgraph: restart; A stays on python",
            setting=_new_admissions(w),
            acceptance=accepted.passed,
            a=_facts(w, wf_a, task_a),
            a_build_run_resumed=True,
            threads=m5.thread_count(w),
        )

        # 3. B is admitted under LangGraph (to its review) and C started: both
        #    pinned to deliver/1, one thread each; A still has none.
        tb = w.admit("Bravo", _body("Bravo"))
        wf_b = w.wf_id
        gate_b = _plan_to_gate(w, a)
        brun_b = _approve(w, gate_b)
        head_b = _build_done(w, a, brun_b, "Bravo")
        rrun_b = _review_run(w)
        start_c = m5.start_draft(w, task_c)
        assert start_c == wf_c
        gate_c = _plan_to_gate(w, a)
        w.settle()
        assert m5.admitted_event(w, wf_b) == {
            "executor": "langgraph",
            "executor_version": "deliver/1",
            "executor_reason": "setting",
        }
        assert m5.admitted_event(w, wf_c) == m5.admitted_event(w, wf_b)
        assert m5.thread_row(w, wf_a) is None and m5.thread_count(w) == 2
        assert _graph_events(w, wf_a) == []
        w.record(
            "3 B admitted and C started under langgraph: one thread each",
            b=_facts(w, wf_b, tb),
            c=_facts(w, wf_c, task_c),
            a=_facts(w, wf_a, task_a),
            threads=m5.thread_count(w),
        )

        # 4. restart again while B's review runs (A builds, C waits at its gate):
        #    every pin survives; nobody is moved to another executor.
        before = {k: m5.save_counts(w, k) for k in (wf_b, wf_c)}
        w.restart()
        w.settle()
        assert w.engine.executor_status["langgraph"].passed
        resumed = sorted(s.run_id for s, _ in w.fake("claude").resumed)
        assert resumed == [fa["build_run"]["id"]]  # A's build; C's plan is done
        assert [s.run_id for s, _ in w.fake("codex").resumed] == [rrun_b["id"]]
        assert w.question()["id"] == gate_c["id"]  # focus is C: its gate waits
        for task, name in (
            (task_a, "python"),
            (tb, "langgraph"),
            (task_c, "langgraph"),
        ):
            assert _executor_api(w, task)["name"] == name
        assert m5.thread_row(w, wf_a) is None and m5.thread_count(w) == 2
        assert _graph_events(w, wf_a) == []
        w.record(
            "4 restart while B's review runs: every pin survives",
            executors={
                "a": _executor_api(w, task_a),
                "b": _executor_api(w, tb),
                "c": _executor_api(w, task_c),
            },
            threads=m5.thread_count(w),
            saves_kept={
                "b": before[wf_b]["saves"] <= m5.save_counts(w, wf_b)["saves"],
                "c": before[wf_c]["saves"] <= m5.save_counts(w, wf_c)["saves"],
            },
        )

        # 5. finish all three: B's review approves; A (python) builds, is
        #    reviewed and published; C is approved, built, reviewed, published.
        m5.focus(w, wf_b)
        _approve_review(w, a, rrun_b)
        _delivered(w)
        m5.focus(w, wf_a)
        head_a = _build_done(w, a, fa["build_run"], "Alpha")
        _approve_review(w, a, _review_run(w))
        _delivered(w)
        m5.focus(w, wf_c)
        brun_c = _approve(w, w.question())
        head_c = _build_done(w, a, brun_c, "Charlie")
        _approve_review(w, a, _review_run(w))
        _delivered(w)

        heads = {wf_a: head_a, wf_b: head_b, wf_c: head_c}
        assert len(set(heads.values())) == 3
        prs = {wf: _one_pr(w, wf) for wf in heads}
        assert len(w.prs()) == 3 and len(gh_calls(w, "pr", "create")) == 3
        opened = [t for t in w.telegram_texts() if t.startswith("PR opened: ")]
        assert len(opened) == 3  # one notice each
        facts = {"a": _facts(w, wf_a, task_a), "b": _facts(w, wf_b, tb)}
        facts["c"] = _facts(w, wf_c, task_c)
        assert facts["a"]["pinned"] == ["python", None] and facts["a"]["thread"] is None
        for key in ("b", "c"):
            assert facts[key]["pinned"] == ["langgraph", "deliver/1"]
            assert facts[key]["thread"] == ["deliver/1", 1, 0]
            assert facts[key]["admitted"]["executor_reason"] == "setting"
        assert m5.thread_count(w) == 2
        assert _graph_events(w, wf_a) == []
        for wf in (wf_b, wf_c):  # the graph ran each thread to its end
            assert m5.thread_row(w, wf)["node"] == "__end__"
            assert m5.thread_row(w, wf)["diverged"] == 0
        # every delivery ran each step once, whatever its executor
        for key in ("a", "b", "c"):
            assert set(facts[key]["runs"].values()) == {1}, facts[key]["runs"]
            assert [k.split(":")[1] for k in facts[key]["runs"]] == [
                "plan",
                "build",
                "review",
            ]
        assert m5.outbound() == []
        w.record(
            "5 all three delivered: one PR each",
            deliveries=facts,
            prs=len(prs),
            pr_create_calls=len(gh_calls(w, "pr", "create")),
            pr_opened_notices=len(opened),
            threads=m5.thread_count(w),
            outbound_connections=m5.outbound(),
        )
        write_world_artifact(w, "m5_executor_pinning", "python_then_langgraph")
        m5.write_companion(w, "m5_executor_pinning.python_then_langgraph")
    finally:
        w.stop()


def test_m5_pinning_langgraph_unavailable_and_repair(tmp_path, monkeypatch, capsys):
    """World 2: B is pinned to LangGraph, then the daemon restarts with LangGraph
    failing its import. B only waits (with the reason): no failed step, no
    question. A (python) finishes; a new delivery D is admitted on Python with
    the reason. The operator's repair moves B to Python; the tick picks it up
    and B finishes there with one PR and its graph thread kept."""
    w = World(tmp_path, monkeypatch, executor="python", accounts=ACCOUNTS)
    w.start()
    try:
        a = Agents(w)
        # 1. A on python (to its build); then langgraph is switched on and B is
        #    admitted under it (to its build): one thread, parked.
        fa = admit_to_build(w, a, "Alpha")
        wf_a, task_a = w.wf_id, fa["task"]
        m5.switch_executor(w, "langgraph")
        w.restart()
        assert w.engine.executor_status["langgraph"].passed
        fb = admit_to_build(w, a, "Bravo")
        wf_b, task_b = w.wf_id, fb["task"]
        w.settle()
        parked = m5.thread_row(w, wf_b)
        assert parked["node"] == "await_outcome", parked
        assert parked["interrupt"]["run_id"] == fb["build_run"]["id"]
        assert m5.thread_row(w, wf_a) is None and m5.thread_count(w) == 1
        saves_b = m5.save_counts(w, wf_b)
        w.record(
            "1 A on python, B pinned to langgraph deliver/1",
            a=_facts(w, wf_a, task_a),
            b=_facts(w, wf_b, task_b),
            parked={"node": parked["node"], "run": "build"},
            saves=saves_b,
        )
        # What the graph did, up to the moment it stops being available.
        m5.write_companion(w, "m5_executor_pinning.langgraph_unavailable")

        # 2. the daemon restarts with LangGraph failing its import.
        def no_langgraph() -> None:
            raise ImportError(NO_LANGGRAPH)

        monkeypatch.setattr(deps, "require_langgraph", no_langgraph)
        w.restart()
        w.settle()
        status = w.engine.executor_status["langgraph"]
        assert not status.passed and status.reason == f"import: {NO_LANGGRAPH}"
        assert "langgraph" not in w.engine._executors  # nothing runs graphs now
        m5.focus(w, wf_b)
        # M5 final fix B: the reason said once (P2-3)
        why = (
            f"the LangGraph executor is unavailable: import: {NO_LANGGRAPH}; "
            "see `switchboard doctor` (executor)"
        )
        # end M5 final fix B
        detail = m5.task_detail(w, task_b)
        executor = detail["delivery"]["executor"]
        assert executor["name"] == "langgraph" and executor["available"] is False
        assert executor["version"] == "deliver/1"
        assert executor["waiting_on"]["reason"] == why
        assert detail["delivery"]["waiting_reason"] == why
        b_steps = [[s["seq"], s["kind"], s["state"]] for s in w.steps()]
        assert not any(s[2] == "failed" for s in b_steps), b_steps  # none failed
        questions = m5.question_rows(w, wf_b)
        assert [q for q in questions if q[1] == "failure"] == [], questions
        assert w.question() is None  # no pending question
        assert w.workflow()["status"] == "active"
        kicked: list[str] = []
        real_rekick = w.engine.rekick_executor_waits

        def rekick() -> list[str]:
            out = real_rekick()
            kicked.extend(out)
            return out

        w.engine.rekick_executor_waits = rekick
        w.record(
            "2 langgraph cannot import: B waits with the reason",
            acceptance={"passed": status.passed, "reason": status.reason},
            b_executor={
                "name": executor["name"],
                "version": executor["version"],
                "available": executor["available"],
                "waiting_on": executor["waiting_on"]["reason"],
            },
            waiting_reason=detail["delivery"]["waiting_reason"],
            b_steps=b_steps,
            questions=questions,
            workflow=w.workflow()["status"],
            new_admissions=_new_admissions(w),
        )

        # 3. B's builder ends its turn while the executor is unavailable: the
        #    output waits to be read; still no failure, no question, no step.
        m5.focus(w, wf_b)
        head_b = _build_done(w, a, fb["build_run"], "Bravo")
        _ticks(w, 8)  # the daemon's ticks go by: nothing picks B up
        assert [[s["seq"], s["kind"], s["state"]] for s in w.steps()] == b_steps
        assert w.call(records.candidates_of, w.core, wf_b) == []  # not frozen
        assert [q for q in m5.question_rows(w, wf_b) if q[1] == "failure"] == []
        assert w.question() is None
        assert m5.task_detail(w, task_b)["delivery"]["waiting_reason"] == why
        assert m5.save_counts(w, wf_b) == saves_b  # the graph wrote nothing
        w.record(
            "3 B's build turn ends while waiting: nothing is read or failed",
            steps_unchanged=True,
            candidates=0,
            waiting_reason_unchanged=True,
            saves_unchanged=True,
        )

        # 4. A (python) is not held up: it finishes to a PR.
        m5.focus(w, wf_a)
        assert _executor_api(w, task_a)["name"] == "python"
        head_a = _build_done(w, a, fa["build_run"], "Alpha")
        _approve_review(w, a, _review_run(w))
        _delivered(w)
        assert _one_pr(w, wf_a)["headRefOid"] == head_a
        assert m5.thread_row(w, wf_a) is None
        w.record(
            "4 A (python) finishes with one PR",
            a=_facts(w, wf_a, task_a),
            prs=len(w.prs()),
        )

        # 5. a new delivery D is admitted: python, with the reason (admission
        #    never refuses because LangGraph is unavailable), and it runs.
        td = w.admit("Delta", _body("Delta"))
        wf_d = w.wf_id
        gate_d = _plan_to_gate(w, a)
        admitted = m5.admitted_event(w, wf_d)
        assert admitted["executor"] == "python" and admitted["executor_version"] is None
        assert admitted["executor_reason"] == (
            f"langgraph unavailable: import: {NO_LANGGRAPH}"
        )
        assert m5.thread_row(w, wf_d) is None
        assert gate_d["body"]["gate"] == "plan"
        assert _executor_api(w, td)["available"] is True
        w.record(
            "5 D admitted on python with the reason, and runs",
            d=_facts(w, wf_d, td),
            gate=gate_d["body"]["gate"],
        )

        # 6. the operator's repair: one command, one tick; B moves to Python.
        assert w.call(records.candidates_of, w.core, wf_b) == []  # B still waits
        before_repair = {
            "thread": m5.thread_row(w, wf_b),
            "saves": m5.save_counts(w, wf_b),
        }
        capsys.readouterr()  # drop what the daemon's start printed
        code = main(["workflow", "executor", wf_b, "python", "--config", str(w.cfg)])
        out = capsys.readouterr()
        assert code == 0, out
        assert out.out.strip() == (
            f"workflow {wf_b} now runs on the python executor; "
            "the daemon picks it up within 10 s"
        )
        row = w.call(records.get_workflow, w.core, wf_b)
        assert [row.executor, row.executor_version] == ["python", None]
        changed = m5.events_of(w, wf_b, "workflow.executor_changed")
        assert len(changed) == 1
        assert [changed[0][k] for k in ("by", "frm", "to")] == [
            "operator",
            "langgraph",
            "python",
        ]
        w.wait(lambda: wf_b in kicked, "the tick's re-kick of B", 30)
        assert kicked.count(wf_b) == 1  # kicked once, not every tick
        m5.focus(w, wf_b)
        cands = w.wait(lambda: w.call(records.candidates_of, w.core, wf_b), "freeze")
        assert [c.head_sha for c in cands] == [head_b]  # Python read the output
        w.record(
            "6 the repair: B on python, picked up by the tick",
            exit_code=code,
            message=out.out.strip().replace(wf_b, "<wf>"),
            b_pinned=[row.executor, row.executor_version],
            executor_changed=[[e["by"], e["frm"], e["to"]] for e in changed],
            kicked_once=kicked.count(wf_b) == 1,
            candidate_frozen=True,
        )

        # 7. B finishes under Python: one review, one PR; its graph thread row
        #    (and its saves) are kept, and Python wrote nothing to them.
        _approve_review(w, a, _review_run(w))
        _delivered(w)
        assert _one_pr(w, wf_b)["headRefOid"] == head_b
        assert len(w.prs()) == 2 and len(gh_calls(w, "pr", "create")) == 2
        after = m5.thread_row(w, wf_b)
        assert after == before_repair["thread"]  # kept as it was
        assert m5.save_counts(w, wf_b) == before_repair["saves"]
        assert m5.thread_count(w) == 1
        facts_b = _facts(w, wf_b, task_b)
        assert facts_b["pinned"] == ["python", None]
        assert facts_b["thread"] == ["deliver/1", 1, 0]  # the row stays
        assert set(facts_b["runs"].values()) == {1}  # one run per step
        assert [t for t in w.telegram_texts() if t.startswith("PR opened: ")] != []
        assert m5.outbound() == []
        w.record(
            "7 B delivered under Python: one PR, its graph thread kept",
            b=facts_b,
            prs=len(w.prs()),
            pr_create_calls=len(gh_calls(w, "pr", "create")),
            thread_kept=after == before_repair["thread"],
            saves_unchanged=m5.save_counts(w, wf_b) == before_repair["saves"],
            threads=m5.thread_count(w),
            outbound_connections=m5.outbound(),
        )
        write_world_artifact(w, "m5_executor_pinning", "langgraph_unavailable")
    finally:
        w.stop()
