"""P2 Task 9: a merged docs-only PR drafts builds for the plans it added.

The ways this fails, written before the code (each is pinned below):
1. a plan that was already built gets a second delivery (an execution record
   links it, or a task's brief mentions its path);
2. a PR that touches code (`switchboard/`) is treated as a docs PR;
3. a restart or a second run after the merge makes a second draft or a
   second notice;
4. a changed spec with no plan is silently dropped, or gets a delivery;
5. the draft carries plan text (the request must only point at the path);
6. a PR whose file list hit gh's cap is treated as docs-only.
"""

from switchboard.core.store import iso
from switchboard.prwatch import gh_reads, merge_next, store
from tests.e2e.m4_harness import commit_files, git, write_world_artifact
from tests.e2e.p2_harness import P2World

ARTIFACT = "p2_merge_next"
PLANS = "docs/superpowers/plans"
BUILT = "2026-10-20-built-thing"
FRESH = "2026-10-21-fresh-thing"
SPEC = "docs/superpowers/specs/2026-10-21-fresh-thing-design.md"
SECRET_PLAN_TEXT = "STEP-ONE-PLAN-BODY-MARKER"


def push_docs(w: P2World, files: dict[str, str], message: str) -> str:
    """Commit `files` to the 'GitHub' remote's main; the merge commit."""
    sha = commit_files(w.src, files, message, w.clock)
    git("push", "-q", str(w.bare), "main", cwd=w.src)
    return sha


def merge(w: P2World, number: int, sha: str, paths: list[str]) -> None:
    w.pr_read(
        number,
        state="MERGED",
        mergedAt="2026-10-05T10:00:00Z",
        mergeCommit={"oid": sha},
        files=[{"path": p} for p in paths],
    )


def tasks(w: P2World) -> list[dict]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT t.title, t.body, wf.status FROM tasks t"
            " JOIN workflows wf ON wf.task_id = t.id ORDER BY t.rowid"
        ).fetchall()
    )
    return [dict(r) for r in rows]


def test_docs_merge_creates_draft_builds(tmp_path, monkeypatch):
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        # PR 5: a spec, a built plan with its execution record, a fresh plan.
        files = {
            SPEC: "# spec\n",
            f"{PLANS}/{BUILT}.md": f"# built\n{SECRET_PLAN_TEXT}\n",
            f"{PLANS}/{BUILT}-execution.md": f"Built from [plan]({BUILT}.md).\n",
            f"{PLANS}/{FRESH}.md": f"# fresh\n{SECRET_PLAN_TEXT}\n",
            f"{PLANS}/README.md": "index\n",
        }
        sha = push_docs(w, files, "docs: spec and plans")
        w.pr_read(5)
        watch5 = w.watch_manual(5)
        w.poll()
        w.record("1 watched, still open", notices=w.notices(), tasks=tasks(w))
        assert tasks(w) == [] and w.notices() == []

        merge(w, 5, sha, list(files))
        w.advance(5)
        assert w.poll() == [watch5]
        (draft,) = tasks(w)
        assert draft["title"] == f"Build {FRESH}" and draft["status"] == "draft"
        assert f"{PLANS}/{FRESH}.md" in draft["body"]
        assert SECRET_PLAN_TEXT not in draft["body"]
        assert len(w.notices()) == 2  # the merge notice, then this one
        notice = w.notices()[-1]
        assert f"Build {FRESH}" in notice and BUILT not in notice
        assert "No plan yet: 2026-10-21-fresh-thing-design.md" in notice
        keys = w.call(
            lambda: [
                r["key"]
                for r in w.core.conn.execute(
                    "SELECT key FROM pr_watch_notices WHERE watch_id = ?", (watch5,)
                ).fetchall()
            ]
        )
        assert f"next:{sha[:7]}" in keys
        w.record("2 merged docs PR: one draft, one notice", tasks=tasks(w),
                 notices=w.notices(), keys=sorted(keys))  # fmt: skip

        # PR 6 touches code: no draft.
        code_files = [f"{PLANS}/{FRESH}-v2.md", "switchboard/src/x.py"]
        sha6 = push_docs(w, {code_files[0]: "# v2\n"}, "docs and code")
        w.pr_read(6)
        watch6 = w.watch_manual(6)
        w.poll()
        merge(w, 6, sha6, code_files)
        w.advance(5)
        assert watch6 in w.poll()
        assert len(tasks(w)) == 1
        w.record("3 a merge touching code: no new draft", tasks=tasks(w),
                 notices=w.notices())  # fmt: skip

        # A restart, then the hook again for PR 5: no second draft or notice.
        w.restart()
        stopped = w.call(store.get_watch, w.core.conn, watch5)
        before = list(w.notices())
        assert stopped is not None and stopped.state == "stopped"
        again = w.call(merge_next.on_merged, w.core, stopped, now=w.clock())
        assert again == [] and len(tasks(w)) == 1 and w.notices() == before
        w.record("4 restart and rerun: nothing new", tasks=tasks(w),
                 notices=w.notices(), at=iso(w.clock()))  # fmt: skip
        write_world_artifact(w, ARTIFACT, "docs_merge")
    finally:
        w.stop()


def test_capped_file_list_is_skipped_and_said(tmp_path, monkeypatch):
    """Failure mode 6: 100 files is gh's cap; the list may be cut, so nothing
    is drafted and the notice says so."""
    w = P2World(tmp_path, monkeypatch)
    w.start()
    try:
        names = [f"docs/notes/n{i}.md" for i in range(gh_reads.FILES_CAP - 1)]
        names.append(f"{PLANS}/{FRESH}.md")
        sha = push_docs(w, {n: "x\n" for n in names}, "docs: many")
        w.pr_read(7)
        w.watch_manual(7)
        w.poll()
        merge(w, 7, sha, names)
        w.advance(5)
        w.poll()
        assert tasks(w) == []
        assert len(w.notices()) == 2
        notice = w.notices()[-1]
        assert "did not look for plans" in notice
        w.record("1 capped list: no draft, notice says why", tasks=tasks(w),
                 notices=w.notices())  # fmt: skip
        write_world_artifact(w, ARTIFACT, "capped")
    finally:
        w.stop()
