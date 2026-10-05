"""M4b Task 11: stack review intake (admission, the synchronous snapshot,
create, start and rerun), over M4's shared `world` (real Core + RunManager +
engine, a real git stack behind the bare "GitHub" remote reached through
Switchboard's own `insteadOf`, the fake gh in read-only mode, FakeRuntime).
The engine's `kick` is a spy here, so these tests do not depend on Task 10's
StackKind (resolved lazily by the engine).

Failure modes, written down before the code (plan Task 11 plus the drift
rulings):
(1) a refusal writes a row: every refusal kind reachable from intake must
    leave `stack_reviews`, `stack_snapshots`, `stack_snapshot_prs`, `tasks`,
    `workflows`, `workflow_steps`, `task_sources` and `events` unchanged;
(2) `wrong_order` loses its suggested order on the way to `to_detail()`;
(3) a head that moves between `gh pr view` and the fetch is accepted (or
    refused at once instead of retried); a second move is retried forever
    instead of refused `moved_while_reading`; a lagging `refs/pull` is not
    retried, or is retried without bound instead of refused `ref_lag`;
(4) a hanging gh is waited on forever, or leaves rows (the snapshot
    timeout is `github_error`);
(5) `create_stack_review(start=True)` writes its rows in more than one
    transaction (a crash leaves a review without a task or a snapshot
    without its first step), stores the snapshot under another id than
    `TakenSnapshot.id`, opens `review_pr` although a PR adds agent config
    (must be `stack_gate`), or does not kick the engine;
(6) a draft (`start=False`) takes a snapshot or opens a step; a start does
    not clear `draft_task_id`, admits another workflow than the draft's, can
    run twice (concurrently or not); a start refused on an out-of-date stack
    changes the draft;
(7) a rerun while the latest review runs is admitted; a rerun does not
    supersede the old snapshot or reuses its task; two concurrent reruns
    both succeed;
(8) personas: the default is not the Stack Reviewer; with no Claude account
    the default is swapped for a Codex stack reviewer instead of refused;
    a persona with role `review`, an archived or an unknown one is admitted;
(9) a repo whose RepoGuard fails, or whose .git/config steers remote calls
    (M7), reaches the network; GitHub off or logged out is admitted; the
    login check is not M4's cached one (one `gh api user` per request);
(10) a retried user wake (same message id) creates a second review, starts
    the draft twice, or reruns twice; a draft created by a message cannot
    then be started by that same message;
(11) git or gh runs on the event loop (they go through threads and
    subprocesses; SQLite never leaves the loop); a `WorktreeError` escapes
    as a 500 instead of `git_error`;
(12) anything is written to GitHub: a gh call other than `pr view` / `api
    user` / `auth git-credential`, or a remote ref changed;
(13) the stack intake source is not registered for the app's life (or
    outlives it), or a stack task has no `task_sources` row naming it.
"""

import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from switchboard.core import persona_store
from switchboard.core.github import run_cmd
from switchboard.workflow import intake as m4_intake
from switchboard.workflow import records as rec
from switchboard.workflow.stack import intake as si
from switchboard.workflow.stack import records as srec
from switchboard.workflow.stack.types import CONFLICT_KINDS, StackRefused
from switchboard.workflow.stack.verdicts import SnapshotFacts, pr_step_input
from tests import workflow_fixtures
from tests.test_worktrees import _ENV

world = workflow_fixtures.world  # the shared fixture (M4 Task 11b)

SLUG = "octo/app"
PRS = {11: "stack-a", 12: "stack-b", 13: "stack-c"}
BASES = {11: "main", 12: "stack-a", 13: "stack-b"}
TABLES = (
    "stack_reviews", "stack_snapshots", "stack_snapshot_prs", "tasks",
    "workflows", "workflow_steps", "task_sources", "events",
)  # fmt: skip
GIT_ENV = {
    **_ENV,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
}


def url(n: int) -> str:
    return f"https://github.com/{SLUG}/pull/{n}"


URLS = [url(n) for n in PRS]


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
        env=GIT_ENV,
    ).stdout.strip()  # fmt: skip


