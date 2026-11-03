"""051 Task 3: orchestrator chat sessions, end to end (spec 2026-11-03-051
§11 worlds 1-7). The real daemon and orchestrator, the scripted brain (each
fresh open gets a new session id; a refused id fails at open), the fake
Telegram. One artifact, `chat_sessions`.

Failure modes, written before the code (AGENTS.md):
1. after the migration the old chat is not in `cs_legacy`, not current, or
   its stored runtime id is lost (the next message starts a new
   conversation);
2. New session resumes the old Claude session (the chat is not clean), or
   the old session loses its id; two clicks in a row break something;
3. sending in a past session does not make it current, or the brain does
   not resume that session's stored id;
4. a refused resume breaks the wake, or the fresh session lacks the thread,
   or the thread does not say it went on in a new session;
5. a Telegram message after a web switch lands in the old session; `/new`
   on Telegram does nothing;
6. a non-user wake files its chat line in a session other than the current
   one, or in more than one;
7. the current session can be archived; unknown ids read as empty; empty or
   over-long titles are stored.
"""

import itertools

from switchboard.core import chat_sessions as cs
from switchboard.orchestrator.agent import (
    CONTINUED_LINE,
    NEW_SESSION_NOTE,
    TELEGRAM_LINE,
    WakeEvent,
)
from tests.e2e.m4_harness import World
from tests.telegram_fakes import CHAT

ARTIFACT = "chat_sessions"


def wire(w: World) -> None:
    """The brain hands out `orch-<n>` per fresh open, records every open, and
    refuses the ids in `refuse`; a run_idle wake writes one chat line."""
    b = w.brain
    assert b is not None
    b.opens, b.refuse = [], set()
    n = itertools.count(1)
    ask = b.ask

    async def open_(sid):
        b.opens.append(sid)
        if sid in b.refuse:
            raise RuntimeError(f"No conversation found with session ID: {sid}")
        b.session_id = sid or f"orch-{next(n)}"

    async def ask_(prompt):
        if prompt.startswith("[run_idle]"):
            await b.call("reply_to_user", {"text": "a run finished its turn"})
        return await ask(prompt)

    b.open, b.ask = open_, ask_


def sessions(w: World) -> list[dict]:
    r = w.api("GET", "/api/chat/sessions")
    assert r.status_code == 200, r.text
    return r.json()


def thread(w: World, sid: str | None = None) -> list[dict]:
    q = f"?session={sid}" if sid else ""
    r = w.api("GET", f"/api/conversation{q}")
    assert r.status_code == 200, r.text
    return r.json()["messages"]


def texts(w: World, sid: str | None = None) -> list[str]:
    return [m["text"] for m in thread(w, sid)]


def runtime(w: World, sid: str) -> str | None:
    return w.call(lambda: cs.get(w.core, sid).runtime_session_id)


def send(w: World, text: str, session: str | None = None) -> None:
    before = len(w.brain_prompts)
    body: dict = {"text": text}
    if session is not None:
        body["session"] = session
    r = w.api("POST", "/api/chat", json=body)
    assert r.status_code == 202, r.text
    w.wait(lambda: len(w.brain_prompts) > before, "the orchestrator's wake")
    w.wait(lambda: w.call(lambda: w.core.get_kv("orchestrator.session_id")), "an id")


def telegram_text(w: World, text: str) -> None:
    w.telegram.updates.append(
        [
            {
                "update_id": 8000 + len(w.telegram.sent),
                "message": {
                    "message_id": 600 + len(w.telegram.sent),
                    "chat": {"id": CHAT, "type": "private"},
                    "from": {"id": CHAT},
                    "text": text,
                },
            }
        ]
    )


def current(w: World) -> dict:
    [row] = [r for r in sessions(w) if r["current"]]
    return row


def shown(rows: list[dict]) -> list[list]:
    """The sidebar as the artifact keeps it (ids are random)."""
    return [[r["title"], r["messages"], r["current"]] for r in rows]


