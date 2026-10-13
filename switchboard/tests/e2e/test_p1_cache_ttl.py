"""P1 Task 8 (CC10): the prompt-cache TTL check and its monthly job.

Ways it can fail, written before the code:
1. a subagent whose calls are 10 min apart is not counted as 2 expiries of
   5-60 min (`ev_5_60 == 2`); the repeated record of one message is counted
   twice; a gap over 60 min is counted as one a 1h TTL would save; a
   subagent's first call counts as an expiry;
2. a bursty subagent (gaps under 5 min) shows a saving, or the main thread
   is priced as if it had a counterfactual (its `usd_cf` must equal `usd_cur`);
3. the 5 % rule is off by one: a saving of exactly 5 % must enable, a hair
   less must not; an empty report must not enable;
4. the CLI's JSON differs from `analyze`, or it reads a root it was not given;
5. the job does not run at the first tick, runs again before 30 days, runs
   again at 30 days, or sends more than one note or more than 3 lines.
"""

import json
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from switchboard.tools import cache_ttl
from tests.e2e.m4_harness import T0, write_world_artifact
from tests.e2e.m4r_harness import M4RWorld
from tests.e2e.m4s_security_harness import run_cli

ARTIFACT = "p1_cache_ttl"
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "cache_ttl"
NOW = datetime(2026, 10, 5, 9, 0, tzinfo=UTC)


def copy_fixtures(dest: Path) -> Path:
    shutil.copytree(FIXTURES, dest)
    for f in dest.rglob("*.jsonl"):  # file times as the transcripts' own
        os.utime(f, (NOW.timestamp(), NOW.timestamp()))
    return dest


def report_for(root: Path, *names: str) -> cache_ttl.TtlReport:
    return cache_ttl.analyze([root / n for n in names], NOW)


def test_analyze_and_recommend(tmp_path):
    root = copy_fixtures(tmp_path / "fx")
    waiting = report_for(root, "waiting")
    sub = waiting.groups["subagent"]
    assert sub.ev_5_60 == 2, "10 min gaps are two 5-60 min expiries"
    assert sub.ev_5_60_tok == 70010  # saved: min(write, previous prompt, 5m write)
    assert sub.calls == 4 and waiting.files == {"main": 1, "subagent": 1}
    main = waiting.groups["main"]
    assert main.usd_cf == main.usd_cur and main.e1 == 2000
    assert sub.usd_cf < sub.usd_cur
    total = waiting.groups["total"]
    assert total.usd_cur == pytest.approx(main.usd_cur + sub.usd_cur)

    bursty = report_for(root, "bursty")
    b = bursty.groups["subagent"]
    assert b.ev_5_60 == 0 and b.usd_cf > b.usd_cur

    both = report_for(root, "waiting", "bursty")
    assert both.calls == 9 and both.files == {"main": 1, "subagent": 2}
    assert both.groups["subagent|claude-sonnet-5-5"].calls == 7

    # a stale window sees nothing; unreadable roots are skipped
    assert cache_ttl.analyze([root], NOW + timedelta(days=30)).calls == 0
    assert cache_ttl.analyze([root / "missing"], NOW).calls == 0

    yes, why_yes = cache_ttl.recommend(waiting)
    no, why_no = cache_ttl.recommend(bursty)
    assert yes and "CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL=1h" in why_yes
    assert not no and "keep 5m" in why_no

    def edge(cf: float) -> tuple[bool, str]:
        g = cache_ttl.GroupCost(calls=1, usd_cur=100.0, usd_cf=cf)
        return cache_ttl.recommend(cache_ttl.TtlReport(groups={"total": g}))

    assert edge(95.0)[0] is True and edge(95.01)[0] is False
    assert cache_ttl.recommend(cache_ttl.TtlReport())[0] is False


def test_cli_json(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        root = copy_fixtures(tmp_path / "fx")
        argv = ["--now", NOW.isoformat(), "--config", str(w.cfg)]
        code, out, err = run_cli(
            "cache-ttl", "--root", str(root / "waiting"), "--json", *argv
        )
        assert code == 0, err
        doc = json.loads(out)
        expect = report_for(root, "waiting").to_json()
        assert {k: doc[k] for k in expect} == expect
        assert doc["enable_1h"] is True and "1h" in doc["advice"]
        code, text, err = run_cli("cache-ttl", "--root", str(root / "bursty"), *argv)
        assert code == 0 and "keep 5m" in text
        w.record("4 the CLI's JSON equals analyze; text names the verdict",
                 json=doc, text=text.splitlines())  # fmt: skip
        write_world_artifact(w, ARTIFACT, "cli")
    finally:
        w.stop()


def test_monthly_job_sends_one_note(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        copy_fixtures(w.tmp / "accounts" / "claude-a" / "projects")
        notes = lambda: [  # noqa: E731
            m["text"] for m in w.telegram.sent if "Prompt-cache" in m["text"]
        ]
        w.tick(minutes=1)  # never run: due at once
        w.wait(lambda: len(notes()) == 1, "the first note")
        first = notes()[0]
        assert len(first.splitlines()) <= 3
        w.clock.advance(timedelta(days=29))
        w.tick(minutes=1)
        assert len(notes()) == 1, "not due before 30 days"
        stamp = w.call(w.core.get_kv, "jobs.cache_ttl.last_run")
        w.clock.advance(timedelta(days=1))
        w.tick(minutes=1)
        # the fixtures are older than 14 days by now: 0 calls, so no note
        w.wait(
            lambda: w.call(w.core.get_kv, "jobs.cache_ttl.last_run") != stamp,
            "the second run",
        )
        assert len(notes()) == 1, "an empty analysis sends nothing"
        w.record(
            "5 one note at the first tick, none before 30 days, none when empty",
            first=first.splitlines(),
            notes=len(notes()),
            last_run=w.call(w.core.get_kv, "jobs.cache_ttl.last_run"),
            started=T0.isoformat(),
        )
        write_world_artifact(w, ARTIFACT, "job")
    finally:
        w.stop()


def test_monthly_job_without_transcripts_is_silent(tmp_path, monkeypatch):
    w = M4RWorld(tmp_path, monkeypatch)
    w.start()
    try:
        w.tick(minutes=1)
        w.wait(
            lambda: w.call(w.core.get_kv, "jobs.cache_ttl.last_run"),
            "the job to run",
        )
        assert not [m for m in w.telegram.sent if "Prompt-cache" in m["text"]]
        w.record(
            "6 no transcripts: no note, the run is still stamped",
            stamped=w.call(w.core.get_kv, "jobs.cache_ttl.last_run") is not None,
        )
        write_world_artifact(w, ARTIFACT, "empty")
    finally:
        w.stop()