def counts(core) -> dict[str, int]:
    return {
        t: core.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in TABLES
    }


class Stack:
    """The PR author's stack in `world.src`, mirrored to the bare remote
    (branches and refs/pull/<n>/head) and described to the fake gh."""

    def __init__(self, w) -> None:
        self.w, self.src, self.bare = w, w.src, w.bare
        self.n = 0

    def commit(self, branch: str, name: str, text: str) -> str:
        git(self.src, "checkout", "-q", branch)
        (self.src / name).parent.mkdir(parents=True, exist_ok=True)
        (self.src / name).write_text(text)
        git(self.src, "add", "-A")
        self.n += 1
        git(self.src, "commit", "-q", "-m", f"commit {self.n}")
        return git(self.src, "rev-parse", "HEAD")

    def sha(self, rev: str) -> str:
        return git(self.src, "rev-parse", rev)

    def push_branches(self, *branches: str) -> None:
        specs = [f"+refs/heads/{b}:refs/heads/{b}" for b in branches]
        git(self.src, "push", "-q", str(self.bare), *specs)

    def push_pull(self, *numbers: int) -> None:
        specs = [f"+refs/heads/{PRS[n]}:refs/pull/{n}/head" for n in numbers]
        git(self.src, "push", "-q", str(self.bare), *specs)

    def push(self) -> None:
        self.push_branches(*PRS.values())
        self.push_pull(*PRS)

    def remote_refs(self) -> str:
        return git(self.bare, "for-each-ref", "--format=%(refname) %(objectname)")

    def restack(self) -> None:
        """b onto a, c onto b (after a moved)."""
        git(self.src, "checkout", "-q", "stack-b")
        git(self.src, "rebase", "-q", "stack-a")
        git(self.src, "checkout", "-q", "stack-c")
        git(self.src, "rebase", "-q", "stack-b")

    def set_pr(self, number: int, **over) -> None:
        state = self.w.gh_state()
        for pr in state["prs"]:
            if pr["number"] == number:
                pr.update(over)
        self.w.set_gh(prs=state["prs"])


def build_stack(w) -> Stack:
    st = Stack(w)
    git(st.src, "branch", "-f", "stack-a", "main")
    st.commit("stack-a", "api.py", "def api():\n    return 1\n")
    git(st.src, "branch", "-f", "stack-b", "stack-a")
    st.commit("stack-b", "lock.py", "LOCK = 1\n")
    git(st.src, "branch", "-f", "stack-c", "stack-b")
    st.commit("stack-c", ".claude/settings.json", "{}\n")
    st.commit("stack-c", "c.py", "c = 3\n")
    st.push()
    w.set_gh(
        read_only=True,
        prs=[
            {
                "number": n,
                "url": url(n),
                "repo": SLUG,
                "state": "OPEN",
                "isDraft": False,
                "author": {"login": "octocat"},
                "head": PRS[n],
                "base": BASES[n],
                "title": f"PR {n}",
                "body": f"body of {n}",
            }
            for n in PRS
        ],
    )
    return st


@pytest.fixture
async def sw(world):
    """The world with a three-PR stack and a kick spy."""
    st = build_stack(world)
    kicked: list[str] = []
    world.engine.kick = kicked.append  # type: ignore[method-assign]
    world.stack, world.kicked = st, kicked  # type: ignore[attr-defined]
    world.remote_before = st.remote_refs()  # type: ignore[attr-defined]
    return world


def gh_calls(w) -> list[list[str]]:
    return [c[:2] for c in w.gh_state()["calls"]]


def assert_read_only(w) -> None:
    state = w.gh_state()
    assert state.get("forbidden", []) == []
    assert {tuple(c[:2]) for c in state["calls"]} <= {
        ("pr", "view"), ("api", "user"), ("auth", "git-credential"),
    }  # fmt: skip
    assert w.stack.remote_refs() == w.remote_before


async def create(w, items=None, *, start=True, **kw):
    return await si.create_stack_review(
        w.engine, list(items if items is not None else URLS), by="operator",
        via="api", start=start, **kw,
    )  # fmt: skip


