"""070, the E2E world (spec 2026-11-10-070 Tests): a reviewer's process
demand (split the PR, add spec or documentation gating) never blocks, on
the real daemon (ComposeWorld), the fake gh and the fake runtimes.

Failure modes, written before the code (AGENTS.md):
1. a `changes` verdict of process demands only still holds the task: the
   builder is woken, `finish` waits, the round is not approved;
2. a declined demand gets a `finding #n` line (crew would wait for a delta
   that never comes) or an inline comment;
3. a real finding next to a demand is declined with it;
4. with the conversation off, the notebook still says `review: changes`.
"""

import json
import re

from tests.e2e import m4_harness
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.test_review_conversation_world import FINDING, last_line, opened, world

ARTIFACT = "process_demands"
DEMANDS = [
    {"severity": "Important", "text": "Please split this PR into smaller PRs."},
    {"severity": "Minor", "text": "Add a spec for this before building it."},
]
REAL = {
    "severity": "Important",
    "path": "app/login.py",
    "line": 2,
    "text": "login() never checks the password",
}
PROCESS = re.compile(r"(?m)^process demand, not blocking: .*$")


def test_only_process_demands_pass(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        p = opened(w)
        head = p.head()
        sent = len(w.sent_texts(p.b))
        said = p.verdict("changes", text="Process only.", findings=DEMANDS)
        assert "Core posted it on PR" in said and "approve at" in said, said
        assert "2 process demand(s)" in said, said
        (rev,) = p.reviews()
        assert last_line(rev["body"]) == f"verdict: approve at {head}"
        assert FINDING.findall(rev["body"]) == []
        assert len(PROCESS.findall(rev["body"])) == 2
        assert p.roots() == []  # nothing inline
        assert [(f["state"], f["answer_kind"]) for f in p.findings()] == [
            ("accepted", "process"),
            ("accepted", "process"),
        ]
        assert [r["state"] for r in p.rounds()] == ["approved"]
        assert len(w.sent_texts(p.b)) == sent  # the builder is not woken
        assert "2 process demand(s) declined" in w.notebook(p.t)
        done = w.brain_user_wake(
            f"finish {p.t}",
            calls=[("finish", {"task": p.t, "outcome": "pr",
                               "pr_url": w.prs()[-1]["url"]})],
        )  # fmt: skip
        assert "review finding(s) are open" not in done["result"], done
        w.record(
            "1 process demands only: posted as approve, nothing open",
            verdict=last_line(rev["body"]),
            process_lines=PROCESS.findall(rev["body"]),
            findings=p.findings(),
            rounds=[r["state"] for r in p.rounds()],
        )
        write_world_artifact(w, ARTIFACT, "only")
    finally:
        w.stop()


def test_a_real_finding_still_blocks(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        p = opened(w)
        head = p.head()
        said = p.verdict("changes", text="One real.", findings=[DEMANDS[0], REAL])
        assert "changes at" in said, said
        (rev,) = p.reviews()
        assert last_line(rev["body"]) == f"verdict: changes at {head}"
        assert [int(m) for m in FINDING.findall(rev["body"])] == [2]
        assert len(PROCESS.findall(rev["body"])) == 1
        assert [(c["path"], c["line"]) for c in p.roots()] == [("app/login.py", 2)]
        assert [(f["n"], f["state"], f["answer_kind"]) for f in p.findings()] == [
            (1, "accepted", "process"),
            (2, "open", None),
        ]
        note = w.sent_texts(p.b)[-1]
        assert "finding #2" in note and "finding #1" not in note
        w.record(
            "2 a demand next to a real finding: only the real one blocks",
            verdict=last_line(rev["body"]),
            findings=p.findings(),
        )
        write_world_artifact(w, ARTIFACT, "mixed")
    finally:
        w.stop()


def test_flag_off_the_notebook_counts_it_passed(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch, on=False)
    try:
        p = opened(w)
        said = p.verdict("changes", text="Process only.", findings=DEMANDS)
        assert "process demand" in said, said
        book = w.notebook(p.t)
        line = f"{p.r} review: approve (070: 2 process demand(s) declined: split, spec)"
        assert line in book, book
        assert f"{p.r} review: changes" not in book
        mixed = p.verdict("changes", text="One real.", findings=[DEMANDS[0], REAL])
        assert "process demand" not in mixed, mixed
        assert f"{p.r} review: changes" in w.notebook(p.t)
        w.record("3 flag off: the notebook line counts it passed", line=line)
        write_world_artifact(w, ARTIFACT, "off")
    finally:
        w.stop()


def test_artifact_is_json():
    data = json.loads((m4_harness.ARTIFACTS / f"{ARTIFACT}.e2e.json").read_text())
    assert set(data["worlds"]) == {"only", "mixed", "off"}
