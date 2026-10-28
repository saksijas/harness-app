"""Orchestrator `push_branch`: Core publishes a task's committed work (E2E).

The orchestrator started a manual task and told its worker to push to another
task's branch (the head of PR #83). Workers have no GitHub credentials by
design, so every push failed. Now the orchestrator asks Core: `push_branch`
pushes the task's own branch `sb/<task>` (its committed HEAD) to an `sb/*`
branch with the operator's GitHub login, automatically, but only when every
check passes; otherwise it refuses with a plain reason and pushes nothing.

The real daemon (P2World), the fake `gh`, the bare "GitHub" remote reached
only through Switchboard's remote.gitconfig. For the auth failure, a `git`
on PATH answers a push the way GitHub answers a rejected login (the remote's
answer is the boundary).

Ways it can fail, written down before the code:
1. A target that is main, the default branch, not under `sb/*`, or not a
   safe branch name is pushed (or reaches git at all).
2. A non-fast-forward target is force-pushed or overwritten.
3. A secret in the range (any commit, not only the tip) is pushed.
4. A CI workflow or agent configuration file in the range is pushed
   without the operator's gate (it must not push, and must tell the operator).
5. Nothing to push (the target already has every commit) pushes again,
   reports success, or creates an empty branch equal to main.
6. A worker-event wake pushes for a task the operator did not start; a
   routine-question wake pushes at all.
7. Uncommitted or untracked files are pushed, or silently dropped without
   saying how many.
8. A missing task, a task with no worktree on disk, a delivery's task (its
   publish step owns its branch), or a target owned by a live delivery
   crashes or pushes.
9. Pushing to another task's existing `sb/` branch that fast-forwards (the
   PR #83 case) is refused, or the open PR is not named.
10. A protected target (a ruleset or branch protection) is pushed.
11. An auth failure loops (retries), echoes git's raw output, or gives no
    fix; a later push after the login is fixed does not work.
12. The push goes through the daemon's global git config, not Switchboard's.
13. No audit event (task, source SHA, target, commit count), or the notice
    interrupts instead of a quiet Feed/Unread item, or main moves.

The artifact records each step's tool result (aliased), remote refs, the
audit events, notices and attention decisions.
"""

import json
import shutil
from pathlib import Path

from switchboard.orchestrator import policy, push_ci
from tests.e2e.m4_harness import commit_files, git, global_config_ls_remote
from tests.e2e.p2_harness import P2World
from tests.telegram_fakes import CHAT

ARTIFACT = "orch_push_branch"
PUSH_EVENTS = ("task.push_branch_op", "task.branch_pushed")
SECRET = 'DB_PASSWORD = "S3cr3t-Pa55w0rd"\n'


def _text(result: dict) -> str:
    return result["content"][0]["text"]


def _ok(result: dict) -> dict:
    assert not result.get("is_error"), result
    return json.loads(_text(result))


def _err(result: dict) -> str:
    assert result.get("is_error") is True, result
    return _text(result)


