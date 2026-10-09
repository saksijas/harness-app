# switchboard/tests/e2e/test_m4_delivery.py (Task 20)
"""Happy path (spec §17 scenario 2; the whole recipe, D5, D13, D15).

chat message -> admission -> plan -> plan gate (always asked) -> approve ->
build -> freeze -> validate -> Codex review approved (bound) -> push + PR
(fake gh) -> delivered, task done; exactly the reviewed SHA pushed.

Failure modes: a SHA other than the reviewed one pushed; the reviewer on a
Claude account or with write access; a PR opened as draft on a non-draft repo
(or ready on a `publish.draft: true` repo); worktrees left behind or the
`sb/<task>` branch deleted; Telegram getting anything beyond the plan gate and
"PR opened"; a second PR."""

import json
from pathlib import Path

from switchboard.workflow import records
from tests.e2e.m4_harness import ARTIFACTS, Agents, World, git, pr_body_lines

ARTIFACT_KEYS = (
    "m4_delivery",
    (
        "body",
        "worktrees",
        "branches",
        "draft_repo",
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

QUEUE_PY = '''def queue_status(locked: bool) -> int:
    """POST /queue on a runtime-locked task answers 409."""
    return 409 if locked else 202
'''
QUEUE_TEST = """from core.queue import queue_status


def test_locked_task_is_409():
    assert queue_status(True) == 409
    assert queue_status(False) == 202
"""
REQUEST = "deliver: make POST /queue on a runtime-locked task answer 409 in app"


def _to_review_approved(w: World, a: Agents) -> dict:
    """Chat -> admission -> plan -> gate -> approve -> build -> freeze ->
    validate -> review approved -> publication finished. Returns the facts
    the scenario asserts on."""
    m = w.chat(REQUEST)
    w.wait(
        lambda: [c for c in w.brain_calls if c["tool"] == "create_delivery"],
        "the create_delivery call",
    )
    plan = w.wait(lambda: w.step("plan", "running"), "the plan run")
    prun = w.wait(lambda: w.run_of(plan), "the plan run row")
    a.plan(prun, criteria=["POST /queue answers 409 for a locked task"])
    a.finish(prun)
    gate = w.wait(w.question, "the plan gate")  # always asked (D2)
    assert gate["body"]["gate"] == "plan"
    w.wait(lambda: w.telegram.sent, "the gate on Telegram")
    r = w.answer(gate["id"], {"action": "approve"})
    assert r.status_code == 200, r.text

    build = w.wait(lambda: w.step("build", "running"), "the build run")
    brun = w.wait(lambda: w.run_of(build), "the build run row")
    tid = w.workflow()["task_id"]
    head = a.build(
        brun,
        files={"core/queue.py": QUEUE_PY, "tests/test_queue.py": QUEUE_TEST},
        message="queue: 409 for a runtime-locked task",
    )
    a.finish(brun)

    review = w.wait(lambda: w.step("review", "running"), "the review run", 60)
    rrun = w.wait(lambda: w.run_of(review), "the review run row")
    return {
        "message": m,
        "gate": gate,
        "task": tid,
        "head": head,
        "build_run": brun,
        "review_step": review,
        "review_run": rrun,
    }


def test_m4_delivery(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        f = _to_review_approved(w, a)
        tid, head, gate = f["task"], f["head"], f["gate"]
        wf = w.workflow()
        assert wf["admitted_via"] == "orchestrator"
        assert w.brief()["transcript"][0]["id"] == f["message"]
        w.record(
            "1 chat -> admission -> plan gate -> approve -> build",
            message=f["message"],
            task=tid,
            gate={"id": gate["id"], "plan_output_id": gate["body"]["plan_output_id"]},
            approved_plan_id=wf["approved_plan_id"],
            build_run={k: f["build_run"][k] for k in ("id", "runtime", "account")},
            head=head,
        )

        # freeze: the candidate is the builder's commit on the remote main.
        cands = w.call(records.candidates_of, w.core, w.wf_id)
        assert len(cands) == 1
        cand = cands[0]
        assert cand.head_sha == head
        assert cand.base_sha == w.remote_sha("main") == w.seed_sha
        # validate: 'unit' passed, one receipt, a digest recorded.
        vals = w.call(records.validations_of, w.core, cand.id)
        assert [v.status for v in vals] == ["passed"]
        receipts = w.call(records.receipts_of, w.core, vals[0].id)
        assert [(r.name, r.status, r.exit_code) for r in receipts] == [
            ("unit", "passed", 0)
        ]
        assert vals[0].evidence_digest and vals[0].evidence_digest.startswith("sha256:")
        # the Codex reviewer: its own read-only checkout, a Codex account.
        rrun = f["review_run"]
        assert rrun["runtime"] == "codex" and rrun["account"] == "codex-a"
        assert rrun["worktree"].endswith(f"/{tid}.c1.review")
        assert w.fake("claude").started and all(
            s.run_id != rrun["id"] for s, _ in w.fake("claude").started
        )
        spec, prompt = w.fake("codex").started[-1]
        assert spec.run_id == rrun["id"]
        assert spec.capability == "read_only"
        assert spec.runtime == "codex"
        binding = f["review_step"]["input"]["binding"]
        assert binding["reviewed_sha"] == head
        assert binding["base_sha"] == cand.base_sha
        assert binding["evidence_digest"] == vals[0].evidence_digest
        for value in (
            head,
            cand.base_sha,
            vals[0].evidence_digest,
            f["review_step"]["id"],
        ):
            assert value in prompt
        w.record(
            "2 freeze -> validate -> review starts on Codex",
            candidate={
                "id": cand.id,
                "seq": cand.seq,
                "status": cand.status,
                "head_sha": cand.head_sha,
                "base_sha": cand.base_sha,
                "files_changed": cand.files_changed,
                "changed": cand.changed,
            },
            validation={
                "status": vals[0].status,
                "evidence_digest": vals[0].evidence_digest,
                "receipts": [[r.name, r.status, r.exit_code] for r in receipts],
            },
            review_run={k: rrun[k] for k in ("id", "runtime", "account", "worktree")},
            review_capability=spec.capability,
            binding=binding,
            prompt_carries_binding=True,
        )

        # review approved -> publication.
        a.review(rrun, verdict="approved")
        a.finish(rrun)
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.settle()
        assert w.remote_sha(f"sb/{tid}") == head  # exactly the reviewed SHA
        prs = w.prs()
        assert len(prs) == 1
        pr = prs[0]
        assert pr["isDraft"] is False
        assert pr["headRefOid"] == head
        assert pr["head"] == f"sb/{tid}" and pr["base"] == "main"
        assert pr["url"] == "https://github.com/octo/app/pull/1"
        task = w.api("GET", f"/api/tasks/{tid}").json()
        assert task["status"] == "done"
        assert task["delivery"]["status"] == "delivered"
        # worktrees released, the branch kept.
        wt_root = Path(w.config.settings.worktree_root)
        ws_rows = w.call(
            lambda: w.core.conn.execute(
                "SELECT kind, path, released_at IS NOT NULL AS released,"
                " release_reason FROM workspaces WHERE task_id = ?"
                " ORDER BY created_at, rowid",
                (tid,),
            ).fetchall()
        )
        worktrees = [
            [
                r["kind"],
                Path(r["path"]).name,
                bool(r["released"]),
                Path(r["path"]).exists(),
            ]
            for r in ws_rows
        ]
        names = {Path(r["path"]).name for r in ws_rows}
        for name in (tid, f"{tid}.plan", f"{tid}.c1.check", f"{tid}.c1.review"):
            assert name in names, (name, names)
        assert all(released and not exists for _, _, released, exists in worktrees)
        build_wt = Path(f["build_run"]["worktree"])
        assert not build_wt.exists()
        leftover = sorted(p.name for p in wt_root.rglob(f"{tid}*") if p.is_dir())
        assert leftover == []
        branches = git("branch", "--list", f"sb/{tid}", cwd=w.repo_path)
        assert branches.strip().lstrip("* ").strip() == f"sb/{tid}"
        # Telegram: exactly the plan gate and "PR opened" (D15).
        texts = w.telegram_texts()
        assert len(texts) == 2
        assert texts[0] == w.first_line(gate)
        assert texts[1].startswith("PR opened: ")
        assert w.telegram.sent[1]["text"].endswith("https://github.com/octo/app/pull/1")
        # repolish Task 19: the "PR opened" row (core_to_user, Telegram) is
        # never in the dashboard conversation, so never a bubble; the chat
        # shows the delivery card, built from the inbox's delivered item.
        convo = w.api("GET", "/api/conversation").json()["messages"]
        assert [m for m in convo if "PR opened" in m["text"]] == []
        inbox = w.api("GET", "/api/inbox").json()["delivered"]
        assert [(d["task_id"], d["task_status"]) for d in inbox] == [(tid, "done")]
        assert inbox[0]["short_title"] and inbox[0]["delivered_at"]
        # end repolish Task 19
        snap = w.snapshot()
        assert snap["ops"] == [["push", "succeeded", 1], ["pr", "succeeded", 1]]
        facts = dict(
            remote_branch=w.remote_sha(f"sb/{tid}"),
            pr={
                k: pr[k]
                for k in (
                    "number",
                    "url",
                    "isDraft",
                    "headRefOid",
                    "head",
                    "base",
                    "title",
                )
            },
            body=pr_body_lines(pr["body"]),
            task_status=task["status"],
            delivery_status=task["delivery"]["status"],
            worktrees=worktrees,
            branches=[branches.strip().lstrip("* ").strip()],
            **{k: snap[k] for k in SNAPSHOT_KEYS},
        )
    finally:
        w.stop()
    # The draft-repo world runs after this daemon stopped (one daemon at a time).
    draft = _draft_repo(tmp_path / "draft", monkeypatch)
    w.record(
        "3 review approved -> push -> one PR -> delivered", draft_repo=draft, **facts
    )
    w.write_artifact("m4_delivery")


def _draft_repo(tmp_path: Path, monkeypatch) -> dict:
    """A second world whose repo has `publish.draft: true` (D13): the same
    recipe opens a draft PR. Returns the facts recorded under `draft_repo`
    (aliased by that world's own transcript)."""
    tmp_path.mkdir()
    w = World(tmp_path, monkeypatch, publish_draft=True)
    w.start()
    try:
        a = Agents(w)
        f = _to_review_approved(w, a)
        a.review(f["review_run"], verdict="approved")
        a.finish(f["review_run"])
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.settle()
        prs = w.prs()
        assert len(prs) == 1
        assert prs[0]["isDraft"] is True
        assert prs[0]["headRefOid"] == f["head"]
        texts = w.telegram_texts()
        assert len(texts) == 2 and texts[0] == w.first_line(f["gate"])
        # Spec §14 / D15: "PR opened: <title> <url>"; a not-approved draft
        # (the cap's publish_draft) says "draft, not approved" (§7.4).
        # M4 final product ruling: an approved PR on a `publish.draft: true`
        # repo says "(draft)" (it was a plain notice).
        assert texts[1].startswith("PR opened (draft): "), texts[1]
        assert texts[1].endswith("https://github.com/octo/app/pull/1")
        snap = w.snapshot()
        w.record(
            "draft repo",
            pr={k: prs[0][k] for k in ("number", "url", "isDraft", "headRefOid")},
            telegram=snap["telegram"],
            workflow=snap["workflow"],
        )
        return w.transcript.steps[-1]
    finally:
        w.stop()


def test_m4_delivery_draft_repo(tmp_path, monkeypatch):
    """The draft-repo world on its own; its facts are also recorded in the
    m4_delivery artifact's draft_repo key (by test_m4_delivery)."""
    facts = _draft_repo(tmp_path / "draft", monkeypatch)
    assert facts["pr"]["isDraft"] is True
    assert facts["workflow"] == "delivered"
    committed = json.loads((ARTIFACTS / "m4_delivery.e2e.json").read_text())
    assert committed[-1]["draft_repo"] == facts
