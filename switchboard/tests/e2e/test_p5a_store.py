"""P5a Task 1: migration 19, ImproveSettings and the improve store.

Ways it can fail, written before the code:
1. the same finding seen twice (same fingerprint) makes two rows;
2. a dismissed fingerprint comes back as `new` when a helper finds it again;
3. spend of one week is counted into another week's cap;
4. a bad `improve` setting (negative cap) is accepted or the error does not
   name the field; a bad source/kind/state is stored instead of refused.
"""

import sqlite3
from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from switchboard.config import load_config
from switchboard.improve import store
from tests.e2e.p5a_harness import ImproveWorld

ARTIFACT = "p5a_store"


def upsert(w: ImproveWorld, fp: str, **kw):
    args = dict(
        source="miner", kind="script", fingerprint=fp, title=f"t {fp}",
        summary="s", detail_md="d", evidence={"sessions": 3}, now=w.clock(),
    )  # fmt: skip
    args.update(kw)
    with w.core.tx():
        return store.upsert_finding_tx(w.core.conn, **args)


def test_findings_and_spend(tmp_path, monkeypatch):
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        fid, new1 = upsert(w, "fp-a", est_usd_saved=1.5)
        again, new2 = upsert(w, "fp-a", title="changed")
        assert new1 is True and new2 is False and again == fid
        rows = w.findings()
        assert len(rows) == 1 and rows[0]["title"] == "t fp-a"
        w.record("1 same fingerprint twice: one row", rows=len(rows),
                 new=[new1, new2], state=rows[0]["state"])  # fmt: skip

        with w.core.tx():
            store.set_state_tx(w.core.conn, fid, "dismissed", now=w.clock())
        back, new3 = upsert(w, "fp-a")
        assert back == fid and new3 is False
        assert w.findings("dismissed") and not w.findings("new")
        states = [r["state"] for r in w.findings()]
        w.record("2 dismissed stays dismissed", states=states)

        other, _ = upsert(w, "fp-b", source="scout", kind="idea")
        assert [r["id"] for r in w.findings("new")] == [other]
        w.record("3 findings(state=...) filters", new=len(w.findings("new")),
                 dismissed=len(w.findings("dismissed")))  # fmt: skip

        w.restart()
        assert len(w.findings()) == 2
        w.record("4 rows survive a restart", count=len(w.findings()))

        now = w.clock()
        wk, next_wk = store.week_of(now), store.week_of(now + timedelta(days=7))
        assert wk != next_wk
        c = w.core.conn
        with w.core.tx():
            store.record_spend_tx(c, source="scout", model="m", usd=1.25, now=now)
            store.record_spend_tx(c, source="miner", model="m", usd=0.5, now=now)
            later = now + timedelta(days=7)
            store.record_spend_tx(c, source="ux", model="m", usd=2.0, now=later)
        assert store.week_spend(w.core.conn, wk) == pytest.approx(1.75)
        assert store.week_spend(w.core.conn, next_wk) == pytest.approx(2.0)
        assert store.week_spend(w.core.conn, "1999-W01") == 0.0
        w.record("5 spend per week", week=wk, this=1.75, next=2.0)

        with pytest.raises(sqlite3.IntegrityError):
            upsert(w, "fp-c", kind="permission")
        with pytest.raises(sqlite3.IntegrityError):
            upsert(w, "fp-d", source="grok")
        w.record("6 unknown kind and source are refused")
    finally:
        w.stop()

    w.edit_settings(improve={"max_usd_per_week": -1})
    with pytest.raises(ValidationError) as err:
        load_config(w.cfg)
    assert "max_usd_per_week" in str(err.value)
    w.record("7 bad config names the field", field="max_usd_per_week")

    w.edit_settings(improve={"max_usd_per_wek": 3})
    with pytest.raises(ValidationError) as err:
        load_config(w.cfg)
    assert "max_usd_per_wek" in str(err.value)
    w.record("8 unknown improve key is rejected", field="max_usd_per_wek")
    w.write_artifact(ARTIFACT)


def test_defaults(tmp_path, monkeypatch):
    w = ImproveWorld(tmp_path, monkeypatch)
    w.start()
    try:
        s = w.config.settings.improve
    finally:
        w.stop()
    # 032 Task 1, a deliberate change: the weekly cap is 20.00 (was 5.00)
    assert (s.enabled, s.max_usd_per_week, s.miner_every_days) == (True, 20.0, 7)
    assert (s.scout_every_days, s.ux_every_days, s.transcript_days) == (7, 30, 14)
    assert (s.label_model, s.ux_model, s.bucket_max_line) == (
        "claude-haiku-5-5", "claude-sonnet-5-5", 500)  # fmt: skip
    assert w.transcripts_dir.is_dir() and isinstance(w.clock(), datetime)
    assert w.clock().tzinfo is UTC


def test_week_is_utc():
    # Sunday 2026-10-18 22:00 at UTC-05:00 is Monday 03:00 UTC: week 43.
    est = timezone(timedelta(hours=-5))
    assert store.week_of(datetime(2026, 10, 18, 22, 0, tzinfo=est)) == "2026-W43"
    assert store.week_of(datetime(2026, 10, 18, 22, 0, tzinfo=UTC)) == "2026-W42"
    with pytest.raises(ValueError):
        store.week_of(datetime(2026, 10, 18, 22, 0))
