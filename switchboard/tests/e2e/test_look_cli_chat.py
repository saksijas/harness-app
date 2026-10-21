"""CLI Chat Task 2: the CLI-style Chat's test world (tests/e2e/look_server.py
`seed_cli_chat`, `POST /_test/cli_chat_world`), read back through the real API.

The real daemon (M4RWorld) with what the route seeds before it (Pair Task 26's
chatter and approvals, Pair Task 17's board), then the CLI Chat world: turns
with Markdown, tables, hostile text and a long word; a crew per browser
project; three open decisions; and Deliver history with fixed step times.
Nothing on screen changes in this delivery: the later deliveries' Look specs
read this world.

Ways it could fail, written down before the code:
1. turns out of order, a direction swapped, or the marker not on the first
   turn of the world (a spec scrolling to "CLI chat:" lands elsewhere);
2. text changed on the way in: a table's pipes, the hostile markup, the long
   word, or the trimmed reply's whitespace (the renderer trims, not the store);
3. a crew item missing from the overview, in another project's tag, or in the
   wrong state (the running run not running, the needs-you run with no open
   question, the idle task started instead of queued);
4. a decision not pending, of the wrong kind, or its hostile title lost;
5. step times that are not the fixed ones (plan 6, build 18, review 9 min
   from AT), a finished workflow with an open step, or the live build closed;
6. the world colliding with the chatter or the board (a title used twice).

CLI Chat Task 4: the rows world (`seed_cli_rows`, called by the same route
right after `seed_cli_chat`): a Telegram user line, two orchestrator replies
in a row (the second one long prose) and a notice. Ways it could fail:
7. the rows world not after the CLI turns, or a direction, channel or kind
   swapped;
8. the lead reply and the long prose not within one grouping window (5 min),
   so they would not group;
9. the notice stored as a reply (no `kind: "notice"`).
"""

from datetime import datetime, timedelta  # CLI Chat Task 4: timedelta

from tests.e2e import look_server
from tests.e2e.look_server import (
    CLI_HOSTILE_TITLE,
    CLI_MARKER,
    CLI_ROWS_LEAD,  # CLI Chat Task 4
    CLI_ROWS_NOTICE,  # CLI Chat Task 4
    CLI_ROWS_PHONE,  # CLI Chat Task 4
    CLI_ROWS_PROSE,  # CLI Chat Task 4
    CLI_TURNS,
    WHOS,
    seed_board,
    seed_chat,
    seed_cli_chat,
    seed_cli_rows,  # CLI Chat Task 4
)
from tests.e2e.m2b_deliveries import AT
from tests.e2e.m4_harness import World, write_world_artifact
from tests.e2e.m4r_harness import M4RWorld
from tests.e2e.p2e_tasks import cool_all

ARTIFACT = "look_cli_chat"


def world(tmp_path, monkeypatch) -> tuple[M4RWorld, dict]:
    """The route's order: the chatter and the board first, then this world.
    Every account cools down, as in the Look server, so a queued task stays
    queued."""
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    w.call(cool_all, w.core)
    w.call(seed_chat, w.core)
    w.call(seed_board, w.core)
    return w, w.call(seed_cli_chat, w.core)


def get(w: World, path: str) -> dict:
    r = w.api("GET", path)
    assert r.status_code == 200, r.text
    return r.json()


def minutes(start: str | None, end: str | None) -> float | None:
    if start is None or end is None:
        return None
    gone = datetime.fromisoformat(end) - datetime.fromisoformat(start)
    return gone.total_seconds() / 60


