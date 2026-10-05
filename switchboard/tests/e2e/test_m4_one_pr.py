# switchboard/tests/e2e/test_m4_one_pr.py (Task 22)
"""Exactly one PR (spec §17 scenario 7; §8.3).

Failure modes: a lost `gh pr create` response leading to a second PR; a
pre-existing PR by someone else adopted or duplicated; a push repeated (or
forced) when the remote already has the candidate SHA; a target branch
rewritten after review publishing anyway (plan review C1); any push other
than `<reviewed sha>:refs/heads/sb/<task>`.

Each test is one world; its transcript is `worlds.<name>` of
`artifacts/m4_one_pr.e2e.json` (`write_world_artifact`)."""

import asyncio

from switchboard.workflow import gitops, publication, records
from tests.e2e.m4_harness import (
    T22_SNAPSHOT_KEYS,
    Agents,
    World,
    admit_to_review,
    bare_reflog,
    enable_bare_reflog,
    gh_calls,
    git,
    write_world_artifact,
)

ARTIFACT_KEYS = (
    "m4_one_pr",
    (
        "worlds",
        "steps",
        "candidates",
        "validations",
        "verdicts",
        "ops",
        "prs",
        "telegram",
        "cycles",
    ),
)


async def _no_sleep(_seconds: float) -> None:
    await asyncio.sleep(0)


def _fast(monkeypatch) -> None:
    """Publication's backoff does not slow the test (the order is kept)."""
    monkeypatch.setattr(publication.PublishStep, "sleep", staticmethod(_no_sleep))


def _ops(w: World) -> dict[str, records.PublicationOp]:
    return {o.kind: o for o in w.call(records.ops_of, w.core, w.wf_id)}


def _push_is_exact(w: World, f: dict) -> dict:
    """The push op carried exactly the reviewed SHA to sb/<task>, no force."""
    push = _ops(w)["push"]
    branch = f"sb/{f['task']}"
    assert push.request["refspec"] == f"{f['head']}:refs/heads/{branch}"
    assert not push.request["refspec"].startswith("+")
    assert push.request["url"] == "https://github.com/octo/app.git"
    return {"refspec": push.request["refspec"], "url": push.request["url"]}


def _snap(w: World) -> dict:
    snap = w.snapshot()
    return {k: snap[k] for k in T22_SNAPSHOT_KEYS}


def test_m4_one_pr_timeout_after_create(tmp_path, monkeypatch):
    """(a) `gh pr create` creates the PR and its response is lost (the
    runner's timeout, patched short) -> op `uncertain` -> the next pass
    lists and adopts it: one PR, one create call, receipt adopted."""
    _fast(monkeypatch)
    monkeypatch.setattr(publication, "CREATE_TIMEOUT", 3.0)
    w = World(tmp_path, monkeypatch)
    enable_bare_reflog(w)
    w.start()
    try:
        a = Agents(w)
        f = admit_to_review(w, a, "One PR after a lost create")
        w.set_gh(fail={"create": "timeout_after_create"})
        a.review(f["review_run"], verdict="approved")
        a.finish(f["review_run"])
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.settle()
        prs = w.prs()
        assert len(prs) == 1
        assert prs[0]["headRefOid"] == f["head"]
        assert prs[0]["author"]["login"] == "sb-bot"
        assert len(gh_calls(w, "pr", "create")) == 1
        ops = _ops(w)
        pr_op = ops["pr"]
        assert pr_op.state == "succeeded" and pr_op.attempts == 1
        assert pr_op.receipt is not None and pr_op.receipt["adopted"] is True
        assert pr_op.receipt["head_sha"] == f["head"]
        assert "timed out" in (pr_op.error or "")
        assert ops["push"].receipt["adopted"] is False
        refspec = _push_is_exact(w, f)
        branch = f"sb/{f['task']}"
        assert w.remote_sha(branch) == f["head"]
        assert bare_reflog(w, branch) == [f["head"]]  # one update, ever
        task = w.api("GET", f"/api/tasks/{f['task']}").json()
        assert task["status"] == "done"
        texts = w.telegram_texts()
        assert len(texts) == 2 and texts[0] == w.first_line(f["gate"])
        assert texts[1].startswith("PR opened: ")
        w.record(
            "lost create response -> uncertain -> listed and adopted",
            task=f["task"],
            head=f["head"],
            pr_op={
                "state": pr_op.state,
                "attempts": pr_op.attempts,
                "adopted": pr_op.receipt["adopted"],
                "error": pr_op.error,
            },
            push=refspec,
            create_calls=len(gh_calls(w, "pr", "create")),
            remote_reflog=bare_reflog(w, branch),
            task_status=task["status"],
            **_snap(w),
        )
        write_world_artifact(w, "m4_one_pr", "timeout_after_create")
    finally:
        w.stop()