async def refused(w, coro_fn, kind: str, *, events: int = 0) -> StackRefused:
    """`events`: M4b final fix 7, a refused draft start records exactly one
    `stack.refused` event (spec §11); nothing else is ever written."""
    before = counts(w.core)
    with pytest.raises(StackRefused) as err:
        await coro_fn()
    assert err.value.kind == kind, err.value.to_detail()
    assert err.value.reason and err.value.fix
    before["events"] += events
    assert counts(w.core) == before, "a refusal wrote rows"
    return err.value


# --- (5) create, started ------------------------------------------------------


async def test_create_started_writes_everything_and_kicks(sw):
    got = await create(sw)
    core = sw.core
    assert got.started and not got.duplicate
    rv = srec.get_review(core, got.review_id)
    assert rv.repo == "app" and rv.repo_slug == SLUG and rv.draft_task_id is None
    assert [p["number"] for p in rv.prs] == [11, 12, 13]
    stack_reviewer = next(
        p.id for p in persona_store.list_personas(core) if p.name == "Stack Reviewer"
    )
    assert rv.personas == {"pr": stack_reviewer, "stack": stack_reviewer}
    task = core.get_task(got.task_id)
    assert task.mode == "review_stack" and task.workflow == "review_stack"
    assert task.title == "Stack review: octo/app #11, #12, #13"
    assert url(11) in task.body and url(13) in task.body
    wf = rec.get_workflow(core, got.workflow_id)
    assert wf.kind == "review_stack" and wf.status == "active"
    assert wf.task_id == task.id and wf.repo_slug == SLUG
    ss = srec.get_snapshot(core, got.snapshot_id)
    assert ss.seq == 1 and ss.workflow_id == wf.id and ss.task_id == task.id
    assert wf.start_sha == ss.combined_base_sha
    prs = srec.snapshot_prs(core, ss.id)
    assert [(p.position, p.number) for p in prs] == [(1, 11), (2, 12), (3, 13)]
    assert prs[2].head_sha == sw.stack.sha("stack-c")
    assert prs[0].body_excerpt == "body of 11"
    steps = rec.steps_of(core, wf.id)
    assert [s.kind for s in steps] == ["stack_gate"]
    assert steps[0].input == {
        "snapshot_id": ss.id,
        "count": 3,
        "paths": [{"pr": 13, "paths": [".claude/settings.json"]}],
    }
    assert sw.kicked == [wf.id]
    # The snapshot's own refs, in the daemon's clone.
    refs = git(sw.repo.path, "for-each-ref", "--format=%(refname)",
               f"refs/switchboard/stack/{ss.id}/")  # fmt: skip
    assert f"refs/switchboard/stack/{ss.id}/pull/13" in refs.split()
    src = rec.task_source(core, task.id)
    assert src is not None and src.source == "stack_review"
    assert_read_only(sw)


async def test_no_agent_config_opens_review_pr_with_its_binding(sw):
    got = await create(sw, URLS[:2])
    core = sw.core
    ss = srec.get_snapshot(core, got.snapshot_id)
    facts = srec.facts_for(core, ss)
    steps = rec.steps_of(core, got.workflow_id)
    assert [s.kind for s in steps] == ["review_pr"]
    assert steps[0].input == pr_step_input(facts, 1)
    assert steps[0].input["pr_number"] == 11 and steps[0].input["count"] == 2
    assert isinstance(facts, SnapshotFacts)


# --- (1) (2) (9) (11) refusals before any row ----------------------------------


@pytest.mark.parametrize(
    ("items", "kind"),
    [
        (["not a url"], "bad_url"),
        ([url(n) for n in range(1, 10)], "too_many"),
        ([url(11), url(11)], "duplicate"),
        ([url(11), "https://github.com/other/app/pull/12"], "mixed_repos"),
        (["https://github.com/other/app/pull/12"], "not_registered"),
        ([url(11), url(13)], "not_a_stack"),
    ],
)
async def test_input_refusals_write_nothing(sw, items, kind):
    await refused(sw, lambda: create(sw, items), kind)
    assert sw.kicked == []


