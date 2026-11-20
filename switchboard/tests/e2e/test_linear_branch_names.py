"""Linear branch names: a composed task of a Linear issue is pushed to
`<issue key lowercased>-<title slug>` on GitHub instead of `sb/<task id>`
(admit.issue_branch). Agents' local branches (`sb/<agent id>`) and stacked
branches (`sb/<task id>-<name>`) keep their names.

Failure modes, written down before the code:
1. an injected or other name outside `sb/*` gets pushed: the push gate lets
   through anything but the one name Core assigned at admission;
2. the title smuggles characters into the name (`../`, spaces, `~`, unicode,
   a leading `-`, `.lock`, 300 characters): anything outside `[a-z0-9-]`
   reaches git, or the name is one `git check-ref-format` refuses, or it is
   longer than the cut, or it ends in `-`;
3. two tasks of one issue get the same branch (the second pushes onto the
   first's PR);
4. a task with no Linear identifier, or with one that is not an issue key,
   changes name;
5. an adopted target (the operator's own PR or branch) is renamed;
6. a worker-wake push to the assigned name is refused (push_branch only
   took `sb/*` from a worker wake: the bug this would otherwise ship);
7. an agent's push to a DIFFERENT readable name is allowed, on a worker wake
   or on the operator's message;
8. stacked `sb/<task>-<name>` pushes stop being recognised (the push, and
   `publish.publishing`), or another task's `<name>-2` counts as this
   task's stacked branch;
9. an unrelated local branch of the assigned name in the operator's clone is
   where the task's agents start from;
10. a task linked to its ticket after admission (the ticket judge) keeps
    `sb/<task>` though nothing was pushed, or is renamed after a push, with
    an adopted target, or in only one of the two columns.

`test_a_linear_task_is_published_on_its_named_branch` writes
`linear_branch_names.e2e.json`.
"""

import re
from types import SimpleNamespace

import pytest

from switchboard.compose import admit, publish, records
from switchboard.orchestrator import push_branch
from switchboard.workflow.targets import Target
from tests.e2e.compose_harness import (
    REPO,
    ComposeLinearWorld,
    ComposeWorld,
    approved_task,
    outcome,
)
from tests.e2e.m4_harness import git

CODE = "def login():\n    return True\n"
ISSUE = "ENG-7"
NAMED = "eng-7-add-login"
SAFE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
H = {"Tailscale-User-Login": "me@example.com"}


class NamedWorld(ComposeWorld):
    """ComposeWorld whose `open_composed` admits the task for a Linear issue
    (`linear_id`), as Linear intake does."""

    linear_id: str | None = ISSUE

    def open_composed(self, title, goal, *, started_by="operator", budget_usd=None):
        got = self.call(
            admit.admit_composed, self.core, self.config, title=title, repo=REPO,
            goal=goal, started_by=started_by, origin="dashboard",
            linear_id=self.linear_id,
        )  # fmt: skip
        assert got.error is None and got.task is not None, got.error
        self.add_ref("tasks", got.task.id)
        return got.task.id


@pytest.fixture
def w(tmp_path, monkeypatch):
    world = NamedWorld(tmp_path, monkeypatch)
    world.start()
    yield world
    world.stop()


def admitted(w, title: str, linear_id: str | None, target: Target | None = None) -> str:
    got = w.call(
        admit.admit_composed, w.core, w.config, title=title, repo=REPO, goal="g",
        started_by="operator", origin="dashboard", linear_id=linear_id,
        target=target,
    )  # fmt: skip
    assert got.error is None and got.task is not None, got.error
    w.add_ref("tasks", got.task.id)
    return got.task.id


def branches(w, t: str) -> str:
    """The task's branch: the same in both columns."""
    c = w.call(records.get, w.core, t)
    (wf,) = w.rows("SELECT branch FROM workflows WHERE task_id = ?", t)
    assert c.branch == wf["branch"], (c.branch, wf["branch"])
    return str(c.branch)


def push_call(t: str, agent: str, **extra: str) -> tuple[str, dict]:
    return ("push_branch", {"task": t, "agent_id": agent, **extra})


