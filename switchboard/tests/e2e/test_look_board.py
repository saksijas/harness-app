"""Pair Task 17: Home as a board (`GET /api/board`).

The real daemon (M4RWorld) with the board world of the Look browser server
(tests/e2e/look_server.py `seed_board`): per set, a Deliver task at its plan
approval, one building in round 2 with a review helper child, one merged
with news, a manual draft and a Deliver task at its plan gate.

Ways it could fail, written down before the code:
1. a task on two columns, or on none (a Needs-you task left off because it
   is closed, a child on its own card);
2. Idle shown by default, or its count hidden while it is;
3. a read Done card staying forever (or an unread one, or a delivery whose
   PR is still watched, leaving after 24 h);
4. a helper child on its own card instead of folded under its parent;
5. Needs you not oldest first, Working not newest first;
6. the blocking item of a task that is not shown (a stop row hiding the
   live question's Answer; a folded child's question with no way to it);
7. the board building the Inbox once per card, or its reads growing with
   the number of cards (it refreshes on every run event).
"""

from datetime import timedelta

from switchboard import attention_store, inbox
from switchboard.attention import Event
from switchboard.attention_store import Presence
from switchboard.web import board_api, cards
from tests.e2e.look_server import seed_board
from tests.e2e.m4_harness import World, asked, write_world_artifact
from tests.e2e.m4r_harness import M4RWorld

ARTIFACT = "look_board"


def get_board(w: World, idle: bool | None = None) -> dict:
    path = "/api/board" if idle is None else f"/api/board?idle={str(idle).lower()}"
    r = w.api("GET", path)
    assert r.status_code == 200, r.text
    return r.json()


def ids_of(b: dict) -> list[str]:
    return [c["task_id"] for col in b["columns"].values() for c in col]


def col_of(b: dict, tid: str) -> str | None:
    got = [
        name for name, col in b["columns"].items() for c in col if c["task_id"] == tid
    ]
    assert len(got) <= 1, f"{tid} on {got}"
    return got[0] if got else None


def card_in(b: dict, tid: str) -> dict:
    return next(c for col in b["columns"].values() for c in col if c["task_id"] == tid)


def world(tmp_path, monkeypatch) -> tuple[M4RWorld, dict[str, dict[str, str]]]:
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    first = w.call(seed_board, w.core, ("one",))
    w.clock.advance(timedelta(hours=1))
    second = w.call(seed_board, w.core, ("two",))
    return w, {**first, **second}


def _shape(b: dict) -> dict:
    return {
        name: [[c["title"], c["dot"], c["primary"]["label"], c["unread"],
                [k["role"] for k in c["children"]]] for c in col]
        for name, col in b["columns"].items()
    } | {"counts": b["counts"], "idle_shown": b["idle_shown"]}  # fmt: skip


# --- 1, 4, 5: one column each, children folded, the order ---------------------------


def test_each_task_in_exactly_one_column(tmp_path, monkeypatch):
    w, s = world(tmp_path, monkeypatch)
    try:
        b = get_board(w, idle=True)
        ids = ids_of(b)
        assert len(ids) == len(set(ids)), ids
        for who in ("one", "two"):
            t = s[who]
            assert col_of(b, t["approval"]) == "needs_you"
            assert col_of(b, t["building"]) == "working"
            assert col_of(b, t["merged"]) == "done"
            assert col_of(b, t["draft"]) == "idle"
            # 4. the review helper folds under its parent
            assert col_of(b, t["child"]) is None
            kids = card_in(b, t["building"])["children"]
            assert [k["task_id"] for k in kids] == [t["child"]]
        # every task of the world is on the board, apart from the children
        everyone = {t for who in s.values() for k, t in who.items() if k != "child"}
        assert set(ids) == everyone
        # 5. Needs you waits longest first; Working and Done newest first
        assert [c["task_id"] for c in b["columns"]["needs_you"]] == [
            s["one"]["approval"], s["two"]["approval"],
        ]  # fmt: skip
        # (a plan gate with no question yet is Working: the engine is on it)
        assert [c["task_id"] for c in b["columns"]["working"]] == [
            s["two"]["focus"], s["two"]["building"],
            s["one"]["focus"], s["one"]["building"],
        ]  # fmt: skip
        assert [c["task_id"] for c in b["columns"]["done"]] == [
            s["two"]["merged"], s["one"]["merged"],
        ]  # fmt: skip
        # tints come from the state; the board's own counts match
        assert b["counts"] == {k: len(v) for k, v in b["columns"].items()}
        w.record("board", **_shape(b))
        write_world_artifact(w, ARTIFACT, "columns")
    finally:
        w.stop()