async def test_wrong_order_carries_the_suggestion(sw):
    err = await refused(sw, lambda: create(sw, [url(12), url(11), url(13)]),
                        "wrong_order")  # fmt: skip
    assert err.to_detail()["suggested_order"] == [11, 12, 13]
    assert_read_only(sw)


async def test_closed_pr_is_not_open(sw):
    sw.stack.set_pr(12, state="CLOSED", headRefOid=sw.stack.sha("stack-b"))
    await refused(sw, lambda: create(sw), "not_open")


async def test_fork_below_the_top_is_refused(sw):
    sw.stack.set_pr(11, headRepositoryOwner={"login": "someone"})
    await refused(sw, lambda: create(sw), "fork_below_top")


async def test_not_restacked_is_refused(sw):
    st = sw.stack
    st.commit("stack-a", "api.py", "def api():\n    return 2\n")
    st.push_branches("stack-a")
    st.push_pull(11)
    await refused(sw, lambda: create(sw), "not_restacked")


async def test_empty_pr_is_refused(sw):
    st = sw.stack
    git(st.src, "branch", "-f", "stack-b", "stack-a")
    st.push_branches("stack-b")
    st.push_pull(12)
    await refused(sw, lambda: create(sw, URLS[:2]), "empty_pr")


async def test_github_read_error_is_github_error(sw):
    sw.set_gh(fail={"view": "error"})
    err = await refused(sw, lambda: create(sw), "github_error")
    assert "ghp_" not in err.reason  # gh's stderr is never echoed


async def test_github_logged_out_and_off(sw):
    sw.set_gh(fail={"user": "error"})
    await refused(sw, lambda: create(sw), "github_off")
    sw.set_gh(fail={})
    sw.engine.github = None
    await refused(sw, lambda: create(sw), "github_off")


async def test_login_check_is_m4s_cached_one(sw):
    await create(sw, URLS[:2])
    await create(sw, URLS[:2])
    assert gh_calls(sw).count(["api", "user"]) == 1


async def test_repo_guard_refuses_before_the_network(sw):
    async def problem(repo):
        return "the repo is not immutable (fix: chattr +i it)"

    sw.manager.repo_guard.problem = problem
    await refused(sw, lambda: create(sw), "repo_guard")
    assert gh_calls(sw) == []


async def test_steering_repo_config_refuses_before_the_network(sw):
    git(sw.repo.path, "config", "url.https://evil.example/.insteadOf",
        "https://github.com/")  # fmt: skip
    err = await refused(sw, lambda: create(sw), "repo_guard")
    assert "url." in err.reason or "url." in err.fix
    assert gh_calls(sw) == []


async def test_worktree_error_is_git_error(sw, monkeypatch):
    from switchboard.core.worktrees import WorktreeError
    from switchboard.workflow.stack import github_read

    def broken(*a, **k):
        raise WorktreeError("fatal: could not read from remote")

    monkeypatch.setattr(github_read, "fetch_stack", broken)
    err = await refused(sw, lambda: create(sw), "git_error")
    assert "could not read" in err.reason


# --- (3) races: moved heads and lagging refs ----------------------------------


def gh_hooks(*, before=None, after=None):
    """The fake gh, with `before[(n, k)]` / `after[(n, k)]` run (in a thread)
    around the k-th `pr view` of PR #n: GitHub changing between Core's read
    and its fetch, or between two attempts."""
    before, after = before or {}, after or {}
    seen: dict[int, int] = {}

    async def runner(argv, env, timeout):
        key = None
        if list(argv[1:3]) == ["pr", "view"]:
            n = int(argv[3])
            seen[n] = seen.get(n, 0) + 1
            key = (n, seen[n])
            if key in before:
                await asyncio.to_thread(before[key])
        res = await run_cmd(argv, env, timeout)
        if key in after:
            await asyncio.to_thread(after[key])
        return res

    return runner


def move_top(st: Stack, text: str):
    def move():
        st.commit("stack-c", "c.py", text)
        st.push_branches("stack-c")
        st.push_pull(13)

    return move


