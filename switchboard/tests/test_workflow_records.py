"""M4 Task 2: workflow records, the consistent view and compare-and-set
transitions.

Failure modes pinned here (written before the code, AGENTS.md):
1. Two transitions racing on one step: the second compare-and-set returns
   False and writes no event.
2. Inserting a second open step raises `Conflict` (never a raw
   IntegrityError) and the transaction that tried it rolls back whole: the
   first step's close is undone too, so no workflow is left with zero open
   steps and no outcome.
3. An event write that fails rolls back its state change (one transaction).
4. `admit` twice: the second is `Conflict` and no second plan step exists.
5. `seq` stays gap-free and unique under repeated `close_and_next`.
6. `load_view` ignores superseded candidates, stale verdicts, answered
   questions and released workspaces, and its reads are one snapshot (a
   write landing mid-view is not seen).
7. A workspace path can be registered again only after the first row is
   released; releasing keeps the row.
8. `personas` and `input` JSON round-trip exactly; personas must be
   `dict[str, str]` (ids only).
9. Closing a step that is not open is `Conflict`; an outcome that is not a
   closed state, or a step column outside the allow-list, is refused before
   anything is written.
10. The output event never carries the body.
"""

import json
import sqlite3

import pytest

from switchboard.core.service import Core, NotFound
from switchboard.core.store import connect
from switchboard.workflow import records as rec
from switchboard.workflow import transitions as tr
from tests.workflow_fixtures import history_task  # 031 Task 14

SHA = "a" * 40


@pytest.fixture
def wf(tmp_path):
    core = Core(connect(tmp_path / "db.sqlite"))
    # 031 Task 14: a Deliver task is history (written raw); its workflow rows
    # are the records this module reads and writes
    task = core.get_task(history_task(core, title="deliver it"))
    wf_id = tr.create_workflow(
        core,
        task_id=task.id,
        personas={"plan": "p_plan", "build": "p_b", "review": "p_r"},
        cycle_cap=5,
        branch=f"sb/{task.id}",
        base_ref="main",
        repo_slug="octo/app",
    )
    return core, task, wf_id


def _admit(core, wf_id):
    return tr.admit(
        core, wf_id, by="operator", via="api", start_sha=SHA, message_id=None
    )


def test_create_workflow_is_a_draft_with_its_event(wf):
    core, task, wf_id = wf
    w = rec.get_workflow(core, wf_id)
    assert (w.status, w.kind, w.version, w.executor, w.cycle_cap, w.cycles_used) == (
        "draft",
        "deliver",
        1,
        "python",
        5,
        0,
    )
    assert w.personas == {"plan": "p_plan", "build": "p_b", "review": "p_r"}
    assert rec.workflow_for_task(core, task.id).id == wf_id
    assert [e["kind"] for e in core.events_for("workflow", wf_id)] == [
        "workflow.created"
    ]
    with pytest.raises(NotFound):
        rec.get_workflow(core, "wf_missing")


def test_personas_must_be_ids(tmp_path):
    core = Core(connect(tmp_path / "db.sqlite"))
    task = core.get_task(history_task(core, title="x"))
    with pytest.raises(TypeError):
        tr.create_workflow(
            core,
            task_id=task.id,
            personas={"plan": {"instructions": "inline"}},
            cycle_cap=5,
            branch="b",
            base_ref="main",
            repo_slug="o/a",
        )
    assert rec.workflow_for_task(core, task.id) is None


def test_admit_inserts_the_plan_step_once(wf):
    core, _, wf_id = wf
    step_id = _admit(core, wf_id)
    with pytest.raises(tr.Conflict):
        _admit(core, wf_id)
    view = rec.load_view(core, wf_id)
    assert (view.workflow.status, view.open_step.id, view.open_step.kind) == (
        "active",
        step_id,
        "plan",
    )
    assert [s.seq for s in view.steps] == [1]
    w = view.workflow
    assert (w.admitted_by, w.admitted_via, w.start_sha) == ("operator", "api", SHA)
    kinds = [e["kind"] for e in core.events_for("workflow", wf_id)]
    assert kinds == ["workflow.created", "workflow.admitted", "step.created"]


