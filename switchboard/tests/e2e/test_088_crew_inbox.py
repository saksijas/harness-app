"""088 T11: the Crew desk end to end (see crew_inbox_harness for the ways the
world could lie). Four worlds, one artifact (artifacts/crew_inbox.e2e.json).

The ways the desk can fail, written before the code:
1. the badge or groups count another person's asks, or a skipped one;
2. Apply default or a typed answer writes the wrong actor (the name must be
   Slack's, through whoami, never config), writes twice, or skips the Slack
   line;
3. a bulk with a T2 id rules anything;
4. Slack fails and Retry Slack writes a second Linear comment, or does not
   post the line;
5. a failed read hides the last good snapshot, or says nothing of why;
6. a protocol change sends anything to Linear or Slack;
7. a skip hides an ask after it changed;
8. a Telegram button takes a path of its own, or quiet hours send a card;
9. a verdict is approved at a head the operator did not see;
10. a manual run's env carries LINEAR_API_KEY or SLACK_USER_TOKEN;
11. an alarm (no ask id) reaches Telegram twice, or never.
"""

import os
from datetime import UTC, datetime

from switchboard.web.crew_platform_api import T2_IN_BULK
from tests.e2e import crew_inbox_harness as h
from tests.e2e.crew_inbox_harness import T1, T2, CrewInboxWorld, issues
from tests.e2e.m4_harness import operator_reply, write_world_artifact
from tests.e2e.test_086_telegram import tap
from tests.test_crew_bridge import ask
from tests.test_crew_verdicts import HEAD

ARTIFACT = "crew_inbox"


def shape(inbox: dict) -> dict:
    return {
        "badge": inbox["badge"],
        "groups": CrewInboxWorld.ids(None, inbox),
        "stale_since": bool(inbox["stale_since"]),
        "unread": inbox["unread"],
    }


def test_rulings_through_the_desk(tmp_path, monkeypatch):
    w = CrewInboxWorld(tmp_path, monkeypatch, {"issues": issues(T2, T1)})
    w.start()
    try:
        # 1. the snapshot gives the inbox groups and the badge
        inbox = w.inbox()
        assert list(inbox["groups"]) == ["t2", "past_due", "open", "alarms", "decided"]
        assert w.ids(inbox) == {"t2": ["c-1"], "past_due": ["c-2"]}
        assert inbox["badge"] == 2 and inbox["person"] == "Mustafa" and inbox["mine"]
        t2, t1 = inbox["groups"]["t2"][0], inbox["groups"]["past_due"][0]
        assert t2["actions"] == ["answer", "skip"]
        assert t1["actions"] == ["default", "answer", "skip"]
        w.record(
            "1 the snapshot",
            inbox=shape(inbox),
            actions={"T2": t2["actions"], "T1": t1["actions"]},
        )

        # 2. T1 apply-default: one comment, the default, the name Slack gave
        job = w.rule("c-2", how="default")
        assert job.status == "done" and job.result["reason"] is None, job
        assert len(w.linear()) == 1
        assert (
            w.linear()[0].splitlines()[0]
            == "ruled NEW-1 Q2: snake (Mustafa, in writing)"
        )
        assert len(w.thread()) == 1 and "NEW-1 Q2: snake" in w.thread()[0]
        inbox = w.inbox()
        assert w.ids(inbox) == {"t2": ["c-1"]} and inbox["badge"] == 1
        w.record(
            "2 apply default",
            result=job.result,
            linear=w.linear(),
            thread=w.thread(),
            inbox=shape(inbox),
        )

        # 5. bulk is refused with a T2 id, and nothing is written
        r = w.api(
            "POST", "/api/crew-platform/rule/bulk", json={"ask_ids": ["c-1", "c-2"]}
        )
        before = (len(w.linear()), len(w.thread()))
        assert r.status_code == 422 and r.json()["detail"] == T2_IN_BULK, r.text
        assert (len(w.linear()), len(w.thread())) == before
        assert w.ids(w.inbox())["t2"] == ["c-1"]  # still open
        w.record(
            "5 bulk refused with a T2",
            status=r.status_code,
            detail=r.json()["detail"],
            written=before,
        )

        # 3. a typed T2 answer is written as (Name, in writing); the name is
        # whoami's (Slack user U2), not the configured person
        w.set_scenario({"issues": issues(T2, T1), "user_id": "U2"})
        job = w.rule("c-1", "ship it, behind the flag")
        assert job.status == "done" and job.result["reason"] is None, job
        said = w.linear()[-1].splitlines()[0]
        assert said == "ruled NEW-1 Q1: ship it, behind the flag (Dhaval, in writing)"
        assert "Mustafa" not in said and len(w.linear()) == 2
        inbox = w.inbox()
        assert w.ids(inbox) == {} and inbox["badge"] == 0
        w.record(
            "3 a typed T2 answer",
            result=job.result,
            ruling=said,
            thread=w.thread(),
            inbox=shape(inbox),
        )

        # 8. skip until changed: gone now, back when the question changes
        t3 = ask("c-3", "NEW-2 Q1", "Which region?", ["Mustafa"])
        w.set_scenario({"issues": issues(t3, ident="NEW-2")}, reset=True)
        w.refresh()
        assert w.ids(w.inbox()) == {"t2": ["c-3"]}
        assert (
            w.api("POST", "/api/crew-platform/skip", json={"ask_id": "c-3"}).status_code
            == 204
        )
        w.refresh()
        hidden = w.inbox()
        assert w.ids(hidden) == {} and hidden["badge"] == 0
        changed = ask("c-3", "NEW-2 Q1", "Which region, EU or US?", ["Mustafa"])
        w.set_scenario({"issues": issues(changed, ident="NEW-2")}, reset=True)
        w.refresh()
        back = w.inbox()
        assert w.ids(back) == {"t2": ["c-3"]} and back["badge"] == 1
        w.record("8 skip until changed", hidden=shape(hidden), back=shape(back))
        write_world_artifact(w, ARTIFACT, "rulings")
    finally:
        w.stop()


