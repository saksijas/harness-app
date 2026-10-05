"""M4b scenario 3 (plan Task 18; B4, spec §8.1): a stale head.

Each world is its own test and its own entry under `worlds` in
`artifacts/m4b_stale_head.e2e.json`.

Failure modes, written down first:
(1) a head pushed after completion is shown as `current` once the cache
    window (`freshness_cache_seconds`, 60 s) has passed, or GitHub is asked
    on every read inside it;
(2) "Check now" asks GitHub again within `check_min_seconds` (10 s);
(3) the export of a stale review does not open with the stale block naming
    the PR, the field and both SHAs;
(4) staleness sends a Telegram message (only the finish notice does);
(5) stale is not sticky: a base retargeted and put back flips the review
    back to `current`, or rewrites the recorded change;
(6) a head moved while the review runs is missed at the finish (the notice
    says "ready" and the review `current`);
(7) a GitHub error at the finish is read as `current` (must be `unknown`,
    with the "ready" text that says GitHub could not be checked), or
    `unknown` is sticky like stale;
(8) anything is written to GitHub (forbidden gh calls, moved remote refs).
"""

from datetime import timedelta

from tests.e2e import m4_harness
from tests.e2e.m4b_harness import (
    StackAgents,
    StackWorld,
    export_md,
    get_stack,
    post_stack,
    pr_view_calls,
    review_through,
    stack_call,
)

ARTIFACT = "m4b_stale_head"
LOCK_C = "import threading\n\n_LOCK = threading.RLock()\n"
ROUTES_D = "def post_queue(task_id: str) -> int:\n    return 202\n"


def _world(tmp_path, monkeypatch) -> tuple[StackWorld, StackAgents]:
    w = StackWorld(tmp_path, monkeypatch)
    w.start()
    return w, StackAgents(w)


def _later(w: StackWorld, seconds: int) -> None:
    w.clock.advance(timedelta(seconds=seconds))


def _fresh(body: dict) -> dict:
    s = body["snapshot"]
    return {"freshness": s["freshness"], "changes": s["changes"]}


def _end(w: StackWorld, world: str) -> None:
    assert w.forbidden_gh_calls() == []  # (8)
    assert w.remote_refs_unchanged()
    w.record("end", gh_calls=w.gh_call_shapes(),
             forbidden_gh_calls=w.forbidden_gh_calls(),
             remote_refs_unchanged=w.remote_refs_unchanged())  # fmt: skip
    m4_harness.write_world_artifact(w, ARTIFACT, world)


def _complete(w: StackWorld, a: StackAgents, **kw) -> dict:
    resp = post_stack(w)
    assert resp.status_code == 201, resp.text
    review_through(w, a, **kw)
    return get_stack(w)


def test_m4b_stale_head(tmp_path, monkeypatch):
    w, a = _world(tmp_path, monkeypatch)
    try:
        done = _complete(w, a)
        assert done["snapshot"]["workflow_status"] == "completed"
        assert _fresh(done) == {"freshness": "current", "changes": []}
        texts = w.telegram_settled()
        assert len(texts) == 1 and texts[0].startswith("Stack review ready: ")
        w.record("completed", **_fresh(done), telegram=texts)

        old = w.remote.sha(12)
        new = w.remote.push_to(12, {"core/lock.py": LOCK_C}, "b: re-entrant lock")
        calls = pr_view_calls(w)
        _later(w, 59)  # (1) inside the cache window: no GitHub read
        assert _fresh(get_stack(w)) == {"freshness": "current", "changes": []}
        assert pr_view_calls(w) == calls
        _later(w, 2)  # 61 s after the finish check
        stale = get_stack(w)
        change = {"pr": 12, "field": "head", "was": old, "now": new}
        assert _fresh(stale) == {"freshness": "stale", "changes": [change]}
        assert pr_view_calls(w) == calls + 3  # one round: a view per PR
        w.record("read after 61 s", **_fresh(stale))

        lines = export_md(w).splitlines()  # (3)
        assert lines[0].startswith("## Switchboard stack review: ")
        stale_at = next(i for i, x in enumerate(lines) if x.startswith("> "))
        assert stale_at == 4, lines[:6]  # the first block after the header
        assert lines[4].startswith("> **Stale:** PR #12 head ")
        assert old[:7] in lines[4] and new[:7] in lines[4]
        w.record("export", stale_line=lines[4])

        calls = pr_view_calls(w)
        _later(w, 9)  # (2) Check now inside check_min_seconds: no GitHub read
        r = stack_call(w, "check")
        # M4b final fix 10 (deliberate): a visible 429 that says when to retry.
        assert r.status_code == 429, r.text
        assert r.json()["detail"]["fix"] == "try again in 1 s"
        assert pr_view_calls(w) == calls
        assert _fresh(get_stack(w))["freshness"] == "stale"
        _later(w, 2)  # 11 s: Check now asks GitHub; stale stays
        r = stack_call(w, "check")
        assert r.status_code == 200, r.text
        assert pr_view_calls(w) == calls + 3
        assert _fresh(r.json()) == {"freshness": "stale", "changes": [change]}
        assert w.telegram_settled() == texts  # (4) no new message
        w.record("check now", **_fresh(r.json()), telegram=w.telegram_texts())
        _end(w, "head")
    finally:
        w.stop()