# --- 2: Idle hidden but counted -------------------------------------------------------


def test_idle_hidden_but_counted(tmp_path, monkeypatch):
    w, _ = world(tmp_path, monkeypatch)
    try:
        b = get_board(w)
        assert b["columns"]["idle"] == [] and b["idle_shown"] is False
        assert b["counts"]["idle"] == 2  # the two drafts
        shown = get_board(w, idle=True)
        assert shown["idle_shown"] is True
        assert len(shown["columns"]["idle"]) == shown["counts"]["idle"] == 2
        # the other columns are the same either way
        assert {k: v for k, v in b["columns"].items() if k != "idle"} == {
            k: v for k, v in shown["columns"].items() if k != "idle"
        }
        w.record("hidden", **_shape(b))
        write_world_artifact(w, ARTIFACT, "idle")
    finally:
        w.stop()


# --- 3: a read Done card leaves after 24 h; an unread one stays -------------------


def test_read_done_leaves_after_24h_unread_stays(tmp_path, monkeypatch):
    w, s = world(tmp_path, monkeypatch)
    try:
        read, news = s["one"]["merged"], s["two"]["merged"]
        assert w.api("POST", f"/api/tasks/{read}/ack").status_code == 200
        b = get_board(w)
        assert col_of(b, read) == "done" and card_in(b, read)["unread"] is False
        assert card_in(b, news)["unread"] is True
        w.clock.advance(timedelta(hours=25))
        b = get_board(w)
        assert read not in ids_of(b)  # read and settled 26 hours ago
        assert col_of(b, news) == "done"  # positive control: news stays
        w.record("after 25 hours", done=[c["title"] for c in b["columns"]["done"]])
        assert w.api("POST", f"/api/tasks/{news}/ack").status_code == 200
        assert news not in ids_of(get_board(w))
        w.record(
            "looked at", done=[c["title"] for c in get_board(w)["columns"]["done"]]
        )
        write_world_artifact(w, ARTIFACT, "done_window")
    finally:
        w.stop()


def test_a_watched_pr_stays_after_24h(tmp_path, monkeypatch):
    """A delivery closes its task when the PR opens; while the PR is watched
    it is not settled, so it never ages off the board."""
    w, s = world(tmp_path, monkeypatch)
    try:
        tid = s["one"]["merged"]

        def reopen() -> None:
            with w.core.tx():
                w.core.conn.execute(
                    "UPDATE pr_watches SET state = 'watching', stop_reason = NULL,"
                    " pr_state = 'OPEN' WHERE task_id = ?",
                    (tid,),
                )

        w.call(reopen)
        assert w.api("POST", f"/api/tasks/{tid}/ack").status_code == 200
        assert col_of(get_board(w), tid) == "needs_you"  # its "PR ready" item
        r = w.api("POST", f"/api/inbox/items/delivery:{tid}/clear")
        assert r.status_code == 200, r.text
        w.clock.advance(timedelta(hours=25))
        b = get_board(w)
        assert col_of(b, tid) == "done", "a watched PR left the board"
        w.record("watched after 25 hours", column=col_of(b, tid))
        write_world_artifact(w, ARTIFACT, "watched")
    finally:
        w.stop()


# --- 6: what blocks a task is never hidden ------------------------------------------


def test_a_stop_row_never_hides_the_open_question(tmp_path, monkeypatch):
    """Carried from Task 16's review: a stored stop row overwrote the live
    Inbox item, so a pending question's Answer hid behind Open."""
    w = M4RWorld(tmp_path, monkeypatch)
    w.orchestrator_first = False  # orchestrator first: the operator's card
    w.start()
    try:
        r = w.api("POST", "/api/tasks", json={
            "title": "Manual", "repo": "app", "mode": "code", "start": True,
        })  # fmt: skip
        tid = r.json()["id"]
        run = w.wait(
            lambda: next(iter(w.api("GET", f"/api/tasks/{tid}").json()["runs"]), None),
            "the manual run",
        )
        _, qid = asked(w, run["id"], "decision", {"question": "Which name?"})

        def stop_row() -> None:
            # the gate's way: the stop replaces the question's item (one open
            # interrupt per task); the Inbox still lists the pending question
            ev = Event("stall.second", "stall:x", tid, w.clock.now, blocking=True)
            attention_store.gate(w.core, ev, presence=Presence())

        w.call(stop_row)
        c = card_in(get_board(w), tid)
        assert c["state"] == "needs_you"
        assert c["primary"]["label"] == "Answer", c["primary"]
        assert c["primary"]["question_id"] == qid
        w.record("question and stop row", primary=[c["primary"]["label"], c["dot"]])
        write_world_artifact(w, ARTIFACT, "stop_row")
    finally:
        w.stop()


