"""Pair Task 16: the shared task card (`GET /api/tasks/{id}/card`, `cards_for`).

One card per task, read from the rows that already exist: its state (the
board's column), its dot, a two-line plain-text preview, its Deliver step and
cycle, its one primary action and its menu, its folded helper children and
its unread dot.

Ways it could fail, written down before the code:
1. a card in the wrong column for its state (a plan gate read as Working, a
   merged PR read as Needs you because the "PR ready" item outlived it, an
   answered question keeping the card in Needs you);
2. an agent's markup or a third line in the preview;
3. a pending question hidden behind the last message;
4. a Deliver card with no step, or a cycle off by one;
5. a helper child shown as its own card;
6. the unread dot surviving a view (`POST /api/tasks/{id}/ack`);
7. a stalled-twice step reads like any question (no red dot).
"""

from switchboard import attention_store
from switchboard.attention import Event
from switchboard.attention_store import Presence
from switchboard.web import cards
from tests.e2e.m4_harness import (
    CHANGE,
    QUEUE_PY,
    Agents,
    World,
    asked,
    open_run,
    packet,
    to_build,
    write_world_artifact,
)
from tests.e2e.m4r_harness import M4RWorld
from tests.e2e.p2_harness import P2World

ARTIFACT = "look_cards"
CAP3 = {"max_correction_cycles": 3}
P1 = packet("p1", "core/queue.py", (1, 2), "An unlocked task must answer 202.")
P2 = packet("p2", "core/queue.py", (5, 6), "The 202 name is not used.")
HOSTILE = "<img src=x onerror=alert(1)> one\n\n**two**\nthree"


def card(w: World, tid: str) -> dict:
    r = w.api("GET", f"/api/tasks/{tid}/card")
    assert r.status_code == 200, r.text
    return r.json()


def _facts(c: dict) -> dict:
    """What the artifact keeps of a card (no ages: they follow the clock)."""
    return {
        "state": c["state"],
        "dot": c["dot"],
        "primary": [c["primary"]["label"], c["primary"]["action"]],
        "menu": [m["label"] for m in c["menu"]],
        "preview": c["preview"],
        "preview_kind": c["preview_kind"],
        "deliver_step": c["step"],
        "unread": c["unread"],
        "children": [k["task_id"] for k in c["children"]],
    }


def _manual(w: World, title: str = "Manual") -> tuple[str, dict]:
    """A started manual (code) task and its run."""
    r = w.api("POST", "/api/tasks", json={
        "title": title, "repo": "app", "mode": "code", "start": True,
    })  # fmt: skip
    assert r.status_code == 201, r.text
    tid = r.json()["id"]
    run = w.wait(
        lambda: next(iter(w.api("GET", f"/api/tasks/{tid}").json()["runs"]), None),
        "the manual run",
    )
    return tid, run


# --- 1. the column follows the task -------------------------------------------------