HOSTILE_TITLES = [
    "Phase B: facts normalised in the run",
    "../../etc/passwd",
    "  spaces   and\ttabs  ",
    "tilde~1 caret^2 colon:3 ?*[x] \\ @{u}",
    "-leading dash --force",
    "ends.lock",
    "refs/heads/main",
    "Ünïcödé ✓ 标题 title",
    "a" * 300,
    "word " * 60,
    "",
    "!!!",
    "ENG-7: says its key twice",
]


def test_names_are_safe_whatever_the_title_says(w):
    names = {}
    for n, title in enumerate(HOSTILE_TITLES, start=1):
        key = f"ENG-{n}"
        name = branches(w, admitted(w, title, key))
        assert SAFE.fullmatch(name), (title, name)
        assert name == key.lower() or name.startswith(key.lower() + "-"), name
        assert len(name) <= admit.BRANCH_MAX and not name.endswith("-"), name
        assert git("check-ref-format", "--branch", name, cwd=w.repo_path) == name
        names[title[:40]] = name
    assert names[HOSTILE_TITLES[0]] == "eng-1-phase-b-facts-normalised-in-the-run"
    assert names[""] == "eng-11" and names["!!!"] == "eng-12"
    # cut at a dash; one endless word is cut inside
    assert names["word " * 8] == "eng-10" + "-word" * 8
    assert names["a" * 40] == "eng-9-" + "a" * 42
    # a team key that starts with a digit (the operator's own)
    t = admitted(w, "Phase B: facts normalised in the run", "1ALL-4708")
    assert branches(w, t) == "1all-4708-phase-b-facts-normalised-in-the-run"


def test_only_a_linear_issue_without_a_target_is_named(w):
    # 4: no identifier, or one that is not an issue key: sb/<task>
    not_keys = ("", "ENG", "ENG-", "../x-1", "eng 1", "ENG-1/x", "-1", "E" * 11 + "-1")
    for bad in (None, *not_keys):
        t = admitted(w, "Add login", bad)
        assert branches(w, t) == f"sb/{t}", bad
    # 5: an adopted target keeps its name
    target = Target("feature/login", "main", w.seed_sha, w.seed_sha, None)
    t = admitted(w, "Add login", ISSUE, target)
    assert branches(w, t) == "feature/login"
    # 3: the same issue again (a Start over): -2, -3, also once the first closed
    first = admitted(w, "Add login", ISSUE)
    second = admitted(w, "Add login", ISSUE)
    w.call(w.core.conn.execute, "UPDATE workflows SET status = 'done'")
    third = admitted(w, "Add  LOGIN!", ISSUE)
    assert [branches(w, x) for x in (first, second, third)] == [
        NAMED, f"{NAMED}-2", f"{NAMED}-3",
    ]  # fmt: skip


# Title keys. This daemon's tasks carry no linear_id (they are opened from chat,
# the issue key leading the title: "1ALL-4708 Phase B: ..."). Ways it can fail,
# written first:
# a. such a task keeps sb/<task> (the feature never fires for the operator);
# b. a title that only mentions a key, or leads with something key-shaped that
#    is not one (a date, a lowercase word, a version), is named after it;
# c. a linked issue loses to the title's key (the link is the truth);
# d. an adopted target is renamed by a title key.
def test_a_title_led_by_an_issue_key_names_the_branch(w):
    t = admitted(w, "1ALL-4708 Phase B: facts normalised in the run", None)
    assert branches(w, t) == "1all-4708-phase-b-facts-normalised-in-the-run"
    t = admitted(w, "ENG-7: fix the login", None)
    assert branches(w, t) == "eng-7-fix-the-login"
    for title in (
        "Fix ENG-7 login", "2026-11 plan", "utf-8 decoding", "v2-3 rollout",
        "ENG-7x cleanup", "ENG-7", "-7 things",
    ):  # fmt: skip
        t = admitted(w, title, None)
        expected = "eng-7" if title == "ENG-7" else f"sb/{t}"
        assert branches(w, t) == expected, title
    t = admitted(w, "OPS-9 rename the thing", ISSUE)  # c: the linked issue wins
    assert branches(w, t).startswith(ISSUE.lower() + "-")
    target = Target("feature/x", "main", w.seed_sha, w.seed_sha, None)
    assert branches(w, admitted(w, "ENG-8 adopt", None, target)) == "feature/x"  # d


