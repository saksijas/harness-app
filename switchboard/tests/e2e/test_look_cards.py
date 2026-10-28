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
    World,
    asked,
    packet,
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
    """031 Task 14: a composed task (a delivery before): working, its
    question, answered, its PR, merged."""
    from switchboard.compose import questions as compose_questions

    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        tid = w.composed("Add login")
        c = card(w, tid)
        assert c["state"] == "working" and c["dot"] == "working", c
        assert c["title"] == "Add login" and c["repo"] == "app"
        w.record("composing", **_facts(c))

        def ask() -> str:
            with w.core.tx():
                return compose_questions.raise_ask_tx(
                    w.core, tid, question="Login with email or SSO?",
                    options=["email", "SSO"],
                )  # fmt: skip

        qid = w.call(ask)
        w.settle()
        c = card(w, tid)
        assert c["state"] == "needs_you" and c["dot"] == "attention", c
        assert c["primary"]["question_id"] == qid, c["primary"]
        assert c["preview_kind"] == "question" and c["preview"], c
        w.record("question", **_facts(c))
        r = w.answer(qid, {"action": "answer", "choice": "email"})
        assert r.status_code == 200, r.text
        c = card(w, tid)
        # answered; nothing runs, so Core asks its idle question next (B)
        assert c["primary"]["question_id"] != qid, c["primary"]
        w.record("answered: Core's idle question", **_facts(c))
        head = w.finish_pr(tid)
        w.pr_read(1, headRefOid=head, headRefName=f"sb/{tid}")
        w.poll()
        c = card(w, tid)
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
    """031 Task 14: a manual run that failed (a delivery's build that stalled
    twice before): its failure question."""
    w = M4RWorld(tmp_path, monkeypatch)
    w.orchestrator_first = False  # orchestrator first: the operator's card
    w.edit_settings(auto_retry_crash=False)
    w.start()
    try:
        r = w.api("POST", "/api/tasks", json={
            "title": "Queue answers 409", "repo": "app", "mode": "code",
            "start": True,
        })  # fmt: skip
        tid = r.json()["id"]
        run = w.wait(
            lambda: next(iter(w.api("GET", f"/api/tasks/{tid}").json()["runs"]), None),
            "the run",
        )
        w.call(w.manager.failed, run["id"], "crash", "boom")
        w.settle()
        q = w.wait(lambda: w.call(w.core.pending_question_for, run["id"]), "the q")
        assert q.kind == "failure"
        c = card(w, tid)
        assert c["state"] == "needs_you" and c["dot"] == "danger", c
        assert c["primary"]["label"] == "Answer"
        w.record("failed", **_facts(c))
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
