"""055 Task 1: the review conversation's settings, knob and rows (migration 39).

Failure modes, written before the code (AGENTS.md):
1. the flow is on by default, or the cap accepts a value outside 1..5;
2. the cap is not a 054 knob, or is registered with other bounds;
3. a second round at the same (PR, SHA) is stored (posting twice);
4. a finding number is reused after a later finding was added;
5. marking an item seen twice fails or counts twice.
"""

import sqlite3
from pathlib import Path

import pytest
from pydantic import ValidationError

from switchboard.config import ReviewSettings, Settings
from switchboard.core import knobs, migrations
from switchboard.review_gh import store

SHA = "a" * 40
SHA2 = "b" * 40


def _settings(**kw) -> Settings:
    return Settings(
        db_path=Path("/tmp/x.db"), worktree_root=Path("/tmp/w"),
        tailscale_login="me@example.com", **kw,
    )  # fmt: skip


def test_flag_off_and_cap_three_by_default():
    s = _settings()
    assert s.review.github_conversation is False
    assert s.review.github_rounds == 3
    with pytest.raises(ValidationError):
        ReviewSettings(github_rounds=6)
    with pytest.raises(ValidationError):
        ReviewSettings(github_rounds=0)


def test_cap_is_a_knob_one_to_five():
    k = knobs.KNOBS["review.github_rounds"]
    assert (k.min, k.max) == (1, 5)
    assert knobs.config_value(_settings(), "review.github_rounds") == 3


def test_migration_39_is_latest_or_below():
    assert 39 in [v for v, _ in migrations.MIGRATIONS]


def test_round_unique_per_pr_and_sha(core):
    with core.tx():
        r = store.add_round_tx(
            core, task_id="t_1", slug="o/r", number=12, round=1, reviewed_sha=SHA,
            verdict="changes", review_id=7, reviewer_agent="t_r", state="builder",
        )  # fmt: skip
    assert store.round_at(core.conn, "o/r", 12, SHA) == r
    with pytest.raises(sqlite3.IntegrityError), core.tx():
        store.add_round_tx(
            core, task_id="t_1", slug="o/r", number=12, round=2, reviewed_sha=SHA,
            verdict="approve", review_id=8, reviewer_agent="t_r", state="approved",
        )  # fmt: skip
    with core.tx():
        store.add_round_tx(
            core, task_id="t_1", slug="o/r", number=12, round=2, reviewed_sha=SHA2,
            verdict="approve", review_id=8, reviewer_agent="t_r", state="approved",
        )  # fmt: skip
        store.set_round_tx(core, r.id, state="done")
    assert store.latest_round(core.conn, "o/r", 12).reviewed_sha == SHA2
    assert store.round_at(core.conn, "o/r", 12, SHA).state == "done"
    assert store.changes_rounds(core.conn, "o/r", 12) == 1


def test_finding_numbers_are_never_reused(core):
    assert store.next_n(core.conn, "o/r", 12) == 1
    with core.tx():
        for _ in range(2):
            store.add_finding_tx(
                core, slug="o/r", number=12, n=store.next_n(core.conn, "o/r", 12),
                task_id="t_1", source="reviewer", severity="Important",
                path="a.py", line=3, text="x", round=1,
            )  # fmt: skip
        store.set_finding_tx(core, "o/r", 12, 1, state="accepted")
    assert store.next_n(core.conn, "o/r", 12) == 3
    assert [f.n for f in store.findings(core.conn, "o/r", 12, open_only=True)] == [2]
    assert [f.n for f in store.findings(core.conn, "o/r", 12)] == [1, 2]
    assert store.findings(core.conn, "o/r", 13) == []


def test_seen_is_idempotent(core):
    assert not store.seen(core.conn, "o/r", 12, "issue_comment:99")
    with core.tx():
        store.mark_seen_tx(core, "o/r", 12, "issue_comment:99")
        store.mark_seen_tx(core, "o/r", 12, "issue_comment:99")
    assert store.seen(core.conn, "o/r", 12, "issue_comment:99")
    assert not store.seen(core.conn, "o/r", 13, "issue_comment:99")