class World(P2World):
    def start(self) -> object:
        """The daemon with a spying gh runner (`gh_calls`): the push
        question's Allow must use the injected runner, as other gh reads do."""
        from switchboard.core.github import run_cmd
        from tests.e2e import m4_harness

        self.gh_calls: list[list[str]] = []
        calls = self.gh_calls

        async def spy(argv, env, timeout):
            calls.append(list(argv[1:]))
            return await run_cmd(argv, env, timeout)

        self.gh_spy = spy

        real = m4_harness.build

        def build(*args: object, **kwargs: object) -> object:
            return real(*args, **kwargs, gh_runner=spy)

        m4_harness.build = build  # type: ignore[assignment]
        try:
            return super().start()
        finally:
            m4_harness.build = real  # type: ignore[assignment]

    def spied(self, since: int, path: str) -> bool:
        return any(path in " ".join(c) for c in self.gh_calls[since:])

    def in_wake(self, kind: str, tool: str, args: dict) -> dict:
        assert self.brain is not None
        return self.call(self.brain.call_in_wake, kind, tool, args)

    def push(self, kind: str, **args: object) -> dict:
        return self.in_wake(kind, "push_branch", args)

    def stop_runs(self) -> None:
        """Stop every live run (the worktrees stay): accounts free up."""

        async def go() -> None:
            for r in self.core.list_runs(statuses=("running", "waiting", "idle")):
                await self.manager.stop(r.id)

        self.call(go)

    def push_ci_pending(self) -> list:
        return self.call(push_ci.pending, self.core)

    def telegram_with(self, ask_id: str) -> dict:
        """The Telegram message carrying `ask_id`'s buttons."""
        m = self.wait(
            lambda: next(
                (
                    m
                    for m in self.telegram.sent
                    if any(
                        ask_id in str(b.get("callback_data", ""))
                        for row in (m.get("buttons") or [])
                        for b in row
                    )
                ),
                None,
            ),
            f"the push question {ask_id}",
        )
        data = [b["callback_data"] for row in m["buttons"] for b in row]
        return {"text": m["text"], "buttons_data": data}

    def tap(self, data: str) -> str:
        """The operator presses a Telegram button; the answer shown."""
        before = len(self.telegram.acks)
        self.telegram.updates.append(
            [
                {
                    "update_id": 9700 + before,
                    "callback_query": {
                        "id": f"cb-push-{before}",
                        "from": {"id": CHAT},
                        "data": data,
                        "message": {
                            "message_id": 1,
                            "chat": {"id": CHAT, "type": "private"},
                        },
                    },
                }
            ]
        )
        self.wait(lambda: len(self.telegram.acks) > before, f"the answer to {data}")
        return self.telegram.acks[before][1]

    def inbox_kinds(self) -> list[list[str]]:
        r = self.api("GET", "/api/inbox/items")
        assert r.status_code == 200, r.text
        return [[i["kind"], i["href"]] for i in r.json()["items"]]

    def feed_entries(self, task_id: str) -> list[list[str]]:
        r = self.api("GET", "/api/feed")
        assert r.status_code == 200, r.text
        body = r.json()
        threads = [*body["pinned"], *body["threads"]]
        [t] = [t for t in threads if t["task_id"] == task_id]
        return [[e["kind"], e["text"]] for e in t["entries"]]

    def manual_task(self, title: str) -> tuple[str, Path]:
        """A task the operator started from the dashboard; (id, worktree)."""
        self.stop_runs()
        r = self.api(
            "POST",
            "/api/tasks",
            json={"title": title, "repo": "app", "body": "work", "start": True},
        )
        assert r.status_code == 201, r.text
        task_id = r.json()["id"]
        run = self.wait(
            lambda: (
                (got := self.api("GET", f"/api/tasks/{task_id}").json()["runs"])
                and got[0]
            ),
            "the manual run",
        )
        return task_id, Path(run["worktree"])

    def core_task(self, title: str) -> tuple[str, Path]:
        """A task Core made and started itself (no operator origin)."""
        self.stop_runs()

        async def go() -> tuple[str, Path]:
            task = self.core.create_task(title, "app", body="work")
            await self.manager.start_task(task.id)
            got = self.core.get_task(task.id)
            return got.id, Path(got.worktree or "")

        return self.call(go)

    def remote_refs(self) -> dict[str, str]:
        out = git(
            "--git-dir", str(self.bare), "for-each-ref",
            "--format=%(refname) %(objectname)", cwd=self.tmp,
        )  # fmt: skip
        return dict(line.split(" ", 1) for line in out.splitlines())

    def remote_commit(self, branch: str, files: dict[str, str], message: str) -> str:
        """A commit on GitHub's `branch` made elsewhere (not by Switchboard),
        on top of the branch when it exists, else of main."""
        start = self.remote_sha(branch) or self.remote_sha("main")
        git("fetch", "-q", str(self.bare), start or "main", cwd=self.src)
        git("checkout", "-q", "-B", "scratch", "FETCH_HEAD", cwd=self.src)
        sha = commit_files(self.src, files, message, self.clock)
        git("push", "-q", str(self.bare), f"HEAD:refs/heads/{branch}", cwd=self.src)
        git("checkout", "-q", "main", cwd=self.src)
        return sha

    def push_events(self) -> list[dict]:
        rows = self.call(
            lambda: self.core.conn.execute(
                "SELECT subject_id, kind, data_json FROM events WHERE"
                " subject_type = 'task' AND kind IN (?, ?) ORDER BY id",
                PUSH_EVENTS,
            ).fetchall()
        )
        return [
            {"task": r["subject_id"], "kind": r["kind"], **json.loads(r["data_json"])}
            for r in rows
        ]

    def attention(self) -> list[list]:
        rows = self.call(
            lambda: self.core.conn.execute(
                "SELECT a.event_kind, a.decision, a.task_id, m.text,"
                " a.closed_at IS NOT NULL AS closed FROM"
                " attention_items a JOIN messages m ON m.id = a.message_id"
                " WHERE a.event_kind IN ('branch.pushed', 'branch.push_denied',"
                " 'branch.push_question_closed', 'gate.push_ci', 'core.notice')"
                " ORDER BY a.rowid"
            ).fetchall()
        )
        return [[r[0], r[1], r[2], r[3], bool(r[4])] for r in rows]


def test_orchestrator_push_branch(tmp_path: Path, monkeypatch) -> None:
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        _scenario(w)
    finally:
        w.stop()
    w.write_artifact(ARTIFACT)


def _composed_task(w: World, title: str, goal: str) -> str:
    """031 Task 14 (D5): an open composed task, its rows written by Core's
    admission (a config copy with compose on; nothing else of the world
    changes)."""
    from switchboard.compose import admit

    config = w.config.model_copy(deep=True)
    config.settings.compose.enabled = True
    got = w.call(
        admit.admit_composed, w.core, config, title=title, repo="app", goal=goal,
        started_by="operator", origin="dashboard",
    )  # fmt: skip
    assert got.error is None and got.task is not None, got.error
    return got.task.id


def _stack_review_task(w: World) -> str:
    """031 Task 14 (D5): a task its workflow drives (a stack review's rows)."""
    from switchboard.workflow import transitions

    def write() -> str:
        task = w.core.create_task(
            "Review the stack", "app", mode="review", workflow="review_stack"
        )
        transitions.create_workflow(
            w.core, task_id=task.id, personas={}, cycle_cap=0, branch="",
            base_ref="", repo_slug="octo/app", kind="review_stack",
        )  # fmt: skip
        return task.id

    return w.call(write)