def test_m4_one_pr_foreign_pr(tmp_path, monkeypatch):
    """(b) an open PR for sb/<task> by someone-else already exists ->
    failure question `pr_refused` (manual, cancel); never adopted, never a
    second PR, never a create call. (Same-repository head: the security
    fix's fork filter keeps such a PR blocking.)"""
    _fast(monkeypatch)
    w = World(tmp_path, monkeypatch)
    enable_bare_reflog(w)
    w.start()
    try:
        a = Agents(w)
        f = admit_to_review(w, a, "One PR beside a foreign PR")
        branch = f"sb/{f['task']}"
        foreign = {
            "number": 1,
            "url": "https://github.com/octo/app/pull/1",
            "repo": "octo/app",
            "state": "OPEN",
            "isDraft": False,
            "headRefOid": "0" * 40,
            "author": {"login": "someone-else"},
            "head": branch,
            "base": "main",
            "title": "Theirs",
            "body": "",
        }
        w.set_gh(prs=[foreign], next=2)
        a.review(f["review_run"], verdict="approved")
        a.finish(f["review_run"])
        q = w.wait(
            lambda: (q := w.question()) and q["kind"] == "failure" and q, "pr_refused"
        )
        assert q["body"]["error_kind"] == "pr_refused"
        assert q["body"]["actions"] == ["manual", "cancel"]
        assert "someone-else" in q["body"]["detail"]
        prs = w.prs()
        assert len(prs) == 1 and prs[0]["author"]["login"] == "someone-else"
        assert gh_calls(w, "pr", "create") == []
        ops = _ops(w)
        assert ops["pr"].state == "failed" and ops["pr"].receipt is None
        assert ops["push"].state == "succeeded"
        refspec = _push_is_exact(w, f)
        assert bare_reflog(w, branch) == [f["head"]]
        assert w.workflow()["status"] == "waiting_operator"
        task = w.api("GET", f"/api/tasks/{f['task']}").json()
        assert task["status"] not in ("done", "cancelled")
        texts = w.telegram_texts()
        assert len(texts) == 2
        assert texts[1] == w.first_line(q)
        w.record(
            "a foreign open PR for the branch -> pr_refused",
            task=f["task"],
            head=f["head"],
            question={
                "id": q["id"],
                "error_kind": q["body"]["error_kind"],
                "actions": q["body"]["actions"],
                "detail": q["body"]["detail"],
            },
            pr_op_error=ops["pr"].error,
            push=refspec,
            create_calls=0,
            remote_reflog=bare_reflog(w, branch),
            workflow=w.workflow()["status"],
            **_snap(w),
        )
        write_world_artifact(w, "m4_one_pr", "foreign_pr")
    finally:
        w.stop()


def _push_from_harness(w: World, sha: str, branch: str) -> None:
    """The candidate SHA reaches the remote branch outside the daemon."""
    git("push", "-q", str(w.bare), f"{sha}:refs/heads/{branch}", cwd=w.repo_path)


def test_m4_one_pr_push_adopted(tmp_path, monkeypatch):
    """(c) the remote already has the candidate SHA on sb/<task> (the
    harness pushed it) and the daemon's push response is lost (its push
    reports a failure without reaching the remote) -> `uncertain` ->
    `ls-remote` finds the SHA -> adopted; no second push, the bare repo's
    reflog holds the harness's single update."""
    _fast(monkeypatch)
    w = World(tmp_path, monkeypatch)
    enable_bare_reflog(w)
    w.start()
    try:
        a = Agents(w)
        f = admit_to_review(w, a, "One push when the remote has it")
        branch = f"sb/{f['task']}"
        _push_from_harness(w, f["head"], branch)
        assert bare_reflog(w, branch) == [f["head"]]
        pushes: list[str] = []
        real_push = gitops.push_sha

        def lost(auth, repo, slug, sha, br):
            pushes.append(sha)
            if len(pushes) == 1:
                return gitops.Pushed(
                    False, "fatal: the remote end hung up unexpectedly"
                )
            return real_push(auth, repo, slug, sha, br)

        monkeypatch.setattr(gitops, "push_sha", lost)
        a.review(f["review_run"], verdict="approved")
        a.finish(f["review_run"])
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.settle()
        ops = _ops(w)
        push = ops["push"]
        assert push.state == "succeeded" and push.attempts == 1
        assert push.receipt["adopted"] is True and push.receipt["sha"] == f["head"]
        assert pushes == [f["head"]]  # never pushed again after the adoption
        assert bare_reflog(w, branch) == [f["head"]]  # no second update
        refspec = _push_is_exact(w, f)
        prs = w.prs()
        assert len(prs) == 1 and prs[0]["headRefOid"] == f["head"]
        w.record(
            "remote already at the candidate; lost push response -> adopted",
            task=f["task"],
            head=f["head"],
            push_op={
                "state": push.state,
                "attempts": push.attempts,
                "adopted": push.receipt["adopted"],
                "error": push.error,
            },
            push=refspec,
            push_calls=len(pushes),
            remote_reflog=bare_reflog(w, branch),
            **_snap(w),
        )
        write_world_artifact(w, "m4_one_pr", "push_adopted")
    finally:
        w.stop()


