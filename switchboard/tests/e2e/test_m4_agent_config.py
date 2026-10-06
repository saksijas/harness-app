# switchboard/tests/e2e/test_m4_agent_config.py (Task 21)
"""Agent-config gate (spec §17 scenario 12; §4.4).

A candidate changing `.codex/config.toml` reaches no reviewer before the
operator answers: deny is a correction (the revert packet `q…/c1`, one
cycle), allow starts the review on that candidate, and a deny at the cap
raises the cap question again.

Failure modes: a candidate changing `.codex/config.toml` reviewed or published
without the operator's approval; deny not becoming a correction (with its
revert packet); a deny at the cap extending the cap silently instead of
raising the cap question again (plan review, unattended)."""

import json
from pathlib import Path
from typing import Any

from switchboard.workflow import records
from tests.e2e.m4_harness import (
    ARTIFACTS,
    CHANGE,
    QUEUE_PY,
    Agents,
    World,
    git,
    open_run,
    packet,
    pr_body_lines,
    to_build,
)

ARTIFACT_KEYS = (
    "m4_agent_config",
    (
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
CONFIG = ".codex/config.toml"
WITH_CONFIG = {**CHANGE, CONFIG: 'model = "o3"\n'}


def _gate(w: World, cand_seq: int) -> dict:
    """The agent-config approval question about candidate `cand_seq`, with
    no reviewer started (asserted)."""
    q = w.wait(w.question, "the agent-config question")
    cands = w.call(records.candidates_of, w.core, w.wf_id)
    cand = cands[cand_seq - 1]
    assert q["kind"] == "approval"
    assert q["body"]["gate"] == "agent_config"
    assert q["body"]["candidate_id"] == cand.id
    assert q["body"]["paths"] == [CONFIG]
    assert q["body"]["actions"] == ["allow", "deny", "manual", "cancel"]
    assert cand.status == "validated" and cand.agent_config_paths == [CONFIG]
    assert w.step("review", "running") is None
    return {
        "candidate": [cand.seq, cand.status, cand.agent_config_paths],
        "paths": q["body"]["paths"],
        "diff_stat": q["body"]["diff_stat"],
        "actions": q["body"]["actions"],
        "first_line": w.first_line(q),
    }


def _delivered(w: World) -> dict:
    w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
    w.settle()
    prs = w.prs()
    assert len(prs) == 1 and prs[0]["isDraft"] is False
    cands = w.call(records.candidates_of, w.core, w.wf_id)
    assert prs[0]["headRefOid"] == cands[-1].head_sha
    return {"body": pr_body_lines(prs[0]["body"])}


def test_m4_agent_config(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        seen: set[str] = set()
        _, brun = to_build(w, a, seen)
        a.build(brun, files=WITH_CONFIG, message="queue: 409, and a codex model")
        a.finish(brun)
        gate = _gate(w, 1)
        assert w.fake("codex").started == []  # no reviewer before the answer
        q = w.question()
        w.record("1 c1 changes .codex/config.toml -> the operator is asked", gate=gate)

        # deny -> a correction with the revert packet, one cycle.
        r = w.answer(q["id"], {"action": "deny"})
        assert r.status_code == 200, r.text
        cstep, crun = open_run(w, "build", seen)
        assert cstep["purpose"] == "correction"
        cs = cstep["input"]["correction_set"]
        assert cs["source"] == "agent_config" and cs["source_id"] == q["id"]
        assert [p["ref"] for p in cs["packets"]] == [f"{q['id']}/c1"]
        assert CONFIG in cs["packets"][0]["required_correction"]
        wf = w.workflow()
        assert [wf["cycles_used"], wf["cycle_cap"]] == [1, 5]
        assert w.fake("codex").started == []
        _, prompt = w.fake("claude").resumed[-1]
        assert f"[{q['id']}/c1]" in prompt
        # M4S Task 18 (deliberate change: agent or CI configuration wording)
        assert (
            "the operator, who denied the change to agent or CI configuration" in prompt
        )

        # The builder reverts the file; c2 has no agent-config paths.
        ws = a.workspace(crun)
        git("rm", "-q", CONFIG, cwd=ws)
        git("commit", "-q", "-m", "revert the codex model", cwd=ws, clock=w.clock)
        a.write(
            crun,
            "build.json",
            {
                "schema": "switchboard.build/1",
                "step_id": cstep["id"],
                "summary_plain": "Reverted the agent configuration change.",
                "claimed_head_sha": None,
                "tests_run": [],
                "addressed": [
                    {
                        "packet_id": f"{q['id']}/c1",
                        "status": "fixed",
                        "note": "reverted",
                    }
                ],
                "blockers": [],
            },
        )
        a.finish(crun)
        rstep, rrun = open_run(w, "review", seen)
        cands = w.call(records.candidates_of, w.core, w.wf_id)
        assert [(c.seq, c.status, c.agent_config_paths) for c in cands] == [
            (1, "superseded", [CONFIG]),
            (2, "validated", []),
        ]
        assert rstep["input"]["binding"]["reviewed_sha"] == cands[1].head_sha
        assert len(w.fake("codex").started) == 1
        a.review(rrun, verdict="approved")
        a.finish(rrun)
        pr = _delivered(w)
        assert not any(CONFIG in line for line in pr["body"])
        snap = w.snapshot()
        assert snap["cycles"] == [1, 5]
        w.record(
            "2 deny -> revert packet, cycle 1 -> c2 without it -> review -> PR",
            packet={
                k: cs["packets"][0][k]
                for k in ("ref", "severity", "summary_plain", "required_correction")
            },
            denied_by=q["id"],
            **pr,
            **{k: snap[k] for k in SNAPSHOT_KEYS},
        )
    finally:
        w.stop()
    worlds = {
        "allow": _allow(tmp_path / "allow", monkeypatch),
        "deny_at_cap": _deny_at_cap(tmp_path / "cap", monkeypatch),
    }
    w.record("3 worlds B and C", worlds=worlds)
    w.write_artifact("m4_agent_config")


def _committed(world: str) -> dict:
    committed = json.loads((ARTIFACTS / "m4_agent_config.e2e.json").read_text())
    return committed[-1]["worlds"][world]


def _world(tmp_path: Path, monkeypatch, body: Any, **kw: Any) -> dict:
    tmp_path.mkdir()
    w = World(tmp_path, monkeypatch, **kw)
    w.start()
    try:
        body(w)
        return w.transcript.steps[-1]
    finally:
        w.stop()


def _allow(tmp_path: Path, monkeypatch) -> dict:
    """World B: allow -> the review starts on c1 (no cycle)."""

    def body(w: World) -> None:
        a = Agents(w)
        seen: set[str] = set()
        _, brun = to_build(w, a, seen)
        head = a.build(brun, files=WITH_CONFIG, message="queue: 409, codex model")
        a.finish(brun)
        gate = _gate(w, 1)
        assert w.fake("codex").started == []
        q = w.question()
        r = w.answer(q["id"], {"action": "allow"})
        assert r.status_code == 200, r.text
        rstep, rrun = open_run(w, "review", seen)
        c1 = w.call(records.candidates_of, w.core, w.wf_id)[0]
        assert rstep["input"]["candidate_id"] == c1.id
        assert rstep["input"]["binding"]["reviewed_sha"] == head
        assert w.workflow()["cycles_used"] == 0
        a.review(rrun, verdict="approved")
        a.finish(rrun)
        pr = _delivered(w)
        snap = w.snapshot()
        w.record(
            "allow",
            gate=gate,
            review_on=[c1.seq, rstep["input"]["binding"]["reviewed_sha"]],
            **pr,
            **{k: snap[k] for k in SNAPSHOT_KEYS},
        )

    return _world(tmp_path, monkeypatch, body)


def test_m4_agent_config_allow(tmp_path, monkeypatch):
    facts = _allow(tmp_path / "allow", monkeypatch)
    assert facts["cycles"] == [0, 5]
    assert facts == _committed("allow")


def _deny_at_cap(tmp_path: Path, monkeypatch) -> dict:
    """World C: the cap is 1 and used when the operator denies -> the cap
    question is raised again; the cap is not extended."""

    def body(w: World) -> None:
        a = Agents(w)
        seen: set[str] = set()
        _, brun = to_build(w, a, seen)
        a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        a.finish(brun)
        _, r1run = open_run(w, "review", seen)
        p1 = packet("p1", "core/queue.py", (3, 3), "An unlocked task must be 202.")
        a.review(r1run, verdict="corrections_required", packets=[p1])
        a.finish(r1run)
        cstep, crun = open_run(w, "build", seen)
        ref = cstep["input"]["correction_set"]["packets"][0]["ref"]
        a.build(
            crun,
            files={"core/queue.py": QUEUE_PY + "\nUNLOCKED = 202\n", CONFIG: "x = 1\n"},
            message="queue: unlocked status, and a codex setting",
            addressed=[{"packet_id": ref, "status": "fixed", "note": "done"}],
        )
        a.finish(crun)
        gate = _gate(w, 2)
        wf = w.workflow()
        assert [wf["cycles_used"], wf["cycle_cap"]] == [1, 1]
        started = len(w.fake("codex").started)
        assert started == 1  # only r1
        q = w.question()
        r = w.answer(q["id"], {"action": "deny"})
        assert r.status_code == 200, r.text
        cap = w.wait(w.question, "the cap question")
        assert cap["id"] != q["id"]
        assert cap["body"]["error_kind"] == "cycle_cap"
        assert cap["body"]["actions"] == [
            "one_more_cycle",
            "publish_draft",
            "manual",
            "cancel",
        ]
        assert [p["id"] for p in cap["body"]["packets"]] == [f"{q['id']}/c1"]
        assert cap["body"]["agent_config_paths"] == [CONFIG]
        wf = w.workflow()
        assert [wf["cycles_used"], wf["cycle_cap"]] == [1, 1]  # not extended
        assert w.step("build", "running") is None
        assert len(w.fake("codex").started) == started
        snap = w.snapshot()
        w.record(
            "deny at the cap",
            gate=gate,
            cap={
                k: cap["body"][k]
                for k in ("error_kind", "detail", "actions", "agent_config_paths")
            },
            cap_packets=[p["id"] for p in cap["body"]["packets"]],
            **{k: snap[k] for k in SNAPSHOT_KEYS},
        )

    return _world(tmp_path, monkeypatch, body, delivery={"max_correction_cycles": 1})


def test_m4_agent_config_deny_at_cap(tmp_path, monkeypatch):
    facts = _deny_at_cap(tmp_path / "cap", monkeypatch)
    assert facts["cycles"] == [1, 1]
    assert facts == _committed("deny_at_cap")