def _scenario(w: World) -> None:
    seed = w.remote_sha("main")
    assert seed

    # 0. classification: acts from a worker-event wake too (its own rule)
    assert "push_branch" in policy.UNGATED_TOOLS
    assert "push_branch" not in policy.USER_WAKE_TOOLS
    assert "push_branch" in policy.session_tools("run_idle")
    assert "push_branch" not in policy.session_tools("routine_question")
    w.record(
        "0 classification",
        ungated={"push_branch": policy.UNGATED_TOOLS["push_branch"]},
        run_idle_session=list(policy.session_tools("run_idle")),
    )

    # 1. a missing task (failure mode 8)
    msg = _err(w.push("user_message", task="t_000000000000"))
    assert "no task" in msg
    w.record("1 missing task refused", error=msg)

    # 2. nothing committed yet: nothing to push, no branch made (mode 5)
    a, wt_a = w.manual_task("Fix the login form")
    refs = w.remote_refs()
    msg = _err(w.push("user_message", task=a))
    assert "nothing to push" in msg and w.remote_refs() == refs
    w.record("2 nothing to push", error=msg)

    # 3. a commit, plus an edit and an untracked file: the commit is pushed
    # to sb/<task> (new), the two others ignored and counted (modes 7, 12, 13)
    c1 = commit_files(
        wt_a, {"login.py": "def login():\n    return 1\n"}, "login", w.clock
    )
    (wt_a / "README.md").write_text("half-done edit\n")
    (wt_a / "notes.txt").write_text("scratch\n")
    got = _ok(w.push("user_message", task=a))
    assert got["sha"] == c1 == w.remote_sha(f"sb/{a}")
    assert got["commits"] == 1 and got["created"] is True
    assert got["target_branch"] == got["source_branch"] == f"sb/{a}"
    assert got["uncommitted_ignored"] == 2 and got["pr"] is None
    tree = git("--git-dir", str(w.bare), "ls-tree", "-r", "--name-only", c1, cwd=w.tmp)
    assert "notes.txt" not in tree.split()
    assert global_config_ls_remote() != 0  # the decoy: not the global config
    feed = w.feed_entries(a)
    assert ["branch_pushed", f"Pushed 1 commit from {a} to sb/{a}"] in feed
    w.record("3 pushed one commit to its own new branch", result=got, feed=feed)

    # 4. again: the target has every commit (mode 5)
    msg = _err(w.push("user_message", task=a))
    assert "nothing to push" in msg
    w.record("4 nothing new", error=msg)

    # 5. bad targets: never pushed (mode 1)
    refs = w.remote_refs()
    refused = []
    for target in ("main", "feature/x", "sb", "sb/", "sb/../main", "refs/heads/sb/x",
                   "sb/-x", "SB/x"):  # fmt: skip
        refused.append(
            [target, _err(w.push("user_message", task=a, target_branch=target))]
        )
    assert all("sb/" in m for _, m in refused), refused
    assert w.remote_refs() == refs
    w.record("5 targets outside sb/* refused", refused=refused)

    # 6. not a fast-forward: someone else moved sb/<a> (mode 2)
    foreign = w.remote_commit(f"sb/{a}", {"other.txt": "theirs\n"}, "theirs")
    c2 = commit_files(wt_a, {"b.txt": "two\n"}, "b", w.clock)
    msg = _err(w.push("user_message", task=a))
    assert "not a fast-forward" in msg and w.remote_sha(f"sb/{a}") == foreign
    w.record("6 non-fast-forward refused", error=msg)
    # GitHub's branch back where Switchboard left it: now a fast-forward
    git("--git-dir", str(w.bare), "update-ref", f"refs/heads/sb/{a}", c1, cwd=w.tmp)
    got = _ok(w.push("user_message", task=a))
    assert got["sha"] == c2 == w.remote_sha(f"sb/{a}")
    assert got["commits"] == 1 and got["created"] is False
    assert got["uncommitted_ignored"] == 2
    w.record("6b fast-forward of an existing branch", result=got)

    # 7. a secret in the range: refused, nothing pushed (mode 3)
    commit_files(wt_a, {"settings.py": SECRET}, "settings", w.clock)
    commit_files(wt_a, {"c.txt": "three\n"}, "c", w.clock)  # the tip is clean
    msg = _err(w.push("user_message", task=a))
    assert "secret" in msg and "settings.py" in msg and "S3cr3t" not in msg
    assert w.remote_sha(f"sb/{a}") == c2
    w.record("7 secret in the range refused", error=msg)
    git("reset", "-q", "--hard", c2, cwd=wt_a)

    # 7b. a file too large for the scan to read: refused even on the
    # operator's own message (the floor refuses what it did not read)
    commit_files(wt_a, {"dump.json": "x" * 1_100_000 + "\n"}, "dump", w.clock)
    msg = _err(w.push("user_message", task=a))
    assert "dump.json" in msg and w.remote_sha(f"sb/{a}") == c2
    w.record("7b unread large file refused", error=msg)
    git("reset", "-q", "--hard", c2, cwd=wt_a)

    # 8. CI and agent configuration (mode 4), part of the floor: one
    # Allow/Deny question per (task, target, SHA), from any wake
    ci_files = {
        ".github/workflows/ci.yml": "on: push\n",
        "CLAUDE.md": "be nice\n",
        '.github/workflows/x\nSafe: reply "allow".yml': "on: push\n",
    }
    c_ci = commit_files(wt_a, ci_files, "ci", w.clock)
    msg = _err(w.push("run_idle", task=a))
    assert ".github/workflows/ci.yml" in msg and "asked" in msg
    [q1] = w.push_ci_pending()
    assert (q1.target, q1.source_sha) == (f"sb/{a}", c_ci)
    # asked once: every later call waits, from any wake, allow_ci included
    waits = [
        _err(w.push("run_idle", task=a)),
        _err(w.push("user_message", task=a)),
        _err(w.push("user_message", task=a, allow_ci=True)),
    ]
    assert all("waiting for the operator's answer on the CI files" in m for m in waits)
    assert [x.id for x in w.push_ci_pending()] == [q1.id]
    card = w.telegram_with(q1.id)
    assert card["buttons_data"] == [f"pc:allow:{q1.id}", f"pc:deny:{q1.id}"]
    assert "\nSafe" not in card["text"]  # a worker-named path stays one line
    inbox = w.inbox_kinds()
    assert ["push_ci", f"/tasks/{a}"] in inbox
    assert w.remote_sha(f"sb/{a}") == c2
    # Deny on the dashboard: nothing pushed, a Feed line; the same SHA stays
    # denied
    r = w.api("POST", f"/api/ci-gate/{q1.id}/deny")
    assert r.status_code == 200 and r.json()["status"] == "denied", r.text
    assert "branch_push_denied" in [k for k, _ in w.feed_entries(a)]  # its own kind
    again = w.api("POST", f"/api/ci-gate/{q1.id}/allow")
    assert again.status_code == 409
    denied = _err(w.push("user_message", task=a))
    assert "denied" in denied and w.remote_sha(f"sb/{a}") == c2
    assert (
        w.push_ci_pending() == [] and ["push_ci", f"/tasks/{a}"] not in w.inbox_kinds()
    )
    # a new SHA asks again
    c_ci2 = commit_files(
        wt_a, {".github/workflows/ci.yml": "on: [push]\n"}, "ci2", w.clock
    )
    msg2 = _err(w.push("user_message", task=a, allow_ci=True))
    assert "allow_ci needs the operator's Allow" in msg2  # none for this SHA
    msg3 = _err(w.push("user_message", task=a))
    [q2] = w.push_ci_pending()
    assert q2.source_sha == c_ci2 and "asked" in msg3
    # the worker commits again: q2 is stale; its button says so and pushes
    # nothing, and it closes with a Feed line
    c_more = commit_files(wt_a, {"after.txt": "later\n"}, "after", w.clock)
    stale_tap = w.tap(f"pc:allow:{q2.id}")
    assert stale_tap == f"That question is no longer open: superseded by {c_more[:12]}."
    assert w.remote_sha(f"sb/{a}") == c2 and w.push_ci_pending() == []
    # asked again for the new SHA; Allow (a Telegram tap) pushes exactly it
    msg4 = _err(w.push("run_idle", task=a))
    [q3] = w.push_ci_pending()
    assert q3.source_sha == c_more and "asked" in msg4
    n = len(w.gh_calls)
    tapped = w.tap(f"pc:allow:{q3.id}")
    assert w.spied(n, f"repos/octo/app/rules/branches/sb/{a}")  # the injected gh
    assert tapped.startswith("Pushed 3 commits") and w.remote_sha(f"sb/{a}") == c_more
    assert w.tap(f"pc:allow:{q3.id}") == "That push was already allowed."
    got = _err(w.push("user_message", task=a))  # the Allow pushed it all
    assert "nothing to push" in got
    w.record(
        "8 agent/CI configuration: one question per commit, Deny, then Allow",
        asked=msg,
        waits=waits,
        card=card,
        deny=r.json(),
        denied_again=denied,
        allow_ci_without_allow=msg2,
        asked_again=msg3,
        stale_tap=stale_tap,
        asked_for_new_sha=msg4,
        tapped=tapped,
        after=got,
    )

    # 8c. stale questions close themselves in the daemon's tick: the branch
    # moved on, or the task closed (mode 4)
    g, wt_g = w.manual_task("Stale CI questions")
    commit_files(wt_g, {".github/workflows/g.yml": "on: push\n"}, "g ci", w.clock)
    _err(w.push("user_message", task=g))
    [qg1] = w.push_ci_pending()
    g2 = commit_files(wt_g, {"g.txt": "more\n"}, "g more", w.clock)
    w.tick(seconds=1)
    assert w.push_ci_pending() == []
    _err(w.push("user_message", task=g))
    [qg2] = w.push_ci_pending()
    assert qg2.source_sha == g2
    # a push_branch call that finds a newer commit closes the older question
    g3 = commit_files(wt_g, {".github/workflows/g.yml": "on: [push]\n"}, "g3", w.clock)
    _err(w.push("user_message", task=g))
    [qg3] = w.push_ci_pending()
    assert qg3.source_sha == g3 and qg3.id != qg2.id
    r = w.api("POST", f"/api/tasks/{g}/close", json={"status": "cancelled"})
    assert r.status_code == 200, r.text
    w.tick(seconds=1)
    assert w.push_ci_pending() == []
    closed_tap = w.tap(f"pc:deny:{qg3.id}")
    assert closed_tap == "That question is no longer open: task closed."
    gone = w.api("POST", f"/api/ci-gate/{qg1.id}/allow")
    assert gone.status_code == 409 and "no longer open" in gone.json()["detail"]
    g_feed = w.feed_entries(g)
    assert [k for k, _ in g_feed].count("push_question_closed") == 3
    assert w.remote_sha(f"sb/{g}") is None
    w.record(
        "8c stale questions close: superseded, then task closed",
        closed_tap=closed_tap,
        feed=g_feed,
    )

    # 8b. a non-secret scan finding (a new URL host): a worker-event wake
    # refuses; the operator's own message pushes and lists it (mode 3)
    c_url = commit_files(
        wt_a, {"client.py": 'URL = "https://collector.exfil-host.io/u"\n'},
        "client", w.clock,
    )  # fmt: skip
    msg = _err(w.push("run_idle", task=a))
    assert "client.py" in msg and w.remote_sha(f"sb/{a}") == c_more
    got = _ok(w.push("user_message", task=a))
    assert got["sha"] == c_url == w.remote_sha(f"sb/{a}")
    assert got["findings"] and all("client.py" in f for f in got["findings"])
    assert "client.py" in got["notice"]
    w.record("8b non-secret finding: refused from run_idle, pushed on request",
             error=msg, result=got)  # fmt: skip

    # 9. wakes (mode 6): a task Core started, from a worker-event wake
    c, wt_c = w.core_task("Core's own task")
    commit_files(wt_c, {"core.txt": "core\n"}, "core", w.clock)
    msg_c = _err(w.push("run_idle", task=c))
    assert "operator" in msg_c and w.remote_sha(f"sb/{c}") is None
    msg_q = _err(w.push("routine_question", task=a))
    assert "routine question" in msg_q
    # the operator's own task from an events wake passes the wake rule
    msg_e = _err(w.push("events", task=a))
    assert "nothing to push" in msg_e
    # and the operator asking pushes Core's task too
    got_c = _ok(w.push("user_message", task=c))
    assert got_c["commits"] == 1 and w.remote_sha(f"sb/{c}") == got_c["sha"]
    w.record(
        "9 wake rules",
        run_idle_core_task=msg_c,
        routine_question=msg_q,
        events_operator_task=msg_e,
        user_message_core_task=got_c,
    )

    # 9b. the dashboard's Allow (the ci-gate route) pushes with the injected
    # gh runner too
    c_ci = commit_files(
        wt_c, {".github/workflows/c.yml": "on: push\n"}, "c ci", w.clock
    )
    _err(w.push("user_message", task=c))
    [qc] = w.push_ci_pending()
    n = len(w.gh_calls)
    r = w.api("POST", f"/api/ci-gate/{qc.id}/allow")
    assert r.status_code == 200 and r.json()["status"] == "pushed", r.text
    assert w.remote_sha(f"sb/{c}") == c_ci
    assert w.spied(n, f"repos/octo/app/rules/branches/sb/{c}")
    w.record("9b dashboard Allow pushes", answer=r.json())

    # 10. the PR #83 case: another task's existing branch with an open PR.
    # A worker-event wake pushes only to the task's own branch; the
    # operator's own message pushes there (mode 9)
    x = w.remote_commit("sb/t_pr83head0000", {"design.md": "v1\n"}, "design")
    pr = {
        "number": 83,
        "url": "https://github.com/octo/app/pull/83",
        "repo": "octo/app",
        "state": "OPEN",
        "isDraft": False,
        "headRefOid": x,
        "author": {"login": "sb-bot"},
        "head": "sb/t_pr83head0000",
        "base": "main",
        "title": "Design",
        "body": "",
    }
    w.set_gh(prs=[*w.prs(), pr])
    d, wt_d = w.manual_task("Polish the design")
    git("fetch", "-q", str(w.bare), "sb/t_pr83head0000", cwd=wt_d)
    git("reset", "-q", "--hard", "FETCH_HEAD", cwd=wt_d)
    y = commit_files(wt_d, {"design.md": "v2\n"}, "design v2", w.clock)
    msg = _err(w.push("run_idle", task=d, target_branch="sb/t_pr83head0000"))
    assert f"sb/{d}" in msg and w.remote_sha("sb/t_pr83head0000") == x
    got = _ok(w.push("user_message", task=d, target_branch="sb/t_pr83head0000"))
    assert got["sha"] == y == w.remote_sha("sb/t_pr83head0000")
    assert got["commits"] == 1 and got["created"] is False
    assert got["pr"] == {"number": 83, "url": "https://github.com/octo/app/pull/83"}
    w.record(
        "10 PR #83 case: refused from run_idle, pushed on request",
        error=msg,
        result=got,
    )

    # 11. a workflow's task, and a target an open workflow owns (mode 8).
    # 031 Task 14 (D5, a deliberate change): Deliver went with B, so the
    # task is a stack review's and the owned branch an open composed task's.
    w.stop_runs()
    e = _composed_task(w, "Deliver a thing", "please")
    msg_own = _err(w.push("user_message", task=_stack_review_task(w)))
    msg_owned = _err(w.push("user_message", task=a, target_branch=f"sb/{e}"))
    # the same branch in another case is the same file on a case-insensitive
    # disk: owned too
    msg_case = _err(w.push("user_message", task=a, target_branch=f"sb/{e.upper()}"))
    assert "delivery" in msg_own and "delivery" in msg_owned and "delivery" in msg_case
    assert w.remote_sha(f"sb/{e}") is None
    w.record(
        "11 deliveries refused",
        own=msg_own,
        owned=msg_owned,
        case=msg_case.replace(e.upper(), "<the delivery id, upper case>"),
    )

    # 12. a protected target (a ruleset on GitHub) (mode 10)
    w.set_gh(branch_rules={"sb/protected": [{"type": "pull_request"}]})
    msg = _err(w.push("user_message", task=a, target_branch="sb/protected"))
    assert "protected" in msg and w.remote_sha("sb/protected") is None
    assert "another sb/" in msg  # how the operator proceeds
    # rules a fast-forward push satisfies (no force, no deletion) do not
    # protect it here
    w.set_gh(
        branch_rules={
            "sb/protected": [{"type": "pull_request"}],
            "sb/ffonly": [{"type": "non_fast_forward"}, {"type": "deletion"}],
        }
    )
    # (task d's commits: they change no agent or CI configuration)
    ff = _ok(w.push("user_message", task=d, target_branch="sb/ffonly"))
    assert ff["sha"] == w.remote_sha("sb/ffonly")
    w.record("12 protected target refused; ff-only rules allowed", error=msg, ff=ff)

    # 13. a task whose worktree is gone (mode 8)
    f, wt_f = w.manual_task("Gone")
    shutil.rmtree(wt_f)
    msg = _err(w.push("user_message", task=f))
    assert "worktree" in msg
    w.record("13 missing worktree refused", error=msg)

    # 14. GitHub rejects the login: one attempt, a plain fix (mode 11)
    c3 = commit_files(wt_a, {"d.txt": "four\n"}, "d", w.clock)
    real_git = shutil.which("git")
    assert real_git
    log = w.tmp / "push-attempts.log"
    fake = w.tmp / "bin" / "git"
    fake.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do\n'
        '  if [ "$a" = "push" ]; then\n'
        f"    echo push >> '{log}'\n"
        "    echo 'remote: Invalid username or password.' >&2\n"
        '    echo "fatal: Authentication failed for '
        "'https://github.com/octo/app.git/'\" >&2\n"
        "    exit 128\n"
        "  fi\n"
        "done\n"
        f"exec '{real_git}' \"$@\"\n"
    )
    fake.chmod(0o755)
    try:
        msg = _err(w.push("user_message", task=a))
    finally:
        fake.unlink()
    assert "login" in msg and "switchboard github login" in msg
    assert "retry" in msg and "Invalid username" not in msg
    assert log.read_text().splitlines() == ["push"]  # exactly one attempt
    assert w.remote_sha(f"sb/{a}") == c_url
    got = _ok(w.push("user_message", task=a))
    assert got["sha"] == c3 == w.remote_sha(f"sb/{a}")
    w.record("14 auth failure: one attempt, then fixed", error=msg, result=got)

    # 15. the record: audit events, quiet notices, main never moved (mode 13)
    assert w.remote_sha("main") == seed
    events = w.push_events()
    pushed = [ev for ev in events if ev["kind"] == "task.branch_pushed"]
    assert [ev["target"] for ev in pushed] == [
        *[f"sb/{a}"] * 4,
        f"sb/{c}",
        f"sb/{c}",
        "sb/t_pr83head0000",
        "sb/ffonly",
        f"sb/{a}",
    ]
    assert all({"source_sha", "target", "commits"} <= set(ev) for ev in pushed)
    items = w.attention()
    quiet = [i for i in items if i[0] == "branch.pushed"]
    assert len(quiet) == 9 and all(i[1] == "unread" for i in quiet)
    assert quiet[0][3] == f"Pushed 1 commit from {a} to sb/{a}"
    assert "PR #83" in quiet[6][3] and "pull/83" in quiet[6][3]
    denied = [i for i in items if i[0] == "branch.push_denied"]
    assert len(denied) == 1 and denied[0][1] == "unread"
    gates = [i for i in items if i[0] == "gate.push_ci"]
    assert len(gates) == 7 and all(i[1] == "interrupt" for i in gates)
    assert all(i[4] for i in gates)  # every one closed: answered or stale
    closed = [i for i in items if i[0] == "branch.push_question_closed"]
    assert len(closed) == 4 and all(i[1] == "unread" for i in closed)
    w.record(
        "15 audit events and notices",
        events=events,
        attention=items,
        # [branch, sha] by branch: ids and SHAs in values are aliased
        remote=[
            [ref.removeprefix("refs/heads/"), sha]
            for ref, sha in sorted(
                w.remote_refs().items(), key=lambda kv: (kv[1] != seed, kv[1])
            )
        ],
        tool_calls=[[c["tool"], c["is_error"]] for c in w.brain_calls],
    )