def test_m4b_stale_base_sticks(tmp_path, monkeypatch):
    w, a = _world(tmp_path, monkeypatch)
    try:
        done = _complete(w, a)
        assert done["snapshot"]["freshness"] == "current"
        w.remote.set_base(13, "main")  # (5) retargeted on GitHub
        _later(w, 61)
        stale = get_stack(w)
        change = {"pr": 13, "field": "base", "was": "stack-b", "now": "main"}
        assert _fresh(stale) == {"freshness": "stale", "changes": [change]}
        w.record("retargeted", **_fresh(stale))
        w.remote.set_base(13, "stack-b")  # put back: still stale
        _later(w, 61)
        calls = pr_view_calls(w)
        back = get_stack(w)
        assert pr_view_calls(w) == calls + 3  # GitHub was asked again
        assert _fresh(back) == {"freshness": "stale", "changes": [change]}
        w.record("put back", **_fresh(back))
        _end(w, "base_sticks")
    finally:
        w.stop()


def test_m4b_stale_during_review(tmp_path, monkeypatch):
    w, a = _world(tmp_path, monkeypatch)
    try:
        moved: dict[str, str] = {}

        def push_after(n: int) -> None:
            if n == 12:  # (6) #13 moves after #12's review, before the combined
                moved["old"] = w.remote.sha(13)
                moved["new"] = w.remote.push_to(13, {"api/routes.py": ROUTES_D},
                                                "c: simpler")  # fmt: skip

        done = _complete(w, a, after_pr=push_after)
        change = {"pr": 13, "field": "head", "was": moved["old"], "now": moved["new"]}
        assert _fresh(done) == {"freshness": "stale", "changes": [change]}
        texts = w.telegram_settled()
        assert len(texts) == 1
        assert texts[0].startswith(
            "Stack review of octo/app #11, #12, #13 finished, but PR #13 changed "
            "during it: the results are stale. Rerun: "
        )
        assert done["snapshot"]["prs"][2]["head_sha"] == moved["old"]  # reviewed
        w.record("completed stale", **_fresh(done), telegram=texts)
        _end(w, "during")
    finally:
        w.stop()


def test_m4b_freshness_unknown(tmp_path, monkeypatch):
    w, a = _world(tmp_path, monkeypatch)
    try:

        def github_down() -> None:  # (7) the finish check fails
            w.set_gh(fail={"view": "error"})

        done = _complete(w, a, before_combined_finish=github_down)
        assert _fresh(done) == {
            "freshness": "unknown",
            "changes": [{"field": "error", "now": "GhFailed"}],
        }
        texts = w.telegram_settled()
        assert len(texts) == 1
        assert texts[0].startswith(
            "Stack review ready: octo/app #11, #12, #13 — 0 critical, 1 important, "
            "0 cross-stack. (GitHub could not be checked: the PRs may have changed) "
        )
        lines = export_md(w).splitlines()
        assert lines[4] == (
            "> Freshness could not be checked; the PRs may have changed."
        )
        w.record("completed unknown", **_fresh(done), telegram=texts,
                 export_line=lines[4])  # fmt: skip
        w.set_gh(fail={})  # GitHub back: unknown is not sticky
        _later(w, 61)
        back = get_stack(w)
        assert _fresh(back) == {"freshness": "current", "changes": []}
        w.record("github back", **_fresh(back))
        _end(w, "unknown")
    finally:
        w.stop()