def test_failed_reads_and_slack(tmp_path, monkeypatch):
    w = CrewInboxWorld(tmp_path, monkeypatch, {"issues": issues(T2, T1)})
    w.start()
    try:
        good = w.inbox()
        assert w.ids(good) == {"t2": ["c-1"], "past_due": ["c-2"]}
        w.record("0 a good read", inbox=shape(good))

        # 7. a stale snapshot after a failed read: the last good one stays, with why
        w.set_scenario({"mode": "linear_error", "issues": issues(T2, T1)})
        job = w.refresh()
        stale = w.inbox()
        assert stale["stale_since"] and stale["as_of"] == good["as_of"]
        assert stale["stale_reason"] == "Linear HTTP 401; nothing listed"
        assert w.ids(stale) == w.ids(good) and stale["badge"] == 2
        w.record(
            "7 a stale snapshot",
            job=job.status,
            inbox=shape(stale),
            stale_reason=stale["stale_reason"],
        )
        w.set_scenario({"issues": issues(T2, T1)})
        w.refresh()
        fresh = w.inbox()
        assert fresh["stale_since"] is None and fresh["stale_reason"] is None

        # 4. a protocol change: a failed snapshot that says so, nothing sent,
        # the last good snapshot still shown
        reads = w.crew_reads()
        w.set_scenario({"missing": ["need_asks"], "issues": issues(T2, T1)})
        w.refresh()
        changed = w.inbox()
        assert changed["stale_reason"].startswith("protocol changed: need_asks")
        assert w.ids(changed) == w.ids(good) and w.crew_reads() == reads
        bad = w.rule("c-1", "yes")
        assert bad.status == "failed" and "protocol changed" in bad.error
        assert w.linear() == [] and w.thread() == []
        w.record(
            "4 a protocol change",
            inbox=shape(changed),
            stale_reason=changed["stale_reason"],
            rule=bad.status,
            rule_error=bad.error,
            reads_after=w.crew_reads() - reads,
            linear=w.linear(),
            thread=w.thread(),
        )
        w.set_scenario({"issues": issues(T2, T1)})
        w.refresh()

        # 6. Slack fails after the comment; Retry Slack posts only the line
        w.set_scenario({"mode": "slack_down", "issues": issues(T2, T1)})
        first = w.rule("c-1", "yes")
        assert len(w.linear()) == 1 and w.thread() == []
        w.record(
            "6a slack fails",
            status=first.status,
            result=first.result,
            error=first.error,
            linear=w.linear(),
            thread=w.thread(),
        )
        w.set_scenario({"issues": issues(T2, T1)})
        retry = w.rule("c-1", "yes")
        assert retry.status == "done" and retry.result["slack"] == "posted"
        assert len(w.linear()) == 1 and len(w.thread()) == 1
        w.record(
            "6b retry slack", result=retry.result, linear=w.linear(), thread=w.thread()
        )
        write_world_artifact(w, ARTIFACT, "failures")
    finally:
        w.stop()


