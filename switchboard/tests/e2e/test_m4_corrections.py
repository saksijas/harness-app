# switchboard/tests/e2e/test_m4_corrections.py (Task 21)
"""Corrections (spec §17 scenario 3; D7, §6.6, §7.2).

r1 corrections_required with p1 (core/queue.py:3-4) and p2
(tests/test_queue.py:1-2) -> a correction build that resumes the builder's
session -> c2 -> r2 re-reviews only the correction set (a packet outside the
delta is rejected) -> approved -> PR.

Failure modes: a correction build that loses the builder's session or account;
packets missing from the correction prompt; a superseded candidate still
used; a re-review that reviews the whole change instead of the correction set;
a new packet outside the delta (no `regression_of`) accepted; a cooling
build account blocking the correction instead of handing off."""

from datetime import timedelta

from switchboard.core import account_state
from switchboard.workflow import records
from tests.e2e.m4_harness import (
    CHANGE,
    QUEUE_PY,
    Agents,
    World,
    open_run,
    packet,
    pr_body_lines,
    rejected_problems,
    to_build,
    wf_events,
)

ARTIFACT_KEYS = (
    "m4_corrections",
    (
        "packets",
        "followups",
        "steps",
        "candidates",
        "validations",
        "verdicts",
        "ops",
        "prs",
        "telegram",
        "cycles",
    ),
)

SNAPSHOT_KEYS = (
    "steps",
    "candidates",
    "validations",
    "verdicts",
    "ops",
    "prs",
    "telegram",
    "cycles",
)

P1 = packet("p1", "core/queue.py", (3, 4), "An unlocked task must answer 202.")
P2 = packet("p2", "tests/test_queue.py", (1, 2), "The test imports a private name.")
FIXED_QUEUE_PY = QUEUE_PY + "\n\nUNLOCKED = 202\n"
DISPUTE = "queue_status is the public entry point; the import is fine"


def _first_review(w: World, a: Agents, seen: set[str]) -> dict:
    """Plan -> build -> c1 -> r1 corrections_required (p1, p2) handed in;
    returns the facts (the r1 verdict is accepted when its run finishes)."""
    _, brun = to_build(w, a, seen)
    head1 = a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
    a.finish(brun)
    rstep, rrun = open_run(w, "review", seen)
    a.review(rrun, verdict="corrections_required", packets=[P1, P2])
    return {"build_run": brun, "head1": head1, "r1": rstep, "r1_run": rrun}