def test_turns_and_tables(tmp_path, monkeypatch):
    w, s = world(tmp_path, monkeypatch)
    try:
        messages = get(w, "/api/conversation?limit=200")["messages"]
        ids = [m["id"] for m in messages]
        # 1. the world's turns come last, in order, the marker on the first
        start = ids.index(s["turns"][0])
        mine = messages[start:]
        assert [m["id"] for m in mine] == s["turns"]
        assert [(m["direction"], m["text"]) for m in mine] == list(CLI_TURNS)
        assert mine[0]["text"].startswith(CLI_MARKER)
        assert sum(m["text"].startswith(CLI_MARKER) for m in messages) == 1
        assert all(m["channel"] == "web" for m in mine)
        # the chatter is older: the route seeds it first
        assert any("Two plans are waiting" in m["text"] for m in messages[:start])
        # 2. tables and hostile text are stored as written
        by_id = {m["id"]: m["text"] for m in mine}
        small, wide = by_id[s["tables"]["small"]], by_id[s["tables"]["wide"]]
        rows = [r for r in small.splitlines() if r.startswith("|")]
        assert len(rows) == 5 and all(r.count("|") == 4 for r in rows)  # 3x3
        wrows = [r for r in wide.splitlines() if r.startswith("|")]
        assert all(r.count("|") == 9 for r in wrows)  # 8 columns
        assert any(len(cell.strip()) > 60 and " " not in cell.strip()
                   for cell in wrows[2].split("|"))  # fmt: skip
        assert "<img src=x onerror=alert(1)>" in wide
        assert any(m["text"].endswith(look_server.HOSTILE) for m in mine)
        assert any(look_server.CLI_LONG_WORD in m["text"] for m in mine)
        dirs = [m["direction"] for m in mine]
        twice = [i for i in range(1, len(dirs)) if dirs[i] == dirs[i - 1]]
        assert [dirs[i] for i in twice] == ["user_to_orch"]  # one pair, the user's
        last = mine[-1]["text"]
        assert last != last.strip() and last.strip().startswith("**")
        w.record(
            "turns",
            turns=[[m["direction"], m["text"]] for m in mine],
            tables={"small": rows, "wide": wrows},
            marker_first=mine[0]["text"].startswith(CLI_MARKER),
            user_twice_at=twice,
        )
        write_world_artifact(w, ARTIFACT, "turns")
    finally:
        w.stop()


def test_crew_and_decisions(tmp_path, monkeypatch):
    w, s = world(tmp_path, monkeypatch)
    try:
        overview = get(w, "/api/overview")
        runs = {r["task_id"]: r for r in overview["runs"]}
        queued = {t["id"]: t for t in overview["queue"]}
        titles = {t["id"]: t["title"] for t in get(w, "/api/tasks")}
        crew = {}
        for who in WHOS:
            c = s["crew"][who]
            # 3. one of each, tagged with its project
            assert who in titles[c["running"]] and who in titles[c["needs_you"]]
            assert who in titles[c["idle"]]
            running, waiting = runs[c["running"]], runs[c["needs_you"]]
            assert running["status"] == "running"
            assert running["pending_question_id"] is None
            assert running["latest"] is not None  # a recent step
            assert waiting["status"] == "waiting" and waiting["pending_question_id"]
            assert c["idle"] in queued and c["idle"] not in runs
            crew[who] = {
                "running": [titles[c["running"]], running["status"],
                            running["latest"]["kind"]],
                "needs_you": [titles[c["needs_you"]], waiting["status"]],
                "idle": [titles[c["idle"]], queued[c["idle"]]["status"]],
            }  # fmt: skip
        # 4. three open decisions, one of each kind
        pending = {q["id"]: q for q in get(w, "/api/inbox")["questions"]}
        d = s["decisions"]
        plan, permission, text = (pending[d[k]] for k in ("plan", "permission", "text"))
        assert plan["kind"] == "approval" and plan["body"]["gate"] == "plan"
        assert plan["task_title"] == CLI_HOSTILE_TITLE  # stays text
        assert permission["kind"] == "permission" and permission["run_id"]
        assert text["kind"] == "routine" and text["body"]["question"]
        assert all(q["status"] == "pending" for q in (plan, permission, text))
        # 6. no title used twice
        everything = list(titles.values())
        assert len(everything) == len(set(everything)), everything
        decided = {
            "plan": [plan["kind"], plan["task_title"]],
            "permission": [permission["kind"], permission["body"]["tool"],
                           permission["body"]["input"]],
            "text": [text["kind"], text["body"]["question"]],
        }  # fmt: skip
        w.record("crew_and_decisions", crew=crew, decisions=decided)
        write_world_artifact(w, ARTIFACT, "crew")
    finally:
        w.stop()


