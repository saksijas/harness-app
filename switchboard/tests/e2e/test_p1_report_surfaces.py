"""P1 Task 10: the work report and digest on Telegram, CLI and the API
(roadmap 001b).

Ways it can fail, written before the code:
1. the "PR opened" notice names the raw task title (a Linear issue's title is
   untrusted) or has no one-line summary of what shipped;
2. `/report <task>` and `switchboard report <task>` show different facts, a
   report runs past 12 lines, or the API disagrees with them;
3. the digest goes out at 7 h of silence, does not go out at 9 h, comes after
   the reply instead of before it, or comes with every command (twice with
   `/digest`);
4. the digest lists a blocked item last or without the question to answer, or
   runs past 20 lines;
5. the Markdown digest changes between two runs over the same rows;
6. building any of these writes a task, step or workflow row.

031 Task 14: 1 (Deliver's publish step built the "PR opened" notice with the
report's summary, and a failing report fell back to the plain one) went with
Deliver; a delivered task here is a delivery's history rows.
"""

from datetime import timedelta

from tests.e2e.m4_harness import BASE_URL, T0, write_world_artifact
from tests.e2e.m4s_security_harness import run_cli
from tests.e2e.rp_harness import RPWorld
from tests.telegram_fakes import CHAT

NAME = "p1_report_surfaces"


def tell(w: RPWorld, text: str, replies: int = 1) -> list[str]:
    """The operator writes `text`; the `replies` messages Switchboard sends
    back, in order."""
    before = len(w.telegram.sent)
    w.telegram.updates.append(
        [
            {
                "update_id": 9000 + before,
                "message": {
                    "message_id": 700 + before,
                    "chat": {"id": CHAT, "type": "private"},
                    "from": {"id": CHAT},
                    "text": text,
                },
            }
        ]
    )
    w.wait(lambda: len(w.telegram.sent) >= before + replies, f"the reply to {text}")
    return [m["text"] for m in w.telegram.sent[before : before + replies]]


def cli(w: RPWorld, *argv: str) -> str:
    code, out, err = run_cli(*argv, "--config", str(w.cfg))
    assert code == 0, err
    return out.rstrip("\n")


def notices(w: RPWorld) -> list[str]:
    return [m["text"] for m in w.telegram.sent if m["text"].startswith("PR opened")]


def test_report_command(tmp_path, monkeypatch):
    w = RPWorld(tmp_path, monkeypatch)
    w.start()
    try:
        tid = w.deliver_one("Queue answers 409")
        pr = "https://github.com/octo/app/pull/1"  # its receipt (history rows)
        tg = tell(w, f"/report {tid}")[0]
        out = cli(w, "report", tid)
        api = w.api("GET", f"/api/tasks/{tid}/report").json()
        unknown = tell(w, "/report t_nope")[0]
        usage = tell(w, "/report")[0]
        w.record("report", telegram=tg, cli=out, api=api)
    finally:
        w.stop()
    assert tg == out
    assert len(tg.splitlines()) <= 12
    assert tg.splitlines()[0] == "Queue answers 409"
    assert f"PR open: {pr}" in tg
    assert api["pr_url"] == pr and api["title"] == "Queue answers 409"
    assert f"Checks: {api['checks_passed']} passed" in tg
    assert unknown == "No task t_nope."
    assert usage == "Use /report <task id>."
    write_world_artifact(w, NAME, "report")


def test_digest_after_silence(tmp_path, monkeypatch):
    w = RPWorld(tmp_path, monkeypatch)
    w.start()
    try:
        tell(w, "/status")  # the operator is here: the silence starts now
        w.deliver_one("First while away")
        w.clock.advance(timedelta(hours=7))
        seven = tell(w, "/status")
        assert not [m for m in w.telegram.sent if m["text"].startswith("Digest")]
        w.wf_id = None
        w.deliver_one("Second while away")
        w.clock.advance(timedelta(hours=9))
        nine = tell(w, "/status", replies=2)
        w.record("silence", seven=seven, nine=nine)
        again = tell(w, "/status")  # right after: no second digest
        sent = len(w.telegram.sent)
        on_demand = tell(w, "/digest")[0]
        assert len(w.telegram.sent) == sent + 1  # /digest once, never twice
    finally:
        w.stop()
    assert not seven[0].startswith("Digest")
    assert nine[0].startswith("Digest ")
    assert "Delivered: Second while away" in nine[0]
    assert "First while away" not in nine[0]  # before the last message
    # P2 final: the watch lines follow the fallback; the rest is the same
    # normal reply (a delivery between the two adds a watch line).
    def without_watches(text: str) -> list[str]:
        return [x for x in text.splitlines() if not x.startswith("PR ")]

    assert without_watches(nine[1]) == without_watches(seven[0])  # normal reply
    # end P2 final
    assert not again[0].startswith("Digest")
    assert on_demand.startswith("Digest ")
    assert len(nine[0].splitlines()) <= 20
    write_world_artifact(w, NAME, "silence")


def test_digest_markdown(tmp_path, monkeypatch):
    """031 Task 14: the blocked task is a composed task waiting on the
    operator's answer (a delivery's plan gate before)."""
    from switchboard.compose import admit
    from switchboard.compose import questions as compose_questions

    w = RPWorld(tmp_path, monkeypatch)
    w.edit_settings(compose={"enabled": True})
    w.start()
    try:
        w.deliver_one("Shipped one")

        def blocked() -> None:
            got = admit.admit_composed(
                w.core, w.config, title="Needs a nod", repo="app", goal="g",
                started_by="operator", origin="dashboard",
            )  # fmt: skip
            assert got.error is None, got.error
            with w.core.tx():
                compose_questions.raise_ask_tx(
                    w.core, got.task.id, question="Which name?", options=["a", "b"]
                )

        w.call(blocked)
        until = w.clock.now + timedelta(minutes=5)
        w.clock.advance(timedelta(minutes=5))
        args = ("digest", "--since", T0.isoformat(), "--until", until.isoformat())
        md = cli(w, *args, "--format", "md")
        again = cli(w, *args, "--format", "md")
        text = cli(w, *args)
        api = w.api("GET", f"/api/digest?since={T0.isoformat().replace('+', '%2B')}")
        assert api.status_code == 200, api.text
        w.record("markdown", md=md.splitlines(), text=text.splitlines())
    finally:
        w.stop()
    assert md == again
    lines = md.splitlines()
    assert lines[0].startswith("# Switchboard digest, 2026-10-05 09:00 to ")
    assert lines.index("## Blocked (1)") < lines.index("## Delivered (1)")
    assert any("Needs a nod" in x for x in lines)
    assert text.splitlines()[1].startswith("Blocked: Needs a nod")  # first
    assert f"({BASE_URL}/questions/" in text
    assert len(text.splitlines()) <= 20
    body = api.json()
    assert [r["title"] for r in body["blocked"]] == ["Needs a nod"]
    assert [r["title"] for r in body["delivered"]] == ["Shipped one"]
    write_world_artifact(w, NAME, "markdown")


