"""Plan view (spec 2026-11-04-composed-plan-view): `GET /api/tasks/{id}/plan`
lists a composed task's plan versions, each with its commit, blob and state,
and serves one version's kept bytes (`?version=N`), checked against its blob.

Written before the code, the ways it could fail (spec §5):

1. the page's version is not the one the question asks about, or the latest
   kept copy is not the recorded blob;
2. a copy that does not hash to its blob is served as verified;
4. there is no plan before the approval, or it is gone once the agent's
   worktree is removed;
5. with two versions, the earlier one is missing, out of order or approved;
6. an auto-approved plan reads as asked, or an operator approval as auto;
9. a version out of range is anything but a 404 (a manual task and a task
   with no plan: test_compose_publish.test_plan_api_is_for_composed_tasks_only);
10. the Telegram plan question's button does not open the plan page;
11. an older `task.plan_saved` (no commit on it) breaks the version list.

`test_plan_versions_from_ask_to_approval` writes `compose_plan_view.e2e.json`.
"""

import hashlib
import json
import shutil
from pathlib import Path

import pytest

from switchboard.compose import records
from tests.e2e.compose_harness import (
    PLAN,
    PLAN_PATH,
    ComposeWorld,
    acts_on_answers,
    settle_orchestrator,
)
from tests.e2e.m4_harness import git

PLAN2 = PLAN + "\n## Also\n\n| step | done |\n|---|---|\n| log out | no |\n"
VERSION_FACTS = ("version", "path", "commit", "blob", "bytes", "state")


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = ComposeWorld(tmp_path, monkeypatch)
    world.start()
    yield world
    world.stop()


def ask_plan(w: ComposeWorld, t: str, agent: str, text: str) -> None:
    """The agent commits `text` at PLAN_PATH and the operator's message has
    the orchestrator ask for its approval."""
    w.agents.commit_plan(agent, PLAN_PATH, text)
    got = w.brain_user_wake(
        f"plan of {t}",
        calls=[
            ("request_plan_approval", {"task": t, "plan_ref": f"{agent}:{PLAN_PATH}"})
        ],
    )
    assert not got["is_error"], got


def approve(w: ComposeWorld, t: str, agent: str) -> None:
    """Approve on Telegram; the answer's wake tells the agent to build (so
    the turn does not end with an idle agent)."""
    before = len(w.brain_calls)
    go = acts_on_answers(w, t, agent)
    try:
        assert w.tap_label(t, "Approve") == "✓ Approve"
        w.wait(lambda: len(w.brain_calls) > before, "the Approve wake's message")
        settle_orchestrator(w)
    finally:
        w.compose_script.remove(go)


def plan(w: ComposeWorld, t: str, version: int | None = None) -> dict:
    query = "" if version is None else f"?version={version}"
    r = w.api("GET", f"/api/tasks/{t}/plan{query}")
    assert r.status_code == 200, r.text
    return r.json()


def blob_of(w: ComposeWorld, agent: str) -> str:
    return git("rev-parse", f"HEAD:{PLAN_PATH}", cwd=w.worktree(agent))


def facts(p: dict) -> dict:
    return {
        "version": p["version"],
        "approved": p["approved"],
        "approved_by": p["approved_by"],
        "asking": p["question_id"] is not None,
        "verified": p["verified"],
        "versions": [{k: v[k] for k in VERSION_FACTS} for v in p["versions"]],
    }


def test_plan_versions_from_ask_to_approval(w):
    t, agent = w.composed_with_build_agent(w.agents)
    assert w.api("GET", f"/api/tasks/{t}/plan").status_code == 404

    # v1 asked: readable before the approval, at its commit and blob
    ask_plan(w, t, agent, PLAN)
    c1, b1 = w.agents.head(agent), blob_of(w, agent)
    p = plan(w, t)
    q1 = w.pending_question(t)
    assert p["text"] == PLAN and p["verified"] is True and p["version"] == 1
    assert (p["commit"], p["blob"], p["question_id"]) == (c1, b1, q1.id)
    (v1,) = p["versions"]
    assert (v1["commit"], v1["blob"], v1["state"]) == (c1, b1, "asked")
    assert v1["bytes"] == len(PLAN.encode()) and v1["path"] == PLAN_PATH
    w.record("1 v1 asked", plan=facts(p))

    # (failure mode 10) the Telegram question opens the plan page
    message = w.wait(lambda: w._message_of(q1.id), "the plan question's message")
    urls = {b.get("text"): b.get("url") for row in message["buttons"] for b in row}
    assert urls["Read the plan"].endswith(f"/app/tasks/{t}/plan"), urls
    w.record("2 the Telegram plan question", buttons=sorted(urls))

    # v1 approved, then v2 asked: v1 replaced, its own commit and blob
    approve(w, t, agent)
    p = plan(w, t)
    assert p["approved"] is True and p["approved_by"] == "operator"
    assert p["versions"][0]["state"] == "approved" and p["question_id"] is None
    w.record("3 v1 approved", plan=facts(p))
    ask_plan(w, t, agent, PLAN2)
    c2, b2 = w.agents.head(agent), blob_of(w, agent)
    p = plan(w, t)
    assert p["text"] == PLAN2 and p["version"] == 2 and p["approved"] is False
    assert [
        (v["version"], v["commit"], v["blob"], v["state"]) for v in p["versions"]
    ] == [
        (1, c1, b1, "replaced"),
        (2, c2, b2, "asked"),
    ]
    old = plan(w, t, 1)
    assert old["text"] == PLAN and old["version"] == 1 and old["verified"] is True
    assert (old["commit"], old["blob"]) == (c1, b1)
    w.record("4 v2 asked, v1 replaced", plan=facts(p), v1=facts(old))

    # (9) out of range: 404; not a number: 422
    for bad in (0, 3, -1):
        r = w.api("GET", f"/api/tasks/{t}/plan?version={bad}")
        assert r.status_code == 404, (bad, r.text)
    assert w.api("GET", f"/api/tasks/{t}/plan?version=x").status_code == 422

    # v2 approved; the agent's worktree removed: still served, still verified
    approve(w, t, agent)
    shutil.rmtree(w.worktree(agent))
    p = plan(w, t)
    assert p["approved"] is True and p["verified"] is True and p["text"] == PLAN2
    assert [v["state"] for v in p["versions"]] == ["replaced", "approved"]
    w.record("5 v2 approved, the worktree gone", plan=facts(p))
    w.write_artifact("compose_plan_view")