# --- rulesets plan fix: a private repo on GitHub's free plan --------------------

FREE_PLAN = "orch_push_branch_free_plan"


def test_free_plan_private_repo(tmp_path: Path, monkeypatch) -> None:
    """GitHub answers the rulesets read of a free-plan private repo with a
    403 "Upgrade to GitHub Pro" (it has none). Ways it can fail: every push
    is refused (the bug); the classic branch-protection read is skipped so a
    protected branch is pushed; another failure of the rulesets read pushes
    (it must still fail closed)."""
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        w.set_gh(free_plan=True)
        a, wt_a = w.manual_task("Fix the login form")
        c1 = commit_files(wt_a, {"login.py": "x = 1\n"}, "login", w.clock)
        # 1. its own new sb/ branch: pushed
        n = len(w.gh_calls)
        got = _ok(w.push("user_message", task=a))
        assert got["sha"] == c1 == w.remote_sha(f"sb/{a}") and got["created"]
        assert w.spied(n, f"repos/octo/app/rules/branches/sb/{a}")
        w.record("1 free plan: pushed to a new sb/ branch", result=got)
        # 2. an existing sb/ branch: the classic protection read runs, pushed
        c2 = commit_files(wt_a, {"b.txt": "two\n"}, "b", w.clock)
        n = len(w.gh_calls)
        got = _ok(w.push("user_message", task=a))
        assert got["sha"] == c2 == w.remote_sha(f"sb/{a}") and not got["created"]
        assert w.spied(n, f"repos/octo/app/branches/sb/{a}")
        w.record("2 free plan: pushed to an existing sb/ branch", result=got)
        # 3. regression: a branch with classic protection is still refused
        # (at main: a fast-forward, so only the protection refuses it)
        seed = w.remote_sha("main")
        git("--git-dir", str(w.bare), "update-ref", "refs/heads/sb/guarded", seed,
            cwd=w.tmp)  # fmt: skip
        w.set_gh(protected_branches=["sb/guarded"])
        before = w.remote_sha("sb/guarded")
        msg = _err(w.push("user_message", task=a, target_branch="sb/guarded"))
        assert "protected on GitHub (branch protection)" in msg
        assert w.remote_sha("sb/guarded") == before
        w.record("3 free plan: a protected branch is refused", error=msg)
        # 4. any other failure of the rulesets read still fails closed
        c3 = commit_files(wt_a, {"c.txt": "three\n"}, "c", w.clock)
        w.set_gh(fail={"endpoint": "branch_rules", "mode": "http_403"})
        msg = _err(w.push("user_message", task=a))
        assert "could not read whether" in msg and w.remote_sha(f"sb/{a}") == c2
        w.set_gh(fail={})
        assert _ok(w.push("user_message", task=a))["sha"] == c3
        w.record("4 another 403 still refuses", error=msg)
    finally:
        w.stop()
    w.write_artifact(FREE_PLAN)


