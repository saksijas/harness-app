"""P1 Task 5 (roadmap 007a): Claude usage windows and one capacity view.

Ways it can fail, written before the tests:
1. a Claude rate-limit event is only a timeline row: `account_state` never
   holds the session and weekly percents (or holds 0.42 instead of 42);
2. a second event (weekly) wipes the first window (session), or a weekly
   `seven_day_opus` event adds a second weekly window instead of replacing;
3. a Codex run's rate-limit event, or one for a run with no account, writes
   usage;
4. a reading 7 h old still shows percents in Telegram `/status` (it must read
   `stale 7h`), or the API's `usage_age_s` is not 25200;
4b. a fresh session event hides an old weekly percent (the age is per
   window: the weekly one shows `stale 7h`, the age of the oldest is the API's);
   a row from before windows carried a time loses its age;
5. the view drops an account of one runtime, or is not sorted by runtime then
   alias;
6. the status snapshot (orchestrator, `/status`) has no `accounts`, or the
   account lines defeat the "Nothing running" line.
"""

from datetime import UTC, datetime, timedelta

from switchboard.core import account_state as st
from switchboard.core.snapshot import status_snapshot
from tests.e2e.m4_harness import CHAT, write_world_artifact
from tests.e2e.rp_harness import RL, RPWorld

ARTIFACT = "p1_capacity_view"
RESETS = int(datetime(2026, 10, 20, 14, 0, tzinfo=UTC).timestamp())


def _usage(w: RPWorld, alias: str) -> list[list]:
    got = w.call(st.get_state, w.core, alias).usage
    return [
        [x.kind, x.used_percent, x.resets_at.isoformat() if x.resets_at else None]
        for x in got
    ]


def _tx(w: RPWorld, fn) -> None:
    with w.core.tx() as conn:
        fn(conn)


def _status_reply(w: RPWorld) -> list[str]:
    """The lines of the Telegram reply to the operator's `/status`."""
    before = len(w.telegram.sent)
    w.telegram.updates.append(
        [
            {
                "update_id": 9100 + before,
                "message": {
                    "message_id": 800 + before,
                    "chat": {"id": CHAT, "type": "private"},
                    "from": {"id": CHAT},
                    "text": "/status",
                },
            }
        ]
    )
    w.wait(lambda: len(w.telegram.sent) > before, "the /status reply")
    return w.telegram.sent[before]["text"].splitlines()


def _accounts(w: RPWorld) -> list[dict]:
    return w.api("GET", "/api/accounts").json()["capacity"]


def test_claude_rate_limit_event_records_windows(tmp_path, monkeypatch):
    w = RPWorld(tmp_path, monkeypatch)
    w.start()
    try:
        run = w.manual_run("Check the usage")
        alias = run["account"]
        assert run["runtime"] == "claude" and alias.startswith("claude-")
        event = {"status": "allowed", "resets_at": RESETS}
        record = w.manager.record_runtime_event

        w.call(
            record, run["id"], RL,
            {**event, "rate_limit_type": "five_hour", "utilization": 0.42},
        )  # fmt: skip
        after_session = _usage(w, alias)
        w.call(
            record, run["id"], RL,
            {**event, "rate_limit_type": "seven_day", "utilization": 0.61},
        )  # fmt: skip
        after_weekly = _usage(w, alias)
        w.call(
            record, run["id"], RL,
            {**event, "rate_limit_type": "seven_day_opus", "utilization": 0.7},
        )  # fmt: skip
        after_opus = _usage(w, alias)
        # a Codex run's event and an event of a run with no account write
        # nothing (the run rows are changed in place: no second daemon)
        spare = [w.manual_run("Second")] * 2
        w.call(
            lambda: _tx(
                w,
                lambda c: c.execute(
                    "UPDATE runs SET runtime = 'codex', account = 'codex-a'"
                    " WHERE id = ?",
                    (spare[0]["id"],),
                ),
            )
        )
        full = {**event, "rate_limit_type": "five_hour", "utilization": 0.99}
        w.call(record, spare[0]["id"], RL, full)
        w.call(
            lambda: _tx(
                w,
                lambda c: c.execute(
                    "UPDATE runs SET runtime = 'claude', account = NULL WHERE id = ?",
                    (spare[1]["id"],),
                ),
            )
        )
        w.call(record, spare[1]["id"], RL, full)
        assert _usage(w, "codex-a") == [] and _usage(w, alias) == after_opus
        # a bare event (no window, no utilization) measures nothing
        w.call(record, run["id"], RL, event)
        assert _usage(w, alias) == after_opus

        assert [after_session[0][:2]] == [["session", 42]]
        assert [x[:2] for x in after_weekly] == [["session", 42], ["weekly", 61]]
        assert [x[:2] for x in after_opus] == [["session", 42], ["weekly", 70]]
        # a Claude run's reading never lands on another account
        others = [a["alias"] for a in _accounts(w) if a["alias"] != alias]
        assert all(not _usage(w, o) for o in others)
        w.record(
            "1 events become windows",
            session_only=after_session,
            session_and_weekly=after_weekly,
            weekly_replaced=after_opus,
            codex_and_accountless_events_write=[],
        )
        write_world_artifact(w, ARTIFACT, "windows")
    finally:
        w.stop()