def test_cas_loses_quietly_and_writes_no_event(wf):
    core, _, wf_id = wf
    step_id = _admit(core, wf_id)
    assert tr.cas_step(core, step_id, ("pending",), "running", run_id=None)
    before = len(core.events_for("workflow", wf_id))
    assert not tr.cas_step(core, step_id, ("pending",), "running")
    assert len(core.events_for("workflow", wf_id)) == before
    assert rec.get_step(core, step_id).started_at is not None
    assert not tr.cas_step(core, "st_missing", ("pending",), "running")


def test_cas_refuses_unknown_columns_and_states(wf):
    core, _, wf_id = wf
    step_id = _admit(core, wf_id)
    with pytest.raises(ValueError):
        tr.cas_step(core, step_id, ("pending",), "running", kind="build")
    with pytest.raises(ValueError):
        tr.cas_step(core, step_id, ("pending",), "exploded")
    with pytest.raises(ValueError):
        tr.close_and_next(core, step_id, "running", "plan_gate")
    assert rec.get_step(core, step_id).state == "pending"


def test_second_open_step_is_a_conflict_and_rolls_back_the_close(wf):
    core, _, wf_id = wf
    step_id = _admit(core, wf_id)
    before = len(core.events_for("workflow", wf_id))
    with pytest.raises(tr.Conflict), core.tx():
        tr.close_and_next_tx(core, step_id, "succeeded", "plan_gate")
        tr.insert_step_tx(core, wf_id, "build")  # a second open step
    step = rec.get_step(core, step_id)
    assert step.state == "pending" and rec.open_step(core, wf_id).id == step_id
    assert [s.seq for s in rec.steps_of(core, wf_id)] == [1]
    assert len(core.events_for("workflow", wf_id)) == before


def test_closing_a_closed_step_is_a_conflict(wf):
    core, _, wf_id = wf
    s = _admit(core, wf_id)
    nxt = tr.close_and_next(core, s, "succeeded", "plan_gate")
    with pytest.raises(tr.Conflict):
        tr.close_and_next(core, s, "failed", "build")
    assert rec.open_step(core, wf_id).id == nxt
    assert rec.get_step(core, s).state == "succeeded"


def test_failed_event_write_rolls_back_the_state_change(wf, monkeypatch):
    core, _, wf_id = wf
    step_id = _admit(core, wf_id)
    real = core._event

    def boom(subject_type, subject_id, kind, **data):
        if kind == "step.state":
            raise sqlite3.OperationalError("disk I/O error")
        real(subject_type, subject_id, kind, **data)

    monkeypatch.setattr(core, "_event", boom)
    with pytest.raises(sqlite3.OperationalError):
        tr.cas_step(core, step_id, ("pending",), "running")
    step = rec.get_step(core, step_id)
    assert (step.state, step.started_at) == ("pending", None)
    with pytest.raises(sqlite3.OperationalError):
        tr.close_and_next(core, step_id, "failed", "plan")
    assert [s.state for s in rec.steps_of(core, wf_id)] == ["pending"]


def test_close_and_next_keeps_seq_gap_free(wf):
    core, _, wf_id = wf
    s = _admit(core, wf_id)
    for kind in ("plan_gate", "build", "freeze"):
        s = tr.close_and_next(core, s, "succeeded", kind)
    steps = rec.steps_of(core, wf_id)
    assert [x.seq for x in steps] == [1, 2, 3, 4]
    assert [x.state for x in steps][:3] == ["succeeded"] * 3
    assert all(x.finished_at is not None for x in steps[:3])
    assert steps[3].finished_at is None and rec.open_step(core, wf_id).id == s
    assert tr.close_and_next(core, s, "failed", None, error="x" * 5000) is None
    assert rec.open_step(core, wf_id) is None
    assert len(rec.get_step(core, s).error) == 2000


def test_input_round_trips_exactly(wf):
    core, _, wf_id = wf
    s = _admit(core, wf_id)
    payload = {
        "candidate_id": "c_1",
        "operator_note": "naïve — ok",
        "n": [1, {"k": None}],
    }
    nxt = tr.close_and_next(
        core, s, "succeeded", "build", purpose="retry", input=payload
    )
    step = rec.get_step(core, nxt)
    assert (step.input, step.purpose, step.state) == (payload, "retry", "pending")
    new = {"a": "b"}
    assert tr.cas_step(core, nxt, ("pending",), "pending", input=new)
    assert rec.get_step(core, nxt).input == new