def test_a_linear_task_is_published_on_its_named_branch(w):
    a = w.agents
    t, agent = approved_task(w, a)
    assert branches(w, t) == NAMED
    assert w.call(records.agent, w.core, agent).branch == f"sb/{agent}"
    sha = a.commit(agent, {"app/login.py": CODE})
    # 7: another readable name, an sb/ name of another task, the default:
    # refused on a worker wake and on the operator's own message
    others = [f"{NAMED}-2", "eng-8-other", "feature/x", "sb/t_other", "main"]
    refusals = {}
    for other in others:
        out = outcome(
            w.brain_task_wake(t, calls=[push_call(t, agent, target_branch=other)])
        )
        mine = outcome(
            w.brain_user_wake(
                f"push {t} to {other}",
                calls=[push_call(t, agent, target_branch=other)],
            )
        )
        assert out.refused and mine.refused, (other, out, mine)
        assert w.remote_sha(other) in (None, w.remote_sha("main")), other
        refusals[other] = out.reason.replace(t, "<task>")
    assert w.remote_sha(NAMED) is None
    # 6: the worker wake pushes the assigned name, and opens its PR from it
    w.brain_task_wake(
        t,
        calls=[
            push_call(t, agent),
            ("open_pr", {"task": t, "title": "Login", "body": "b"}),
        ],
    )
    pushed, opened = (outcome(r) for r in w.brain_calls[-2:])
    assert not pushed.refused and pushed.status == "pushed", pushed
    assert pushed.result["source_branch"] == f"sb/{agent}"
    assert pushed.result["target_branch"] == NAMED
    assert not opened.refused, opened
    assert w.remote_sha(NAMED) == sha and w.remote_sha(f"sb/{t}") is None
    pr = w.prs()[-1]
    assert pr["head"] == NAMED and pr["base"] == "main"
    # 8: a stacked branch is still sb/<task>-<name>
    sha2 = a.commit(agent, {"app/logout.py": CODE})
    stacked = outcome(
        w.brain_task_wake(t, calls=[push_call(t, agent, target_branch=f"sb/{t}-two")])
    )
    assert not stacked.refused and stacked.status == "pushed", stacked
    assert w.remote_sha(f"sb/{t}-two") == sha2 and w.remote_sha(NAMED) == sha
    done = w.brain_task_wake(
        t, calls=[("finish", {"task": t, "outcome": "pr", "pr_url": pr["url"]})]
    )
    assert done["result"] == "finished: PR verified", done
    assert w.task(t)["status"] == "done"
    w.record(
        "1 a Linear task is pushed to its named branch, and nowhere else",
        branch=NAMED,
        refused=refusals,
        pushed={k: pushed.result[k] for k in ("source_branch", "target_branch")},
        pr={"head": pr["head"], "base": pr["base"]},
        stacked=stacked.result["target_branch"].replace(t, "<task>"),
        finished=done["result"],
    )
    w.write_artifact("linear_branch_names")


def test_a_branch_core_did_not_name_is_not_pushed_from_a_worker_wake(w):
    """1: the gate takes the name only as admission wrote it: with a target
    recorded (an adopted branch, B-R27) or a name of another shape, a worker
    wake does not push it."""
    a = w.agents
    t, agent = approved_task(w, a)
    a.commit(agent, {"app/login.py": CODE})
    for branch, target_json in (
        ("feature/injected", None),
        ("Eng-7-Add-Login", None),
        (NAMED, '{"branch": "' + NAMED + '"}'),
    ):
        w.call(
            w.core.conn.execute,
            "UPDATE composed_tasks SET branch = ?, target_json = ? WHERE task_id = ?",
            (branch, target_json, t),
        )
        out = outcome(w.brain_task_wake(t, calls=[push_call(t, agent)]))
        assert out.refused, (branch, out)
        assert w.remote_sha(branch) is None, branch