def test_m4_one_pr_push_already_there(tmp_path, monkeypatch):
    """(c') the remote already has the candidate SHA and the push op is
    still `pending` (never dispatched): spec §8.3 reconciles only an op that
    was dispatched, so Core pushes the same SHA once (exit 0, nothing to
    update, receipt `adopted: false`) - the remote is not updated a second
    time (reflog) and nothing is forced. Recorded as a deviation from the
    plan's "adopted by ls-remote without a push" wording (Task 22 report)."""
    _fast(monkeypatch)
    w = World(tmp_path, monkeypatch)
    enable_bare_reflog(w)
    w.start()
    try:
        a = Agents(w)
        f = admit_to_review(w, a, "One update when the remote has it")
        branch = f"sb/{f['task']}"
        _push_from_harness(w, f["head"], branch)
        a.review(f["review_run"], verdict="approved")
        a.finish(f["review_run"])
        w.wait(lambda: w.workflow()["status"] == "delivered", "delivered", 60)
        w.settle()
        push = _ops(w)["push"]
        assert push.state == "succeeded" and push.attempts == 1
        assert push.receipt["sha"] == f["head"]
        assert bare_reflog(w, branch) == [f["head"]]
        assert len(w.prs()) == 1
        w.record(
            "remote already at the candidate; pending op -> one no-op push",
            task=f["task"],
            head=f["head"],
            push_op={
                "state": push.state,
                "attempts": push.attempts,
                "adopted": push.receipt["adopted"],
            },
            push=_push_is_exact(w, f),
            remote_reflog=bare_reflog(w, branch),
            **_snap(w),
        )
        write_world_artifact(w, "m4_one_pr", "push_already_there")
    finally:
        w.stop()


def test_m4_one_pr_target_rewritten(tmp_path, monkeypatch):
    """Plan review C1: after the review, `main` on the remote is rewritten
    to a history without the candidate's base -> `publish_preconditions`
    question (manual, cancel); nothing pushed, no op row, no PR."""
    _fast(monkeypatch)
    w = World(tmp_path, monkeypatch)
    enable_bare_reflog(w)
    w.start()
    try:
        a = Agents(w)
        f = admit_to_review(w, a, "No push onto a rewritten target")
        branch = f"sb/{f['task']}"
        # Someone force-pushes an unrelated history to main.
        git("checkout", "-q", "--orphan", "rewrite", cwd=w.src)
        git("rm", "-rq", "--cached", ".", cwd=w.src)
        (w.src / "REWRITE.md").write_text("rewritten\n")
        git("add", "REWRITE.md", cwd=w.src)
        git("commit", "-q", "-m", "rewrite", cwd=w.src, clock=w.clock)
        rewritten = git("rev-parse", "HEAD", cwd=w.src)
        git("push", "-q", "--force", str(w.bare), "rewrite:refs/heads/main",
            cwd=w.src)  # fmt: skip
        assert w.remote_sha("main") == rewritten != w.seed_sha
        a.review(f["review_run"], verdict="approved")
        a.finish(f["review_run"])
        q = w.wait(
            lambda: (q := w.question()) and q["kind"] == "failure" and q,
            "publish_preconditions",
        )
        assert q["body"]["error_kind"] == "publish_preconditions"
        assert q["body"]["actions"] == ["manual", "cancel"]
        assert "nothing was pushed" in q["body"]["detail"]
        assert w.remote_sha(branch) is None
        assert bare_reflog(w, branch) == []
        assert _ops(w) == {}
        assert w.prs() == [] and gh_calls(w, "pr", "create") == []
        w.record(
            "target rewritten after review -> refused before any push",
            task=f["task"],
            head=f["head"],
            rewritten_main=rewritten,
            question={
                "error_kind": q["body"]["error_kind"],
                "actions": q["body"]["actions"],
                "detail": q["body"]["detail"],
            },
            remote_branch=w.remote_sha(branch),
            **_snap(w),
        )
        write_world_artifact(w, "m4_one_pr", "target_rewritten")
    finally:
        w.stop()
