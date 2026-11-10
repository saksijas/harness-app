"""034 Task 7, the E2E world (spec 2026-11-03-034 Tests): the gate
checklist and the interrupt counter on the real daemon.

The P2 world with the Telegram fake: manual tasks run on the Claude fake
and ask decision questions through the real RunManager listener path, so
each reaches Telegram through the attention gate. Six checks are recorded
as passes first; then two results are recorded, one through the API and one
through Telegram `/gate`, and the gate goes from 6/8 to passed.

Failure modes, written before the code (AGENTS.md):
1. the gate passes before every check's newest result is a pass, or not
   after it;
2. a question and its Telegram item count twice, a quiet notice counts, or
   the count of today differs from the questions asked plus the notice
   that interrupts;
3. a Telegram record is not the operator's, or is not on the page.
"""

from switchboard import attention_store
from switchboard.attention import Event
from switchboard.core import gate
from tests.e2e.m4_harness import write_world_artifact
from tests.e2e.test_attention_telegram import ask, manual_task, pump, world
from tests.telegram_fakes import CHAT

ARTIFACT = "gate"
PR = "https://github.com/octo/app/pull/34"


def test_gate_world(tmp_path, monkeypatch):
    w = world(tmp_path, monkeypatch)
    try:
        # the agents ask two questions (two run slots); Telegram gets each
        # through the gate
        for n in range(2):
            _, run = manual_task(w, f"Task {n}")
            ask(w, run, f"Question {n}?")
        pump(w)

        # a Core notice that interrupts, and a quiet one (Unread) that does not
        def notices() -> None:
            for kind, key in (
                ("core.notice", "notice:1"),
                ("run.turn_finished", "q:1"),
            ):
                task = w.core.create_task(f"Notice {key}", "app")
                attention_store.gate(w.core, Event(kind, key, task.id, w.core.clock()))

        w.call(notices)
        got = w.api("GET", "/api/gate").json()
        assert got["interrupts"]["today"] == 3, got["interrupts"]
        assert got["interrupts"]["days"][-1]["count"] == 3
        w.record(
            "1 interrupts today: two questions and one notice",
            today=got["interrupts"]["today"],
            target=got["interrupts"]["target"],
            telegram_items=w.call(
                lambda: w.core.conn.execute(
                    "SELECT COUNT(*) FROM attention_items WHERE decision = 'interrupt'"
                ).fetchone()[0]
            ),
        )

        for check in ("G1", "G2", "G3", "G4", "G5", "G6"):
            w.call(
                gate.record, w.core, check, "pass",
                evidence_url=PR, by="operator", via="web",
            )  # fmt: skip
        got = w.api("GET", "/api/gate").json()
        assert (got["passed"], got["total"], got["passes"]) == (6, 8, False)
        w.record("2 six of eight", gate=f"{got['passed']}/{got['total']}")

        r = w.api(
            "POST",
            "/api/gate/L1-030/results",
            json={"result": "pass", "note": "seen mid-turn", "evidence_url": PR},
        )
        assert r.status_code == 201, r.text
        assert w.api("GET", "/api/gate").json()["passes"] is False
        msg = {"message_id": 900, "chat": {"id": CHAT, "type": "private"},
               "from": {"id": CHAT},
               "text": f"/gate L3-030 pass {PR} 2 h build, no compact"}  # fmt: skip
        before = len(pump(w))
        w.call(w.app.state.telegram.handle_update, {"update_id": 900, "message": msg})
        reply = pump(w)[before:]
        assert reply and reply[-1]["text"].startswith("Recorded L3-030: pass")
        got = w.api("GET", "/api/gate").json()
        assert (got["passed"], got["total"], got["passes"]) == (8, 8, True)
        l3 = next(c for c in got["checks"] if c["id"] == "L3-030")
        assert (l3["latest"]["by"], l3["latest"]["via"]) == ("operator", "telegram")
        assert l3["latest"]["note"] == "2 h build, no compact"
        # recording is never an interrupt
        assert w.api("GET", "/api/gate").json()["interrupts"]["today"] == 3
        w.record(
            "3 two results recorded: the gate passes",
            gate=f"{got['passed']}/{got['total']}",
            passes=got["passes"],
            vias=[c["latest"]["via"] for c in got["checks"][-2:]],
        )
        write_world_artifact(w, ARTIFACT, "gate_pass")
    finally:
        w.stop()
