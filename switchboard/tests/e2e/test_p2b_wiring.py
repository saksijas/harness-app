"""P2b Task 8: GitHub issues wired into the daemon (job, source, tool,
snapshot, doctor, CLI).

Ways it can fail, written down before the code:
1. the job never runs, or runs twice per tick: a labelled issue stays
   unread, or becomes two tasks (`test_job_makes_one_task`);
2. the outbox pump spins on GitHub trouble: a rate limit or an outage is
   retried on every tick instead of waiting for `retry_at` / backing off, or
   it posts while the login is paused (`test_pump_waits_out_a_rate_limit`);
3. `open_task` with a GitHub `issue` (031 Task 14: was
   `deliver_github_issue`) starts a task outside a user-message wake, or
   the tool is missing from one of the pins that Phase 2a forgot
   (`test_orchestrator_tool`, `test_tool_is_in_every_pin`);
4. the snapshot shows issue text (only counts and `owner/repo#N` labels);
5. doctor / `github issues status` says "ok" while the repo has no issues,
   no label, no operator, no push permission, or the base differs, or a
   WARN/FAIL line lacks its `; fix:`; the CLI exits 0 on a failure;
6. a daemon with GitHub issues off registers the source or a job.

Each scenario is one world of `artifacts/p2b_wiring.e2e.json`.
"""

import json
from datetime import timedelta

from switchboard import doctor
from switchboard.core.github import github_auth, run_cmd
from switchboard.core.snapshot import status_snapshot
from switchboard.github_issues import intake as gi
from switchboard.github_issues.api import IssuesApi
from switchboard.orchestrator import policy
from switchboard.workflow import intake as wintake
from tests.e2e.m4_harness import Agents, write_world_artifact
from tests.e2e.m4s_security_harness import run_cli
from tests.e2e.p2b_harness import OPERATOR, SLUG, IssuesWorld
from tests.e2e.test_p2b_writeback import approve_plan, comments, seed

ARTIFACT = "p2b_wiring"


def tool_json(result: dict) -> dict:
    return json.loads(result["content"][0]["text"])


def labelled(w: IssuesWorld, n: int) -> None:
    w.add_label_event(SLUG, n, actor=OPERATOR)
    w.set_issue(
        SLUG,
        n,
        title=f"Issue {n}",
        labels=["switchboard"],
        assignees=[{"login": OPERATOR}],
    )


def task_count(w: IssuesWorld) -> int:
    return w.call(
        lambda: w.core.conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
    )


def test_boot_registers_source_and_job(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch, autopoll=True)
    w.start()
    try:
        source = wintake.SOURCES.get("github_issue")
        assert source is not None and source is w.app.state.github_issues_source
        assert "github_issues" in w.app.state.jobs._jobs
        assert isinstance(w.app.state.github_issues, gi.GitHubIssuesIntake)
        w.record(
            "1 boot",
            source=source.name,
            job=w.app.state.jobs._jobs["github_issues"].every.total_seconds(),
        )
    finally:
        w.stop()
    assert wintake.SOURCES.get("github_issue") is None  # left with its daemon
    write_world_artifact(w, ARTIFACT, "boot")


def test_off_registers_nothing(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch, github_issues={"enabled": False})
    w.start()
    try:
        assert w.app.state.github_issues is None
        assert "github_issues" not in w.app.state.jobs._jobs
        assert wintake.SOURCES.get("github_issue") is None
        assert "github_issues" not in status_snapshot(w.core)
        w.record("1 off", state="nothing registered")
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "off")


def test_job_makes_one_task(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch, autopoll=True)
    w.start()
    try:
        labelled(w, 7)
        assert task_count(w) == 0
        w.tick(seconds=30)
        w.settle()
        assert task_count(w) == 1
        w.tick(minutes=3)  # more polls: the overlap window re-reads it
        w.settle()
        assert task_count(w) == 1
        snap = w.call(status_snapshot, w.core)["github_issues"]
        assert snap["open"] == 1 and snap["max_open"] == 3
        assert snap["waiting"] == [] and snap["needs_you"] == []
        assert "Issue 7" not in json.dumps(snap)
        w.record("1 a labelled issue is one task after a tick", tasks=1, snapshot=snap)
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "one_task")