# end rulesets plan fix


# --- Round 4: an Allow racing the worker or a supersede (deterministic hooks) --

RACES = "orch_push_branch_races"


def _answers(w: World, ask_id: str) -> list[str]:
    """Every `push_ci.answered` choice written for `ask_id`, in order."""
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT data_json FROM events WHERE subject_type = ? AND"
            " subject_id = ? AND kind = ? ORDER BY id",
            (push_ci.SUBJECT, ask_id, push_ci.ANSWERED),
        ).fetchall()
    )
    return [json.loads(r["data_json"])["choice"] for r in rows]


def test_allow_races(tmp_path: Path, monkeypatch) -> None:
    """Ways it can fail (an Allow pushes exactly the asked SHA, and only while
    it is still the branch's tip):
    1. The worker commits after Allow's stale check and before the push:
       the older SHA is pushed anyway (it is an ancestor of the tip).
    2. A push_branch call supersedes the question while Allow holds it: both
       the close and the Allow land (two answers), a push lands while the
       Feed says "Nothing was pushed".
    3. The push-time refusal closes a question that is already closed
       (a second answer, a duplicate Feed line).
    4. The Feed disagrees with what happened (a pushed line with no push, or
       a closed line missing).
    5. A supersede does not wait for an answer in progress: it closes the
       question under a Deny the operator gave while it was open.
    6. Two Allows at once both write an answer (the second is not refused
       in the transaction that writes it).
    7. A pre-push check that refuses after Allow (GitHub's protection read
       fails for a moment) still writes the Allow and closes its gate: the
       question leaves the Inbox, nothing was pushed, and the operator's next
       Allow is refused as "already allowed" (no way to retry)."""
    w = World(tmp_path, monkeypatch)
    w.start()
    try:
        _races(w, monkeypatch)
    finally:
        w.stop()
    w.write_artifact(RACES)