def test_telegram_and_alarms(tmp_path, monkeypatch):
    seat = [ask("c-1", "NEW-1 Q1", "Ship it?", ["Dhaval"])]
    default = ask("c-2", "NEW-1 Q2", "Name it?", ["Dhaval"], tier="T1", default="snake")
    w = CrewInboxWorld(
        tmp_path,
        monkeypatch,
        {"issues": issues(*seat, default), "user_id": "U2", "alarm_person": "Dhaval"},
        person="Dhaval",
    )
    (w.state / "crew" / "posted").mkdir(parents=True)  # crew's own claims: an alarm
    w.start()
    try:
        # 12. an alarm (no ask id) reaches Telegram once, however often it is read
        for _ in range(2):
            w.refresh()
        sent = w.cards()
        alarms = [m for m in sent if m["text"].startswith("alarm:")]
        assert len(alarms) == 1 and not alarms[0]["buttons"], sent
        w.record(
            "12 an alarm reaches Telegram once",
            reads=w.crew_reads() >= 3,
            alarm=alarms[0]["text"].splitlines()[0],
            kinds=sorted(m["text"].split(":")[0] for m in sent),
        )

        # 9. the buttons go through the same job as the web's
        t1 = next(m for m in sent if m["text"].startswith("T1-past:"))
        t2 = next(m for m in sent if m["text"].startswith("T2:"))
        assert [b["text"] for r in t1["buttons"] for b in r] == [
            "Apply default",
            "Answer",
            "Skip",
        ]
        data = [b["callback_data"] for r in t1["buttons"] for b in r]
        ack = tap(w, data[0], message_id=t1["message_id"])

        def ruled_events() -> list[dict]:
            return [
                e
                for e in w.call(w.core.events_for, "crew_platform", "c-2")
                if e["kind"] == "crew_platform.ruled"
            ]

        # the event is written after the comment lands: wait on the event itself
        w.wait(lambda: ruled_events() and w.linear(), "the ruling event")
        w.drain()
        ruled = ruled_events()
        assert ack == "Ruling started." and len(ruled) == 1
        assert ruled[0]["how"] == "default" and ruled[0]["ok"] is True
        assert (
            w.linear()[0].splitlines()[0]
            == "ruled NEW-1 Q2: snake (Dhaval, in writing)"
        )
        operator_reply(w, t2["message_id"], "ship it")
        w.wait(lambda: len(w.linear()) == 2, "the typed answer's comment")
        assert (
            w.linear()[1].splitlines()[0]
            == "ruled NEW-1 Q1: ship it (Dhaval, in writing)"
        )
        w.record(
            "9a buttons and replies rule through the job",
            ack=ack,
            linear=w.linear(),
            thread=w.thread(),
        )

        # 9b. quiet hours (23:00 to 06:00 ET) hold a new card until 06:00
        late = ask("c-4", "NEW-3 Q1", "Rotate the key?", ["Dhaval"])
        w.set_scenario(
            {
                "issues": issues(late, ident="NEW-3"),
                "user_id": "U2",
                "alarm_person": "Dhaval",
            },
            reset=True,
        )
        before = len(w.cards())
        w.clock.now = datetime(2026, 11, 18, 4, 30, tzinfo=UTC)  # 23:30 ET
        w.refresh()
        w.drain()
        assert len(w.cards()) == before and w.ids(w.inbox())["t2"] == ["c-4"]
        w.clock.now = datetime(2026, 11, 18, 10, 59, tzinfo=UTC)  # 05:59 ET
        w.refresh()
        assert len(w.cards()) == before
        w.clock.now = datetime(2026, 11, 18, 11, 0, tzinfo=UTC)  # 06:00 ET
        w.refresh()
        w.drain()
        new = w.cards()[before:]
        assert len(new) == 1 and "Rotate the key?" in new[0]["text"]
        w.record(
            "9b quiet hours hold until 06:00",
            held_until="06:00 ET",
            sent_after=[m["text"].splitlines()[0] for m in new],
        )
        write_world_artifact(w, ARTIFACT, "telegram")
    finally:
        w.stop()