def test_weekly_windows_keep_the_fullest(tmp_path, monkeypatch):
    """final-fix 2: seven_day, seven_day_opus and seven_day_sonnet share the
    weekly kind; a later, emptier reading of another type must not hide the
    fullest one, a newer reading of the same type replaces it."""
    w = RPWorld(tmp_path, monkeypatch)
    w.start()
    try:
        run = w.manual_run("Weekly windows")
        alias = run["account"]
        record = w.manager.record_runtime_event

        def event(kind: str, util: float, resets: int) -> None:
            w.call(
                record, run["id"], RL,
                {"status": "allowed", "resets_at": resets,
                 "rate_limit_type": kind, "utilization": util},
            )  # fmt: skip

        far = RESETS + 86400
        event("seven_day", 0.95, RESETS)
        overall = _usage(w, alias)
        event("seven_day_sonnet", 0.10, far)
        after_sonnet = _usage(w, alias)
        assert after_sonnet == overall and overall[0][1] == 95
        event("seven_day", 0.40, RESETS)
        after_overall = _usage(w, alias)
        assert after_overall[0][1] == 40
        event("seven_day_opus", 0.55, far)
        after_opus = _usage(w, alias)
        assert after_opus[0][1] == 55 and len(after_opus) == 1
        w.record(
            "2b the fullest weekly window wins; the same type replaces",
            overall_95=overall,
            sonnet_10_keeps_95=after_sonnet,
            overall_40=after_overall,
            opus_55_replaces_40=after_opus,
        )
        write_world_artifact(w, ARTIFACT, "weekly_fullest")
    finally:
        w.stop()