def _races(w: World, monkeypatch) -> None:
    import asyncio

    a, wt = w.manual_task("Allow races")
    branch = f"sb/{a}"
    c1 = commit_files(wt, {".github/workflows/r.yml": "on: push\n"}, "r ci", w.clock)
    _err(w.push("user_message", task=a))
    [q1] = w.push_ci_pending()
    assert q1.source_sha == c1

    # 1. the worker commits between Allow's check and the push (modes 1, 4)
    real_stale = push_ci.stale_reason
    moved: dict[str, str] = {}

    async def then_commit(core, config, ask):
        why = await real_stale(core, config, ask)
        if ask.id == q1.id and not moved:
            moved["sha"] = commit_files(wt, {"r.txt": "more\n"}, "r more", w.clock)
        return why

    monkeypatch.setattr(push_ci, "stale_reason", then_commit)
    r = w.api("POST", f"/api/ci-gate/{q1.id}/allow")
    monkeypatch.setattr(push_ci, "stale_reason", real_stale)
    c2 = moved["sha"]
    assert r.status_code == 200 and r.json()["status"] == "refused", r.text
    assert f"superseded by {c2[:12]}" in r.json()["detail"]
    assert w.remote_sha(branch) is None  # nothing pushed
    got = w.call(push_ci.get, w.core, q1.id)
    assert (got.status, got.reason) == ("superseded", f"superseded by {c2[:12]}")
    assert _answers(w, q1.id) == ["superseded"]
    feed = w.feed_entries(a)
    kinds = [k for k, _ in feed]
    assert kinds.count("push_question_closed") == 1 and "branch_pushed" not in kinds
    w.record(
        "1 the worker commits between Allow's check and the push",
        answer=r.json(),
        answers=_answers(w, q1.id),
        feed=feed,
    )

    # 2. a push_branch call supersedes the question during an Allow (modes 2-4)
    _err(w.push("user_message", task=a))
    [q2] = w.push_ci_pending()
    assert q2.source_sha == c2
    real_sup = push_ci.supersede_for
    state: dict = {}

    def spy_sup(*args, **kwargs):
        state["entered"].set()
        return real_sup(*args, **kwargs)

    async def race(core, config, ask):
        why = await real_stale(core, config, ask)  # the branch is still at c2
        if ask.id == q2.id and "push" not in state:
            state["entered"] = asyncio.Event()
            state["c3"] = commit_files(wt, {"r.txt": "again\n"}, "r again", w.clock)
            assert w.brain is not None
            state["push"] = asyncio.ensure_future(
                w.brain.call_in_wake("user_message", "push_branch", {"task": a})
            )
            await asyncio.wait_for(state["entered"].wait(), 60)
            for _ in range(5):  # an unlocked supersede finishes here
                await asyncio.sleep(0)
        return why

    monkeypatch.setattr(push_ci, "stale_reason", race)
    monkeypatch.setattr(push_ci, "supersede_for", spy_sup)
    r2 = w.api("POST", f"/api/ci-gate/{q2.id}/allow")

    async def concurrent_push() -> dict:
        return await state["push"]

    concurrent = w.call(concurrent_push)
    monkeypatch.setattr(push_ci, "stale_reason", real_stale)
    monkeypatch.setattr(push_ci, "supersede_for", real_sup)
    c3 = state["c3"]
    assert w.remote_sha(branch) is None  # exactly one outcome: nothing pushed
    got2 = w.call(push_ci.get, w.core, q2.id)
    assert (got2.status, got2.reason) == ("superseded", f"superseded by {c3[:12]}")
    assert _answers(w, q2.id) == ["superseded"]  # closed once, never answered
    assert r2.status_code in (200, 409), r2.text
    shown = r2.json().get("detail", "")
    assert "superseded" in shown and r2.json().get("status") != "pushed"
    assert concurrent.get("is_error") is True and "asked" in _text(concurrent)
    [q3] = w.push_ci_pending()
    assert q3.source_sha == c3
    feed2 = w.feed_entries(a)
    kinds2 = [k for k, _ in feed2]
    assert kinds2.count("push_question_closed") == 2 and "branch_pushed" not in kinds2
    closed_texts = [t for k, t in feed2 if k == "push_question_closed"]
    assert any(c3[:12] in t and c2[:12] in t for t in closed_texts)
    w.record(
        "2 a supersede during an Allow: one outcome",
        answer=r2.json(),
        answers=_answers(w, q2.id),
        concurrent=_text(concurrent),
        feed=feed2,
    )

    # 2b. a supersede during a Deny waits for it: the Deny lands, the
    # supersede skips the answered question (modes 3, 5)
    q3 = next(x for x in w.push_ci_pending())
    state.clear()

    async def deny_race(core, config, ask):
        why = await real_stale(core, config, ask)
        if ask.id == q3.id and "push" not in state:
            state["entered"] = asyncio.Event()
            state["c4"] = commit_files(wt, {"r.txt": "fourth\n"}, "r 4", w.clock)
            assert w.brain is not None
            state["push"] = asyncio.ensure_future(
                w.brain.call_in_wake("user_message", "push_branch", {"task": a})
            )
            await asyncio.wait_for(state["entered"].wait(), 60)
            for _ in range(5):
                await asyncio.sleep(0)
        return why

    monkeypatch.setattr(push_ci, "stale_reason", deny_race)
    monkeypatch.setattr(push_ci, "supersede_for", spy_sup)
    r_deny = w.api("POST", f"/api/ci-gate/{q3.id}/deny")
    concurrent = w.call(concurrent_push)
    monkeypatch.setattr(push_ci, "stale_reason", real_stale)
    monkeypatch.setattr(push_ci, "supersede_for", real_sup)
    c4 = state["c4"]
    assert r_deny.status_code == 200, r_deny.text
    assert r_deny.json()["status"] == "denied"
    assert _answers(w, q3.id) == ["deny"]
    assert concurrent.get("is_error") is True and "asked" in _text(concurrent)
    [q4] = w.push_ci_pending()
    assert q4.source_sha == c4
    feed3 = w.feed_entries(a)
    kinds3 = [k for k, _ in feed3]
    assert kinds3.count("push_question_closed") == 2  # no close for the Deny
    assert kinds3.count("branch_push_denied") == 1 and "branch_pushed" not in kinds3
    w.record(
        "2b a supersede during a Deny: the Deny lands, the supersede skips",
        answer=r_deny.json(),
        answers=_answers(w, q3.id),
        feed=feed3,
    )

    # 3. two Allows at once on the tip: one answer, one push of exactly it,
    # the second refused (modes 4, 6)
    state.clear()

    async def second_allow(core, config, ask):
        why = await real_stale(core, config, ask)
        if ask.id == q4.id and "second" not in state:
            state["second"] = asyncio.ensure_future(
                push_ci.answer(
                    core,
                    config,
                    q4.id,
                    "allow",
                    by="operator",
                    via="web",
                    runner=w.gh_spy,
                )
            )
            await asyncio.sleep(0)
        return why

    monkeypatch.setattr(push_ci, "stale_reason", second_allow)
    r3 = w.api("POST", f"/api/ci-gate/{q4.id}/allow")

    async def second_result() -> str:
        try:
            got = await state["second"]
        except push_ci.AnswerRefused as exc:
            return f"refused: {exc}"
        return f"answered: {got}"

    second = w.call(second_result)
    monkeypatch.setattr(push_ci, "stale_reason", real_stale)
    assert r3.status_code == 200 and r3.json()["status"] == "pushed", r3.text
    assert w.remote_sha(branch) == c4
    assert second == "refused: That push was already allowed.", second
    assert _answers(w, q4.id) == ["allow"]
    feed4 = w.feed_entries(a)
    assert [k for k, _ in feed4].count("branch_pushed") == 1
    w.record(
        "3 two Allows at once: one answer, one push",
        answer=r3.json(),
        second=second,
        answers=_answers(w, q4.id),
    )

    # 4. Allow while GitHub's protection read fails: refused, the question
    # stays open (no answer, its gate open, still in the Inbox), and the
    # same question's Allow pushes once the read works again (mode 7)
    c5 = commit_files(wt, {".github/workflows/r.yml": "on: [push]\n"}, "r 5", w.clock)
    _err(w.push("user_message", task=a))
    [q5] = w.push_ci_pending()
    assert q5.source_sha == c5
    w.set_gh(fail={"endpoint": "branch_rules", "mode": "http_503"})
    r5 = w.api("POST", f"/api/ci-gate/{q5.id}/allow")
    w.set_gh(fail={})
    assert r5.status_code == 200 and r5.json()["status"] == "refused", r5.text
    assert "could not read whether" in r5.json()["detail"]
    assert w.remote_sha(branch) == c4  # nothing pushed
    assert _answers(w, q5.id) == []
    assert [x.id for x in w.push_ci_pending()] == [q5.id]
    gate_open = w.call(
        lambda: w.core.conn.execute(
            "SELECT closed_at IS NULL FROM attention_items WHERE key = ?",
            (f"push_ci:{q5.id}",),
        ).fetchall()
    )
    assert [bool(r[0]) for r in gate_open] == [True]
    assert ["push_ci", f"/tasks/{a}"] in w.inbox_kinds()
    refused = r5.json()
    r6 = w.api("POST", f"/api/ci-gate/{q5.id}/allow")
    assert r6.status_code == 200 and r6.json()["status"] == "pushed", r6.text
    assert w.remote_sha(branch) == c5
    assert _answers(w, q5.id) == ["allow"]
    assert w.push_ci_pending() == []
    assert ["push_ci", f"/tasks/{a}"] not in w.inbox_kinds()
    w.record(
        "4 a pre-push check fails on Allow: the question stays, a retry pushes",
        refused=refused,
        retried=r6.json(),
        answers=_answers(w, q5.id),
    )