def test_chat_sessions(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        wire(w)
        b = w.brain
        # 1. migration: the existing chat is cs_legacy, current, id kept
        send(w, "hello before sessions")
        rows = sessions(w)
        assert [r["id"] for r in rows] == [cs.LEGACY_ID] and rows[0]["current"]
        assert rows[0]["title"] == "Before sessions"
        assert runtime(w, cs.LEGACY_ID) == "orch-1"
        assert texts(w) == texts(w, cs.LEGACY_ID) == ["hello before sessions"]
        w.record("1 legacy", sessions=shown(rows), opens=list(b.opens))

        # 2. New session: clean thread, the next wake is fresh with the note,
        # the old session keeps its id; a second click is just one more
        r = w.api("POST", "/api/chat/sessions")
        assert r.status_code == 201, r.text
        first = r.json()
        r = w.api("POST", "/api/chat/sessions")
        assert r.status_code == 201, r.text
        new = r.json()
        assert new["current"] and new["title"] == "" and new["messages"] == 0
        assert texts(w) == []
        send(w, "plan the release")
        assert b.opens[-1] is None
        assert w.brain_prompts[-1].startswith(NEW_SESSION_NOTE)
        assert runtime(w, new["id"]) == "orch-2"
        assert runtime(w, cs.LEGACY_ID) == "orch-1"
        assert runtime(w, first["id"]) is None
        rows = sessions(w)
        assert rows[0]["id"] == new["id"] and rows[0]["title"] == "plan the release"
        w.record("2 new session", sessions=shown(rows), opens=list(b.opens))

        # 3. send in a past session: it becomes current and resumes its id
        send(w, "back to the old one", session=cs.LEGACY_ID)
        assert b.opens[-1] == "orch-1"
        assert current(w)["id"] == cs.LEGACY_ID
        legacy = texts(w, cs.LEGACY_ID)
        assert legacy[-2:] == [TELEGRAM_LINE, "back to the old one"]
        assert "back to the old one" not in texts(w, new["id"])
        w.record("3 continue a past session", thread=legacy, opens=list(b.opens))

        # 4. resume refused: one fresh session, the 40-message seed, one line
        b.refuse.add("orch-2")
        send(w, "and the release again", session=new["id"])
        assert b.opens[-2:] == ["orch-2", None]
        prompt = w.brain_prompts[-1]
        assert "<<<DATA chat_thread:" in prompt and "plan the release" in prompt
        assert runtime(w, new["id"]) == "orch-3"
        lines = texts(w, new["id"])
        assert lines.count(CONTINUED_LINE) == 1
        w.record("4 resume refused", thread=lines, opens=list(b.opens))

        # 5. Telegram follows the web switch; /new on Telegram works too
        w.api("POST", f"/api/chat/sessions/{cs.LEGACY_ID}/current")
        before = len(w.brain_prompts)
        telegram_text(w, "from my phone")
        w.wait(lambda: len(w.brain_prompts) > before, "the Telegram wake")
        assert texts(w, cs.LEGACY_ID)[-1] == "from my phone"
        assert "from my phone" not in texts(w, new["id"])
        count = len(sessions(w))
        telegram_text(w, "/new")
        w.wait(lambda: len(sessions(w)) == count + 1, "the Telegram /new")
        assert current(w)["messages"] == 0 and current(w)["title"] == ""
        w.wait(
            lambda: any("New session started" in s["text"] for s in w.telegram.sent),
            "the /new reply",
        )
        w.record("5 telegram", sessions=shown(sessions(w)))

        # 6. a non-user wake's chat line lands in the current session only
        cur = current(w)["id"]
        w.call(w.app.state.orchestrator.submit, WakeEvent("run_idle", "Run r_1 idle"))
        w.wait(lambda: "a run finished its turn" in texts(w, cur), "the wake's line")
        everywhere = [
            s["id"]
            for s in w.api("GET", "/api/chat/sessions").json()
            if "a run finished its turn" in texts(w, s["id"])
        ]
        assert everywhere == [cur]
        w.record("6 a wake's line", where=len(everywhere))

        # 7. archive the current: 409; unknown: 404; bad titles: 422
        r = w.api("PATCH", f"/api/chat/sessions/{cur}", json={"archived": True})
        assert r.status_code == 409 and "start a new session first" in r.text
        r = w.api("PATCH", f"/api/chat/sessions/{first['id']}", json={"archived": True})
        assert r.status_code == 200 and r.json()["archived_at"]
        assert first["id"] not in [s["id"] for s in sessions(w)]
        arch = w.api("GET", "/api/chat/sessions?archived=true").json()
        assert [s["id"] for s in arch] == [first["id"]]
        r = w.api("PATCH", f"/api/chat/sessions/{new['id']}", json={"title": "Rel"})
        assert r.status_code == 200 and r.json()["title_set"]
        for bad in ("  ", "x" * 200):
            r = w.api("PATCH", f"/api/chat/sessions/{new['id']}", json={"title": bad})
            assert r.status_code == 422, r.text
        assert w.api("GET", "/api/conversation?session=cs_nope").status_code == 404
        assert w.api("POST", "/api/chat/sessions/cs_nope/current").status_code == 404
        r = w.api("PATCH", "/api/chat/sessions/cs_nope", json={"title": "x"})
        assert r.status_code == 404
        r = w.api("POST", "/api/chat", json={"text": "x", "session": "cs_nope"})
        assert r.status_code == 404
        w.record(
            "7 archive and errors",
            sessions=shown(sessions(w)),
            archived=shown(arch),
        )
        w.write_artifact(ARTIFACT)
    finally:
        w.stop()