async def test_head_moved_once_is_retried_and_succeeds(sw):
    st = sw.stack
    sw.engine.gh_runner = gh_hooks(after={(13, 1): move_top(st, "c = 4\n")})
    got = await create(sw)
    prs = srec.snapshot_prs(sw.core, got.snapshot_id)
    assert prs[2].head_sha == st.sha("stack-c")  # the moved head, re-read
    assert gh_calls(sw).count(["pr", "view"]) == 6


async def test_head_moved_twice_is_moved_while_reading(sw):
    st = sw.stack
    sw.engine.gh_runner = gh_hooks(
        after={(13, k): move_top(st, f"c = {k}\n") for k in (1, 2, 3)}
    )
    before = counts(sw.core)
    with pytest.raises(StackRefused) as err:
        await create(sw)
    assert err.value.kind == "moved_while_reading" and "#13" in err.value.reason
    assert counts(sw.core) == before
    assert gh_calls(sw).count(["pr", "view"]) == 2 * len(PRS)  # bounded


def lagging(sw) -> None:
    """The author restacked everything, but GitHub's refs/pull/11/head still
    has #11's old head."""
    st = sw.stack
    st.commit("stack-a", "api.py", "def api():\n    return 2\n")
    st.restack()
    st.push_branches(*PRS.values())
    st.push_pull(12, 13)


async def test_ref_lag_is_retried_once_and_succeeds(sw):
    lagging(sw)
    # GitHub catches up between the two attempts.
    sw.engine.gh_runner = gh_hooks(before={(11, 2): lambda: sw.stack.push_pull(11)})
    got = await create(sw)
    prs = srec.snapshot_prs(sw.core, got.snapshot_id)
    assert prs[0].head_sha == sw.stack.sha("stack-a")
    assert gh_calls(sw).count(["pr", "view"]) == 2 * len(PRS)


async def test_persistent_ref_lag_is_refused(sw):
    lagging(sw)
    err = await refused(sw, lambda: create(sw), "ref_lag")
    assert "#11" in err.reason and "#12" in err.reason
    assert gh_calls(sw).count(["pr", "view"]) == 2 * len(PRS)


# --- (4) the snapshot timeout -------------------------------------------------


async def test_snapshot_timeout_is_github_error_and_writes_nothing(sw):
    async def hang(argv, env, timeout):
        if list(argv[1:3]) == ["pr", "view"]:
            await asyncio.Event().wait()
        return await run_cmd(argv, env, timeout)

    sw.engine.gh_runner = hang
    # Below the config minimum (10 s) only so the test is quick.
    sw.config.settings.stack_review.snapshot_timeout_seconds = 0.5
    err = await refused(sw, lambda: create(sw), "github_error")
    assert "longer than" in err.reason


# --- (8) personas -------------------------------------------------------------


async def test_no_claude_account_is_refused_not_swapped(sw):
    sw.persona("Codex Stacker", role="review_stack", runtime="codex",
               capability="read_only")  # fmt: skip
    sw.drop_account("claude-a")
    sw.drop_account("claude-b")
    err = await refused(sw, lambda: create(sw), "persona")
    assert "claude" in err.reason


@pytest.mark.parametrize("which", ["role_review", "archived", "unknown"])
async def test_bad_explicit_persona_is_refused(sw, which):
    if which == "role_review":
        pid = sw.personas["review"]
    elif which == "archived":
        pid = sw.persona("Old Stacker", role="review_stack", runtime="claude",
                         capability="read_only")  # fmt: skip
        persona_store.set_archived(sw.core, pid, True)
    else:
        pid = "p_nope"
    await refused(
        sw,
        lambda: create(sw, personas=si.StackPersonas(pr=pid)),
        "persona",
    )


async def test_explicit_personas_are_recorded(sw):
    codex = sw.persona("Codex Stacker", role="review_stack", runtime="codex",
                       capability="read_only")  # fmt: skip
    got = await create(sw, URLS[:2], personas=si.StackPersonas(stack=codex))
    rv = srec.get_review(sw.core, got.review_id)
    assert rv.personas["stack"] == codex and rv.personas["pr"] != codex