def test_status_cycles_cap_rebuilds_and_plan_approval(wf):
    core, _, wf_id = wf
    _admit(core, wf_id)
    assert not tr.set_status(core, wf_id, "delivered", expect=("draft",))
    assert tr.set_status(
        core, wf_id, "waiting_operator", expect=("active",), why="gate"
    )
    with pytest.raises(ValueError):
        tr.set_status(core, wf_id, "exploded")
    assert tr.bump_cycle(core, wf_id, reason="review", source="v_1") == 1
    assert tr.bump_cycle(core, wf_id, reason="validation", source="va_1") == 2
    assert tr.extend_cap(core, wf_id, by_whom="operator") == 6
    assert tr.bump_rebuilds(core, wf_id) == 1
    w = rec.get_workflow(core, wf_id)
    assert (w.status, w.cycles_used, w.cycle_cap, w.rebuilds_used) == (
        "waiting_operator",
        2,
        6,
        1,
    )
    assert rec.workflows_with_status(core, ("waiting_operator",))[0].id == wf_id
    assert rec.workflows_with_status(core, ("delivered",)) == []
    events = core.events_for("workflow", wf_id)
    status = [e for e in events if e["kind"] == "workflow.status"]
    assert [(e["from"], e["to"], e.get("why")) for e in status] == [
        ("active", "waiting_operator", "gate")
    ]
    assert [e["kind"] for e in events].count("workflow.cycle") == 2
    assert "workflow.cap_extended" in [e["kind"] for e in events]


def test_output_record_event_carries_no_body(wf):
    core, _, wf_id = wf
    s = _admit(core, wf_id)
    with core.tx():
        out = tr.record_output_tx(
            core,
            wf_id=wf_id,
            step_id=s,
            run_id=None,
            kind="plan",
            schema="switchboard.plan/1",
            author="agent",
            status="accepted",
            body={"summary_plain": "SECRET-BODY"},
            text="# plan SECRET-TEXT",
            sha256="0" * 64,
            problems=[],
            version=1,
        )
    assert rec.get_output(core, out).body == {"summary_plain": "SECRET-BODY"}
    events = str(core.events_for("workflow", wf_id))
    assert "SECRET-BODY" not in events and "SECRET-TEXT" not in events
    assert [o.id for o in rec.accepted_plans(core, wf_id)] == [out]
    assert rec.latest_plan(core, wf_id).id == out
    tr.set_approved_plan(core, wf_id, out)
    assert rec.get_workflow(core, wf_id).approved_plan_id == out


def test_plans_order_by_version_and_skip_rejected(wf):
    core, _, wf_id = wf
    s = _admit(core, wf_id)

    def out(status, version, problems=()):
        return tr.record_output(
            core,
            wf_id=wf_id,
            step_id=s,
            run_id=None,
            kind="plan",
            schema="switchboard.plan/1",
            author="agent",
            status=status,
            body=None,
            text="t",
            sha256="0" * 64,
            problems=list(problems),
            version=version,
        )

    v2 = out("accepted", 2)
    v1 = out("accepted", 1)
    bad = out("rejected", None, ["p"] * 30)
    assert [o.id for o in rec.accepted_plans(core, wf_id)] == [v1, v2]
    assert rec.latest_plan(core, wf_id).id == v2
    assert rec.get_output(core, bad).problems == ["p"] * 30
    ev = [e for e in core.events_for("workflow", wf_id) if e["kind"] == "step.output"]
    assert len(ev[-1]["problems"]) == 10
    assert tr.bump_output_retries(core, s) == 1


def test_link_run_and_run_for_step(wf):
    core, task, wf_id = wf
    s = _admit(core, wf_id)
    assert rec.run_for_step(core, s) is None
    r1 = core.create_run(task.id, "claude", "planner", "a", "/w", "b", step_id=s)
    r2 = core.create_run(task.id, "claude", "planner", "a", "/w", "b", step_id=s)
    tr.link_run(core, s, r2.id)
    assert rec.get_step(core, s).run_id == r2.id
    assert rec.run_for_step(core, s).id == r2.id != r1.id
    nxt = tr.close_and_next(core, s, "succeeded", "plan_gate")
    with pytest.raises(tr.Conflict):
        tr.link_run(core, s, r1.id)
    assert rec.load_view(core, wf_id).run is None and nxt