def test_publishing_knows_the_task_by_its_branch_and_its_stacked_ones(w):
    t = admitted(w, "Add login", ISSUE)
    again = admitted(w, "Add login", ISSUE)
    assert branches(w, again) == f"{NAMED}-2"
    held = SimpleNamespace(locked=lambda: True)
    locks = push_branch._LOCKS.setdefault(w.core, {})

    def busy(target: str) -> tuple[bool, bool]:
        locks.clear()
        locks[(REPO, target)] = held
        try:
            return (
                w.call(publish.publishing, w.core, t),
                w.call(publish.publishing, w.core, again),
            )
        finally:
            locks.clear()

    assert busy(NAMED) == (True, False)
    assert busy(f"sb/{t}-two") == (True, False)
    assert busy(f"{NAMED}-2") == (False, True)  # the other task's, not a stack
    assert busy(f"sb/{again}-two") == (False, True)


def test_agents_never_start_from_a_local_branch_of_that_name(w):
    """9: the operator's clone has its own `eng-7-add-login`."""
    theirs = git(
        "-c", "user.name=o", "-c", "user.email=o@example.com", "commit-tree",
        f"{w.seed_sha}^{{tree}}", "-p", w.seed_sha, "-m", "theirs", cwd=w.repo_path,
    )  # fmt: skip
    git("update-ref", f"refs/heads/{NAMED}", theirs, cwd=w.repo_path)
    t = w.open_composed("Add login", "g")
    assert branches(w, t) == NAMED
    agent = w.spawn(t)
    start = git("rev-parse", "HEAD", cwd=w.worktree(agent))
    assert start == git("rev-parse", "main", cwd=w.repo_path) != theirs
    # an sb/<task> branch Switchboard has locally is still the start
    w.linear_id = None
    plain = w.open_composed("Add logout", "g")
    git("update-ref", f"refs/heads/sb/{plain}", theirs, cwd=w.repo_path)
    agent = w.spawn(plain)
    assert git("rev-parse", "HEAD", cwd=w.worktree(agent)) == theirs


# --- 10: the ticket comes after admission (the ticket judge) ---------------------


@pytest.fixture
def lw(tmp_path, monkeypatch):
    world = ComposeLinearWorld(tmp_path, monkeypatch, linear={"ticket_judge": True})
    world.start()
    yield world
    world.stop()


def test_a_ticket_made_after_admission_names_the_branch(lw):
    w = lw
    r = w.client.post(
        "/api/tasks", headers=H,
        json={"title": "Fix the login crash!", "repo": REPO, "mode": "deliver",
              "body": "The login form crashes on an empty password."},
    )  # fmt: skip
    assert r.status_code == 201, r.text
    t = r.json()["id"]
    w.add_ref("tasks", t)
    key = w.task(t)["linear_id"]
    assert key is not None
    name = f"{key.lower()}-fix-the-login-crash"
    assert branches(w, t) == name
    (named,) = [e for e in w.events(kind=admit.BRANCH_NAMED) if e["subject_id"] == t]
    assert (named["branch"], named["was"]) == (name, f"sb/{t}")

    def rename(task: str) -> None:
        with w.core.tx():
            admit.rename_for_issue_tx(w.core, task, "ENG-900", "Another name")

    # never again: the task has its name
    w.call(rename, t)
    assert branches(w, t) == name
    # never after a push started, with a PR, or with an adopted target
    for column, value in (
        (None, None),
        ("pr_number", 4),
        ("target_json", '{"branch": "x"}'),
    ):
        got = w.call(
            admit.admit_composed, w.core, w.config, title="Later", repo=REPO,
            goal="g", started_by="operator", origin="dashboard",
        )  # fmt: skip
        other = got.task.id
        w.add_ref("tasks", other)
        if column is None:
            w.call(
                w.core._event, "task", other, push_branch.OP_EVENT, target=f"sb/{other}"
            )
        else:
            w.call(
                w.core.conn.execute,
                f"UPDATE composed_tasks SET {column} = ? WHERE task_id = ?",
                (value, other),
            )
        w.call(rename, other)
        assert w.call(records.get, w.core, other).branch == f"sb/{other}", column
    # and with nothing in the way, it does
    got = w.call(
        admit.admit_composed, w.core, w.config, title="Later", repo=REPO,
        goal="g", started_by="operator", origin="dashboard",
    )  # fmt: skip
    w.add_ref("tasks", got.task.id)
    w.call(rename, got.task.id)
    assert branches(w, got.task.id) == "eng-900-another-name"
