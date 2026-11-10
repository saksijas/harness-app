"""054 Task 1: the scorecard (core/scorecard.py; spec 2026-11-03-054 §1).

Failure modes, written before the code (AGENTS.md):
1. a row reads anything but Core's own rows, or a day's row counts another
   UTC day's facts (a merge, a stop, an interrupt, a finding);
2. the gate k/n of a past day uses a result recorded after that day;
3. fix rounds, tokens or time to merge are averaged over PRs not merged
   that day, or a day with no merge gives 0 instead of no value;
4. a stop is coded differently from what 052 sends crew, or a run that
   ended twice counts twice;
5. a metric name crew's pattern refuses (`:`, upper case) reaches crew, or
   a row with no value is sent.
"""

import json
from datetime import UTC, date, datetime, timedelta

import pytest

from switchboard.core import gate, scorecard

DAY = date(2026, 11, 3)
T0 = datetime(2026, 11, 3, 9, 0, tzinfo=UTC)
PR = "https://github.com/octo/app/pull/7"


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t


@pytest.fixture
def c(core):
    core.clock = Clock()
    return core


def at(day_offset=0, hour=9, minute=0):
    return (
        (T0 + timedelta(days=day_offset)).replace(hour=hour, minute=minute).isoformat()
    )


def event(core, subject_type, subject_id, kind, when, **data):
    with core.tx():
        core.conn.execute(
            "INSERT INTO events(at, subject_type, subject_id, kind, data_json)"
            " VALUES (?,?,?,?,?)",
            (when, subject_type, subject_id, kind, json.dumps(data)),
        )


def merged_pr(core, number, *, created, merged, task_id=None, fixups=0):
    wid = f"w{number}"
    with core.tx():
        core.conn.execute(
            "INSERT INTO pr_watches(id, url, slug, number, task_id, origin, state,"
            " next_poll_at, deadline_at, created_at, updated_at) VALUES"
            " (?,?,?,?,?,'delivery','stopped',?,?,?,?)",
            (wid, f"https://github.com/octo/app/pull/{number}", "octo/app", number,
             task_id, created, created, created, merged),
        )  # fmt: skip
        core.conn.execute(
            "INSERT INTO pr_watch_notices(watch_id, key, at) VALUES (?, 'merged', ?)",
            (wid, merged),
        )
    for _ in range(fixups):
        event(core, "pr_watch", wid, "pr_watch.fixup_started", created, task_id="t")
    return wid


def usage(core, task_id, run_id, tokens):
    with core.tx():
        core.conn.execute(
            "INSERT INTO run_usage(id, run_id, task_id, runtime, account, segment,"
            " seq, input_tokens, output_tokens, cache_read_tokens,"
            " cache_write_tokens, reasoning_tokens, cost_usd, cost_source,"
            " raw_json, recorded_at) VALUES (?,?,?,'claude','a','s',?,?,?,?,?,0,"
            " NULL,'none','{}',?)",
            (f"u{run_id}{tokens}", run_id, task_id, 1, tokens, tokens, 10, tokens,
             at()),
        )  # fmt: skip


def a_run(core, title="Fix login", parent=None):
    task = core.create_task(title, "app")
    if parent:
        with core.tx():
            core.conn.execute(
                "UPDATE tasks SET parent_id = ? WHERE id = ?", (parent, task.id)
            )
    run = core.create_run(task.id, "claude", "build", "claude-a", "/w", "b")
    return task, run


def test_empty_day_has_no_values(c):
    card = scorecard.compute(c, DAY)
    assert (card.gate_passed, card.gate_total) == (0, 8)
    assert card.merged == 0
    assert card.fix_rounds is None
    assert card.tokens_per_merged_pr is None
    assert card.time_to_merge_min is None
    assert card.findings == {} and card.stops == {}
    assert (card.restacks, card.conflicts, card.interrupts) == (0, 0, 0)
    m = scorecard.metrics(card)
    assert "switchboard.fix_rounds" not in m
    assert m["switchboard.gate_total"] == 8 and m["switchboard.gate_rate"] == 0


def test_gate_of_a_past_day_ignores_later_results(c):
    gate.record(c, "G1", "pass", evidence_url=PR, by="operator", via="web")
    c.clock.t = T0 + timedelta(days=1)
    gate.record(c, "G1", "fail", by="operator", via="web")
    gate.record(c, "G2", "pass", evidence_url=PR, by="operator", via="web")
    past = scorecard.compute(c, DAY)
    assert (past.gate_passed, past.gate_total) == (1, 8)
    today = scorecard.compute(c, DAY + timedelta(days=1))
    assert today.gate_passed == 1  # G1 now fails, G2 passes


