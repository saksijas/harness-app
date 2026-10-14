"""P2 Task 2: the watch store, migration 16 and PrWatchSettings.

Ways it can fail, written before the code:
1. a second start for a PR that is already watched makes a duplicate live
   watch (two notices for one PR);
2. a stopped watch blocks a new watch of the same PR (the unique index is
   not partial), so a re-opened PR can never be watched again;
3. rows are lost across a daemon restart;
4. a bad `pr_watch` setting (poll_seconds 10) is accepted, or the error does
   not name the field.
"""

import pytest
from pydantic import ValidationError

from switchboard.config import load_config
from tests.e2e.p2_harness import P2World

ARTIFACT = "p2_store"
URL = "https://github.com/o/app/pull/7"


def start(w: P2World, **kw):
    return w.call(
        lambda: w.core.start_watch(
            slug="o/app", number=7, url=URL, task_id=None, origin="manual",
            settings=w.config.settings.pr_watch, **kw,
        )
    )  # fmt: skip


def test_watch_rows_and_dedupe(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        first, new1 = start(w)
        again, new2 = start(w)
        assert new1 is True and new2 is False and again.id == first.id
        assert first.state == "watching" and first.next_poll_at == first.created_at
        assert first.deadline_at > first.created_at
        w.record("1 started twice: one live watch", rows=len(w.watch_rows()),
                 new=[new1, new2], same_id=again.id == first.id)  # fmt: skip

        w.restart()
        (row,) = w.watch_rows()
        assert row["id"] == first.id and row["state"] == "watching"
        w.record("2 after restart the row is still there", row=row)

        assert w.call(lambda: w.core.stop_watch(first.id, "operator")) is True
        assert w.call(lambda: w.core.stop_watch(first.id, "operator")) is False
        second, new3 = start(w)
        assert new3 is True and second.id != first.id
        rows = w.watch_rows()
        assert [r["state"] for r in rows] == ["stopped", "watching"]
        w.record("3 stopped then started again: a new id", rows=rows)

        assert w.notices() == []
        w.send_notice("watch test notice")
        assert w.notices() == ["watch test notice"]
        w.record("4 notices() reads what send_notice sends", notices=w.notices())

        w.record("5 events", events=w.watch_events())
    finally:
        w.stop()

    w.edit_settings(pr_watch={"poll_seconds": 10})
    with pytest.raises(ValidationError) as err:
        load_config(w.cfg)
    assert "poll_seconds" in str(err.value)
    w.record("6 bad config names the field", field="poll_seconds")
    w.write_artifact(ARTIFACT)