# --- (6) drafts and start ------------------------------------------------------


async def test_draft_then_start(sw):
    core = sw.core
    draft = await create(sw, start=False)
    assert not draft.started and draft.snapshot_id is None
    rv = srec.get_review(core, draft.review_id)
    assert rv.draft_task_id == draft.task_id
    assert rec.get_workflow(core, draft.workflow_id).status == "draft"
    assert rec.steps_of(core, draft.workflow_id) == []
    assert srec.latest_snapshot(core, draft.review_id) is None
    assert sw.kicked == []
    started = await si.start_stack_review(sw.engine, draft.review_id, by="operator",
                                          via="api")  # fmt: skip
    assert started.task_id == draft.task_id
    assert started.workflow_id == draft.workflow_id and started.started
    assert srec.get_review(core, draft.review_id).draft_task_id is None
    assert rec.get_workflow(core, draft.workflow_id).status == "active"
    assert srec.latest_snapshot(core, draft.review_id).id == started.snapshot_id
    assert sw.kicked == [draft.workflow_id]
    err = await refused(
        sw,
        lambda: si.start_stack_review(sw.engine, draft.review_id, by="operator",
                                      via="api"),
        "not_draft",
    )  # fmt: skip
    assert err.kind in CONFLICT_KINDS


async def test_create_draft_without_network(sw):
    got = si.create_draft(sw.core, sw.config, URLS, repo_alias=None,
                          personas=si.StackPersonas(), by="cli", via="cli")  # fmt: skip
    assert not got.started
    assert srec.get_review(sw.core, got.review_id).draft_task_id == got.task_id
    assert sw.gh_state()["calls"] == []


async def test_out_of_date_start_leaves_the_draft(sw):
    core = sw.core
    draft = await create(sw, start=False)
    st = sw.stack
    st.commit("stack-a", "api.py", "def api():\n    return 2\n")
    st.push_branches("stack-a")
    st.push_pull(11)
    await refused(
        sw,
        lambda: si.start_stack_review(sw.engine, draft.review_id, by="operator",
                                      via="api"),
        "not_restacked",
        events=1,  # M4b final fix 7 (deliberate): stack.refused, spec §11
    )  # fmt: skip
    assert srec.get_review(core, draft.review_id).draft_task_id == draft.task_id
    assert rec.get_workflow(core, draft.workflow_id).status == "draft"


async def test_two_concurrent_starts_admit_once(sw):
    draft = await create(sw, start=False)

    async def start():
        return await si.start_stack_review(sw.engine, draft.review_id,
                                           by="operator", via="api")  # fmt: skip

    results = await asyncio.gather(start(), start(), return_exceptions=True)
    ok = [r for r in results if not isinstance(r, BaseException)]
    bad = [r for r in results if isinstance(r, BaseException)]
    assert len(ok) == 1 and len(bad) == 1, results
    assert isinstance(bad[0], StackRefused) and bad[0].kind == "not_draft"
    assert len(rec.steps_of(sw.core, draft.workflow_id)) == 1
    assert len(srec.snapshots_of(sw.core, draft.review_id)) == 1


async def test_unknown_review_is_not_found(sw):
    await refused(
        sw,
        lambda: si.start_stack_review(sw.engine, "sr_nope", by="operator", via="api"),
        "not_found",
    )
    await refused(
        sw,
        lambda: si.rerun_stack_review(sw.engine, "sr_nope", by="operator", via="api"),
        "not_found",
    )


# --- (7) rerun -----------------------------------------------------------------


def finish(w, wf_id: str) -> None:
    with w.core.tx():
        w.core.conn.execute(
            "UPDATE workflows SET status = 'completed' WHERE id = ?", (wf_id,)
        )


