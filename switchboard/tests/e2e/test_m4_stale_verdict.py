# switchboard/tests/e2e/test_m4_stale_verdict.py (Task 21)
"""Stale verdict (spec §17 scenario 5; §6.5).

A verdict with the wrong `reviewed_sha`, wrong `evidence_digest` or an old
`step_id` is rejected with a follow-up naming the expected value (bounded by
`delivery.output_retries`); a verdict whose candidate was superseded is
stored `stale` and never used to publish.

Failure modes: a verdict with the wrong reviewed_sha, evidence_digest or an
earlier step_id accepted or "corrected"; a follow-up that does not name the
expected value; output retries not bounded by delivery.output_retries; a
verdict for a superseded candidate used to publish; an old review run's late
idle changing anything."""

import json
from pathlib import Path

from switchboard.workflow import outputs, records
from tests.e2e.m4_harness import (
    ARTIFACTS,
    CHANGE,
    QUEUE_PY,
    Agents,
    World,
    commit_files,
    git,
    open_run,
    packet,
    rejected_problems,
    to_build,
)

ARTIFACT_KEYS = (
    "m4_stale_verdict",
    (
        "followups",
        "worlds",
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

WRONG_DIGEST = "sha256:" + "0" * 64
P1 = packet("p1", "core/queue.py", (3, 4), "An unlocked task must answer 202.")
FIXED_QUEUE_PY = QUEUE_PY + "\n\nUNLOCKED = 202\n"


def _followups(w: World, run_id: str) -> list[str]:
    return [t for rid, t, _ in w.fake("codex").sent if rid == run_id]


def test_m4_stale_verdict(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, delivery={"output_retries": 3})
    w.start()
    try:
        a = Agents(w)
        seen: set[str] = set()
        _, brun = to_build(w, a, seen)
        a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        a.finish(brun)
        r1, r1run = open_run(w, "review", seen)
        a.review(r1run, verdict="corrections_required", packets=[P1])
        a.finish(r1run)
        cstep, crun = open_run(w, "build", seen)
        ref = cstep["input"]["correction_set"]["packets"][0]
        a.build(
            crun,
            files={"core/queue.py": FIXED_QUEUE_PY},
            message="queue: name the unlocked status",
            addressed=[{"packet_id": ref["ref"], "status": "fixed", "note": "done"}],
        )
        a.finish(crun)
        r2, r2run = open_run(w, "review", seen)
        binding = r2["input"]["binding"]
        resolved = [{"packet_id": ref["ref"], "status": "resolved", "note": ""}]

        # (a) wrong reviewed_sha (the previous candidate's head).
        a.review(
            r2run,
            resolved=resolved,
            binding_override={"reviewed_sha": r1["input"]["binding"]["reviewed_sha"]},
        )
        a.finish(r2run)
        # (b) wrong evidence_digest.
        a.review(
            r2run, resolved=resolved, binding_override={"evidence_digest": WRONG_DIGEST}
        )
        a.finish(r2run)
        # (c) the previous review step's verdict.json copied over (binding
        # brought up to date, its step_id left as r1's).
        old = a.workspace(r1run) / outputs.out_dir_rel(r1["id"]) / "verdict.json"
        copied = json.loads(old.read_text())
        assert copied["step_id"] == r1["id"]
        copied.update(
            {k: binding[k] for k in binding},
            verdict="approved",
            packets=[],
            resolved=resolved,
        )
        a.write(r2run, "verdict.json", copied)
        a.finish(r2run)

        problems = rejected_problems(w, r2["id"])
        assert len(problems) == 3, problems
        assert all(len(p) == 1 for p in problems), problems
        assert problems[0][0].startswith("`reviewed_sha` is ")
        assert f"it must be exactly {binding['reviewed_sha']!r}" in problems[0][0]
        assert problems[1][0].startswith("`evidence_digest` is ")
        assert f"it must be exactly {binding['evidence_digest']!r}" in problems[1][0]
        # The reader refuses another step's file before the binding check.
        assert problems[2][0].startswith(f"step_id is {r1['id']!r}")
        assert problems[2][0].endswith(f"with step_id {r2['id']!r}")
        sent = _followups(w, r2run["id"])
        assert len(sent) == 3
        for text, probs in zip(sent, problems, strict=True):
            assert probs[0] in text
        assert w.step("review", "running")["id"] == r2["id"]  # still open
        c2 = w.call(records.latest_candidate, w.core, w.wf_id)
        assert w.call(records.verdicts_of, w.core, c2.id) == []
        assert w.question() is None

        # (d) the fourth (good) output is accepted.
        a.review(r2run, verdict="approved", resolved=resolved)
        a.finish(r2run)
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.settle()
        snap = w.snapshot()
        assert snap["verdicts"] == [
            ["corrections_required", "accepted"],
            ["approved", "accepted"],
        ]
        w.record(
            "1 output_retries 3: wrong reviewed_sha, digest, old step_id -> follow-ups;"
            " the fourth is accepted",
            r1=r1["id"],
            r2=r2["id"],
            expected={
                "reviewed_sha": binding["reviewed_sha"],
                "evidence_digest": binding["evidence_digest"],
                "step_id": r2["id"],
            },
            followups=problems,
            **{k: snap[k] for k in SNAPSHOT_KEYS},
        )
    finally:
        w.stop()
    worlds = {
        "default_retries": _default_retries(tmp_path / "default", monkeypatch),
        "superseded": _superseded(tmp_path / "superseded", monkeypatch),
    }
    w.record("2 other worlds", worlds=worlds)
    w.write_artifact("m4_stale_verdict")


def _committed(world: str) -> dict:
    committed = json.loads((ARTIFACTS / "m4_stale_verdict.e2e.json").read_text())
    return committed[-1]["worlds"][world]


def _default_retries(tmp_path: Path, monkeypatch) -> dict:
    """Default output_retries (2): the third bad output fails the step with
    a retry_step question; retry_step starts a new review run."""
    tmp_path.mkdir()
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        seen: set[str] = set()
        _, brun = to_build(w, a, seen)
        a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        a.finish(brun)
        r1, rrun = open_run(w, "review", seen)
        for _ in range(3):
            a.review(rrun, binding_override={"evidence_digest": WRONG_DIGEST})
            a.finish(rrun)
        problems = rejected_problems(w, r1["id"])
        assert len(problems) == 3
        assert len(_followups(w, rrun["id"])) == 2  # the third one is not sent
        q = w.wait(w.question, "the failure question")
        assert q["kind"] == "failure"
        assert q["body"]["error_kind"] == "invalid_output"
        assert q["body"]["actions"] == ["retry_step", "manual", "cancel"]
        assert w.step("review")["state"] == "failed"
        assert w.run_of(r1)["status"] == "stopped"
        assert w.call(records.verdicts_of, w.core, r1["input"]["candidate_id"]) == []
        r = w.answer(q["id"], {"action": "retry_step"})
        assert r.status_code == 200, r.text
        retry, retry_run = open_run(w, "review", seen)
        assert retry["purpose"] == "retry"
        assert retry_run["runtime"] == "codex" and retry_run["id"] != rrun["id"]
        assert retry["input"]["binding"] == r1["input"]["binding"]
        snap = w.snapshot()
        w.record(
            "default retries",
            problems=problems,
            question={
                "error_kind": q["body"]["error_kind"],
                "actions": q["body"]["actions"],
            },
            steps=snap["steps"],
            verdicts=snap["verdicts"],
        )
        return w.transcript.steps[-1]
    finally:
        w.stop()


def test_m4_stale_verdict_default_retries(tmp_path, monkeypatch):
    facts = _default_retries(tmp_path / "default", monkeypatch)
    assert facts["question"]["error_kind"] == "invalid_output"
    assert facts == _committed("default_retries")


def _superseded(tmp_path: Path, monkeypatch) -> dict:
    """c1 approved, `main` moved with a conflict -> base_moved -> rebuild ->
    c2; c1's verdict is stale and never used: c2 needs its own review."""
    tmp_path.mkdir()
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        seen: set[str] = set()
        _, brun = to_build(w, a, seen)
        head1 = a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        a.finish(brun)
        _, r1run = open_run(w, "review", seen)
        a.review(r1run, verdict="approved")
        # Someone pushes a conflicting change to GitHub's main meanwhile.
        moved = commit_files(
            w.src,
            {"core/queue.py": "QUEUE = 'theirs'\n"},
            "main: their queue",
            w.clock,
        )
        git("push", "-q", str(w.bare), "main", cwd=w.src)
        a.finish(r1run)
        q = w.wait(w.question, "the base_moved question")
        assert q["body"]["error_kind"] == "base_moved"
        assert q["body"]["actions"] == ["rebuild", "publish_anyway", "manual", "cancel"]
        assert "core/queue.py" in q["body"]["detail"]
        assert w.prs() == [] and w.remote_sha(f"sb/{w.workflow()['task_id']}") is None
        c1 = w.call(records.candidates_of, w.core, w.wf_id)[0]
        assert c1.status == "approved"

        r = w.answer(q["id"], {"action": "rebuild"})
        assert r.status_code == 200, r.text
        fstep, frun = open_run(w, "build", seen)
        assert fstep["purpose"] == "rebuild"
        assert fstep["input"]["fixup"]["target_sha"] == moved
        # The builder merges main (keeping its own queue.py).
        ws = a.workspace(frun)
        git("merge", "-q", "--no-edit", "-X", "ours", moved, cwd=ws, clock=w.clock)
        head2 = git("rev-parse", "HEAD", cwd=ws)
        a.write(
            frun,
            "build.json",
            {
                "schema": "switchboard.build/1",
                "step_id": fstep["id"],
                "summary_plain": "Merged main.",
                "claimed_head_sha": head2,
                "tests_run": [],
                "addressed": [],
                "blockers": [],
            },
        )
        a.finish(frun)
        r2, r2run = open_run(w, "review", seen)
        cands = w.call(records.candidates_of, w.core, w.wf_id)
        assert [(c.seq, c.status) for c in cands] == [
            (1, "superseded"),
            (2, "validated"),
        ]
        assert cands[1].head_sha == head2 and cands[1].base_sha == moved
        v1 = w.call(records.verdicts_of, w.core, c1.id)
        assert [(v.verdict, v.status) for v in v1] == [("approved", "stale")]
        # A full review of c2, not a re-review of the stale verdict.
        assert "rereview_of" not in r2["input"]
        assert r2["input"]["binding"]["reviewed_sha"] == head2

        # The old review run goes idle again after its step closed.
        before = w.snapshot()
        w.call(w.manager.turn_finished, r1run["id"], "late idle")
        w.settle()
        assert w.snapshot() == before
        assert w.step("review", "running")["id"] == r2["id"]

        a.review(r2run, verdict="approved")
        a.finish(r2run)
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.settle()
        prs = w.prs()
        assert len(prs) == 1 and prs[0]["headRefOid"] == head2 != head1
        snap = w.snapshot()
        assert snap["verdicts"] == [["approved", "stale"], ["approved", "accepted"]]
        w.record(
            "superseded",
            base_moved={
                "error_kind": q["body"]["error_kind"],
                "actions": q["body"]["actions"],
            },
            rebuild_step=[fstep["kind"], fstep["purpose"]],
            heads=[head1, moved, head2],
            late_idle_changed_nothing=True,
            **{k: snap[k] for k in SNAPSHOT_KEYS},
        )
        return w.transcript.steps[-1]
    finally:
        w.stop()


def test_m4_stale_verdict_superseded(tmp_path, monkeypatch):
    facts = _superseded(tmp_path / "superseded", monkeypatch)
    assert facts["verdicts"] == [["approved", "stale"], ["approved", "accepted"]]
    assert facts == _committed("superseded")