def test_m4_corrections(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        seen: set[str] = set()
        f = _first_review(w, a, seen)
        a.finish(f["r1_run"])
        brun = f["build_run"]

        # 1. the correction build: one cycle, the builder's session resumed
        # on the same account, the packets listed in the prompt.
        cstep, crun = open_run(w, "build", seen)
        assert cstep["purpose"] == "correction"
        wf = w.workflow()
        assert [wf["cycles_used"], wf["cycle_cap"]] == [1, 5]
        cands = w.call(records.candidates_of, w.core, w.wf_id)
        vd1 = w.call(records.verdicts_of, w.core, cands[0].id)[0]
        assert (vd1.verdict, vd1.status) == ("corrections_required", "accepted")
        refs = [f"{vd1.id}/p1", f"{vd1.id}/p2"]
        assert [p["ref"] for p in cstep["input"]["correction_set"]["packets"]] == refs
        claude = w.fake("claude")
        spec, prompt = claude.resumed[-1]
        assert spec.run_id == crun["id"]
        assert crun["account"] == brun["account"]
        assert crun["session_id"] == brun["session_id"]
        mode = wf_events(w, "step.builder_session")
        assert [(e["step_id"], e["mode"]) for e in mode] == [(cstep["id"], "resumed")]
        data = prompt.split("correction_set", 1)[1]
        assert data.index(f"[{refs[0]}]") < data.index(f"[{refs[1]}]")
        assert f"- {refs[0]}\n- {refs[1]}" in prompt
        w.record(
            "1 r1 corrections_required (p1, p2) -> correction build resumes",
            packets=[
                [p["ref"], p["file"], p["line_start"], p["line_end"]]
                for p in cstep["input"]["correction_set"]["packets"]
            ],
            correction_step={k: cstep[k] for k in ("id", "kind", "purpose")},
            build_run={k: brun[k] for k in ("id", "account", "session_id")},
            correction_run={k: crun[k] for k in ("id", "account", "session_id")},
            builder_session=[e["mode"] for e in mode],
            prompt_refs_in_order=True,
            cycles=[wf["cycles_used"], wf["cycle_cap"]],
        )

        # 2. p1 fixed, p2 disputed with a note -> c2, c1 superseded.
        head2 = a.build(
            crun,
            files={"core/queue.py": FIXED_QUEUE_PY},
            message="queue: name the unlocked status",
            addressed=[
                {"packet_id": refs[0], "status": "fixed", "note": "named it"},
                {"packet_id": refs[1], "status": "disputed", "note": DISPUTE},
            ],
        )
        a.finish(crun)
        r2, r2run = open_run(w, "review", seen)
        cands = w.call(records.candidates_of, w.core, w.wf_id)
        assert [(c.seq, c.status) for c in cands] == [
            (1, "superseded"),
            (2, "validated"),
        ]
        assert cands[1].head_sha == head2
        assert cands[1].correction_of == vd1.id
        vals = w.call(records.validations_of, w.core, cands[1].id)
        assert [v.status for v in vals] == ["passed"]
        # r2 is a re-review: the delta range and the disputed note (a claim).
        assert r2["input"]["rereview_of"] == vd1.id
        spec2, rprompt = w.fake("codex").started[-1]
        assert spec2.run_id == r2run["id"]
        delta_range = f"{f['head1']}..{head2}"
        assert delta_range in rprompt
        assert DISPUTE in rprompt
        assert "they are the Builder's claims, not evidence" in rprompt
        assert "core/queue.py" in rprompt.split("delta_files", 1)[1]
        w.record(
            "2 p1 fixed, p2 disputed -> c2 frozen, c1 superseded -> r2 re-review",
            candidates=[[c.seq, c.status, c.head_sha, c.correction_of] for c in cands],
            validation=[v.status for v in vals],
            rereview_of=r2["input"]["rereview_of"],
            delta_range=delta_range,
            prompt_carries_dispute=True,
        )

        # 3. a new packet outside the delta is rejected (follow-up names the
        # delta); the second output resolves both -> approved -> PR.
        resolved = [
            {"packet_id": refs[0], "status": "resolved", "note": ""},
            {"packet_id": refs[1], "status": "resolved", "note": "dispute accepted"},
        ]
        a.review(
            r2run,
            verdict="corrections_required",
            packets=[packet("p1", "README.md", (1, 1), "The README is stale.")],
            resolved=resolved,
        )
        a.finish(r2run)
        problems = rejected_problems(w, r2["id"])
        assert len(problems) == 1 and len(problems[0]) == 1, problems
        assert "outside the delta" in problems[0][0]
        assert problems[0][0].endswith("the delta is: core/queue.py")
        sent = [t for rid, t, _ in w.fake("codex").sent if rid == r2run["id"]]
        assert len(sent) == 1 and problems[0][0] in sent[0]
        a.review(r2run, verdict="approved", resolved=resolved)
        a.finish(r2run)
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.settle()
        prs = w.prs()
        assert len(prs) == 1 and prs[0]["headRefOid"] == head2
        assert prs[0]["isDraft"] is False
        assert w.remote_sha(f"sb/{w.workflow()['task_id']}") == head2
        snap = w.snapshot()
        assert snap["verdicts"] == [
            ["corrections_required", "accepted"],
            ["approved", "accepted"],
        ]
        assert snap["cycles"] == [1, 5]
        w.record(
            "3 r2: outside-delta packet rejected -> resolved -> approved -> PR",
            followups=problems,
            body=pr_body_lines(prs[0]["body"]),
            **{k: snap[k] for k in SNAPSHOT_KEYS},
        )
    finally:
        w.stop()
    w.write_artifact("m4_corrections")


def test_m4_corrections_handoff(tmp_path, monkeypatch):
    """The build account is cooling when the correction starts: the run
    lands on the other Claude account with the handoff prompt."""
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        seen: set[str] = set()
        f = _first_review(w, a, seen)
        brun = f["build_run"]
        old = brun["account"]
        w.call(
            account_state.set_typed_cooldown,
            w.core,
            old,
            w.clock.now + timedelta(hours=3),
            "session",
            "test: the builder's account is cooling",
        )
        a.finish(f["r1_run"])
        cstep, crun = open_run(w, "build", seen)
        assert cstep["purpose"] == "correction"
        assert crun["account"] != old
        assert {old, crun["account"]} == {"claude-a", "claude-b"}
        mode = wf_events(w, "step.builder_session")
        assert [(e["mode"], e["account"]) for e in mode] == [
            ("handoff", crun["account"])
        ]
        spec, prompt = w.fake("claude").started[-1]
        assert spec.run_id == crun["id"]
        assert prompt.startswith(
            'You are continuing the task "Queue answers 409" on a different account'
        )
        assert f"{old} stopped with" in prompt
        assert "correction_set" in prompt
        assert w.workflow()["cycles_used"] == 1
        assert not [s for s, _ in w.fake("claude").resumed if s.run_id == crun["id"]]
    finally:
        w.stop()