def test_timed_history(tmp_path, monkeypatch):
    w, s = world(tmp_path, monkeypatch)
    try:
        times = {}
        # 5. the finished deliveries' fixed step times, from AT
        for wf in s["eta"]["done"]:
            d = get(w, f"/api/workflows/{wf}")
            assert d["open_step"] is None, d["open_step"]
            steps = {st["kind"]: st for st in d["steps"]}
            assert all(st["state"] == "succeeded" for st in d["steps"])
            took = {k: minutes(steps[k]["started_at"], steps[k]["finished_at"])
                    for k in ("plan", "build", "review")}  # fmt: skip
            assert took == {"plan": 6, "build": 18, "review": 9}, took
            assert all(st["started_at"] >= AT for st in d["steps"])
            times[wf] = [[st["kind"], st["state"], st["started_at"], st["finished_at"]]
                         for st in d["steps"]]  # fmt: skip
        # the live one: the plan done, the build running since a fixed time
        live = get(w, f"/api/workflows/{s['eta']['live']}")
        steps = {st["kind"]: st for st in live["steps"]}
        assert minutes(steps["plan"]["started_at"], steps["plan"]["finished_at"]) == 6
        assert live["open_step"]["kind"] == "build"
        assert steps["build"]["state"] == "running"
        assert steps["build"]["finished_at"] is None and steps["build"]["started_at"]
        times[s["eta"]["live"]] = [
            [st["kind"], st["state"], st["started_at"], st["finished_at"]]
            for st in live["steps"]
        ]
        w.record("history", steps=times, live_status=live["status"])
        write_world_artifact(w, ARTIFACT, "history")
    finally:
        w.stop()


# CLI Chat Task 4
def test_rows(tmp_path, monkeypatch):
    w, s = world(tmp_path, monkeypatch)
    try:
        r = w.call(seed_cli_rows, w.core)
        messages = get(w, "/api/conversation?limit=200")["messages"]
        ids = [m["id"] for m in messages]
        # 7. the rows come last, right after the CLI turns, in order
        assert ids[-4:] == [r[k] for k in ("phone", "lead", "prose", "notice")]
        assert ids[-5] == s["turns"][-1]
        rows = messages[-4:]
        assert [(m["direction"], m["channel"], m["text"]) for m in rows] == [
            ("user_to_orch", "telegram", CLI_ROWS_PHONE),
            ("orch_to_user", "web", CLI_ROWS_LEAD),
            ("orch_to_user", "web", CLI_ROWS_PROSE),
            ("orch_to_user", "web", CLI_ROWS_NOTICE),
        ]
        # 9. the notice is a notice; the others are plain messages
        assert [m.get("kind") for m in rows] == [None, None, None, "notice"]
        # 8. the lead and the prose group (buildRows' 5-minute window)
        lead, prose = (datetime.fromisoformat(m["created_at"]) for m in rows[1:3])
        assert timedelta(0) <= prose - lead <= timedelta(minutes=5)
        assert len(CLI_ROWS_PROSE) > 600 and "\n" not in CLI_ROWS_PROSE
        w.record(
            "rows",
            ids=dict(r),
            rows=[
                [m["direction"], m["channel"], m.get("kind"), m["text"]] for m in rows
            ],
        )
        write_world_artifact(w, ARTIFACT, "rows")
    finally:
        w.stop()


# end CLI Chat Task 4