def test_workspaces_register_again_only_after_release(wf):
    core, task, wf_id = wf
    s = _admit(core, wf_id)
    with core.tx():
        a = tr.add_workspace_tx(core, task_id=task.id, kind="plan", path="/w/p")
        assert tr.release_workspace_tx(core, a, "test")
        b = tr.add_workspace_tx(core, task_id=task.id, kind="plan", path="/w/p")
    assert [w.id for w in rec.live_workspaces(core, task.id)] == [b]
    released = rec.get_workspace(core, a)
    assert (released.released_at is not None, released.release_reason) == (True, "test")
    with pytest.raises(sqlite3.IntegrityError), core.tx():
        tr.add_workspace_tx(core, task_id=task.id, kind="plan", path="/w/p")
    assert not tr.release_workspace(core, a, "again")
    assert rec.get_workspace(core, a).release_reason == "test"
    kinds = [e["kind"] for e in core.events_for("task", task.id)]
    assert (
        kinds.count("workspace.created") == 2 and kinds.count("workspace.released") == 1
    )
    assert rec.load_view(core, wf_id).candidate is None  # none yet
    assert rec.load_view(core, wf_id).open_step.id == s


def _candidate(core, wf_id, step_id, seq, status):
    cid = f"c_{seq}"
    now = core.now()
    with core.tx():
        core.conn.execute(
            "INSERT INTO candidates (id, workflow_id, step_id, seq, branch, head_sha,"
            " tree_sha, base_sha, target_ref, target_sha, changed_json, files_changed,"
            " insertions, deletions, agent_config_paths_json, status, created_at,"
            " updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                cid,
                wf_id,
                step_id,
                seq,
                "sb/x",
                "h" * 40,
                "t" * 40,
                "b" * 40,
                "refs/heads/main",
                "b" * 40,
                json.dumps([{"path": "a.py"}]),
                1,
                3,
                0,
                json.dumps(["CLAUDE.md"]),
                status,
                now,
                now,
            ),
        )
    return cid


def _verdict(core, cand, step_id, out_id, vid, status):
    with core.tx():
        core.conn.execute(
            "INSERT INTO verdicts (id, candidate_id, step_id, output_id, runtime,"
            " verdict, reviewed_sha, base_sha, evidence_digest, status, packets_json,"
            " summary_plain, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                vid,
                cand,
                step_id,
                out_id,
                "codex",
                "approve",
                "h" * 40,
                "b" * 40,
                "e" * 64,
                status,
                "[]",
                "ok",
                core.now(),
            ),
        )


def test_view_ignores_superseded_stale_and_answered(wf):
    core, _, wf_id = wf
    s1 = _admit(core, wf_id)
    s2 = tr.close_and_next(core, s1, "succeeded", "build")
    s3 = tr.close_and_next(core, s2, "succeeded", "build", purpose="correction")
    s4 = tr.close_and_next(core, s3, "succeeded", "review")
    c1 = _candidate(core, wf_id, s2, 1, "superseded")
    c2 = _candidate(core, wf_id, s3, 2, "frozen")
    out = tr.record_output(
        core,
        wf_id=wf_id,
        step_id=s4,
        run_id=None,
        kind="verdict",
        schema="switchboard.verdict/1",
        author="agent",
        status="accepted",
        body={},
        text=None,
        sha256="0" * 64,
        problems=[],
    )
    _verdict(core, c1, s4, out, "v_old", "accepted")
    _verdict(core, c2, s4, out, "v_stale", "stale")
    with core.tx():
        core.conn.execute(
            "INSERT INTO validations (id, candidate_id, attempt, status,"
            " config_digest, started_at) VALUES"
            " ('va_1', ?, 1, 'failed', 'd', ?), ('va_2', ?, 2, 'passed', 'd', ?)",
            (c2, core.now(), c2, core.now()),
        )
        core.conn.execute(
            "INSERT INTO validation_receipts (id, validation_id, seq, name, argv_json,"
            " cwd, required, network, status, timed_out, runner_json, started_at)"
            " VALUES ('rc_1', 'va_2', 1, 'test', '[\"pytest\"]', '.', 1, 0, 'passed',"
            ' 0, \'{"kind": "test"}\', ?)',
            (core.now(),),
        )
        core.conn.execute(
            "INSERT INTO workflow_questions (id, workflow_id, step_id, kind, body_json,"
            " status, answer_json, created_at) VALUES"
            " ('q_old', ?, ?, 'decision', '{}', 'answered', '{\"action\": \"x\"}', ?)",
            (wf_id, s4, core.now()),
        )
    view = rec.load_view(core, wf_id)
    assert view.candidate.id == c2 and view.candidate.changed == [{"path": "a.py"}]
    assert view.candidate.agent_config_paths == ["CLAUDE.md"]
    assert view.verdict is None  # c2's only verdict is stale; c1 is superseded
    assert view.question is None
    assert view.validation.id == "va_2" and view.last_step.id == s4
    assert [v.id for v in rec.validations_of(core, c2)] == ["va_1", "va_2"]
    (receipt,) = rec.receipts_of(core, "va_2")
    assert (receipt.argv, receipt.required, receipt.network, receipt.timed_out) == (
        ["pytest"],
        True,
        False,
        False,
    )
    assert receipt.runner == {"kind": "test"}
    assert [c.id for c in rec.candidates_of(core, wf_id)] == [c1, c2]
    assert [v.id for v in rec.verdicts_of(core, c2)] == ["v_stale"]
    assert rec.accepted_verdict(core, c1).id == "v_old"
    with core.tx():
        core.conn.execute(
            "INSERT INTO workflow_questions (id, workflow_id, step_id, kind, body_json,"
            " status, created_at) VALUES ('q_new', ?, ?, 'decision', '{\"a\": 1}',"
            " 'pending', ?)",
            (wf_id, s4, core.now()),
        )
    q = rec.load_view(core, wf_id).question
    assert (q.id, q.workflow_id, q.run_id, q.body) == ("q_new", wf_id, None, {"a": 1})


