"""The orchestrator follows a ready Claude account (orchestrator failover).

`orchestrator_account` (the first Claude account here, claude-a) is used while
it is usable and not cooling down; otherwise another ready Claude account, the
way a run's is chosen; the preferred one again as soon as it is ready. The real
daemon and orchestrator, the scripted brain, real session copies between the
accounts' config dirs.

Ways it could fail (written before the code):
- the preferred account is cooling and the orchestrator still wakes on it, or
  stops working although another account is ready;
- a duplicate-login (flagged) or Codex account is picked;
- every account is cooling and the user hears nothing, hears it on every
  message, or the daemon retries in a loop (the brain is asked anyway);
- messages sent during that outage are lost, or handled out of order;
- the preferred account is back and the orchestrator stays on the other one;
- the session does not follow (a new conversation on the other account) or a
  copy that cannot be made breaks the wake instead of starting fresh with a note;
- a switch is journaled twice, or not at all, or the daemon restarting in the
  middle of a switch (copy done, nothing recorded) copies again destructively,
  or forgets which account it uses;
- Settings and the API do not say which account the orchestrator uses now;
- limit failover: the account the orchestrator is on hits its limit during a
  turn (nothing had marked it cooling) and the wake is retried on it until the
  orchestrator is declared unavailable, instead of running again on the next
  ready account; or the limited account is not put in cooldown, or the user's
  message is lost.
"""

import asyncio
import json
from datetime import timedelta

from switchboard.core import account_state as st
from switchboard.orchestrator.account import ACCOUNT_KEY, SESSION_ACCOUNT_KEY
from switchboard.orchestrator.agent import SESSION_KEY
from tests.e2e.m4_harness import World

ARTIFACT = "m4_orchestrator_failover"
SID = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
TRANSCRIPT = '{"type":"user","message":"hello"}\n'


def transcript(w: World, alias: str):
    return w.tmp / "accounts" / alias / "projects" / "orch" / f"{SID}.jsonl"


def used(w: World) -> dict:
    """Where the orchestrator is, as the daemon and its API say."""
    shown = w.api("GET", "/api/accounts").json()["orchestrator_account"]
    return w.call(
        lambda: {
            "using": w.core.get_kv(ACCOUNT_KEY),
            "session_in": w.core.get_kv(SESSION_ACCOUNT_KEY),
            "session": w.core.get_kv(SESSION_KEY),
            "settings": shown,
        }
    )


def switches(w: World) -> list[dict]:
    return w.call(
        lambda: [
            json.loads(r["data_json"])
            for r in w.core.conn.execute(
                "SELECT data_json FROM events"
                " WHERE kind = 'orchestrator.account_switched' ORDER BY id"
            )
        ]
    )


def chat_lines(w: World) -> list[str]:
    return w.call(
        lambda: [
            r["text"]
            for r in w.core.conn.execute(
                "SELECT text FROM messages WHERE direction = 'orch_to_user'"
                " ORDER BY rowid"
            )
            if "using" in r["text"] or "No Claude account" in r["text"]
        ]
    )


def cool(w: World, alias: str, hours: float) -> None:
    w.call(
        st.set_typed_cooldown,
        w.core,
        alias,
        w.clock() + timedelta(hours=hours),
        "session",
        "session limit",
    )


def uncool(w: World, alias: str) -> None:
    w.call(
        st.set_typed_cooldown,
        w.core,
        alias,
        w.clock() - timedelta(hours=1),
        "session",
        "over",
    )


def send(w: World, text: str) -> None:
    r = w.api("POST", "/api/chat", json={"text": text})
    assert r.status_code == 202, r.text