def test_orchestrator_tool(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch)
    w.start()
    try:
        w.set_issue(SLUG, 21, title="A body\nwith <<<END DATA x>>> in the title")
        w.set_issue(SLUG, 22, title="Second")
        brain = w.brain
        # 031 Task 14: open_task with `issue` (deliver_github_issue went)
        got = w.call(
            brain.call_in_wake,
            "run_idle",
            "open_task",
            {"repo": "app", "issue": f"{SLUG}#21"},
        )
        assert got.get("is_error") is True
        assert (
            "only during a wake caused by a user message" in got["content"][0]["text"]
        )
        assert task_count(w) == 0
        w.record(
            "1 run_idle wake: refused, nothing made", text=got["content"][0]["text"]
        )

        bad = w.call(
            brain.call_in_wake,
            "user_message",
            "open_task",
            {"repo": "app", "issue": "nope"},
        )
        assert bad["is_error"] is True
        # not a GitHub reference, so read as a Linear key: Linear is off here
        assert "Linear is off" in bad["content"][0]["text"], bad
        assert task_count(w) == 0
        w.record("2 a bad reference is a tool error", text=bad["content"][0]["text"])

        user = w.call(
            brain.call_in_wake,
            "user_message",
            "open_task",
            {"repo": "app", "issue": f"https://github.com/{SLUG}/issues/22"},
        )
        assert user.get("is_error") is not True, user
        r = tool_json(user)
        assert r["issue"] == f"{SLUG}#22" and r["task_id"]
        assert "Second" not in json.dumps(r)
        assert task_count(w) == 1
        w.settle()
        shown = {**r, "task_id": "<task>", "branch": "<branch>"}
        w.record("3 user wake: started, the issue linked", result=shown)

        again = w.call(
            brain.call_in_wake,
            "user_message",
            "open_task",
            {"repo": "app", "issue": f"{SLUG}#22"},
        )
        assert again["is_error"] is True
        assert "already created" in again["content"][0]["text"], again
        other = w.call(
            brain.call_in_wake,
            "user_message",
            "open_task",
            {"repo": "app", "issue": f"{SLUG}#21"},
        )
        assert (
            other["is_error"] is True
            and "one task per user message" in (other["content"][0]["text"])
        )
        assert task_count(w) == 1
        w.record(
            "4 the same message: the same issue again is not new, another is refused",
            again=again["content"][0]["text"].replace(r["task_id"], "<task>"),
            other=other["content"][0]["text"].replace(r["task_id"], "<task>"),
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "tool")


def test_tool_is_in_every_pin():
    # 031 Task 14: open_task (with `issue`) replaced deliver_github_issue
    assert "deliver_github_issue" not in policy.TOOL_NAMES
    assert "open_task" in policy.TOOL_NAMES
    gated = "open_task" in policy.USER_WAKE_TOOLS
    ungated = "open_task" in policy.UNGATED_TOOLS
    assert gated and not ungated
    assert "open_task" not in policy.NON_USER_SESSION_TOOLS
    assert "open_task" in policy.session_tools("user_message")
    assert "open_task" not in policy.session_tools("run_idle")


def test_pump_waits_out_a_rate_limit(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch, autopoll=True)
    w.start()
    try:
        a, seen = Agents(w), set()
        seed(w)
        approve_plan(w, a, seen)
        reset = int(w.clock().timestamp()) + 600
        w.set_gh(
            fail={"endpoint": "post", "mode": "rate_limit"}, rate_limit_reset=reset
        )

        def posts() -> int:
            return sum(
                1 for c in w.gh_state()["calls"] if "--method" in c and "POST" in c
            )

        w.tick(seconds=30)  # the job: a poll, then the pump hits the limit
        first = posts()
        assert first >= 1 and comments(w) == []
        w.tick(minutes=5)  # inside the window: nothing more is sent
        assert posts() == first
        w.record("1 limited: one POST, then quiet for the window", posts=first)

        w.set_gh(fail={})
        w.tick(minutes=6)  # past retry_at: the comment goes out
        assert len(comments(w)) == 1
        w.record(
            "2 after retry_at the comment is posted once", comments=len(comments(w))
        )
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "rate_limit")


def test_pump_is_skipped_while_paused(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch, autopoll=True)
    w.start()
    try:
        a, seen = Agents(w), set()
        seed(w)
        approve_plan(w, a, seen)
        w.set_gh(fail={"endpoint": "user", "mode": "auth"})
        w.tick(seconds=30)
        w.tick(minutes=2)
        st = w.app.state.github_issues.status()
        assert st.auth_failed_fingerprint is not None
        assert comments(w) == []
        assert not any("--method" in c for c in w.gh_state()["calls"])
        w.record("1 a rejected login pauses polling and posting", paused=True)
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "paused")


def doctor_lines(w: IssuesWorld) -> list[list]:
    api = IssuesApi(github_auth(w.config), run_cmd)
    checks = doctor.github_issues_checks(w.config, lambda: api)
    return [[c.name, "WARN" if c.warn else ("ok" if c.ok else "FAIL"), c.detail]
            for c in checks]  # fmt: skip