async def test_rerun(sw):
    core = sw.core
    first = await create(sw)
    err = await refused(
        sw,
        lambda: si.rerun_stack_review(sw.engine, first.review_id, by="operator",
                                      via="api"),
        "running",
    )  # fmt: skip
    assert err.kind in CONFLICT_KINDS
    finish(sw, first.workflow_id)
    again = await si.rerun_stack_review(sw.engine, first.review_id, by="operator",
                                        via="api")  # fmt: skip
    assert again.task_id != first.task_id and again.workflow_id != first.workflow_id
    snaps = srec.snapshots_of(core, first.review_id)
    assert [s.seq for s in snaps] == [2, 1]
    assert snaps[1].superseded_by == again.snapshot_id
    assert snaps[0].id == again.snapshot_id and snaps[0].superseded_by is None
    assert rec.get_workflow(core, again.workflow_id).kind == "review_stack"
    assert sw.kicked == [first.workflow_id, again.workflow_id]


async def test_rerun_of_a_draft_is_refused(sw):
    draft = await create(sw, start=False)
    await refused(
        sw,
        lambda: si.rerun_stack_review(sw.engine, draft.review_id, by="operator",
                                      via="api"),
        "not_draft",
    )  # fmt: skip


async def test_two_concurrent_reruns_one_wins(sw):
    first = await create(sw)
    finish(sw, first.workflow_id)

    async def rerun():
        return await si.rerun_stack_review(sw.engine, first.review_id,
                                           by="operator", via="api")  # fmt: skip

    results = await asyncio.gather(rerun(), rerun(), return_exceptions=True)
    ok = [r for r in results if not isinstance(r, BaseException)]
    bad = [r for r in results if isinstance(r, BaseException)]
    assert len(ok) == 1 and len(bad) == 1, results
    assert isinstance(bad[0], StackRefused) and bad[0].kind == "running"
    assert [s.seq for s in srec.snapshots_of(sw.core, first.review_id)] == [2, 1]


# --- (10) one review per user message -------------------------------------------


async def test_a_retried_message_does_not_create_twice(sw):
    first = await create(sw, message_id="m_1")
    before = counts(sw.core)
    views = gh_calls(sw).count(["pr", "view"])
    again = await create(sw, message_id="m_1")
    assert again.duplicate and again.review_id == first.review_id
    assert again.workflow_id == first.workflow_id
    assert counts(sw.core) == before
    assert gh_calls(sw).count(["pr", "view"]) == views  # no network either
    assert sw.kicked == [first.workflow_id]
    other = await create(sw, URLS[:2], message_id="m_2")
    assert not other.duplicate and other.review_id != first.review_id


async def test_concurrent_creates_from_one_message_make_one_review(sw):
    results = await asyncio.gather(
        create(sw, message_id="m_1"), create(sw, message_id="m_1")
    )
    assert {r.review_id for r in results} == {results[0].review_id}
    assert sorted(r.duplicate for r in results) == [False, True]
    assert counts(sw.core)["stack_reviews"] == 1
    assert len(sw.kicked) == 1


async def test_a_draft_message_may_start_it_once(sw):
    draft = await create(sw, start=False, message_id="m_1")
    started = await si.start_stack_review(sw.engine, draft.review_id, by="operator",
                                          via="api", message_id="m_1")  # fmt: skip
    assert started.started and not started.duplicate
    again = await si.start_stack_review(sw.engine, draft.review_id, by="operator",
                                        via="api", message_id="m_1")  # fmt: skip
    assert again.duplicate and again.snapshot_id == started.snapshot_id
    assert sw.kicked == [draft.workflow_id]


async def test_a_retried_rerun_message_reruns_once(sw):
    first = await create(sw)
    finish(sw, first.workflow_id)
    again = await si.rerun_stack_review(sw.engine, first.review_id, by="operator",
                                        via="api", message_id="m_9")  # fmt: skip
    finish(sw, again.workflow_id)
    retry = await si.rerun_stack_review(sw.engine, first.review_id, by="operator",
                                        via="api", message_id="m_9")  # fmt: skip
    assert retry.duplicate and retry.snapshot_id == again.snapshot_id
    assert len(srec.snapshots_of(sw.core, first.review_id)) == 2
    assert si.review_for_message(sw.core, "m_9") == first.review_id
    assert si.review_for_message(sw.core, "m_nope") is None