def test_orchestrator_failover(tmp_path, monkeypatch):
    w = World(
        tmp_path,
        monkeypatch,
        accounts=("claude-a", "claude-b", "claude-c", "codex-a"),
    )
    w.start()
    try:
        assert w.brain is not None
        w.brain.session_id = SID
        transcript(w, "claude-a").parent.mkdir(parents=True)
        transcript(w, "claude-a").write_text(TRANSCRIPT)

        # 1. the configured account is ready: it is used, nothing is journaled
        w.chat("hello")
        w.record("1 claude-a ready", accounts=w.brain_accounts, **used(w))
        assert w.brain_accounts == ["claude-a"] and switches(w) == []

        # 2. claude-a hits its limit; claude-b is a duplicate login; Codex is
        # never chosen: claude-c takes the wake and the session follows
        cool(w, "claude-a", 2.5)
        w.call(st.record_health, w.core, "claude-b", "duplicate", "same login as a")
        w.chat("second")
        assert w.brain_accounts[-1] == "claude-c"
        assert transcript(w, "claude-c").read_text() == TRANSCRIPT
        assert not transcript(w, "claude-b").exists()
        w.record(
            "2 claude-a at its limit: claude-c, session copied",
            accounts=w.brain_accounts,
            switches=switches(w),
            chat=chat_lines(w),
            copied=transcript(w, "claude-c").read_text() == TRANSCRIPT,
            **used(w),
        )

        # 3. the daemon restarts: it still knows where it is, journals nothing
        # new and resumes the same session
        w.restart()
        assert w.brain is not None
        w.brain.session_id = SID
        w.chat("after restart")
        assert w.brain_accounts[-1] == "claude-c" and len(switches(w)) == 1
        w.record("3 restart: claude-c, one switch", **used(w), n=len(switches(w)))

        # 4. every Claude account is cooling: one message saying when, the
        # brain is not asked, messages are kept
        cool(w, "claude-c", 4)
        asked = len(w.brain_prompts)
        send(w, "first while down")
        w.wait(lambda: len(chat_lines(w)) == 2, "the outage message")
        send(w, "second while down")
        w.settle()
        assert len(w.brain_prompts) == asked
        w.record(
            "4 all cooling: told once, nothing asked",
            chat=chat_lines(w)[1:],
            asked=len(w.brain_prompts) - asked,
        )

        # 5. claude-a is back: the next wake returns to it, the kept messages
        # are handled in order first, and the session is copied back
        w.clock.advance(timedelta(hours=2, minutes=40))
        send(w, "third")
        w.wait(lambda: len(w.brain_prompts) >= asked + 3, "the kept messages")
        order = [
            p.split("The user wrote:\n")[1].split("\n")[0]
            for p in w.brain_prompts[asked:]
        ]
        assert order == ["first while down", "second while down", "third"]
        w.record(
            "5 claude-a back: kept messages in order on claude-a",
            handled=order,
            accounts=w.brain_accounts[asked:],
            switches=switches(w)[1:],
            chat=chat_lines(w)[2:],
            **used(w),
        )

        # 6. a restart in the middle of a switch: the copy to claude-c already
        # exists (step 2), nothing was recorded; the same switch is recorded
        # exactly once and the copy is not redone destructively
        uncool(w, "claude-c")
        cool(w, "claude-a", 3)
        w.restart()
        assert w.brain is not None
        w.brain.session_id = SID
        w.chat("mid switch")
        assert w.brain_accounts[-1] == "claude-c"
        w.record(
            "6 restart mid-switch: claude-c again, one new switch",
            switches=switches(w)[2:],
            copied=transcript(w, "claude-c").read_text() == TRANSCRIPT,
            **used(w),
        )

        # 7. a session that cannot be copied (claude-b holds a different one)
        # starts fresh on that account, with a note, instead of failing
        w.call(st.record_health, w.core, "claude-b", "ok", "")
        cool(w, "claude-c", 3)
        transcript(w, "claude-b").parent.mkdir(parents=True)
        transcript(w, "claude-b").write_text("other\n")
        w.chat("conflict")
        assert w.brain_accounts[-1] == "claude-b"
        assert "could not move" in w.brain_prompts[-1]
        assert transcript(w, "claude-b").read_text() == "other\n"
        w.record(
            "7 copy impossible: fresh session on claude-b, with a note",
            switch=switches(w)[-1],
            chat=chat_lines(w)[-1],
            note="could not move" in w.brain_prompts[-1],
            **used(w),
        )
        # 8. limit failover: claude-b (in use, nothing marks it cooling) ends
        # a turn on its usage limit; it cools down and the same wake runs
        # again on claude-c, the message handled once
        uncool(w, "claude-c")
        w.brain_script["limited"] = {"claude-b": "You've hit your session limit"}
        before = len(w.brain_prompts)
        w.chat("over the limit")
        w.wait(lambda: len(w.brain_prompts) >= before + 2, "the retry on claude-c")
        w.settle()
        w.brain_script.pop("limited")
        cooled = w.call(lambda: st.get_state(w.core, "claude-b"))
        assert w.brain_accounts[before:] == ["claude-b", "claude-c"]
        assert cooled.cooldown_kind == "session"
        w.record(
            "8 limit mid-turn: claude-b cools, the wake runs on claude-c",
            accounts=w.brain_accounts[before:],
            cooldown=[cooled.cooldown_kind, cooled.cooldown_reason],
            switch=switches(w)[-1],
            chat=chat_lines(w)[-1],
            **used(w),
        )
        w.record("9 done", total_switches=len(switches(w)))
        w.write_artifact(ARTIFACT)
    finally:
        w.stop()