def test_card_state_follows_the_task(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        a = Agents(w)
        tid = w.admit("Add login", "Add a login page.")
        c = card(w, tid)
        assert c["state"] == "working" and c["dot"] == "working", c
        assert c["title"] == "Add login" and c["repo"] == "app"
        w.record("planning", **_facts(c))
        _, prun = open_run(w, "plan", set())
        a.plan(prun)
        a.finish(prun)
        gate = w.wait(w.question, "the plan gate")
        c = card(w, tid)
        assert c["state"] == "needs_you" and c["dot"] == "attention", c
        assert c["primary"]["label"] == "Approve", c["primary"]
        assert c["primary"]["question_id"] == gate["id"]
        assert c["preview_kind"] == "question" and c["preview"], c
        w.record("plan gate", **_facts(c))
        r = w.answer(gate["id"], {"action": "approve"})
        assert r.status_code == 200, r.text
        c = card(w, tid)
        assert c["state"] == "working", c  # an answered gate leaves Needs you
        _, brun = open_run(w, "build", {prun["id"]})
        a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        a.finish(brun)
        _, rrun = open_run(w, "review", set())
        a.review(rrun, verdict="approved")
        a.finish(rrun)
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.settle()
        head = w.call(
            lambda: w.core.conn.execute(
                "SELECT head_sha FROM candidates ORDER BY rowid DESC LIMIT 1"
            ).fetchone()["head_sha"]
        )
        w.pr_read(1, headRefOid=head, headRefName=f"sb/{tid}")
        w.poll()
        c = card(w, tid)
        assert c["primary"]["action"] == "open_pr", c["primary"]
        assert c["primary"]["href"] == "https://github.com/octo/app/pull/1"
        w.record("pr ready", **_facts(c))
        w.pr_read(1, state="MERGED", mergedAt="2026-10-05T10:00:00Z")
        w.advance(5)
        w.poll()
        c = card(w, tid)
        assert c["state"] == "done" and c["dot"] == "success", c
        assert c["settled_at"] is not None
        w.record("merged", **_facts(c))
        write_world_artifact(w, ARTIFACT, "state")
    finally:
        w.stop()


# --- 2, 3. the preview --------------------------------------------------------------


def test_preview_is_two_clean_lines_of_the_last_message(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        tid, run = _manual(w)
        w.agents.say(run, HOSTILE)
        c = w.wait(lambda: (c := card(w, tid))["preview"] and c, "the preview")
        assert c["preview"] == "one\n**two**", c["preview"]
        assert c["preview_kind"] == "message"
        assert c["state"] == "working" and c["step"] is None
        w.record("message", **_facts(c))
        write_world_artifact(w, ARTIFACT, "preview")
    finally:
        w.stop()


def test_pending_question_preview_wins(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.orchestrator_first = False  # orchestrator first: the operator's card
    w.start()
    try:
        tid, run = _manual(w)
        w.agents.say(run, "Looking at the queue.")
        w.wait(lambda: card(w, tid)["preview"], "the message preview")
        _, qid = asked(
            w, run["id"], "decision", {"question": "Which <b>name</b>?\nA or B\nC"}
        )
        c = card(w, tid)
        assert c["state"] == "needs_you" and c["dot"] == "attention", c
        assert c["preview_kind"] == "question", c
        assert c["preview"] == "Which name?\nA or B", c["preview"]
        assert c["primary"] == {
            "label": "Answer", "action": "answer", "href": f"/questions/{qid}",
            "question_id": qid, "item_key": f"question:{qid}",
        }  # fmt: skip
        assert [m["action"] for m in c["menu"]] == ["open_task", "snooze"]
        w.record("question", **_facts(c))
        write_world_artifact(w, ARTIFACT, "question")
    finally:
        w.stop()


# --- 4. the Deliver step and cycle; a manual task has none ----------------------------


def test_deliver_card_shows_step_and_cycle(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch, delivery=CAP3)
    w.start()
    try:
        a, seen = Agents(w), set()
        _, brun = to_build(w, a, seen)
        tid = w.workflow()["task_id"]
        assert card(w, tid)["step"] == {"label": "Build", "cycle": 0}
        a.build(brun, files=CHANGE, message="queue: 409 for a locked task")
        a.finish(brun)
        _, rrun = open_run(w, "review", seen)
        a.review(rrun, verdict="corrections_required", packets=[P1])
        a.finish(rrun)
        cstep, crun = open_run(w, "build", seen)
        assert card(w, tid)["step"] == {"label": "Build", "cycle": 1}
        refs = [p["ref"] for p in cstep["input"]["correction_set"]["packets"]]
        fixed = {"core/queue.py": QUEUE_PY + "\n\nUNLOCKED = 202\n"}
        addressed = [{"packet_id": r, "status": "fixed", "note": "done"} for r in refs]
        a.build(crun, files=fixed, message="fix 1", addressed=addressed)
        a.finish(crun)
        _, r2run = open_run(w, "review", seen)
        a.review(r2run, verdict="corrections_required", packets=[P2],
                 resolved=[{"packet_id": r, "status": "resolved", "note": ""}
                           for r in refs])  # fmt: skip
        a.finish(r2run)
        open_run(w, "build", seen)
        c = card(w, tid)
        assert c["step"] == {"label": "Build", "cycle": 2}, c["step"]
        assert c["state"] == "working"
        assert [m["action"] for m in c["menu"]] == ["open_task", "stop"]
        w.record("cycle 2", **_facts(c))
        write_world_artifact(w, ARTIFACT, "step")
    finally:
        w.stop()


def test_manual_task_has_no_step(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        r = w.api("POST", "/api/tasks", json={
            "title": "Manual draft", "repo": "app", "mode": "code", "start": False,
        })  # fmt: skip
        tid = r.json()["id"]
        c = card(w, tid)
        assert c["step"] is None
        assert c["state"] == "idle" and c["dot"] == "neutral", c
        assert c["primary"]["label"] == "Start" and c["primary"]["action"] == "start"
        assert c["preview"] == "" and c["preview_kind"] == "none"
        assert w.api("GET", "/api/tasks/t_nope/card").status_code == 404
        w.record("draft", **_facts(c))
        write_world_artifact(w, ARTIFACT, "manual")
    finally:
        w.stop()


# --- 5. a helper child folds under its parent ---------------------------------------


def test_helper_child_folds_under_its_parent(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        t, _ = _manual(w, "Queue fix")

        def seed_child() -> str:
            child = w.core.create_task("Review helper", "app", body="Review it.").id
            with w.core.tx():
                w.core.conn.execute(
                    "UPDATE tasks SET parent_id = ?, status = 'active' WHERE id = ?",
                    (t, child),
                )
                w.core.conn.execute(
                    "INSERT INTO helper_requests(id, parent_task_id, parent_run_id,"
                    " kind, brief, state, child_task_id, created_at, updated_at)"
                    " VALUES ('h_look1', ?, 'r_none', 'review', 'Review it.',"
                    " 'running', ?, ?, ?)",
                    (t, child, w.core.now(), w.core.now()),
                )
            return child

        child = w.call(seed_child)
        got = w.call(cards.cards_for, w.core, w.config, [t, child], w.clock.now)
        assert [c.task_id for c in got] == [t]
        [kid] = got[0].children
        assert kid.task_id == child and kid.role == "review"
        c = card(w, t)
        assert [k["task_id"] for k in c["children"]] == [child]
        # the child's own page still has its own card
        assert card(w, child)["task_id"] == child
        w.record("folded", **_facts(c))
        write_world_artifact(w, ARTIFACT, "helper")
    finally:
        w.stop()


# --- 6. unread until the task is opened ---------------------------------------------


def test_unread_until_the_task_is_opened(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        tid, run = _manual(w)
        assert card(w, tid)["unread"] is False
        ev = Event("run.turn_finished", f"turn:{run['id']}", tid, w.clock.now)
        w.call(attention_store.gate, w.core, ev, presence=Presence())
        assert card(w, tid)["unread"] is True
        w.record("news", unread=True)
        assert w.api("POST", f"/api/tasks/{tid}/ack").status_code == 200
        assert card(w, tid)["unread"] is False
        w.record("viewed", unread=False)
        write_world_artifact(w, ARTIFACT, "unread")
    finally:
        w.stop()


# --- 7. stalled twice: Needs you with a red dot ---------------------------------------


def test_stopped_task_is_needs_you_with_a_red_dot(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        a, seen = w.agents, set()
        _, brun = to_build(w, a, seen)
        tid = w.workflow()["task_id"]
        a.hang(brun)
        w.mark()
        w.tick_until("silent", limit_minutes=25)
        _, rrun = open_run(w, "build", seen)
        a.hang(rrun)
        w.mark()
        w.tick_until("silent", limit_minutes=25)
        q = w.wait(w.question, "the stall question")
        assert q["body"]["error_kind"] == "stalled"
        c = card(w, tid)
        assert c["state"] == "needs_you" and c["dot"] == "danger", c
        assert c["primary"]["label"] == "Answer"
        w.record("stalled twice", **_facts(c))
        write_world_artifact(w, ARTIFACT, "stopped")
    finally:
        w.stop()


# --- the pure parts ------------------------------------------------------------------


def test_state_of_and_preview_text():
    s = cards.state_of
    assert s(status="active", open_interrupt=True, live_run=True,
             stage_reason="building") == "needs_you"  # fmt: skip
    assert s(status="active", open_interrupt=False, live_run=False,
             stage_reason="waiting") == "working"  # fmt: skip
    assert s(status="done", open_interrupt=False, live_run=False,
             stage_reason="watching") == "done"  # fmt: skip
    assert s(status="active", open_interrupt=False, live_run=False,
             stage_reason="merged") == "done"  # fmt: skip
    assert s(status="draft", open_interrupt=False, live_run=False,
             stage_reason="draft") == "idle"  # fmt: skip
    assert cards.preview_text(None) == ""
    assert cards.preview_text("\n\n a ‮ b\n<i>c</i>\nd") == "a b\nc"