# --- (13) the intake source ------------------------------------------------------


def test_the_app_registers_the_stack_source_for_its_life(config):
    from switchboard.app import build
    from switchboard.runtimes.fake import FakeRuntime
    from tests.test_worktrees import make_repo

    make_repo(config.repos[0].path)
    app, _ = build(config, runtimes={"claude": FakeRuntime()}, environ={})
    with TestClient(app):
        source = m4_intake.SOURCES["stack_review"]
        assert isinstance(source, si.StackSource)
        assert isinstance(source, m4_intake.IntakeSource)
    assert "stack_review" not in m4_intake.SOURCES


async def test_the_task_source_holds_the_pr_list(sw):
    got = await create(sw, start=False)
    src = rec.task_source(sw.core, got.task_id)
    brief = json.loads(
        sw.core.conn.execute(
            "SELECT brief_json FROM task_sources WHERE task_id = ?", (got.task_id,)
        ).fetchone()[0]
    )
    assert src.source == "stack_review" and brief["source"] == "stack_review"
    assert all(u in brief["request"] for u in URLS)


# --- M4b final fix 7: a refused start or rerun names the way out ----------------
# Failure modes, written first: a draft listed in the wrong order, or whose
# PR closed, can never be started, and the refusal says only what is wrong
# (a dead end: start and rerun reuse the stored list); the way out names a
# closed PR again, or loses the order; the refused draft start leaves no
# trace (spec §11: `stack.refused`), or the event carries PR-author text; a
# refused create or rerun records the event too.


def _last_event(core):
    row = core.conn.execute(
        "SELECT subject_type, subject_id, kind, data_json FROM events"
        " ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return row[0], row[1], row[2], json.loads(row[3])


async def test_a_draft_in_the_wrong_order_names_the_new_review(sw):
    draft = await create(sw, [url(12), url(11), url(13)], start=False)
    err = await refused(
        sw,
        lambda: si.start_stack_review(sw.engine, draft.review_id, by="operator",
                                      via="api"),
        "wrong_order",
        events=1,
    )  # fmt: skip
    assert err.fix == "create a new stack review with #11, #12, #13"
    assert err.to_detail()["suggested_order"] == [11, 12, 13]
    assert _last_event(sw.core) == (
        "stack_review", draft.review_id, "stack.refused",
        {"kind": "wrong_order", "suggested_order": [11, 12, 13]},
    )  # fmt: skip


async def test_a_draft_with_a_closed_pr_names_the_rest(sw):
    draft = await create(sw, start=False)
    sw.stack.set_pr(12, state="CLOSED", headRefOid=sw.stack.sha("stack-b"))
    err = await refused(
        sw,
        lambda: si.start_stack_review(sw.engine, draft.review_id, by="operator",
                                      via="api"),
        "not_open",
        events=1,
    )  # fmt: skip
    assert err.fix == "create a new stack review with #11, #13"
    assert err.to_detail()["suggested_order"] == [11, 13]
    assert _last_event(sw.core)[2:] == (
        "stack.refused", {"kind": "not_open", "suggested_order": [11, 13]},
    )  # fmt: skip


async def test_a_rerun_with_a_merged_pr_names_the_rest_without_an_event(sw):
    first = await create(sw)
    finish(sw, first.workflow_id)
    sw.stack.set_pr(11, state="MERGED", headRefOid=sw.stack.sha("stack-a"))
    err = await refused(
        sw,
        lambda: si.rerun_stack_review(sw.engine, first.review_id, by="operator",
                                      via="api"),
        "not_open",
    )  # fmt: skip
    assert err.fix == "create a new stack review with #12, #13"
    assert err.to_detail()["suggested_order"] == [12, 13]


async def test_a_create_refusal_keeps_its_own_fix(sw):
    sw.stack.set_pr(12, state="CLOSED", headRefOid=sw.stack.sha("stack-b"))
    err = await refused(sw, lambda: create(sw), "not_open")
    assert "create a new stack review" not in err.fix
    assert err.to_detail()["suggested_order"] is None