def test_view_reads_are_one_snapshot(wf, tmp_path, monkeypatch):
    core, _, wf_id = wf
    s = _admit(core, wf_id)
    other = connect(tmp_path / "db.sqlite")
    real = rec.latest_candidate

    def write_mid_view(c, w):
        # Another writer lands after the view began reading.
        other.execute(
            "INSERT INTO workflow_questions (id, workflow_id, step_id, kind,"
            " body_json, status, created_at) VALUES ('q_mid', ?, ?, 'decision',"
            " '{}', 'pending', 'x')",
            (wf_id, s),
        )
        return real(c, w)

    monkeypatch.setattr(rec, "latest_candidate", write_mid_view)
    assert rec.load_view(core, wf_id).question is None
    assert not core.conn.in_transaction
    monkeypatch.setattr(rec, "latest_candidate", real)
    assert rec.load_view(core, wf_id).question.id == "q_mid"


def test_view_inside_a_transaction_and_on_error(wf):
    core, _, wf_id = wf
    s = _admit(core, wf_id)
    with core.tx():
        assert rec.load_view(core, wf_id).open_step.id == s
        assert core.conn.in_transaction
    with pytest.raises(NotFound):
        rec.load_view(core, "wf_missing")
    assert not core.conn.in_transaction


def test_ops_and_task_source_readers(wf):
    core, task, wf_id = wf
    s1 = _admit(core, wf_id)
    s2 = tr.close_and_next(core, s1, "succeeded", "build")
    c = _candidate(core, wf_id, s2, 1, "frozen")
    with core.tx():
        core.conn.execute(
            "INSERT INTO publication_ops (id, workflow_id, candidate_id, kind, op_key,"
            " state, request_json, created_at, updated_at) VALUES"
            " ('op_1', ?, ?, 'push', 'k1', 'attempted', '{\"sha\": \"h\"}', ?, ?)",
            (wf_id, c, core.now(), core.now()),
        )
        core.conn.execute(
            "INSERT INTO task_sources (task_id, source, external_ref, brief_json,"
            " created_at) VALUES (?, 'conversation', NULL, '{\"messages\": []}', ?)",
            (task.id, core.now()),
        )
    (op,) = rec.ops_of(core, wf_id)
    assert (op.request, op.receipt) == ({"sha": "h"}, None)
    assert rec.get_op(core, "op_1") == op == rec.op_by_key(core, "k1")
    assert rec.op_by_key(core, "nope") is None
    assert rec.load_view(core, wf_id).ops == (op,)
    assert rec.task_source(core, task.id).brief == {"messages": []}
    assert rec.task_source(core, "t_none") is None
    assert rec.get_candidate(core, c).status == "frozen"
    for reader in (
        rec.get_step,
        rec.get_output,
        rec.get_candidate,
        rec.get_op,
        rec.get_workspace,
    ):
        with pytest.raises(NotFound):
            reader(core, "missing")