def test_verdict_guard_and_runs_keep_the_keys_out(tmp_path, monkeypatch):
    seen = "abc1234"
    verdict = ask(
        "c-7", f"NEW-9 #7 at {seen} money-path", "verdict?", ["Mustafa"], pr=7
    )
    # ask cards: an ask whose question ends with crew's options tail
    choice = ask(
        "c-8", "NEW-9 Q2", "Which cache? · options: Redis | Memcached | none",
        ["Mustafa"], tier="T1", default="Redis",
    )  # fmt: skip
    w = CrewInboxWorld(
        tmp_path, monkeypatch, {"issues": issues(verdict, choice, ident="NEW-9")}
    )
    w.start()
    try:
        # 10. the verdict sha guard: the PR moved since the operator looked
        w.refresh()
        asks = [a for g in w.inbox()["groups"].values() for a in g]
        item = next(a for a in asks if a["ask_id"] == "c-7")
        assert item["actions"] == ["verdict"] and item["verdict"]["sha"] == seen
        # 12. the card says what is being approved: the PR as the refresh
        # read it (description, author, link, files), with no gh on the read
        pr = item["verdict"]
        assert pr["title"] and pr["body"] and pr["author"] and pr["url"]
        assert [f["path"] for f in pr["files"]] == [
            "packages/sizer/cap.ts", "packages/sizer/cap.test.ts",
        ]  # fmt: skip
        # 13. an ask with options: the card gets the question and the list;
        # the picked option is ruled in writing, as a typed answer is
        picked = next(a for a in asks if a["ask_id"] == "c-8")
        assert picked["question"] == "Which cache?"
        assert picked["options"] == ["Redis", "Memcached", "none"]
        ruled = w.rule("c-8", answer=picked["options"][1])
        assert ruled.status == "done" and ruled.result["reason"] is None, ruled
        assert (
            w.linear()[-1].splitlines()[0]
            == "ruled NEW-9 Q2: Memcached (Mustafa, in writing)"
        )
        w.record(
            "12 the verdict card reads the PR",
            verdict={k: pr[k] for k in ("title", "body", "author", "url", "files")},
        )
        w.record(
            "13 an ask with options",
            question=picked["question"],
            options=picked["options"],
            default=picked["default"],
            ruled=w.linear()[-1].splitlines()[0],
        )
        body = {"pr": 7, "cls": "money-path", "seen_sha": seen}
        w.gh.head = "ffff000" + "0" * 33
        r = w.api("POST", "/api/crew-platform/verdict", json=body)
        assert r.status_code == 202, r.text
        moved = w.job(r.json()["job_id"])
        assert (
            moved.result["ok"] is False
            and moved.result["reason"] == "The PR changed since you looked."
        )
        assert w.gh.argv("review") == []
        w.gh.head = HEAD
        r = w.api("POST", "/api/crew-platform/verdict", json=body)
        done = w.job(r.json()["job_id"])
        (review,) = w.gh.argv("review")
        assert done.result["ok"] is True
        assert (
            review[review.index("--body") + 1]
            == "verdict: money-path (Mustafa, in writing)"
        )
        w.record(
            "10 the verdict sha guard",
            moved=moved.result["reason"],
            reviews_while_moved=0,
            approved=review[1:3] + review[-2:],
        )

        # 11. no other run's env carries the crew keys (a manual run's SDK options)
        _task, run = w.start_task("probe the env")
        env = dict(w.claude_client(run["id"]).options.env or {})
        effective = h.effective_env(w.claude_client(run["id"]).options)
        leaks = {k: v for k, v in effective.items() if v in h.KEYS.values()}
        assert leaks == {}, sorted(leaks)
        assert {env.get(n) for n in h.KEYS} == {""}
        w.record(
            "11 a manual run's env has no crew keys",
            blanked=sorted(n for n in h.KEYS if env.get(n) == ""),
            daemon_had_them=sorted(n for n in h.KEYS if os.environ.get(n)),
        )
        write_world_artifact(w, ARTIFACT, "verdict_and_env")
    finally:
        w.stop()
