# switchboard/tests/e2e/test_m4_cap.py (Task 21)
"""Cap reached (spec §17 scenario 6; D4, D12, §7.4).

Five correction cycles; the sixth review still requires corrections -> the
cap question (one_more_cycle, publish_draft, manual, cancel). Four worlds:
A one_more_cycle -> a sixth cycle -> approved -> normal PR; B manual ->
nothing published, the task is a draft that can be queued; C publish_draft
-> one draft PR marked "Not approved by review"; D the last candidate
changed `.codex/config.toml` -> publish_draft asks the agent-config
question first, allow -> the draft lists the path.

Failure modes: a sixth correction cycle starting without the operator; the cap
question missing an action or the unresolved packets; `manual` publishing
anything; `publish_draft` opening a second PR, a ready PR, or a body that does
not say "Not approved by review"; a draft publishing agent-config changes
nobody allowed (plan review I6)."""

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
    open_run,
    packet,
    pr_body_lines,
    to_build,
    wf_events,
)

ARTIFACT_KEYS = (
    "m4_cap",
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
CAP_ACTIONS = ["one_more_cycle", "publish_draft", "manual", "cancel"]
CODEX_CONFIG = {".codex/config.toml": 'model = "o3"\n'}
FAILING = {"tests/test_cap.py": "def test_cap():\n    assert 1 == 2\n"}


class Cycles:
    """Drives the build/review loop: every review requires corrections with
    one new packet on core/queue.py (in the delta) and resolves the previous
    one; every correction build appends a line to core/queue.py."""

    def __init__(self, w: World) -> None:
        self.w = w
        self.a = Agents(w)
        self.seen: set[str] = set()
        self.text = QUEUE_PY
        self.refs: list[str] = []  # the open correction set's refs
        self.n = 0

    def first_build(self) -> None:
        _, brun = to_build(self.w, self.a, self.seen)
        self.a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        self.a.finish(brun)

    def review(self, verdict: str = "corrections_required") -> None:
        self.n += 1
        _, rrun = open_run(self.w, "review", self.seen)
        resolved = [
            {"packet_id": r, "status": "resolved", "note": ""} for r in self.refs
        ]
        packets = []
        if verdict != "approved":
            line = self.text.count("\n")
            packets = [
                packet(
                    "p1",
                    "core/queue.py",
                    (line, line),
                    f"Round {self.n}: the status table is still incomplete.",
                )
            ]
        self.a.review(rrun, verdict=verdict, packets=packets, resolved=resolved)
        self.a.finish(rrun)

    def correction(self, extra: dict[str, str] | None = None) -> dict:
        cstep, crun = open_run(self.w, "build", self.seen)
        assert cstep["purpose"] == "correction"
        self.refs = [p["ref"] for p in cstep["input"]["correction_set"]["packets"]]
        self.text += f"STATUS_{self.n} = {200 + self.n}\n"
        self.a.build(
            crun,
            files={"core/queue.py": self.text, **(extra or {})},
            message=f"queue: correction {self.n}",
            addressed=[
                {"packet_id": r, "status": "fixed", "note": "done"} for r in self.refs
            ],
        )
        self.a.finish(crun)
        return cstep

    def to_cap(self) -> dict:
        """Five corrections_required reviews, five correction builds, and a
        sixth review that still requires corrections: the cap question."""
        self.first_build()
        for _ in range(5):
            self.review()
            self.correction()
        assert self.w.workflow()["cycles_used"] == 5
        self.review()
        return self.w.wait(self.w.question, "the cap question")


def _cap_facts(w: World, q: dict) -> dict:
    """What every world asserts about the cap question."""
    body = q["body"]
    assert q["kind"] == "failure"
    assert body["error_kind"] == "cycle_cap"
    assert body["actions"] == CAP_ACTIONS
    wf = w.workflow()
    assert [wf["cycles_used"], wf["cycle_cap"]] == [5, 5]
    assert len(body["packets"]) >= 1
    for p in body["packets"]:
        assert p["id"] and p["summary_plain"]
    msg = w.telegram.sent[-1]
    labels = [b["text"] for row in msg.get("buttons") or [] for b in row]
    assert "Publish draft (not approved)" in labels, labels
    # No sixth cycle starts without the operator.
    assert w.step("build", "running") is None
    return {
        "error_kind": body["error_kind"],
        "detail": body["detail"],
        "actions": body["actions"],
        "packets": body["packets"],
        "agent_config_paths": body["agent_config_paths"],
        "telegram_buttons": labels,
    }


def test_m4_cap(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        c = Cycles(w)
        q = c.to_cap()
        cap = _cap_facts(w, q)
        assert [p["file"] for p in cap["packets"]] == ["core/queue.py"]
        assert cap["agent_config_paths"] == []
        w.record("1 the sixth review still requires corrections -> cap", cap=cap)

        # World A: one_more_cycle -> cap 6, one more correction, approved.
        r = w.answer(q["id"], {"action": "one_more_cycle"})
        assert r.status_code == 200, r.text
        c.correction()
        wf = w.workflow()
        assert [wf["cycles_used"], wf["cycle_cap"]] == [6, 6]
        c.review(verdict="approved")
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.settle()
        prs = w.prs()
        cands = w.call(records.candidates_of, w.core, w.wf_id)
        assert len(prs) == 1 and prs[0]["isDraft"] is False
        assert prs[0]["headRefOid"] == cands[-1].head_sha and len(cands) == 7
        assert not prs[0]["body"].startswith("> **Not approved")
        assert w.telegram_texts()[-1].startswith("PR opened: ")
        snap = w.snapshot()
        assert snap["cycles"] == [6, 6]
        w.record(
            "2 world A: one_more_cycle -> cycle 6 -> approved -> PR",
            pr={k: prs[0][k] for k in ("number", "isDraft", "headRefOid")},
            **{k: snap[k] for k in SNAPSHOT_KEYS},
        )
    finally:
        w.stop()
    worlds = {
        "manual": _manual(tmp_path / "manual", monkeypatch),
        "publish_draft": _publish_draft(tmp_path / "draft", monkeypatch),
        "agent_config": _agent_config(tmp_path / "agent", monkeypatch),
    }
    w.record("3 worlds B, C, D", worlds=worlds)
    w.write_artifact("m4_cap")


def _committed(world: str) -> dict:
    committed = json.loads((ARTIFACTS / "m4_cap.e2e.json").read_text())
    return committed[-1]["worlds"][world]


def _world(tmp_path: Path, monkeypatch, body: Any) -> dict:
    tmp_path.mkdir()
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        body(w)
        return w.transcript.steps[-1]
    finally:
        w.stop()


def _manual(tmp_path: Path, monkeypatch) -> dict:
    """World B: manual -> workflow manual, task draft, nothing published;
    the task can be queued (a Claude run in the build worktree)."""

    def body(w: World) -> None:
        c = Cycles(w)
        q = c.to_cap()
        _cap_facts(w, q)
        tid = w.workflow()["task_id"]
        build_wt = w.call(records.live_workspace, w.core, tid, "build").path
        r = w.answer(q["id"], {"action": "manual"})
        assert r.status_code == 200, r.text
        assert w.workflow()["status"] == "manual"
        task = w.api("GET", f"/api/tasks/{tid}").json()
        assert task["status"] == "draft"
        assert w.prs() == [] and w.call(records.ops_of, w.core, w.wf_id) == []
        assert w.remote_sha(f"sb/{tid}") is None
        r = w.api("POST", f"/api/tasks/{tid}/queue")
        assert r.status_code in (200, 202), r.text

        def manual_run() -> dict | None:
            row = w.call(
                lambda: w.core.conn.execute(
                    "SELECT id, runtime, worktree, status FROM runs WHERE task_id = ?"
                    " AND step_id IS NULL ORDER BY created_at DESC, rowid DESC",
                    (tid,),
                ).fetchone()
            )
            return dict(row) if row else None

        run = w.wait(manual_run, "the manual run")
        assert run["runtime"] == "claude"
        assert Path(run["worktree"]).resolve() == Path(build_wt).resolve()
        spec, _ = w.fake("claude").started[-1]
        assert spec.run_id == run["id"]
        snap = w.snapshot()
        w.record(
            "manual",
            workflow=snap["workflow"],
            task_status=task["status"],
            queue_status=r.status_code,
            manual_run={
                "runtime": run["runtime"],
                "in_build_worktree": True,
            },
            **{k: snap[k] for k in ("ops", "prs", "cycles", "telegram")},
        )

    return _world(tmp_path, monkeypatch, body)


def _draft_facts(w: World, tid: str) -> dict:
    """One draft PR, marked not approved, through the journal."""
    w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
    w.settle()
    prs = w.prs()
    assert len(prs) == 1 and prs[0]["isDraft"] is True
    cands = w.call(records.candidates_of, w.core, w.wf_id)
    assert prs[0]["headRefOid"] == cands[-1].head_sha
    assert w.remote_sha(f"sb/{tid}") == cands[-1].head_sha
    body = pr_body_lines(prs[0]["body"])
    assert body[0].startswith("> **Not approved by review.**"), body[0]
    ops = w.call(records.ops_of, w.core, w.wf_id)
    assert [(o.kind, o.state) for o in ops] == [
        ("push", "succeeded"),
        ("pr", "succeeded"),
    ]
    # The flag lives on the PR receipt (and the delivered event); the push
    # receipt records only what was pushed.
    push, pr = ops
    assert push.receipt and push.receipt["sha"] == cands[-1].head_sha
    assert pr.receipt and pr.receipt["not_approved"] is True
    assert pr.receipt["head_sha"] == cands[-1].head_sha
    delivered = wf_events(w, "workflow.delivered")
    assert len(delivered) == 1 and delivered[0]["not_approved"] is True
    assert w.telegram_texts()[-1].startswith("PR opened (draft, not approved): ")
    assert w.api("GET", f"/api/tasks/{tid}").json()["status"] == "done"
    snap = w.snapshot()
    return {
        "body": body,
        "pr_receipt_not_approved": pr.receipt["not_approved"],
        "delivered_not_approved": delivered[0]["not_approved"],
        **{k: snap[k] for k in SNAPSHOT_KEYS},
    }


def _publish_draft(tmp_path: Path, monkeypatch) -> dict:
    """World C: publish_draft -> one draft PR listing the unresolved packets."""

    def body(w: World) -> None:
        c = Cycles(w)
        q = c.to_cap()
        cap = _cap_facts(w, q)
        tid = w.workflow()["task_id"]
        r = w.answer(q["id"], {"action": "publish_draft"})
        assert r.status_code == 200, r.text
        facts = _draft_facts(w, tid)
        line = cap["packets"][0]
        listed = [x for x in facts["body"] if line["summary_plain"] in x]
        assert len(listed) == 1, listed
        assert f"core/queue.py:{line['line_start']}" in listed[0], listed
        w.record("publish_draft", unresolved_listed=listed, **facts)

    return _world(tmp_path, monkeypatch, body)


def _agent_config(tmp_path: Path, monkeypatch) -> dict:
    """World D: the fifth correction also changes .codex/config.toml and
    fails validation -> the cap question (one counter for review and
    validation returns) lists the path; publish_draft asks the agent-config
    question before any op row; allow -> the draft lists the path."""

    def body(w: World) -> None:
        c = Cycles(w)
        c.first_build()
        for i in range(5):
            c.review()
            c.correction(extra={**CODEX_CONFIG, **FAILING} if i == 4 else None)
        q = w.wait(w.question, "the cap question")
        cap = _cap_facts(w, q)
        assert cap["agent_config_paths"] == [".codex/config.toml"]
        cands = w.call(records.candidates_of, w.core, w.wf_id)
        assert cands[-1].status == "validation_failed"
        assert cands[-1].agent_config_paths == [".codex/config.toml"]
        tid = w.workflow()["task_id"]
        r = w.answer(q["id"], {"action": "publish_draft"})
        assert r.status_code == 200, r.text
        ac = w.wait(w.question, "the agent-config question")
        assert ac["kind"] == "approval"
        assert ac["body"]["gate"] == "agent_config"
        assert ac["body"]["paths"] == [".codex/config.toml"]
        assert ac["body"]["actions"] == ["allow", "manual", "cancel"]
        assert w.call(records.ops_of, w.core, w.wf_id) == []
        assert w.prs() == []
        r = w.answer(ac["id"], {"action": "allow"})
        assert r.status_code == 200, r.text
        facts = _draft_facts(w, tid)
        assert any(".codex/config.toml" in x for x in facts["body"])
        w.record(
            "agent_config",
            cap=cap,
            agent_config_question={
                k: ac["body"][k] for k in ("gate", "context", "paths", "actions")
            },
            **facts,
        )

    return _world(tmp_path, monkeypatch, body)


def test_m4_cap_worlds_match_artifact(tmp_path, monkeypatch):
    """World C on its own (the quickest proof that publish_draft is stable);
    its facts are also in the m4_cap artifact (written by test_m4_cap)."""
    assert _publish_draft(tmp_path / "draft", monkeypatch) == _committed(
        "publish_draft"
    )
