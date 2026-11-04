"""Review-outcome learning Task 1: the outcome of each finding of an ended
055 review conversation (review_gh/learn.py; spec 2026-11-04-review-outcome-
learning D1-D5).

Failure modes, written before the code (AGENTS.md):
1. a finding disagreed, followed up and then fixed is counted withdrawn (the
   last answer must win);
2. an approve that sweeps an unanswered finding is counted fixed;
3. a late finding that was withdrawn counts as a miss (it was no defect);
4. a git diff that fails makes a finding late (or raises);
5. recording twice (approve, then merge) duplicates rows;
6. the reviewer's runtime, account or 038 fallback is lost.
"""

from dataclasses import replace

import pytest

from switchboard.core.store import iso
from switchboard.review_gh import learn, store
from switchboard.review_gh.store import Finding

SLUG, NUM = "octo/app", 7
SHA1, SHA2, SHA3 = "a" * 40, "b" * 40, "c" * 40

BASE = Finding(
    slug=SLUG, number=NUM, n=1, task_id="t", source="reviewer",
    severity="Important", path="app/x.py", line=1, text="x", comment_id=None,
    state="accepted", answer_kind="delta", answer_sha=None, answer_text=None,
    round=1,
)  # fmt: skip


@pytest.mark.parametrize(
    ("path", "kind"),
    [
        (None, "none"),
        ("app/login.py", "code"),
        ("tests/test_login.py", "test"),
        ("app/test_x.py", "test"),
        ("web/src/a.test.tsx", "test"),
        ("pkg/x_test.go", "test"),
        ("docs/a.txt", "docs"),
        ("README.md", "docs"),
        ("config/app.yaml", "config"),
        ("pyproject.toml", "config"),
        ("uv.lock", "config"),
    ],
)
def test_file_kind(path, kind):
    assert learn.file_kind(path) == kind


@pytest.mark.parametrize(
    ("state", "answer", "late", "want"),
    [
        ("accepted", "delta", False, ("fixed", "fixed")),
        ("accepted", "disagree", False, ("withdrawn", "withdrawn")),
        ("accepted", None, False, ("withdrawn", "withdrawn")),
        ("open", None, False, ("stood", "stood")),
        ("answered", "delta", False, ("stood", "stood")),
        ("accepted", "delta", True, ("late", "fixed")),
        ("open", None, True, ("late", "stood")),
        ("accepted", "disagree", True, ("withdrawn", "withdrawn")),
    ],
)
def test_classify(state, answer, late, want):
    f = replace(BASE, state=state, answer_kind=answer)
    assert learn.classify(f, late) == want


def _task(core, config, title):
    return core.create_task(title, config.repos[0].alias).id


def _agent(core, parent, agent_id, ordinal, runtime, account):
    core.conn.execute(
        "INSERT INTO compose_agents (agent_id, task_id, ordinal, capability,"
        " runtime, account, state, brief_digest, created_at)"
        " VALUES (?, ?, ?, 'review', ?, ?, 'idle', 'd', ?)",
        (agent_id, parent, ordinal, runtime, account, iso(core.clock())),
    )


def _seed(core, config):
    """Round 1 (codex) raised #1 on app/x.py and #2 on app/y.py; the builder
    fixed #1 and disagreed with #2; round 2 (claude, a 038 fallback) accepted
    both and raised #3 on app/y.py (unchanged) and #4 on app/x.py (changed);
    round 3 approved with #3 fixed and #4 never answered."""
    t = _task(core, config, "Add login")
    r1, r2 = _task(core, config, "review 1"), _task(core, config, "review 2")
    with core.tx():
        _agent(core, t, r1, 1, "codex", "cx1")
        _agent(core, t, r2, 2, "claude", None)
        core._event("task", r2, "compose.review_fallback", cause="out")
        for rnd, sha, who, verdict, state in (
            (1, SHA1, r1, "changes", "done"),
            (2, SHA2, r2, "changes", "done"),
            (3, SHA3, r2, "approve", "approved"),
        ):
            store.add_round_tx(
                core, task_id=t, slug=SLUG, number=NUM, round=rnd, reviewed_sha=sha,
                verdict=verdict, review_id=rnd, reviewer_agent=who, state=state,
            )  # fmt: skip
        for n, path, rnd, answer in (
            (1, "app/x.py", 1, "delta"),
            (2, "app/y.py", 1, "disagree"),
            (3, "app/y.py", 2, "delta"),
            (4, "app/x.py", 2, None),
        ):
            store.add_finding_tx(
                core, slug=SLUG, number=NUM, n=n, task_id=t, source="reviewer",
                severity="Important" if n != 2 else "Minor", path=path, line=1,
                text=f"finding {n}", round=rnd, state="accepted", answer_kind=answer,
            )  # fmt: skip
    return t, r1, r2


async def _changed(path, a, b):
    assert (a, b) == (SHA1, SHA2)
    return {"app/x.py"}


def _rows(core):
    return {
        r["n"]: dict(r)
        for r in core.conn.execute("SELECT * FROM review_outcomes ORDER BY n")
    }


async def test_record_outcomes_and_reviewers(core, config):
    _seed(core, config)
    assert await learn.record(core, config, SLUG, NUM, "approved", git=_changed) == 4
    rows = _rows(core)
    assert {n: r["outcome"] for n, r in rows.items()} == {
        1: "fixed", 2: "withdrawn", 3: "late", 4: "withdrawn",
    }  # fmt: skip
    assert rows[3]["resolution"] == "fixed" and rows[3]["late_basis"] == "git"
    assert rows[4]["late"] == 0 and rows[1]["late_basis"] == "n/a"
    assert (rows[1]["reviewer_runtime"], rows[1]["reviewer_account"]) == (
        "codex",
        "cx1",
    )
    assert rows[1]["fallback"] == 0
    assert (rows[3]["reviewer_runtime"], rows[3]["fallback"]) == ("claude", 1)
    assert rows[2]["file_kind"] == "code" and rows[2]["severity"] == "Minor"
    assert rows[1]["pr_url"] == f"https://github.com/{SLUG}/pull/{NUM}"
    conv = core.conn.execute("SELECT * FROM review_conversations").fetchall()
    assert len(conv) == 1 and conv[0]["rounds"] == 3
    assert conv[0]["ended"] == "approved" and conv[0]["merged"] == 0
    assert conv[0]["reviewer_runtime"] == "claude"


async def test_git_failing_is_never_late(core, config):
    _seed(core, config)

    async def broken(path, a, b):
        return None

    await learn.record(core, config, SLUG, NUM, "approved", git=broken)
    rows = _rows(core)
    assert rows[3]["outcome"] == "fixed" and rows[3]["late_basis"] == "unknown"


async def test_recording_again_at_merge_replaces(core, config):
    _seed(core, config)
    await learn.record(core, config, SLUG, NUM, "approved", git=_changed)
    with core.tx():
        store.set_finding_tx(core, SLUG, NUM, 4, state="open")
    await learn.record(core, config, SLUG, NUM, "merged", git=_changed)
    rows = _rows(core)
    assert len(rows) == 4 and rows[4]["outcome"] == "stood"
    assert {r["ended"] for r in rows.values()} == {"merged"}
    conv = core.conn.execute("SELECT * FROM review_conversations").fetchall()
    assert len(conv) == 1 and conv[0]["merged"] == 1


async def test_no_conversation_records_nothing(core, config):
    assert await learn.record(core, config, SLUG, 99, "merged", git=_changed) == 0
    assert core.conn.execute("SELECT * FROM review_conversations").fetchall() == []
