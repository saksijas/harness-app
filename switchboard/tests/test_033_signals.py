"""033 signals (spec §2): derived from the rows Switchboard already keeps,
joined by durable links, with the Rule of Two's trust on each."""

import asyncio
from pathlib import Path

import pytest

from switchboard.improve import signals
from switchboard.improve.signals import MergedPr
from tests.support_033 import NOW, composed, days, digest, make_core, proposal, question


@pytest.fixture
def core(tmp_path):
    c = make_core(tmp_path)
    yield c
    c.conn.close()


def _kinds(sigs):
    return sorted((s.kind, s.category) for s in sigs)


def test_proposal_decisions_are_the_finding_states(core) -> None:
    proposal(core, "ui", state="dismissed", n=1)
    proposal(core, "ui", state="started", n=2)
    proposal(core, "doc", state="done", n=3)
    proposal(core, "doc", state="new", n=4)  # undecided
    assert _kinds(signals.proposal_signals(core.conn)) == [
        ("dismissed", "ui"),
        ("started", "doc"),
        ("started", "ui"),
    ]


def test_a_digest_skip_counts_once_and_only_after_a_week(core) -> None:
    fid = proposal(core, "ui", at=NOW - days(10), n=1)
    proposal(core, "ui", at=NOW - days(1), n=2)  # after the digest
    digest(core, NOW - days(8))
    digest(core, NOW - days(1))
    got = signals.digest_skips(core.conn, NOW)
    assert [(s.kind, s.finding_id) for s in got] == [("skipped", fid)]
    assert signals.digest_skips(core.conn, NOW - days(2)) == []  # week not over


def test_pr_outcomes_are_joined_by_the_task_not_by_time(core) -> None:
    clean = proposal(core, "script", state="started", n=1)
    changed = proposal(core, "doc", state="started", n=2)
    composed(core, finding=clean, rounds=1)
    composed(core, finding=changed, rounds=3)
    composed(core, pr_state="CLOSED")  # no finding: other
    composed(core, pr_state="OPEN")  # undecided
    composed(core, pr_state=None, outcome="cancelled")
    assert _kinds(signals.pr_outcomes(core.conn)) == [
        ("closed", "other"),
        ("closed", "other"),
        ("merged_changed", "doc"),
        ("merged_clean", "script"),
    ]


def test_a_stack_with_one_closed_pr_is_closed(core) -> None:
    task = composed(core, pr_state="MERGED")
    with core.tx():
        core.conn.execute(
            "INSERT INTO pr_watches (id, url, slug, number, task_id, origin, state,"
            " pr_state, next_poll_at, deadline_at, created_at, updated_at)"
            " VALUES ('w2', 'u', 'o/r', 2, ?, 'delivery', 'stopped', 'CLOSED',"
            " 'x', 'x', 'x', 'x')",
            (task,),
        )
    assert signals.task_outcome(core.conn, task)[0] == "closed"


def test_operator_words_are_trusted_and_a_picked_option_is_not(core) -> None:
    t = composed(core)
    question(
        core, t, compose="plan", answer={"action": "comment", "text": "Fewer files"}
    )
    question(core, t, compose="ask", answer={"action": "answer", "text": "Use v2"}, n=1)
    question(core, t, compose="ask", answer={"action": "answer", "choice": "B"}, n=2)
    question(core, t, compose="plan", answer={"action": "approve"}, n=3)
    question(
        core,
        t,
        compose="plan",
        answer={"action": "comment", "text": "by an agent"},
        by="orchestrator",
        n=4,
    )
    got = [(s.kind, s.text, s.trusted) for s in signals.operator_words(core.conn)]
    assert got == [
        ("plan_comment", "Fewer files", True),
        ("ask_answer", "Use v2", True),
        ("ask_answer", "B", False),
    ]


def test_an_auto_start_is_known_by_the_tasks_started_by(core) -> None:
    fid = proposal(core, "ui", state="started")
    composed(core, finding=fid, started_by="core")
    (s,) = signals.proposal_signals(core.conn)
    assert s.auto is True


def test_follow_up_fixes_need_an_earlier_merge_within_the_window() -> None:
    def pr(task, day, *files):
        return MergedPr(task, (NOW + days(day)).isoformat(), frozenset(files))

    got = signals.fix_files(
        [
            pr("t1", 0, "a.py", "b.py"),
            pr("t2", 3, "a.py"),
            pr("t3", 5, "a.py", "c.py"),
            pr("t4", 40, "b.py"),  # too late after t1
        ]
    )
    assert got == {"a.py": ["t2", "t3"]}


def test_a_fast_forwarded_or_unreadable_merge_is_skipped(core) -> None:
    for head in ("h_ff", "h_squash", "h_fail"):
        t = composed(core)
        core.conn.execute(
            "UPDATE pr_watches SET head_sha = ?, base_ref = 'main' WHERE task_id = ?",
            (head, t),
        )

    async def merge_base(repo, a, b):
        return {"h_ff": "h_ff", "h_squash": "base1"}.get(b)

    async def changed(repo, a, b):
        return {"x.py"}

    got = asyncio.run(
        signals.merged_prs(
            core.conn,
            lambda t: Path("."),
            NOW - days(1),
            changed=changed,
            merge_base=merge_base,
        )
    )
    assert len(got) == 1 and got[0].files == {"x.py"}
