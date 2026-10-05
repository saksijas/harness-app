# switchboard/tests/e2e/test_m4_validation.py (Task 21)
"""Failed validation (spec §17 scenario 4; §5.5).

A required command fails -> Core packet with the output tail -> cycle 1 ->
fix -> passes -> review; an advisory failure never blocks; a wrapper refusal
is `infra_error` with no cycle and a fresh checkout on retry.

Failure modes: a failing required command not blocking; its tail missing from
the correction packet; an advisory failure blocking; a wrapper refusal read as
a command failure (consuming a correction cycle); a retried validation reusing
the old checkout."""

import json
import sys
from pathlib import Path

from switchboard.workflow import records
from tests.e2e.m4_harness import (
    ARTIFACTS,
    CHANGE,
    Agents,
    World,
    normalise_tail,
    open_run,
    pr_body_lines,
    to_build,
)
from tests.fakes.check_runner import DirectCheckRunner

ARTIFACT_KEYS = (
    "m4_validation",
    (
        "receipts",
        "advisory",
        "infra",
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
    "receipts",
    "steps",
    "candidates",
    "validations",
    "verdicts",
    "ops",
    "prs",
    "telegram",
    "cycles",
)

UNIT = {
    "name": "unit",
    "run": [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"],
}
ADVISORY = {"name": "lint", "run": ["false"], "required": False}
FAILING = "def test_unlocked_is_202():\n    assert 1 == 2\n"
PASSING = "def test_unlocked_is_202():\n    assert 202 == 202\n"


def test_m4_validation(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, validation=[UNIT, ADVISORY])
    w.start()
    try:
        a = Agents(w)
        seen: set[str] = set()
        _, brun = to_build(w, a, seen)
        a.build(
            brun,
            files={**CHANGE, "tests/test_unlocked.py": FAILING},
            message="queue: 409 for a locked task",
        )
        a.finish(brun)

        # 1. the required command fails: candidate validation_failed, one
        # cycle, a correction build whose packet carries the pytest tail.
        cstep, crun = open_run(w, "build", seen)
        assert cstep["purpose"] == "correction"
        wf = w.workflow()
        assert [wf["cycles_used"], wf["cycle_cap"]] == [1, 5]
        c1 = w.call(records.candidates_of, w.core, w.wf_id)[0]
        assert c1.status == "validation_failed"
        va1 = w.call(records.validations_of, w.core, c1.id)
        assert [v.status for v in va1] == ["failed"]
        receipts = w.call(records.receipts_of, w.core, va1[0].id)
        assert [(r.name, r.required, r.status) for r in receipts] == [
            ("unit", True, "failed"),
            ("lint", False, "failed"),
        ]
        cs = cstep["input"]["correction_set"]
        assert cs["source"] == "validation" and cs["source_id"] == va1[0].id
        assert [p["ref"] for p in cs["packets"]] == [f"{va1[0].id}/c1"]  # unit only
        pk = cs["packets"][0]
        assert "assert 1 == 2" in pk["evidence"]
        assert "1 failed" in pk["evidence"]
        _, prompt = w.fake("claude").resumed[-1]
        assert f"[{va1[0].id}/c1]" in prompt and "assert 1 == 2" in prompt
        w.record(
            "1 a required command fails -> packet with its tail -> cycle 1",
            candidate=[c1.seq, c1.status],
            validation=[va1[0].attempt, va1[0].status],
            receipts=[[r.name, r.required, r.status, r.exit_code] for r in receipts],
            packet={
                "ref": pk["ref"],
                "severity": pk["severity"],
                "summary_plain": pk["summary_plain"],
                "evidence": normalise_tail(
                    pk["evidence"].replace(sys.executable, "<python>"), w.tmp
                ).splitlines(),
            },
            cycles=[wf["cycles_used"], wf["cycle_cap"]],
        )

        # 2. the fix passes; the advisory command still fails and does not
        # block; review -> approved -> PR with lint shown as advisory.
        a.build(
            crun,
            files={"tests/test_unlocked.py": PASSING},
            message="tests: the unlocked status",
            addressed=[
                {"packet_id": pk["ref"], "status": "fixed", "note": "test fixed"}
            ],
        )
        a.finish(crun)
        _, rrun = open_run(w, "review", seen)
        c2 = w.call(records.candidates_of, w.core, w.wf_id)[1]
        va2 = w.call(records.validations_of, w.core, c2.id)
        assert [v.status for v in va2] == ["passed"]
        r2 = w.call(records.receipts_of, w.core, va2[0].id)
        assert [(r.name, r.status) for r in r2] == [
            ("unit", "passed"),
            ("lint", "failed"),
        ]
        a.review(rrun, verdict="approved")
        a.finish(rrun)
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.settle()
        prs = w.prs()
        assert len(prs) == 1 and prs[0]["headRefOid"] == c2.head_sha
        body = pr_body_lines(prs[0]["body"])
        advisory = [line for line in body if line.startswith("| lint ")]
        assert len(advisory) == 1 and "advisory" in advisory[0], advisory
        assert "failed" in advisory[0]
        snap = w.snapshot()
        assert snap["cycles"] == [1, 5]
        w.record(
            "2 fixed -> passes (advisory lint fails, never blocks) -> PR",
            advisory=advisory,
            body=body,
            **{k: snap[k] for k in SNAPSHOT_KEYS},
        )
    finally:
        w.stop()
    # The infra world runs after this daemon stopped (one daemon at a time).
    infra = _infra_world(tmp_path / "infra", monkeypatch)
    w.record("3 a wrapper refusal is infra_error, no cycle", infra=infra)
    w.write_artifact("m4_validation")


def _infra_world(tmp_path: Path, monkeypatch) -> dict:
    """DirectCheckRunner(refuse_preflight=...) -> infra_error, no cycle;
    swap the runner, retry_validation -> a fresh `.c1.check-2` checkout.
    Returns the facts (aliased by this world's own transcript)."""
    tmp_path.mkdir()
    w = World(tmp_path, monkeypatch)
    w.check_runner = DirectCheckRunner(refuse_preflight="bwrap missing")
    w.start()
    try:
        a = Agents(w)
        seen: set[str] = set()
        _, brun = to_build(w, a, seen)
        a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        a.finish(brun)
        q = w.wait(w.question, "the infra_error question")
        assert q["kind"] == "failure"
        assert q["body"]["error_kind"] == "infra_error"
        assert "bwrap missing" in q["body"]["detail"]
        assert q["body"]["actions"] == ["retry_validation", "manual", "cancel"]
        wf = w.workflow()
        assert wf["cycles_used"] == 0
        cand = w.call(records.candidates_of, w.core, w.wf_id)[0]
        tid = wf["task_id"]

        def checks() -> list[str]:
            rows = w.call(
                lambda: w.core.conn.execute(
                    "SELECT path FROM workspaces WHERE task_id = ? AND kind = 'check'"
                    " ORDER BY created_at, rowid",
                    (tid,),
                ).fetchall()
            )
            return [Path(r["path"]).name for r in rows]

        first = checks()
        assert first == [f"{tid}.c1.check"]
        w.engine.check_runner = DirectCheckRunner()  # the sandbox is fixed
        r = w.answer(q["id"], {"action": "retry_validation"})
        assert r.status_code == 200, r.text
        _, rrun = open_run(w, "review", seen)
        assert checks() == [f"{tid}.c1.check", f"{tid}.c1.check-2"]
        vals = w.call(records.validations_of, w.core, cand.id)
        assert vals[-1].status == "passed"
        assert w.workflow()["cycles_used"] == 0
        assert rrun["runtime"] == "codex"
        snap = w.snapshot()
        w.record(
            "infra",
            question={
                "error_kind": q["body"]["error_kind"],
                "detail": q["body"]["detail"],
                "actions": q["body"]["actions"],
            },
            checkouts=checks(),
            validations=snap["validations"],
            steps=snap["steps"],
            cycles=snap["cycles"],
        )
        return w.transcript.steps[-1]
    finally:
        w.stop()


def test_m4_validation_infra_error(tmp_path, monkeypatch):
    """The infra world on its own; its facts are also recorded in the
    m4_validation artifact's `infra` key (by test_m4_validation)."""
    facts = _infra_world(tmp_path / "infra", monkeypatch)
    assert facts["cycles"] == [0, 5]
    assert facts["checkouts"][-1].endswith(".c1.check-2")
    committed = json.loads((ARTIFACTS / "m4_validation.e2e.json").read_text())
    assert committed[-1]["infra"] == facts