def test_capacity_view_stale_age(tmp_path, monkeypatch):
    w = RPWorld(tmp_path, monkeypatch)
    w.start()
    try:
        reset = datetime(2026, 10, 20, 14, 0, tzinfo=UTC)
        weekly = datetime(2026, 10, 26, 9, 0, tzinfo=UTC)  # a Monday
        windows = [
            st.UsageWindow("session", 42, reset),
            st.UsageWindow("weekly", 61, weekly),
        ]
        w.call(st.record_usage, w.core, "claude-a", windows)
        w.clock.advance(timedelta(minutes=3))
        fresh = _status_reply(w)
        w.clock.advance(timedelta(hours=7) - timedelta(minutes=3))
        stale = _status_reply(w)
        row = next(a for a in _accounts(w) if a["alias"] == "claude-a")
        assert row["usage_age_s"] == 25200
        # a new session reading does not make the old weekly one fresh
        w.call(
            st.merge_usage, w.core, "claude-a", [st.UsageWindow("session", 50, reset)]
        )
        mixed = _status_reply(w)
        line = next(x for x in mixed if x.startswith("claude-a"))
        assert "session 50%" in line and "weekly stale 7h" in line, line
        assert "61%" not in line and line.endswith("0m old"), line
        row2 = next(a for a in _accounts(w) if a["alias"] == "claude-a")
        assert row2["usage_age_s"] == 25200  # the oldest window's
        assert sorted(x["age_s"] for x in row2["windows"]) == [0, 25200]
        now = w.clock.now
        weekly_age = w.call(st.window_age, w.core, "claude-a", "weekly", now)
        session_age = w.call(st.window_age, w.core, "claude-a", "session", now)
        assert weekly_age == timedelta(hours=7) and session_age == timedelta(0)
        # a row from before windows carried seen_at falls back to usage_at
        w.call(
            lambda: _tx(
                w,
                lambda c: c.execute(
                    "UPDATE accounts SET usage_json = ?, usage_at = ?"
                    " WHERE alias = 'claude-b'",
                    (
                        '[{"kind": "weekly", "used_percent": 10, "resets_at": null}]',
                        (now - timedelta(hours=2)).isoformat(),
                    ),
                ),
            )
        )
        old_row = w.call(st.window_age, w.core, "claude-b", "weekly", now)
        assert old_row == timedelta(hours=2)
        # final-fix 3: a session event on that old row does not make its
        # legacy weekly window look fresh
        w.call(
            st.merge_usage, w.core, "claude-b", [st.UsageWindow("session", 5, reset)]
        )
        old_merged = w.call(st.window_age, w.core, "claude-b", "weekly", now)
        assert old_merged == timedelta(hours=2), old_merged
        assert any(x.startswith("claude-a") and "stale 7h" in x for x in stale), stale
        assert not any("42%" in x for x in stale), stale
        assert any(
            "session 42% (resets 14:00) · weekly 61% (Mon) · 3m old" in x for x in fresh
        )
        w.record(
            "2 a reading goes stale",
            telegram_fresh=[x for x in fresh if x.startswith("claude-a")],
            telegram_stale=[x for x in stale if x.startswith("claude-a")],
            usage_age_s=row["usage_age_s"],
            telegram_mixed=[line],
            window_ages_h=[
                weekly_age.total_seconds() / 3600,
                session_age.total_seconds(),
            ],
            old_row_age_h=old_row.total_seconds() / 3600,
            old_row_after_session_event_h=old_merged.total_seconds() / 3600,
        )
        write_world_artifact(w, ARTIFACT, "stale")
    finally:
        w.stop()


def test_status_lists_both_runtimes(tmp_path, monkeypatch):
    w = RPWorld(tmp_path, monkeypatch)
    w.start()
    try:
        soon = datetime(2026, 10, 20, 14, 0, tzinfo=UTC)
        w.call(st.record_usage, w.core, "codex-a", [st.UsageWindow("weekly", 30, soon)])
        rows = _accounts(w)
        snap = w.call(status_snapshot, w.core)["accounts"]
        assert [a["alias"] for a in snap] == [a["alias"] for a in rows]
        assert [(a["runtime"], a["alias"]) for a in rows] == [
            ("claude", "claude-a"),
            ("claude", "claude-b"),
            ("codex", "codex-a"),
        ]
        lines = _status_reply(w)
        # the account lines do not replace the "nothing running" line
        assert lines[0] == "Nothing running, queue empty, no pending questions."
        assert any(x.startswith("codex-a") and "weekly 30%" in x for x in lines)
        assert any(x.startswith("claude-a") and "no usage yet" in x for x in lines)
        w.record(
            "3 both runtimes",
            api=[
                [a["runtime"], a["alias"], a["state"], len(a["windows"])] for a in rows
            ],
            telegram=[x for x in lines if x.startswith(("claude", "codex"))],
        )
        write_world_artifact(w, ARTIFACT, "both")
    finally:
        w.stop()