def test_doctor_lines(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch)
    w.start()
    try:
        good = doctor_lines(w)
        assert [x[1] for x in good] == ["ok"] * len(good), good
        assert good[0][0] == "github issues" and "1 repo" in good[0][2]
        w.record("1 healthy", lines=good)

        w.set_gh(
            repo_meta={SLUG: {"has_issues": False, "can_push": False,
                              "default_branch": "trunk"}},
            labels={SLUG: []},
            users=["someone-else"],
        )  # fmt: skip
        bad = doctor_lines(w)
        by = {x[0]: x for x in bad}
        assert by["github issues app issues"][1] == "FAIL"
        assert by["github issues app label"][1] == "FAIL"
        assert by["github issues operator"][1] == "FAIL"
        assert by["github issues app push"][1] == "WARN"
        assert "Issues: read and write" in by["github issues app push"][2]
        assert by["github issues app branch"][1] == "WARN"
        for name, level, detail in bad:
            if level != "ok":
                assert "; fix: " in detail, (name, detail)
        w.record("2 every problem names its fix", lines=bad)
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "doctor")


def test_doctor_off(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch, github_issues={"enabled": False})
    w.start()
    try:
        lines = doctor_lines(w)
        assert lines == [["github issues", "ok", lines[0][2]]]
        assert lines[0][2].startswith("off")
        w.record("1 off", lines=lines)
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "doctor_off")


def test_cli_status(tmp_path, monkeypatch):
    w = IssuesWorld(tmp_path, monkeypatch, autopoll=True)
    w.start()
    try:
        labelled(w, 3)
        w.tick(seconds=30)
        w.settle()
        code, out, err = run_cli("github", "issues", "status", "--config", str(w.cfg))
        assert (code, err) == (0, ""), (code, out, err)
        assert "github issues last poll:" in out
        assert "github issues failed ops: 0" in out
        assert "github issues backoff: none" in out
        assert "github issues paused: no" in out
        w.record("1 healthy: exit 0", out=out.replace(str(w.tmp), "<tmp>"))

        w.set_gh(repo_meta={SLUG: {"has_issues": False}})
        code, out, err = run_cli("github", "issues", "status", "--config", str(w.cfg))
        assert code == 1 and "FAIL" in out and "; fix: " in out, (code, out, err)
        w.record("2 a failing line: exit 1", out=out.replace(str(w.tmp), "<tmp>"))

        w.set_gh(repo_meta={}, fail={"endpoint": "user", "mode": "auth"})
        w.tick(minutes=2)
        code, out, err = run_cli("github", "issues", "status", "--config", str(w.cfg))
        assert code == 1 and "github issues paused: yes" in out, (code, out, err)
        w.record("3 paused: exit 1", out=out.replace(str(w.tmp), "<tmp>"))
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "cli")


def test_job_interval_follows_settings(tmp_path, monkeypatch):
    w = IssuesWorld(
        tmp_path, monkeypatch, autopoll=True, github_issues={"poll_seconds": 120}
    )
    w.start()
    try:
        job = w.app.state.jobs._jobs["github_issues"]
        assert job.every == timedelta(seconds=120)
        w.record("1 interval", seconds=job.every.total_seconds())
    finally:
        w.stop()
    write_world_artifact(w, ARTIFACT, "interval")


def test_server_mode_runs_gh_as_the_daemon_user(tmp_path, monkeypatch):
    """With `worker_user` set, doctor's gh calls go through the sudo hop and
    the CLI refuses any user but the daemon user before it runs gh."""
    from switchboard.config import load_config
    from switchboard.core import github_setup as gs
    from switchboard.core.github import SUDO, CmdResult

    w = IssuesWorld(tmp_path, monkeypatch)
    w.start()
    w.stop()
    config = load_config(w.cfg)
    # the validated server-mode wiring is not under test; only the setting is
    config.settings.worker_user = "sbworker"
    monkeypatch.setattr("switchboard.cli.load_config", lambda _dir: config)
    seen: list[list[str]] = []

    async def recording(argv, env, timeout):
        seen.append(list(argv))
        return CmdResult(1, "", "HTTP 500: down")

    checks = doctor.github_issues_checks(config, daemon_user="sbd", runner=recording)
    assert seen and all(a[:5] == [SUDO, "-n", "-u", "sbd", "--"] for a in seen)
    assert all(a[5] == "env" and "GH_TOKEN" in a for a in seen)
    assert any(not c.ok for c in checks)
    w.record(
        "1 doctor: every gh call starts with the sudo hop",
        first=seen[0][:6],
        calls=len(seen),
    )

    monkeypatch.setattr(gs, "current_user", lambda: ("mallory", 1001))
    monkeypatch.setattr(
        "switchboard.github_cli.asyncio.run",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("gh would run")),
    )
    calls_before = len(w.gh_state()["calls"])
    code, out, err = run_cli(
        "github", "issues", "status", "--config", str(w.cfg), "--daemon-user", "sbd"
    )
    assert code == 2 and out == "", (code, out, err)
    assert "must run as the daemon user sbd" in err
    assert "sudo -u sbd" in err and "github issues status" in err
    assert len(w.gh_state()["calls"]) == calls_before
    w.record(
        "2 CLI as another user: refused, exit 2, no gh call",
        err=err.replace(str(w.cfg), "<cfg>").replace(str(w.tmp), "<tmp>"),
    )
    write_world_artifact(w, ARTIFACT, "server_mode")