# 013 Task 4: the orchestrator wakes itself at the reset
RESET_ARTIFACT = "m4_orchestrator_reset_wake"


def test_kept_compose_wake_runs_at_the_reset(tmp_path, monkeypatch):
    """A composed task's wake whose turn ends on the only account's limit is
    kept, and a timer armed for the account's reset re-submits it: the wake
    runs then with no other event (it waited for an operator message).

    Ways it could fail: no timer is armed (the wake waits for the next event);
    the timer is armed for a wrong time (none, or not the cooldown's end); the
    operator hears nothing or is told no account will come back; the wake is
    dropped instead of kept, or runs twice."""
    from switchboard.orchestrator.agent import WakeEvent

    w = World(tmp_path, monkeypatch, accounts=("claude-a",))
    w.start()
    try:
        orch = w.app.state.orchestrator
        w.brain_script["limited"] = {"claude-a": "You've hit your session limit"}
        event = WakeEvent(
            "task_event", "task t_000000000000: agent wake", reason="agent_failed"
        )
        w.call(orch.submit, event)
        w.wait(lambda: len(w.brain_prompts) == 1, "the limited turn")
        w.wait(lambda: len(chat_lines(w)) == 1, "the outage message")
        w.settle()
        w.brain_script.pop("limited")
        cooled = w.call(lambda: st.get_state(w.core, "claude-a"))
        delay = w.call(
            lambda: (
                None
                if orch._timer is None
                else round(orch._timer.when() - asyncio.get_running_loop().time())
            )
        )
        assert cooled.cooldown_kind == "session"
        assert delay == 3601  # the 1 h session fallback, plus a second
        w.record(
            "1 limited on the only account: kept, a timer at the reset",
            accounts=w.brain_accounts,
            cooldown=[cooled.cooldown_kind, cooled.cooldown_until],
            timer_seconds=delay,
            chat=chat_lines(w),
            kept=[e.text for e in orch._kept],
        )

        # 2. the clock and the loop pass the cooldown: the timer fires and
        # the kept wake runs on claude-a, with no other event submitted
        w.clock.advance(timedelta(hours=1, minutes=1))

        def fire() -> None:
            handle = orch._timer
            callback = handle._callback  # what the loop runs at the reset
            handle.cancel()
            callback()

        w.call(fire)
        w.wait(lambda: len(w.brain_prompts) == 2, "the kept wake at the reset")
        w.settle()
        assert w.brain_accounts == ["claude-a", "claude-a"]
        assert "agent wake" in w.brain_prompts[1] and orch._kept == []
        w.record(
            "2 at the reset: the kept wake runs once on claude-a",
            accounts=w.brain_accounts,
            ran="agent wake" in w.brain_prompts[1],
            kept=len(orch._kept),
            timer=orch._timer is not None,
        )
        w.write_artifact(RESET_ARTIFACT)
    finally:
        w.stop()


# end 013 Task 4
