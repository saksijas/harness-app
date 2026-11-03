"""054 Task 3: the nightly scorecard report and the knob sync
(jobs/crew_jobs.py; spec 2026-11-03-054 §1, §2).

Failure modes, written before the code (AGENTS.md):
1. the report runs before 22:30 UTC, or twice the same day;
2. crew down marks the day reported (the metrics would never arrive);
3. a refused metric keeps the job retrying every pass for the rest of the day;
4. with crew off a job is registered or calls crew.
054 v1.2:
5. the report is more than one crew call (`metric put --batch`);
6. Switchboard's manifest is not registered with crew at start, or a crew
   down at start is never tried again.
"""

from datetime import UTC, datetime, timedelta

import pytest

from switchboard.core import gate
from switchboard.jobs import crew_jobs
from switchboard.jobs.runner import JobRunner
from tests.crew_fixtures import fake_crew

PR = "https://github.com/octo/app/pull/7"
EVENING = datetime(2026, 11, 3, 22, 45, tzinfo=UTC)


@pytest.fixture
def fake(tmp_path):
    return fake_crew(tmp_path / "crew")


@pytest.fixture
def on(config, fake):
    config.settings.crew = fake.settings
    return config


async def test_reports_once_after_2230(core, on, fake):
    core.clock = lambda: EVENING
    gate.record(core, "G1", "pass", evidence_url=PR, by="operator", via="web")
    assert (
        await crew_jobs.report_scorecard(
            core, EVENING - timedelta(hours=1), on.settings
        )
        is None
    )
    assert fake.metrics("2026-11-03") == {}
    assert await crew_jobs.report_scorecard(core, EVENING, on.settings) == []
    m = fake.metrics("2026-11-03")
    assert m["switchboard.gate_passed"] == 1 and m["switchboard.gate_total"] == 8
    assert "switchboard.fix_rounds" not in m  # nothing merged: not sent
    puts = [c for c in fake.commands() if c[:2] == ["metric", "put"]]
    assert puts == [["metric", "put", "--batch", "--json"]]  # one call (054 v1.2)
    assert set(fake.state["metrics"]) == {"2026-11-03"}  # each line's day
    assert (
        await crew_jobs.report_scorecard(
            core, EVENING + timedelta(minutes=15), on.settings
        )
        is None
    )
    assert len([c for c in fake.commands() if c[:2] == ["metric", "put"]]) == len(puts)
    ev = core.conn.execute(
        "SELECT kind FROM events WHERE kind = 'scorecard.reported'"
    ).fetchall()
    assert len(ev) == 1


async def test_crew_down_is_tried_again(core, on, fake):
    fake.set(unavailable=True)
    got = await crew_jobs.report_scorecard(core, EVENING, on.settings)
    assert got and "unavailable" in got[0]
    assert core.get_kv(crew_jobs.REPORTED) is None
    fake.set(unavailable=False)
    assert await crew_jobs.report_scorecard(core, EVENING, on.settings) == []
    assert core.get_kv(crew_jobs.REPORTED) == "2026-11-03"


async def test_a_refused_metric_does_not_retry_all_day(core, on, fake):
    fake.set(refuse={"metric": "no"})
    got = await crew_jobs.report_scorecard(core, EVENING, on.settings)
    assert got and all("refused" in p for p in got)
    assert core.get_kv(crew_jobs.REPORTED) == "2026-11-03"


async def test_rules_registered_at_start_and_retried(core, on, fake):
    from switchboard.core import protocol

    repo = on.repos[0]
    repo.github = "octo/app"
    (repo.path / "docs/protocol").mkdir(parents=True, exist_ok=True)
    (repo.path / protocol.MANIFEST).write_text("version: 1\nrules: []\n")
    runner = JobRunner(core)
    start = crew_jobs.register(runner, on)
    fake.set(unavailable=True)
    assert "rules register failed" in await start()
    assert fake.rules() == {}
    fake.set(unavailable=False)
    await runner._jobs["knobs_sync"].run(core, EVENING)  # the sync tries again
    assert fake.rules() == {"switchboard": {"repo": "octo/app",
                                            "manifest": protocol.MANIFEST}}  # fmt: skip
    n = len([c for c in fake.commands() if c[:1] == ["rules"]])
    await runner._jobs["knobs_sync"].run(core, EVENING)  # done: not sent again
    assert len([c for c in fake.commands() if c[:1] == ["rules"]]) == n


async def test_no_manifest_registers_nothing(core, on, fake):
    start = crew_jobs.register(JobRunner(core), on)
    assert await start() is None
    assert not [c for c in fake.commands() if c[:1] == ["rules"]]


async def test_off_registers_nothing_and_calls_nothing(core, config, fake):
    runner = JobRunner(core)
    assert crew_jobs.register(runner, config) is None
    assert runner._jobs == {}
    assert await crew_jobs.report_scorecard(core, EVENING, config.settings) is None
    await crew_jobs.sync_knobs(core, EVENING, config.settings)
    assert fake.calls() == []


async def test_on_registers_both_and_the_sync_runs(core, on, fake):
    runner = JobRunner(core)
    crew_jobs.register(runner, on)
    assert set(runner._jobs) == {"scorecard_report", "knobs_sync", "protocol_proposals"}
    # no GitHub login (gh_config_dir): the proposal pass does nothing
    assert await crew_jobs.review_proposals(core, on, gh_runner=None) is None
    await crew_jobs.sync_knobs(core, EVENING, on.settings)
    assert "switchboard.tasks.retry_limit" in fake.knobs()