def test_merges_fix_rounds_tokens_and_time_to_merge(c):
    t1, r1 = a_run(c)
    child, rc = a_run(c, "child", parent=t1.id)
    t2, r2 = a_run(c, "other")
    usage(c, t1.id, r1.id, 100)  # counted: in 100 + out 100 + cache write 100
    usage(c, child.id, rc.id, 50)  # the child's 150 belong to t1's PR
    usage(c, t2.id, r2.id, 10)
    merged_pr(c, 1, created=at(-1, 9), merged=at(0, 9), task_id=t1.id, fixups=2)
    merged_pr(c, 2, created=at(0, 8), merged=at(0, 10), task_id=t2.id, fixups=0)
    merged_pr(c, 3, created=at(0, 8), merged=at(1, 1), fixups=5)  # tomorrow
    card = scorecard.compute(c, DAY)
    assert card.merged == 2
    assert card.fix_rounds == 1.0  # (2 + 0) / 2
    assert card.tokens_per_merged_pr == (450 + 30) // 2
    # 24 h and 2 h: the median of two is their mean, in minutes
    assert card.time_to_merge_min == (24 * 60 + 120) / 2


def test_findings_restacks_conflicts(c):
    c.conn.execute("PRAGMA foreign_keys=OFF")
    with c.tx():
        for i, (kind, when) in enumerate(
            [("bug", at()), ("bug", at()), ("style", at()), ("bug", at(1))]
        ):
            c.conn.execute(
                "INSERT INTO stack_findings(id, snapshot_id, step_id, output_id,"
                " ref, kind, scope, reviewed_sha, summary_plain, body_json,"
                " created_at) VALUES (?,'s','st','o',?,?,'pr','sha','x','{}',?)",
                (f"f{i}", f"F{i}", kind, when),
            )
        c.conn.execute(
            "INSERT INTO pr_watches(id, url, slug, number, origin, state,"
            " next_poll_at, deadline_at, created_at, updated_at) VALUES"
            " ('w9','u','octo/app',9,'manual','watching',?,?,?,?)",
            (at(), at(), at(), at()),
        )
        for gh_id, kind, baseline in [(1, "review_comment", 0), (2, "comment", 0),
                                      (3, "comment", 1)]:  # fmt: skip
            c.conn.execute(
                "INSERT INTO pr_watch_items(watch_id, kind, gh_id, author,"
                " association, body, created_at, baseline) VALUES"
                " ('w9',?,?,'bob','MEMBER','b',?,?)",
                (kind, gh_id, at(), baseline),
            )
    event(c, "task", "t", "compose.pr_retargeted", at())
    event(c, "task", "t", "compose.pr_retargeted", at(-1))
    event(c, "task", "t", "compose.pr_retarget_failed", at())
    card = scorecard.compute(c, DAY)
    assert card.findings == {"bug": 2, "style": 1, "pr_review_comment": 1,
                             "pr_comment": 1}  # fmt: skip
    assert (card.restacks, card.conflicts) == (1, 1)


def test_stops_by_reason_code_as_crew_hears_them(c):
    _, r1 = a_run(c)
    _, r2 = a_run(c)
    _, r3 = a_run(c)
    _, r4 = a_run(c)
    event(c, "run", r1.id, "run.status", at(), status="done")
    event(c, "run", r2.id, "run.status", at(), status="failed", error_kind="stalled")
    event(c, "run", r3.id, "run.status", at(), status="running")
    event(c, "run", r3.id, "run.status", at(), status="failed")
    event(c, "run", r3.id, "run.status", at(0, 11), status="failed")  # twice: once
    event(c, "run", r4.id, "run.status", at(1), status="stopped",
          reason="rotate:context")  # fmt: skip
    card = scorecard.compute(c, DAY)
    assert card.stops == {"done": 1, "stale": 1, "error:failed": 1}
    m = scorecard.metrics(card)
    assert m["switchboard.stops.error_failed"] == 1
    assert m["switchboard.stops.stale"] == 1


def test_interrupts_of_the_day(c):
    from switchboard.attention import Event
    from switchboard.attention_store import gate as attention_gate

    task = c.create_task("Notice", "app")
    attention_gate(c, Event("prwatch.needs_operator", "k1", task.id, c.clock()))
    c.clock.t = T0 + timedelta(days=1)
    other = c.create_task("Notice 2", "app")
    attention_gate(c, Event("prwatch.needs_operator", "k2", other.id, c.clock()))
    assert scorecard.compute(c, DAY).interrupts == 1


def test_metric_names_fit_crews_pattern():
    import re

    pattern = re.compile(r"^([a-z0-9][a-z0-9_-]*)\.([a-z0-9][a-z0-9_.-]*)$")
    card = scorecard.Scorecard(
        day="2026-11-03", gate_passed=3, gate_total=8, merged=1, fix_rounds=0.5,
        findings={"Bug Risk": 2}, restacks=0, conflicts=1,
        stops={"rotate:context": 2, "error:start aborted": 1}, interrupts=4,
        tokens_per_merged_pr=1200, time_to_merge_min=90.0,
    )  # fmt: skip
    m = scorecard.metrics(card)
    assert all(pattern.match(k) for k in m), m
    assert m["switchboard.stops.rotate_context"] == 2
    assert m["switchboard.stops.error_start_aborted"] == 1
    assert m["switchboard.findings.bug_risk"] == 2
    assert m["switchboard.gate_rate"] == 3 / 8


def test_text_names_every_row(c):
    text = scorecard.text(scorecard.compute(c, DAY))
    for word in ("Scorecard 2026-11-03", "Gate 0/8", "Fix rounds", "Findings",
                 "Restacks", "Stops", "Interrupts", "Tokens per merged PR",
                 "Time to merge"):  # fmt: skip
        assert word in text, (word, text)