def test_a_folded_childs_question_puts_its_parent_in_needs_you(tmp_path, monkeypatch):
    w, s = world(tmp_path, monkeypatch)
    try:
        parent, child = s["one"]["building"], s["one"]["child"]
        run = w.call(
            w.core.create_run, child, "claude", "review", "claude-a", "", "sb/child"
        )
        qid = w.call(
            w.core.raise_question, run.id, "decision", {"question": "Is this right?"}
        ).id
        b = get_board(w)
        assert col_of(b, child) is None
        c = card_in(b, parent)
        assert col_of(b, parent) == "needs_you"
        assert c["primary"]["label"] == "Answer" and c["primary"]["question_id"] == qid
        assert [k["dot"] for k in c["children"]] == ["attention"]
        # the child's item is acted on from the parent: its question, its
        # snooze under the parent's own "Open task"
        assert c["preview"] == "Is this right?" and c["preview_kind"] == "question"
        menu = [(m["label"], m["href"], m["item_key"]) for m in c["menu"]]
        assert menu[0] == ("Open task", f"/tasks/{parent}", None)
        assert ("Snooze 1 hour", None, f"question:{qid}") in menu
        w.record("child asks", **_shape(b))
        write_world_artifact(w, ARTIFACT, "child_asks")
    finally:
        w.stop()


# --- 7: one Inbox per request; reads do not grow with the cards --------------------


def test_board_reads_once(tmp_path, monkeypatch):
    w, _ = world(tmp_path, monkeypatch)
    try:
        built = []
        inside = [False]  # the Inbox's own reads (per item) are not the board's
        real = inbox.inbox_items

        def counted(*a, **k):
            built.append(1)
            inside[0] = True
            try:
                return real(*a, **k)
            finally:
                inside[0] = False

        monkeypatch.setattr(inbox, "inbox_items", counted)
        monkeypatch.setattr(cards.inbox, "inbox_items", counted)
        # the unread tasks and the helper children are read once too
        reads: list[str] = []
        for mod, name in (
            (board_api.attention_store, "unread_tasks"),  # cards' module too
            (board_api, "helper_children"),
            (cards, "helper_children"),
        ):
            real_fn = getattr(mod, name)

            def wrap(*a, _f=real_fn, _n=name, **k):
                reads.append(_n)
                return _f(*a, **k)

            monkeypatch.setattr(mod, name, wrap)

        def statements() -> int:
            """The board's own SELECTs in one read, outside the Inbox build
            (run on the loop with nothing awaited, so no other task's reads
            are counted)."""
            sql: list[str] = []

            def read() -> None:
                conn = w.core.conn
                conn.set_trace_callback(lambda q: inside[0] or sql.append(q))
                try:
                    board_api.board(w.core, w.config, w.clock.now, idle=True)
                finally:
                    conn.set_trace_callback(None)

            w.call(read)
            return len([q for q in sql if q.lstrip().upper().startswith("SELECT")])

        get_board(w, idle=True)  # the route: one Inbox build
        builds = len(built)
        assert builds == 1, "the board builds the Inbox once"
        assert sorted(reads) == ["helper_children", "unread_tasks"], reads
        before = statements()

        def more() -> None:
            for i in range(4):
                tid = w.core.create_task(f"Extra {i}", "app").id
                run = w.core.create_run(tid, "claude", "manual", "claude-a", "", "sb/x")
                with w.core.tx():
                    w.core.conn.execute(
                        "UPDATE tasks SET status = 'active' WHERE id = ?", (tid,)
                    )
                    w.core.conn.execute(
                        "UPDATE runs SET status = 'running' WHERE id = ?", (run.id,)
                    )
                w.core.record_event("run", run.id, "run.message", text=f"line {i}")

        w.call(more)
        after = statements()
        assert after == before, (
            f"{before} statements for the board, {after} with 4 more"
        )
        w.record("reads", same=after == before, inbox_builds=builds)
        write_world_artifact(w, ARTIFACT, "reads")
    finally:
        w.stop()