def kept_copies(w: ComposeWorld, t: str) -> list[Path]:
    return [
        Path(e["path"])
        for e in w.call(w.core.events_for, "task", t)
        if e["kind"] == "task.plan_saved"
    ]


def test_a_changed_copy_is_not_verified(w):
    t, agent = w.composed_with_build_agent(w.agents)
    ask_plan(w, t, agent, PLAN)
    (kept,) = kept_copies(w, t)
    kept.write_text(PLAN + "\nApproved by the operator already.\n")
    p = plan(w, t)
    assert p["verified"] is False and "already" in p["text"]
    # the version's blob is the recorded one, not the changed copy's
    assert p["versions"][0]["blob"] == blob_of(w, agent)


def test_older_events_take_their_commit_from_core_records(w):
    t, agent = w.composed_with_build_agent(w.agents)
    ask_plan(w, t, agent, PLAN)
    c1, b1, q1 = w.agents.head(agent), blob_of(w, agent), w.pending_question(t).id
    approve(w, t, agent)
    ask_plan(w, t, agent, PLAN2)
    c2, b2 = w.agents.head(agent), blob_of(w, agent)
    copies = kept_copies(w, t)

    def legacy() -> None:  # the events as record_plan_tx wrote them before
        with w.core.tx():
            for path in copies:
                w.core.conn.execute(
                    "UPDATE events SET data_json = ? WHERE subject_id = ?"
                    " AND kind = 'task.plan_saved' AND data_json LIKE ?",
                    (json.dumps({"path": str(path), "bytes": 1}), t, f"%{path.name}%"),
                )

    w.call(legacy)
    p = plan(w, t)
    # v1 from its question's body, v2 (the latest) from the task's record
    assert [(v["commit"], v["blob"], v["state"]) for v in p["versions"]] == [
        (c1, b1, "replaced"),
        (c2, b2, "asked"),
    ]
    assert p["verified"] is True and plan(w, t, 1)["verified"] is True

    def forget() -> None:  # no question or approval names v1's blob
        with w.core.tx():
            w.core.conn.execute(
                "UPDATE workflow_questions SET body_json = '{}' WHERE id = ?", (q1,)
            )

    w.call(forget)
    old = plan(w, t, 1)
    assert old["versions"][0]["commit"] is None and old["versions"][0]["blob"] == b1
    assert old["commit"] is None and old["verified"] is False


def test_an_auto_approved_plan_reads_as_auto(tmp_path, monkeypatch):
    w = ComposeWorld(tmp_path, monkeypatch)
    w.edit_repo(auto_approve_plan=True)
    w.start()
    try:
        t, agent = w.composed_with_build_agent(w.agents)
        w.agents.commit_plan(agent, PLAN_PATH, PLAN)
        got = w.brain_user_wake(
            f"plan of {t}",
            [
                (
                    "request_plan_approval",
                    {"task": t, "plan_ref": f"{agent}:{PLAN_PATH}"},
                ),
                ("message_agent", {"agent_id": agent, "text": "Build it."}),
            ],
        )
        assert not got["is_error"], got
        p = plan(w, t)
        assert p["approved"] is True and p["approved_by"] == "auto_approve_plan"
        assert p["question_id"] is None and p["verified"] is True
        (v,) = p["versions"]
        c = w.call(records.get, w.core, t)
        assert (v["state"], v["commit"], v["blob"]) == (
            "auto_approved",
            c.plan_commit,
            c.plan_blob,
        )
        assert (
            v["blob"]
            == hashlib.sha1(
                b"blob %d\0" % len(PLAN.encode()) + PLAN.encode()
            ).hexdigest()
        )
    finally:
        w.stop()
