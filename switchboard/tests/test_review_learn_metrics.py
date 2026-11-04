"""Review-outcome learning Task 2: the nightly metrics (review_gh/learn.py
`metrics`, jobs/crew_jobs.py; spec 2026-11-04-review-outcome-learning D6).

Failure modes, written before the code (AGENTS.md):
1. a day with no findings divides by zero or sends a 0 rate;
2. the rates are not split per reviewer runtime (Codex vs Claude);
3. tokens per merged PR counts a conversation that never merged;
4. 029's bounces and outcomes are missing, or another day's are counted;
5. the nightly batch does not carry them to crew.
"""

from datetime import UTC, date, datetime

from switchboard.jobs import crew_jobs
from switchboard.review_gh import learn
from tests.crew_fixtures import fake_crew

DAY = date(2026, 11, 3)
AT = "2026-11-03T12:00:00+00:00"
EVENING = datetime(2026, 11, 3, 22, 45, tzinfo=UTC)


def _outcome(core, number, n, outcome, runtime, at=AT):
    core.conn.execute(
        "INSERT INTO review_outcomes (slug, number, n, task_id, outcome,"
        " resolution, late, late_basis, severity, file_kind, source, path, text,"
        " round, reviewer_agent, reviewer_runtime, reviewer_account, fallback,"
        " ended, pr_url, recorded_at) VALUES ('o/r', ?, ?, 't', ?, ?, ?, 'git',"
        " 'Important', 'code', 'reviewer', 'a.py', 'x', 1, 'a', ?, NULL, 0,"
        " 'merged', 'u', ?)",
        (number, n, outcome, "stood" if outcome == "late" else outcome,
         int(outcome == "late"), runtime, at),
    )  # fmt: skip


def _conv(core, number, rounds, runtime, tokens, merged, at=AT):
    core.conn.execute(
        "INSERT INTO review_conversations (slug, number, task_id, rounds, ended,"
        " reviewer_runtime, review_tokens, merged, pr_url, recorded_at)"
        " VALUES ('o/r', ?, 't', ?, ?, ?, ?, ?, 'u', ?)",
        (number, rounds, "merged" if merged else "capped", runtime, tokens,
         int(merged), at),
    )  # fmt: skip


def _seed(core):
    with core.tx():
        for n, outcome in enumerate(("fixed", "withdrawn", "late", "fixed"), 1):
            _outcome(core, 1, n, outcome, "codex")
        _outcome(core, 2, 1, "withdrawn", "claude")
        _outcome(core, 3, 1, "withdrawn", "claude", at="2026-11-02T12:00:00+00:00")
        _conv(core, 1, 3, "codex", 3000, True)
        _conv(core, 2, 1, "claude", 1000, False)
        core._event("task", "ag1", "admission.bounced", role="review", task_id="t")
        core._event("task", "ag1", "admission.outcome", role="review",
                    task_id="t", outcome="flagged")  # fmt: skip
        core.conn.execute(
            "UPDATE events SET at = ? WHERE kind LIKE 'admission.%'", (AT,)
        )
        core._event("task", "ag1", "admission.bounced", role="build", task_id="t")
        core.conn.execute(
            "UPDATE events SET at = '2026-11-01T00:00:00+00:00'"
            " WHERE kind = 'admission.bounced' AND at != ?",
            (AT,),
        )


def test_metrics_in_total_and_per_runtime(core):
    _seed(core)
    m = learn.metrics(core, DAY)
    assert m["switchboard.review.findings"] == 5
    assert m["switchboard.review.fp_rate"] == 0.4
    assert m["switchboard.review.miss_rate"] == 0.2
    assert m["switchboard.review.fp_rate.codex"] == 0.25
    assert m["switchboard.review.miss_rate.codex"] == 0.25
    assert m["switchboard.review.fp_rate.claude"] == 1.0
    assert m["switchboard.review.rounds_per_pr"] == 2.0
    assert m["switchboard.review.rounds_per_pr.codex"] == 3.0
    assert m["switchboard.review.tokens_per_merged_pr"] == 3000
    assert "switchboard.review.tokens_per_merged_pr.claude" not in m
    assert m["switchboard.review.admission.bounced.review"] == 1
    assert m["switchboard.review.admission.bounced.review.unknown"] == 1
    assert m["switchboard.review.admission.outcome.review.flagged"] == 1
    assert "switchboard.review.admission.bounced.build" not in m


def test_an_empty_day_sends_no_rate(core):
    assert learn.metrics(core, DAY) == {}


async def test_the_nightly_batch_carries_them(core, config, tmp_path):
    fake = fake_crew(tmp_path / "crew")
    config.settings.crew = fake.settings
    _seed(core)
    core.clock = lambda: EVENING
    assert await crew_jobs.report_scorecard(core, EVENING, config.settings) == []
    m = fake.metrics(DAY.isoformat())
    assert m["switchboard.review.fp_rate"] == 0.4
    assert m["switchboard.review.miss_rate.codex"] == 0.25
