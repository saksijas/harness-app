"""M4 Task 15: publication - the journal, the SHA push, create-or-adopt PR,
reconciliation and "delivered" - over the `world` fixture: real git, a bare
"GitHub" remote behind `insteadOf` in Switchboard's remote gitconfig, the
fake `gh` (live heads through FAKE_GH_REMOTES), rows by raw SQL
(`world.publishable`, plan review I14). `PublishStep.sleep` is a no-op.

Failure modes, written down before the tests:
(1) a push that succeeded but whose response was lost (`attempted` /
    `uncertain`, also across a restart) is pushed again instead of being
    adopted through ls-remote;
(2) a remote branch at a foreign SHA (not an ancestor of ours) is forced, or
    retried, instead of a `push_refused` question; an ancestor (our own
    earlier push) is not fast-forwarded;
(3) `gh pr create` that timed out after creating is retried blindly: two PRs;
(4) a PR for the branch by someone else, or closed/merged, does not stop
    publication (a second PR, or adopting theirs);
(5) a ref name is pushed instead of the candidate's SHA (a worker moving
    sb/<task> after freeze changes what is published);
(6) the PR opens as a draft by default, ready with `publish.draft: true`, or
    ready for a not-approved publish; its body does not start with "Not
    approved by review";
(7) after the receipt: the workflow is not `delivered`, the task not `done`,
    the build worktree not released or the branch deleted, the "PR opened"
    notice missing, sent twice, or lost by a crash after deliver_tx (I10);
(8) base moved with conflicts publishes without asking; `publish_anyway` or
    `rebuild` cannot be carried out;
(9) preconditions failing (a digest mismatch, a candidate that is not
    approved) still push;
(10) an external call happens before its op row is `attempted` in a
    committed transaction; a crash leaves `attempted` rows that block
    close/cancel forever;
(11) a target branch rewritten so the candidate's base is not in it is
    pushed to (C1);
(12) a not-approved draft that changes agent configuration publishes
    without an explicit operator `allow` (I6);
(13) a rebuild after a partial push tells the builder to rebase (rewriting
    what is on GitHub); a non-descendant head on top of our own push is
    reported as a foreign commit;
(14) `push_failed` / `pr_failed` offer a `retry_step` that cannot be carried
    out (I12);
(15) the task is closed while publication backs off between attempts and
    Core still creates the PR afterwards.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest

from switchboard.config import PublishConfig
from switchboard.workflow import gitops, publication, records, transitions
from tests import workflow_fixtures
from tests.test_worktrees import _ENV
from tests.workflow_fixtures import DIGEST, GIT_ID, commit_file

world = workflow_fixtures.world


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch):
    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(publication.PublishStep, "sleep", staticmethod(no_sleep))


def _ops(w, wf_id: str) -> dict[str, records.PublicationOp]:
    return {op.kind: op for op in records.ops_of(w.core, wf_id)}


def _events(w, wf_id: str, kind: str) -> list[dict]:
    """The workflow's events of `kind` as {"data": <the event's fields>}."""
    return [
        {"data": e} for e in w.core.events_for("workflow", wf_id) if e["kind"] == kind
    ]


def _count_pushes(monkeypatch) -> list[str]:
    """A spy (not a fake): every gitops.push_sha call still runs."""
    calls: list[str] = []
    real = gitops.push_sha

    def spy(auth, repo, slug, sha, branch):
        calls.append(sha)
        return real(auth, repo, slug, sha, branch)

    monkeypatch.setattr(gitops, "push_sha", spy)
    return calls


def _clone_branch(w, branch: str) -> str:
    return subprocess.run(
        ["git", "rev-parse", f"refs/heads/{branch}"],
        cwd=w.repo.path,
        capture_output=True,
        text=True,
        check=True,
        env=_ENV,
    ).stdout.strip()


def _core_notices(w) -> list[str]:
    rows = w.core.conn.execute(
        "SELECT text FROM messages WHERE direction = 'core_to_user' ORDER BY rowid"
    ).fetchall()
    return [r["text"] for r in rows]


# --- (5) (7) the happy path ---------------------------------------------------


async def test_publishes_exactly_the_bound_sha(world, monkeypatch):
    pushes = _count_pushes(monkeypatch)
    p = world.publishable()
    # A worker moves the branch after freeze: nothing downstream reads it.
    moved = commit_file(p.worktree, "later.txt", "late\n", "after freeze")
    await world.advance(p.wf_id)

    assert world.bare_sha(p.branch) == p.head_sha != moved
    assert pushes == [p.head_sha]
    prs = world.prs()
    assert len(prs) == 1
    pr = prs[0]
    assert pr["isDraft"] is False
    assert pr["head"] == p.branch and pr["base"] == "main"
    assert pr["title"] == "Add a health endpoint"
    assert "## Verification" in pr["body"]
    assert DIGEST in pr["body"]
    assert "Looks right; tests cover it." in pr["body"]
    assert "add health.py" in pr["body"]  # the commit subject
    # the identity block (Markdown-escaped: `_` becomes `\\_`)
    assert p.candidate_id.replace("_", "\\_") in pr["body"]

    wf = records.get_workflow(world.core, p.wf_id)
    assert wf.status == "delivered"
    assert world.core.get_task(p.task_id).status == "done"
    assert records.get_candidate(world.core, p.candidate_id).status == "published"
    assert world.step(p.step_id).state == "succeeded"
    assert not p.worktree.exists()
    assert _clone_branch(world, p.branch) == moved  # the branch is kept
    url = "https://github.com/octo/app/pull/1"
    # P1 Task 10: the agent title, a one-line summary, then the link
    [notice] = world.telegram_notices
    assert notice.startswith("PR opened: Add a health endpoint. ")
    assert notice.endswith(f" {url}")

    ops = _ops(world, p.wf_id)
    assert ops["push"].state == "succeeded" and ops["push"].attempts == 1
    assert ops["push"].request["refspec"] == f"{p.head_sha}:refs/heads/{p.branch}"
    assert ops["push"].receipt["adopted"] is False
    assert ops["pr"].state == "succeeded"
    receipt = ops["pr"].receipt
    assert receipt["url"] == url and receipt["number"] == 1
    assert receipt["head_sha"] == p.head_sha and receipt["author"] == "sb-bot"
    assert receipt["draft"] is False and receipt["not_approved"] is False
    assert receipt["adopted"] is False
    delivered = _events(world, p.wf_id, "workflow.delivered")
    assert len(delivered) == 1
    assert delivered[0]["data"]["url"] == url
    assert delivered[0]["data"]["not_approved"] is False
    assert delivered[0]["data"]["notice_message_id"] == world.notices[0]
    # (10) every op was journaled pending -> attempted -> succeeded.
    states = [
        (e["data"]["op_id"], e["data"]["state"])
        for e in _events(world, p.wf_id, "publication.op")
    ]
    for op in ops.values():
        assert [s for i, s in states if i == op.id] == [
            "pending",
            "attempted",
            "succeeded",
        ]
    # The body file is kept in the daemon-owned publication directory.
    body_file = world.engine.state_dir / "publication" / f"{ops['pr'].id}.md"
    assert body_file.read_text() == pr["body"]


# --- (1) (10) a lost push response, across a restart --------------------------


async def test_lost_push_response_is_adopted(world, monkeypatch):
    p = world.publishable()
    world.push_to_bare(p.worktree, p.head_sha, p.branch)  # it landed...
    with world.core.tx():  # ...but the daemon died before the receipt
        op = transitions.insert_op_tx(
            world.core,
            wf_id=p.wf_id,
            candidate_id=p.candidate_id,
            kind="push",
            op_key=f"push:octo/app:{p.branch}:{p.head_sha}",
            request={"refspec": f"{p.head_sha}:refs/heads/{p.branch}"},
        )
        transitions.cas_op_tx(world.core, op, ("pending",), "attempted", attempt=True)
    pushes = _count_pushes(monkeypatch)

    world.engine.recover()  # daemon start: kicks the active workflow
    await world.settle()

    assert pushes == []  # no second push
    got = records.get_op(world.core, op)
    assert got.state == "succeeded" and got.receipt["adopted"] is True
    assert got.attempts == 1
    states = [
        e["data"]["state"]
        for e in _events(world, p.wf_id, "publication.op")
        if e["data"]["op_id"] == op
    ]
    # recovery turned the dead `attempted` into `uncertain`, then adopted it
    assert states == ["pending", "attempted", "uncertain", "succeeded"]
    assert records.get_workflow(world.core, p.wf_id).status == "delivered"
    assert len(world.prs()) == 1


# --- (2) a foreign remote commit ----------------------------------------------


async def test_foreign_remote_commit_is_never_forced(world, monkeypatch):
    p = world.publishable()
    foreign = commit_file(world.src, "evil.txt", "x\n", "someone else's commit")
    world.push_to_bare(world.src, foreign, p.branch)
    pushes = _count_pushes(monkeypatch)
    await world.advance(p.wf_id)

    q = world.question(p.wf_id)
    assert q is not None and q.body["error_kind"] == "push_refused"
    assert q.body["actions"] == ["manual", "cancel"]
    assert "Switchboard did not push" in q.body["detail"]
    assert foreign[:12] in q.body["detail"]
    assert world.bare_sha(p.branch) == foreign
    assert pushes == [p.head_sha]  # one plain push, rejected, never forced
    assert _ops(world, p.wf_id)["push"].state == "failed"
    assert world.prs() == []


async def test_the_last_lost_push_response_is_adopted_not_failed(world, monkeypatch):
    """The third push lands but its response is lost: the final
    reconciliation adopts it (never `push_failed` for a branch that holds
    our SHA)."""
    real = gitops.push_sha
    calls: list[int] = []

    def flaky(auth, repo, slug, sha, branch):
        calls.append(1)
        if len(calls) == publication.PUSH_ATTEMPTS:
            real(auth, repo, slug, sha, branch)
        return gitops.Pushed(False, "connection reset")

    monkeypatch.setattr(gitops, "push_sha", flaky)
    p = world.publishable()
    await world.advance(p.wf_id)

    assert len(calls) == publication.PUSH_ATTEMPTS
    op = _ops(world, p.wf_id)["push"]
    assert op.state == "succeeded" and op.receipt["adopted"] is True
    assert records.get_workflow(world.core, p.wf_id).status == "delivered"


async def test_our_ancestor_on_the_remote_is_fast_forwarded(world):
    p1 = world.publishable()
    world.push_to_bare(p1.worktree, p1.head_sha, p1.branch)
    p2 = world.publishable(delivery=p1.delivery, files={"more.py": "x = 1\n"})
    await world.advance(p2.wf_id)
    assert world.bare_sha(p2.branch) == p2.head_sha
    assert records.get_workflow(world.core, p2.wf_id).status == "delivered"


# --- (3) (4) the PR -----------------------------------------------------------


async def test_lost_create_response_is_adopted(world, monkeypatch):
    monkeypatch.setattr(publication, "CREATE_TIMEOUT", 1.0)
    world.set_gh(fail={"create": "timeout_after_create"})
    p = world.publishable()
    await world.advance(p.wf_id)

    assert len(world.prs()) == 1
    op = _ops(world, p.wf_id)["pr"]
    assert op.state == "succeeded" and op.receipt["adopted"] is True
    assert op.attempts == 1  # created once, never again
    states = [
        e["data"]["state"]
        for e in _events(world, p.wf_id, "publication.op")
        if e["data"]["op_id"] == op.id
    ]
    assert states == ["pending", "attempted", "uncertain", "succeeded"]
    creates = [c for c in world.gh_state()["calls"] if c[:2] == ["pr", "create"]]
    assert len(creates) == 1
    lists = [c for c in world.gh_state()["calls"] if c[:2] == ["pr", "list"]]
    assert any("--author=sb-bot" in c for c in lists)
    assert records.get_workflow(world.core, p.wf_id).status == "delivered"


async def test_foreign_pr_blocks(world):
    p = world.publishable()
    world.set_gh(
        prs=[
            {
                "number": 7,
                "url": "https://github.com/octo/app/pull/7",
                "repo": "octo/app",
                "state": "OPEN",
                "isDraft": False,
                "headRefOid": "1" * 40,
                "author": {"login": "someone-else"},
                "head": p.branch,
                "base": "main",
                "title": "theirs",
                "body": "",
            }
        ],
        next=8,
    )
    await world.advance(p.wf_id)

    q = world.question(p.wf_id)
    assert q is not None and q.body["error_kind"] == "pr_refused"
    assert q.body["actions"] == ["manual", "cancel"]
    assert "someone-else" in q.body["detail"]
    assert "pull/7" in q.body["detail"]
    assert len(world.prs()) == 1
    assert not [c for c in world.gh_state()["calls"] if c[:2] == ["pr", "create"]]
    assert _ops(world, p.wf_id)["pr"].state == "failed"


async def test_our_closed_pr_blocks(world):
    p = world.publishable()
    world.set_gh(
        prs=[
            {
                "number": 3,
                "url": "https://github.com/octo/app/pull/3",
                "repo": "octo/app",
                "state": "CLOSED",
                "isDraft": False,
                "headRefOid": "2" * 40,
                "author": {"login": "sb-bot"},
                "head": p.branch,
                "base": "main",
                "title": "ours, closed",
                "body": "",
            }
        ],
        next=4,
    )
    await world.advance(p.wf_id)
    q = world.question(p.wf_id)
    assert q is not None and q.body["error_kind"] == "pr_refused"
    assert "closed" in q.body["detail"]
    assert len(world.prs()) == 1


# --- (6) draft switch and not approved ----------------------------------------


async def test_draft_switch_and_not_approved(world):
    world.set_repo(publish=PublishConfig(draft=True))
    p = world.publishable()
    await world.advance(p.wf_id)
    assert world.prs()[0]["isDraft"] is True
    assert not world.prs()[0]["body"].startswith("> **Not approved")
    # M4 final product: an approved draft PR says so in the notice.
    assert world.telegram_notices[0].startswith("PR opened (draft): ")

    world.set_repo(publish=PublishConfig(draft=False))
    q = world.publishable(
        not_approved=True, status="corrections_required", verdict="corrections_required"
    )
    await world.advance(q.wf_id)
    pr = world.prs()[1]
    assert pr["isDraft"] is True
    assert pr["body"].startswith("> **Not approved by review.**")
    assert "health() ignores the database" in pr["body"]
    assert "status not approved" in pr["body"]
    assert world.telegram_notices[1].startswith("PR opened (draft, not approved): ")
    op = _ops(world, q.wf_id)["pr"]
    assert op.receipt["not_approved"] is True and op.receipt["draft"] is True
    delivered = _events(world, q.wf_id, "workflow.delivered")
    assert delivered[0]["data"]["not_approved"] is True


async def test_not_approved_needs_the_answered_cap_question(world):
    p = world.publishable(
        not_approved=True, status="corrections_required", verdict="corrections_required"
    )
    with world.core.tx():  # the cap question was never answered publish_draft
        world.core.conn.execute(
            "UPDATE workflow_questions SET answer_json = ? WHERE workflow_id = ?",
            (json.dumps({"action": "one_more_cycle"}), p.wf_id),
        )
    await world.advance(p.wf_id)
    q = world.question(p.wf_id)
    assert q is not None and q.body["error_kind"] == "publish_preconditions"
    assert "publish_draft" in q.body["detail"]
    assert world.bare_sha(p.branch) is None and world.prs() == []


# --- (8) base moved -----------------------------------------------------------


async def test_base_moved_with_conflicts_asks(world):
    p = world.publishable(files={"health.py": "ours\n"})
    world.push_upstream("health.py", "theirs\n", "upstream change")
    await world.advance(p.wf_id)

    q = world.question(p.wf_id)
    assert q is not None and q.body["error_kind"] == "base_moved"
    assert q.body["actions"] == ["rebuild", "publish_anyway", "manual", "cancel"]
    assert "health.py" in q.body["detail"]
    assert world.bare_sha(p.branch) is None

    await world.answer(q.id, {"action": "publish_anyway"})
    wf = records.get_workflow(world.core, p.wf_id)
    assert wf.status == "delivered"
    assert world.bare_sha(p.branch) == p.head_sha
    assert len(world.prs()) == 1
    publish_steps = [s for s in world.steps(p.wf_id) if s.kind == "publish"]
    assert publish_steps[-1].input["allow_conflicts"] is True


async def test_base_moved_rebuild_opens_a_rebuild(world):
    p = world.publishable(files={"health.py": "ours\n"})
    target = world.push_upstream("health.py", "theirs\n", "upstream change")
    await world.advance(p.wf_id)
    q = world.question(p.wf_id)
    fixup = q.body["plan"]["rebuild"]["input"]["fixup"]
    assert fixup["kind"] == "conflicts" and fixup["pushed"] is False
    assert fixup["target_sha"] == target and fixup["paths"] == ["health.py"]
    assert "rebase onto origin/main" in fixup["reason"]

    await world.answer(q.id, {"action": "rebuild"})
    build = [s for s in world.steps(p.wf_id) if s.kind == "build"][-1]
    assert build.purpose == "rebuild" and build.state != "succeeded"
    assert records.get_workflow(world.core, p.wf_id).rebuilds_used == 1
    assert world.bare_sha(p.branch) is None


async def test_clean_base_move_publishes_as_is(world):
    p = world.publishable()
    world.push_upstream("other.txt", "fine\n", "unrelated upstream change")
    await world.advance(p.wf_id)
    assert records.get_workflow(world.core, p.wf_id).status == "delivered"
    assert world.bare_sha(p.branch) == p.head_sha


# --- (13) a rebuild after a partial push --------------------------------------


def _pushed_op(w, p) -> None:
    w.push_to_bare(p.worktree, p.head_sha, p.branch)
    with w.core.tx():
        op = transitions.insert_op_tx(
            w.core,
            wf_id=p.wf_id,
            candidate_id=p.candidate_id,
            kind="push",
            op_key=f"push:octo/app:{p.branch}:{p.head_sha}",
            request={},
        )
        transitions.cas_op_tx(w.core, op, ("pending",), "attempted", attempt=True)
        transitions.cas_op_tx(
            w.core,
            op,
            ("attempted",),
            "succeeded",
            receipt={"kind": "push", "sha": p.head_sha, "branch": p.branch},
        )


async def test_rebuild_after_partial_push(world):
    c1 = world.publishable(files={"health.py": "ours\n"})
    _pushed_op(world, c1)  # an earlier attempt pushed, then stopped at the PR
    world.push_upstream("health.py", "theirs\n", "upstream change")
    await world.advance(c1.wf_id)

    q = world.question(c1.wf_id)
    assert q.body["error_kind"] == "base_moved"
    fixup = q.body["plan"]["rebuild"]["input"]["fixup"]
    assert fixup["pushed"] is True
    assert "merge origin/main" in fixup["reason"]
    assert "do not rebase" in fixup["reason"]
    assert c1.head_sha[:12] in fixup["reason"]


async def test_non_descendant_after_our_push_names_it(world):
    c1 = world.publishable()
    _pushed_op(world, c1)
    wf = records.get_workflow(world.core, c1.wf_id)
    c2 = world.publishable(
        delivery=c1.delivery, from_sha=wf.start_sha, files={"other.py": "y = 2\n"}
    )
    await world.advance(c2.wf_id)

    q = world.question(c2.wf_id)
    assert q is not None and q.body["error_kind"] == "push_refused"
    assert "Switchboard pushed for candidate c1" in q.body["detail"]
    assert "did not push" not in q.body["detail"]
    assert world.bare_sha(c2.branch) == c1.head_sha


# --- (9) (11) preconditions ---------------------------------------------------


async def test_preconditions(world, monkeypatch):
    pushes = _count_pushes(monkeypatch)
    p = world.publishable(validation_digest="sha256:" + "0" * 64)
    await world.advance(p.wf_id)
    q = world.question(p.wf_id)
    assert q is not None and q.body["error_kind"] == "publish_preconditions"
    assert "evidence_digest" in q.body["detail"]
    assert q.body["actions"] == ["manual", "cancel"]
    assert world.bare_sha(p.branch) is None
    assert pushes == [] and world.prs() == []
    assert records.ops_of(world.core, p.wf_id) == []


async def test_a_candidate_that_is_not_approved_is_not_published(world):
    p = world.publishable(status="validated")
    await world.advance(p.wf_id)
    q = world.question(p.wf_id)
    assert q.body["error_kind"] == "publish_preconditions"
    assert "approved" in q.body["detail"]
    assert world.bare_sha(p.branch) is None


async def test_rewritten_target_is_refused(world):
    p = world.publishable()
    env = _ENV
    bare = str(world.bare)
    tree = subprocess.run(
        ["git", "--git-dir", bare, "mktree"],
        input="",
        capture_output=True,
        text=True,
        check=True,
        env=env,
    ).stdout.strip()
    orphan = subprocess.run(
        ["git", "--git-dir", bare, *GIT_ID, "commit-tree", tree, "-m", "rewritten"],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    ).stdout.strip()
    subprocess.run(
        ["git", "--git-dir", bare, "update-ref", "refs/heads/main", orphan],
        check=True,
        env=env,
    )
    await world.advance(p.wf_id)

    q = world.question(p.wf_id)
    assert q is not None and q.body["error_kind"] == "publish_preconditions"
    assert p.base_sha[:12] in q.body["detail"]
    assert orphan[:12] in q.body["detail"]
    assert "nothing was pushed" in q.body["detail"]
    assert world.bare_sha(p.branch) is None
    assert world.prs() == []


# --- (12) agent configuration in a not-approved draft -------------------------


async def test_draft_with_agent_config_needs_an_allow(world):
    p = world.publishable(
        not_approved=True,
        status="corrections_required",
        verdict="corrections_required",
        files={".codex/config.toml": "model = 'x'\n", "health.py": "ok\n"},
    )
    await world.advance(p.wf_id)

    q = world.question(p.wf_id)
    assert q is not None and q.kind == "approval"
    assert q.body["gate"] == "agent_config"
    assert q.body["context"] == "publish_draft"
    assert q.body["paths"] == [".codex/config.toml"]
    assert q.body["actions"] == ["allow", "manual", "cancel"]
    assert ".codex/config.toml" in q.body["detail"]
    assert world.bare_sha(p.branch) is None and world.prs() == []
    # The waiting step can never be read as a finished publication.
    assert world.step(p.step_id).state != "succeeded"

    await world.answer(q.id, {"action": "allow"})
    wf = records.get_workflow(world.core, p.wf_id)
    assert wf.status == "delivered"
    prs = world.prs()
    assert len(prs) == 1 and prs[0]["isDraft"] is True
    # M4S Task 18 (deliberate change: agent or CI configuration wording)
    assert "Agent or CI configuration changed" in prs[0]["body"]
    assert ".codex/config.toml" in prs[0]["body"]
    last = [s for s in world.steps(p.wf_id) if s.kind == "publish"][-1]
    assert last.input["agent_config_allowed_by"] == q.id


# --- (14) retry_step after push and PR failures -------------------------------


async def test_retry_step_after_push_failures(world, monkeypatch):
    hook = world.bare / "hooks" / "pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho refused >&2\nexit 1\n")
    hook.chmod(0o755)
    pushes = _count_pushes(monkeypatch)
    p = world.publishable()
    await world.advance(p.wf_id)

    q = world.question(p.wf_id)
    assert q is not None and q.body["error_kind"] == "push_failed"
    assert q.body["actions"] == ["retry_step", "manual", "cancel"]
    assert len(pushes) == publication.PUSH_ATTEMPTS == 3
    assert _ops(world, p.wf_id)["push"].state == "uncertain"
    assert world.bare_sha(p.branch) is None

    os.remove(hook)
    await world.answer(q.id, {"action": "retry_step", "note": "remote fixed"})
    retry = [s for s in world.steps(p.wf_id) if s.kind == "publish"][-1]
    assert retry.id != p.step_id and retry.purpose == "retry"
    assert retry.input["candidate_id"] == p.candidate_id
    assert retry.input["operator_note"] == "remote fixed"
    assert records.get_workflow(world.core, p.wf_id).status == "delivered"
    assert world.bare_sha(p.branch) == p.head_sha


async def test_retry_step_after_pr_failures(world):
    world.set_gh(fail={"create": "error"})
    p = world.publishable()
    await world.advance(p.wf_id)

    q = world.question(p.wf_id)
    assert q is not None and q.body["error_kind"] == "pr_failed"
    assert q.body["actions"] == ["retry_step", "manual", "cancel"]
    creates = [c for c in world.gh_state()["calls"] if c[:2] == ["pr", "create"]]
    assert len(creates) == publication.PR_ATTEMPTS
    assert world.prs() == []

    world.set_gh(fail={})
    await world.answer(q.id, {"action": "retry_step"})
    retry = [s for s in world.steps(p.wf_id) if s.kind == "publish"][-1]
    assert retry.purpose == "retry" and retry.input["verdict_id"]
    assert records.get_workflow(world.core, p.wf_id).status == "delivered"
    assert len(world.prs()) == 1


# --- (15) a close during the backoff ------------------------------------------


async def test_close_during_backoff_stops_publication(world, monkeypatch):
    world.set_gh(fail={"create": "error"})
    p = world.publishable()
    closed: list[str] = []

    async def close_then_sleep(_seconds: float) -> None:
        if not closed:
            closed.append("x")
            world.set_gh(fail={})
            await world.manager.close_task(p.task_id, "cancelled")

    monkeypatch.setattr(
        publication.PublishStep, "sleep", staticmethod(close_then_sleep)
    )
    await world.advance(p.wf_id)

    assert closed
    assert world.core.get_task(p.task_id).status == "cancelled"
    assert records.get_workflow(world.core, p.wf_id).status == "cancelled"
    assert world.prs() == []
    creates = [c for c in world.gh_state()["calls"] if c[:2] == ["pr", "create"]]
    assert len(creates) == 1


# --- (7) the notice survives a crash after delivering -------------------------


async def test_notice_survives_a_crash_after_delivering(world, monkeypatch):
    p = world.publishable()
    real = world.manager.close_task
    failures: list[str] = []

    async def close_once(task_id, status):
        if not failures:
            failures.append(task_id)
            raise RuntimeError("daemon died here")
        return await real(task_id, status)

    monkeypatch.setattr(world.manager, "close_task", close_once)
    await world.advance(p.wf_id)

    assert failures == [p.task_id]
    assert records.get_workflow(world.core, p.wf_id).status == "delivered"
    assert world.core.get_task(p.task_id).status != "done"
    assert len(_core_notices(world)) == 1
    assert _core_notices(world)[0].startswith("PR opened: ")
    assert world.notices == []  # not posted: the close came first

    world.engine.recover()
    await world.settle()
    assert world.core.get_task(p.task_id).status == "done"
    assert len(world.notices) == 1
    assert len(_core_notices(world)) == 1
    world.engine.recover()
    await world.settle()
    assert len(world.notices) == 1 and len(_core_notices(world)) == 1


# --- the journal itself -------------------------------------------------------


async def test_op_key_is_unique(world):
    p = world.publishable()
    with world.core.tx():
        a = transitions.insert_op_tx(
            world.core,
            wf_id=p.wf_id,
            candidate_id=p.candidate_id,
            kind="pr",
            op_key="pr:k",
            request={"a": 1},
        )
        b = transitions.insert_op_tx(
            world.core,
            wf_id=p.wf_id,
            candidate_id=p.candidate_id,
            kind="pr",
            op_key="pr:k",
            request={"b": 2},
        )
    assert a == b
    assert len(records.ops_of(world.core, p.wf_id)) == 1
    assert records.get_op(world.core, a).request == {"a": 1}
    with world.core.tx():
        assert not transitions.cas_op_tx(world.core, a, ("attempted",), "succeeded")


def test_body_dir_is_private(tmp_path: Path):
    path = publication.body_path(tmp_path / "state", "op_1")
    assert path.parent == tmp_path / "state" / "publication"
    assert (path.parent.stat().st_mode & 0o777) == 0o700


# --- M4 Wave 3 review A fixes ------------------------------------------------
# Failure modes, written before the fixes:
# (I3) a PR whose head is not the candidate's SHA after `gh pr create` (a
#      foreign push raced ours) is recorded "delivered approved";
# (M2) a close that lands during the push reconciliation (ls-remote) is
#      followed by another push;
# (M3) a fork's PR with the same branch name (head repository owned by
#      someone else) blocks publication forever;
# (M5) deliver_tx publishes a superseded (or already published) candidate;
# (M7) a publish step that is no longer pending/running still publishes.


async def test_foreign_head_after_create_is_refused(world, monkeypatch):
    p = world.publishable()
    real = publication.github_pr.create_pr
    foreign: list[str] = []

    async def racing_create(*a, **kw):
        # someone pushes on top of ours between our push and the PR
        commit_file(p.worktree, "evil.txt", "x\n", "someone else's commit")
        sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=p.worktree, capture_output=True, text=True, check=True, env=_ENV,
        ).stdout.strip()  # fmt: skip
        world.push_to_bare(p.worktree, sha, p.branch)
        foreign.append(sha)
        return await real(*a, **kw)

    monkeypatch.setattr(publication.github_pr, "create_pr", racing_create)
    await world.advance(p.wf_id)

    q = world.question(p.wf_id)
    assert q is not None and q.body["error_kind"] == "pr_refused"
    assert q.body["actions"] == ["manual", "cancel"]
    assert foreign[0][:12] in q.body["detail"]
    op = _ops(world, p.wf_id)["pr"]
    assert op.state == "failed" and foreign[0][:12] in (op.error or "")
    wf = records.get_workflow(world.core, p.wf_id)
    assert wf.status == "waiting_operator"  # never "delivered approved"
    assert records.get_candidate(world.core, p.candidate_id).status == "approved"
    assert _events(world, p.wf_id, "workflow.delivered") == []


async def test_close_during_push_reconcile_pushes_no_more(world, monkeypatch):
    hook = world.bare / "hooks" / "pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho refused >&2\nexit 1\n")
    hook.chmod(0o755)
    pushes = _count_pushes(monkeypatch)
    p = world.publishable()
    real_to_thread = publication.asyncio.to_thread
    closed: list[str] = []

    async def to_thread(fn, *a, **kw):
        if fn is gitops.ls_remote and pushes and not closed:
            closed.append("x")  # the operator cancels while we reconcile
            await world.manager.close_task(p.task_id, "cancelled")
        return await real_to_thread(fn, *a, **kw)

    shim = type("A", (), {"to_thread": staticmethod(to_thread)})
    monkeypatch.setattr(publication, "asyncio", shim)
    await world.advance(p.wf_id)

    assert closed
    assert pushes == [p.head_sha]  # nothing pushed after the close
    assert records.get_workflow(world.core, p.wf_id).status == "cancelled"


async def test_fork_pr_with_the_same_branch_name_does_not_block(world):
    p = world.publishable()
    world.set_gh(
        prs=[
            {
                "number": 7,
                "url": "https://github.com/octo/app/pull/7",
                "repo": "octo/app",
                "state": "OPEN",
                "isDraft": False,
                "headRefOid": "1" * 40,
                "author": {"login": "forker"},
                "headRepositoryOwner": {"login": "forker"},
                "head": p.branch,
                "base": "main",
                "title": "from a fork",
                "body": "",
            }
        ],
        next=8,
    )
    await world.advance(p.wf_id)
    assert records.get_workflow(world.core, p.wf_id).status == "delivered"
    assert len(world.prs()) == 2
    lists = [c for c in world.gh_state()["calls"] if c[:2] == ["pr", "list"]]
    assert all("headRepositoryOwner" in " ".join(c) for c in lists)


@pytest.mark.parametrize("status", ["superseded", "published"])
async def test_deliver_tx_refuses_a_closed_candidate(world, status):
    p = world.publishable()
    with world.core.tx():
        world.core.conn.execute(
            "UPDATE candidates SET status = ? WHERE id = ?", (status, p.candidate_id)
        )
    with pytest.raises(transitions.Conflict), world.core.tx():
        transitions.deliver_tx(
            world.core,
            p.wf_id,
            candidate_id=p.candidate_id,
            step_id=p.step_id,
            receipt={"url": "https://github.com/octo/app/pull/1"},
            notice_channel=None,
            notice="x",
        )
    assert records.get_candidate(world.core, p.candidate_id).status == status
    assert records.get_workflow(world.core, p.wf_id).status == "active"


async def test_a_closed_publish_step_does_not_publish(world, monkeypatch):
    pushes = _count_pushes(monkeypatch)
    p = world.publishable()
    with world.core.tx():
        transitions.cas_step_tx(world.core, p.step_id, ("pending",), "superseded")
    step = world.step(p.step_id)
    await publication.PublishStep(world.engine).run(world.view(p.wf_id), step)
    assert pushes == [] and world.prs() == []
    assert records.ops_of(world.core, p.wf_id) == []


# --- M4 final security review (M1) ---------------------------------------------
# Failure mode (written before the code): `gh pr list --author` is a search,
# and GitHub's search index lags: our own open PR is missing from it right
# after a lost create response, so Core opens a second PR for the branch.
# "Ours" must also come from the plain list, by author and head owner.


async def test_our_pr_missing_from_the_author_search_is_still_adopted(world):
    p = world.publishable()
    world.push_to_bare(p.worktree, p.head_sha, p.branch)
    world.set_gh(
        prs=[
            {
                "number": 3,
                "url": "https://github.com/octo/app/pull/3",
                "repo": "octo/app",
                "state": "OPEN",
                "isDraft": False,
                "headRefOid": p.head_sha,
                "author": {"login": "sb-bot"},
                "headRepositoryOwner": {"login": "octo"},
                "head": p.branch,
                "base": "main",
                "title": "ours",
                "body": "",
            }
        ],
        next=4,
        author_search_stale=True,
    )
    await world.advance(p.wf_id)
    assert records.get_workflow(world.core, p.wf_id).status == "delivered"
    assert len(world.prs()) == 1  # adopted, not a second PR
    calls = world.gh_state()["calls"]
    assert not [c for c in calls if c[:2] == ["pr", "create"]]


async def test_a_pr_by_us_from_a_fork_is_not_ours(world):
    """The same login, but the head lives in another owner's fork: not this
    branch's PR, neither adopted nor blocking."""
    p = world.publishable()
    world.set_gh(
        prs=[
            {
                "number": 5,
                "url": "https://github.com/octo/app/pull/5",
                "repo": "octo/app",
                "state": "CLOSED",
                "isDraft": False,
                "headRefOid": "2" * 40,
                "author": {"login": "sb-bot"},
                "headRepositoryOwner": {"login": "someone-else"},
                "head": p.branch,
                "base": "main",
                "title": "fork",
                "body": "",
            }
        ],
        next=6,
    )
    await world.advance(p.wf_id)
    assert records.get_workflow(world.core, p.wf_id).status == "delivered"
    assert len(world.prs()) == 2


# end M4 final security review (M1)
