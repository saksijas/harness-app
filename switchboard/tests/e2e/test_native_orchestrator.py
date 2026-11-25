"""091 Task 7: the orchestrator hands off (spec 2026-11-25-091 §9, §9.1).
One artifact, `native_handoff`.

Failure modes, written before the code (AGENTS.md):
1. open_task on a native repo admits a composed task (a workflow, a
   compose.resume wake) instead of a native one, or admits a native task
   whose session never starts;
2. the reviewers open_task names do not replace the repo's default, or the
   repo's default is lost when none is named;
3. plan "skip" is lost on the way (no Mode line), or waived through the
   composed path and refused;
4. create_issue runs on a wake that is not the operator's message, or makes
   an issue in a team that is not configured;
5. a compose tool (spawn_agent, request_plan_approval, open_pr, finish,
   wait_for) acts on a native task, or refuses it with the composed scope
   check's "not a composed task" instead of saying why;
6. message_agent / stop_agent with {task} never reach the native session;
7. the Linear label intake on a native repo still admits a composed task;
8. a composed repo's open_task changes (no compose.resume wake, or a native
   row appears).
"""

import json

import pytest

from switchboard.native.lane import DIRECT_LINE
from switchboard.orchestrator.policy import NEEDS_USER_MESSAGE, NOT_YOUR_TASK
from tests.e2e.native_harness import NativeOrchestratorWorld

REFUSAL = (
    "{tool} does not apply: {task} is a native task and its own session "
    "drives it. Use message_agent to tell it something."
)


@pytest.fixture
def native_world(tmp_path, monkeypatch):
    w = NativeOrchestratorWorld(tmp_path, monkeypatch)
    yield w
    w.stop()


def _ok(w):
    errors = [c for c in w.brain_calls if c["is_error"]]
    assert errors == [], errors


def test_jam_ends_in_a_ticket_and_a_session(native_world):
    w = native_world
    w.native_repo(reviewers=["okudrenko"])
    w.chat("create the ticket and send it", brain_calls=[
        ("create_issue", {"team": "1ALL", "title": "Fee retry", "description": "D"}),
        ("open_task", {"repo": "app", "issue": "$issue", "reviewers": ["jpaterson"]}),
    ])  # fmt: skip
    _ok(w)
    task = w.last_task()
    assert w.linear_created() == [("1ALL", "Fee retry", "D")]
    assert w.native(task).reviewers == ("jpaterson",)
    w.spec(task)  # the session started
    assert w.prompt(task).endswith("Reviewers: jpaterson")
    assert "Linear: 1ALL-" in w.prompt(task)
    assert w.compose_wakes_for(task) == []
    w.artifact("native_handoff")


def test_plan_skip_is_direct(native_world):
    w = native_world
    w.native_repo()
    w.chat("build the fee retry directly", brain_calls=[
        ("open_task", {"repo": "app", "title": "Fee retry",
                       "goal": "Add a retry to the fee sync", "plan": "skip"}),
    ])  # fmt: skip
    _ok(w)
    task = w.last_task()
    w.spec(task)
    assert w.native(task).direct is True
    assert w.prompt(task).startswith("Add a retry to the fee sync")
    assert w.prompt(task).endswith(DIRECT_LINE)
    assert w.compose_wakes_for(task) == []


def test_repo_default_reviewers(native_world):
    w = native_world
    w.native_repo(reviewers=["okudrenko"])
    w.chat("send the fee retry", brain_calls=[
        ("open_task", {"repo": "app", "title": "Fee retry",
                       "goal": "Add a retry to the fee sync"}),
    ])  # fmt: skip
    _ok(w)
    task = w.last_task()
    w.spec(task)
    assert w.native(task).reviewers == ("okudrenko",)
    assert w.native(task).direct is False
    assert w.prompt(task).endswith("Reviewers: okudrenko")


def test_compose_tools_refuse_on_a_native_task(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("Fee retry")
    calls = {
        "spawn_agent": {"task": task, "brief": "b", "runtime": "claude",
                        "capability": "build"},
        "request_plan_approval": {"task": task, "plan_ref": "t_x:docs/plan.md"},
        "open_pr": {"task": task, "title": "T", "body": "B"},
        "finish": {"task": task, "outcome": "answered"},
        "wait_for": {"task": task, "until": "any_idle"},
    }  # fmt: skip
    for tool, args in calls.items():
        got = w.tool_call(tool, args)
        assert got["is_error"] is True, (tool, got)
        assert got["result"] == REFUSAL.format(tool=tool, task=task), got
    assert len(w.runs(task)) == 1  # nothing was spawned


def test_message_agent_reaches_the_session(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("Fee retry")
    run = w.run(task)
    w.spec(task)
    got = w.tool_call("message_agent", {"task": task, "text": "also log the retry"})
    assert got["is_error"] is False, got
    sent = [t for r, t, _ in w.fake("claude").sent if r == run.id]
    assert sent == ["also log the retry"]


def test_stop_agent_stops_the_session(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("Fee retry")
    run = w.run(task)
    w.spec(task)
    got = w.tool_call("stop_agent", {"task": task})
    assert got["is_error"] is False, got
    assert w.call(w.core.get_run, run.id).status == "stopped"


def test_create_issue_only_on_the_operators_message(native_world):
    w = native_world
    w.native_repo()
    args = {"team": "1ALL", "title": "Fee retry", "description": "D"}
    got = w.tool_call("create_issue", args, kind="task_event")
    assert got["is_error"] is True and NEEDS_USER_MESSAGE in got["result"], got
    assert w.linear_created() == []
    got = w.brain_call("create_issue", {**args, "team": "1all"})
    assert got["is_error"] is False, got
    made = json.loads(got["result"])
    assert made["identifier"] == "1ALL-1"  # Linear's answer parses
    assert made["url"].startswith("https://linear.app/")
    assert w.linear_created() == [("1ALL", "Fee retry", "D")]


def test_create_issue_resolves_a_team_by_key_or_name(native_world):
    w = native_world
    w.native_repo()
    args = {"title": "Fee retry", "description": "D"}
    got = w.brain_call("create_issue", {**args, "team": "all hands"})  # a name
    assert got["is_error"] is False, got
    assert json.loads(got["result"])["identifier"].startswith("1ALL-")
    for team in ("Shared", "NOPE", "123"):  # two teams, none, digits only
        got = w.brain_call("create_issue", {**args, "team": team})
        assert got["is_error"] is True, got
        assert "1ALL" in got["result"] and "ENG" in got["result"], got
    assert "more than one team" in w.brain_call(
        "create_issue", {**args, "team": "shared"}
    )["result"]
    assert w.linear_created() == [("1ALL", "Fee retry", "D")]


def test_issue_keys_need_a_letter():
    from switchboard.gateway import registry
    from switchboard.linear import brief, client

    for good in ("1ALL-4708", "ENG-1", "A1-2"):
        assert client.IDENTIFIER_RE.match(good), good
        assert brief.IDENT_RE.fullmatch(good), good
        assert registry.ISSUE_ID.fullmatch(good), good
    for bad in ("123-4", "1-1", "eng-1", "ABCDEFGHIJK-1"):
        assert not client.IDENTIFIER_RE.match(bad), bad
        assert not brief.IDENT_RE.fullmatch(bad), bad
        assert not registry.ISSUE_ID.fullmatch(bad), bad
    assert client.TEAM_KEY_RE.match("1ALL") and client.TEAM_KEY_RE.match("ENG")
    assert not client.TEAM_KEY_RE.match("123")
    url = "https://linear.app/acme/issue/1ALL-4708/phase-b"
    assert brief.parse_issue_ref(url, org_url_key="acme") == "1ALL-4708"


def test_open_task_on_a_1all_issue_admits_and_starts(native_world):
    w = native_world
    w.native_repo()
    w.linear_fake.teams["1ALL"]["next"] = 4708
    w.issue("Phase B", team="1ALL", labelled_by=None, description="D")
    w.chat("send 1ALL-4708", brain_calls=[
        ("open_task", {"issue": "1ALL-4708", "plan": "skip"}),  # routed by team
    ])  # fmt: skip
    _ok(w)
    task = w.last_task()
    assert w.native(task) is not None and w.native(task).direct is True
    run = w.run(task)
    w.spec(task)
    assert run.branch == "1all-4708-phase-b"
    assert w.prompt(task).startswith("Work on Linear issue 1ALL-4708")
    assert w.prompt(task).endswith(DIRECT_LINE)
    assert "Linear: 1ALL-4708" in w.prompt(task)


def test_linear_label_intake_admits_a_native_task(native_world):
    w = native_world
    w.native_repo()
    w.issue("Fee retry", team="1ALL", description="Retry the fee sync")
    w.poll()
    task = w.last_task()
    assert w.native(task) is not None
    w.spec(task)  # the session started
    assert w.prompt(task).startswith("Work on Linear issue 1ALL-1")
    assert "Linear: 1ALL-1" in w.prompt(task)
    assert w.compose_wakes_for(task) == []


def test_a_native_draft_starts_on_its_start(native_world):
    from switchboard.compose import admit

    w = native_world
    w.native_repo()
    got = w.call(
        admit.admit_composed, w.core, w.config, title="Fee retry", repo="app",
        goal="Add a retry", started_by="operator", origin="dashboard", draft=True,
    )  # fmt: skip
    assert got.error is None and got.workflow_id is None
    task = got.task.id
    assert w.call(w.core.get_task, task).status == "draft"
    assert w.runs(task) == []
    r = w.api("POST", f"/api/tasks/{task}/queue")
    assert r.status_code == 200, r.text
    w.spec(task)
    assert w.prompt(task) == w.native(task).brief


def test_open_task_on_a_composed_repo_is_unchanged(native_world):
    from switchboard.compose import records

    w = native_world  # "app" left composed
    w.up()
    issue = w.issue("Fee retry", labelled_by=None, description="D")
    w.chat("send this ticket", brain_calls=[
        ("open_task", {"repo": "app", "issue": issue.identifier}),
    ])  # fmt: skip
    _ok(w)
    task = w.last_task()
    assert w.native(task) is None
    assert w.call(records.get, w.core, task).workflow_id is not None
    assert w.compose_wakes_for(task) == ["compose.resume"]


# 091 Task 7 fix 1 ----------------------------------------------------------------


def test_stop_agent_keeps_a_failed_run_failed(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("Fee retry")
    first = w.run(task)
    w.spec(task)
    # an earlier run that failed: its session closed, its row `failed`
    w.call(w.manager.stop, first.id)
    w.call(
        lambda: w.core.conn.execute(
            "UPDATE runs SET status = 'failed' WHERE id = ?", (first.id,)
        )
    )
    w.call(w.manager.start_task, task, runtime="claude", prompt="again")
    second = w.run(task)
    assert second.id != first.id
    got = w.tool_call("stop_agent", {"task": task})
    assert got["is_error"] is False, got
    assert json.loads(got["result"])["runs"] == 1
    assert w.call(w.core.get_run, first.id).status == "failed"
    assert w.call(w.core.get_run, second.id).status == "stopped"


def test_message_agent_on_another_wakes_task_is_refused(native_world):
    w = native_world
    w.native_repo()
    task = w.admit("Fee retry")
    w.spec(task)
    for compose_on in (True, False):
        if not compose_on:
            w.edit_settings(compose={"enabled": False})
            w.restart()
        for tool, args in (
            ("message_agent", {"task": task, "text": "x"}),
            ("stop_agent", {"task": task}),
        ):
            got = w.tool_call(tool, args, kind="task_event")
            assert got["is_error"] is True, (compose_on, got)
            assert got["result"] == NOT_YOUR_TASK.format(ids="none"), got
    assert [t for r, t, _ in w.fake("claude").sent] == []


def test_dashboard_form_on_a_native_repo_starts_a_session(native_world):
    w = native_world
    w.native_repo(reviewers=["okudrenko"])
    r = w.api("POST", "/api/tasks", json={
        "title": "Fee retry", "repo": "app", "body": "Add a retry",
        "mode": "deliver", "start": True,
    })  # fmt: skip
    assert r.status_code == 201, r.text
    task = r.json()["id"]
    assert w.native(task) is not None
    w.spec(task)
    assert w.prompt(task).endswith("Reviewers: okudrenko")
    assert w.compose_wakes_for(task) == []


def test_create_task_deliver_on_a_native_repo_says_native(native_world):
    from switchboard.orchestrator.tools import NATIVE_CREATED_NOTE

    w = native_world
    w.native_repo()
    got = w.brain_call("create_task", {
        "title": "Fee retry", "body": "Add a retry", "repo": "app", "mode": "deliver",
    })  # fmt: skip
    assert got["is_error"] is False, got
    out = json.loads(got["result"])
    assert out["workflow"] == "native" and out["note"] == NATIVE_CREATED_NOTE
    w.spec(out["task_id"])  # its session started


def test_start_over_keeps_the_kind(native_world):
    from switchboard.compose import records

    w = native_world
    w.up()
    composed = w.open_composed("Fee retry", "Add a retry")
    w.native_repo()  # the repo turns native afterwards
    r = w.api("POST", f"/api/tasks/{composed}/start-over", json={})
    assert r.status_code == 200, r.text
    again = w.last_task()
    assert again != composed and w.native(again) is None
    assert w.call(records.get, w.core, again).workflow_id is not None
    native = w.admit("Native fee retry")
    r = w.api("POST", f"/api/tasks/{native}/start-over", json={})
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == (
        "start over does not apply to a native task: message its session, or "
        "open a new task."
    )


# 091 Task 7 fix 2 ----------------------------------------------------------------


def test_issues_tab_start_on_a_1all_issue_starts_a_session(native_world):
    from tests.e2e.compose_harness import Rule

    w = native_world
    w.native_repo()
    w.linear_fake.teams["1ALL"]["next"] = 4708
    w.issue("Phase B", team="1ALL", description="D")  # on the Issues tab
    snap = w.app.state.snapshots["issues"]
    w.call(snap.settled)
    assert w.call(snap.refresh) is True
    text = "Start work on linear:1ALL-4708."
    w.compose_script.append(Rule(
        lambda v: v.kind == "user_message" and text in v.text,
        [("open_task", {"issue": "1ALL-4708"})],
    ))  # fmt: skip
    r = w.api("POST", "/api/issues/start", json={"ref": "linear:1ALL-4708"})
    assert r.status_code == 202, r.text
    w.wait(lambda: w.brain_calls, "the open_task call")
    _ok(w)
    task = w.last_task()
    assert w.native(task) is not None
    w.spec(task)
    assert w.prompt(task).startswith("Work on Linear issue 1ALL-4708")


def test_a_1all_task_shows_its_identifier_and_link(native_world):
    from switchboard.core.models import agent_title
    from switchboard.web.linear_api import link_out

    w = native_world
    w.native_repo()
    w.linear_fake.teams["1ALL"]["next"] = 4708
    w.issue("Phase B", team="1ALL", labelled_by=None, description="D")
    w.chat("send 1ALL-4708", brain_calls=[("open_task", {"issue": "1ALL-4708"})])
    _ok(w)
    task = w.last_task()
    t = w.call(w.core.get_task, task)
    assert agent_title(t, "linear") == "Linear issue 1ALL-4708"
    link = w.call(link_out, w.core, task)
    assert link is not None and link.url == "https://linear.app/acme/issue/1ALL-4708"


def test_every_issue_key_pattern_takes_a_leading_digit():
    from switchboard.config import LINEAR_TEAM_RE
    from switchboard.core.models import LINEAR_IDENTIFIER_RE, LINEAR_TITLE_RE
    from switchboard.pr_review.closure import _TICKET
    from switchboard.runtimes.worker_tools import _ISSUE_REF
    from switchboard.web.issues_api import REF_RE
    from switchboard.wiki.refs import CITATION
    from switchboard.workflow.publication import _LINEAR_URL

    assert REF_RE.fullmatch("linear:1ALL-4708")
    assert not REF_RE.fullmatch("linear:123-4")
    assert LINEAR_IDENTIFIER_RE.fullmatch("1ALL-4708")
    assert not LINEAR_IDENTIFIER_RE.fullmatch("123-4")
    assert LINEAR_TITLE_RE.fullmatch("Linear issue 1ALL-4708")
    assert not LINEAR_TITLE_RE.fullmatch("Linear issue 123-4")
    assert _ISSUE_REF.fullmatch("1ALL-4708") and not _ISSUE_REF.fullmatch("123-4")
    assert _TICKET.search("tracked in 1ALL-4708, later")
    assert not _TICKET.search("released 2026-11 and 123-4")
    assert LINEAR_TEAM_RE.fullmatch("1ALL") and not LINEAR_TEAM_RE.fullmatch("123")
    m = _LINEAR_URL.fullmatch("https://linear.app/acme/issue/1ALL-4708/phase-b")
    assert m is not None and m.group(2) == "1ALL-4708"
    assert not _LINEAR_URL.fullmatch("https://linear.app/acme/issue/123-4/x")
    assert CITATION.search("[LIN-1ALL-4708]")
    assert not CITATION.search("[LIN-123-4]")


def test_create_issue_says_when_no_repo_maps_the_team(native_world):
    w = native_world
    w.native_repo()
    args = {"title": "Fee retry", "description": "D"}
    got = json.loads(w.brain_call("create_issue", {**args, "team": "ENG"})["result"])
    assert got["note"] == "No repo is mapped to team ENG: pass repo= to open_task."
    got = json.loads(w.brain_call("create_issue", {**args, "team": "1ALL"})["result"])
    assert "note" not in got


# --- 091 final fix I2: a failed start is reported, not "started" -----------------


def _card(w, task: str) -> str:
    from switchboard.native import status

    return w.call(status.phase, w.core, task).text


def _broken_setup(w) -> str:
    """A native repo whose `agent_setup_from` is not there; the reason the
    setup link gives."""
    missing = w.tmp / "no-such-checkout"
    w.native_repo(agent_setup_from=missing)
    return f"{missing}: agent_setup_from is not a directory"


def test_i2_open_task_says_not_started_with_the_reason(native_world):
    w = native_world
    reason = _broken_setup(w)
    w.chat("build the fee retry", brain_calls=[
        ("open_task", {"repo": "app", "title": "Fee retry", "goal": "Add a retry"}),
    ])  # fmt: skip
    task = w.last_task()
    [call] = [c for c in w.brain_calls if c["tool"] == "open_task"]
    out = json.loads(call["result"])
    assert out["task_id"] == task
    assert out["note"] == f"not started: {reason}", out
    assert _card(w, task) == f"Needs you: {reason}"


def test_i2_create_task_says_not_started_with_the_reason(native_world):
    w = native_world
    reason = _broken_setup(w)
    got = w.brain_call("create_task", {
        "title": "Fee retry", "body": "Add a retry", "repo": "app", "mode": "deliver",
    })  # fmt: skip
    out = json.loads(got["result"])
    assert out["workflow"] == "native" and out["note"] == f"not started: {reason}"
    assert _card(w, out["task_id"]) == f"Needs you: {reason}"


def test_i2_the_label_intake_records_not_started(native_world):
    w = native_world
    reason = _broken_setup(w)
    w.issue("Fee retry", team="1ALL", description="Retry the fee sync")
    w.poll()
    task = w.last_task()
    assert _card(w, task) == f"Needs you: {reason}"
    [row] = w.rows("SELECT reason FROM linear_issues WHERE task_id = ?", task)
    assert row["reason"] == f"not started: {reason}"


# --- 091 final fix I4: someone else's label does not start a native session --------


def test_i4_someone_elses_label_leaves_a_draft_waiting_for_you(tmp_path, monkeypatch):
    w = NativeOrchestratorWorld(
        tmp_path, monkeypatch, linear={"require_own_label": False}
    )
    try:
        w.native_repo()
        w.issue("Fee retry", team="1ALL", labelled_by="ana", description="D")
        w.poll()
        task = w.last_task()
        assert w.native(task) is not None
        assert w.call(w.core.get_task, task).status == "draft"
        assert w.runs(task) == []  # no session the operator did not start
        notices = w.rows(
            "SELECT text FROM messages WHERE direction = 'core_to_user'"
            " AND text LIKE '%is waiting for you%'"
        )
        assert [n["text"] for n in notices] == [
            f"Linear 1ALL-1 (labelled by Ana) is waiting for you: "
            f"{w.config.settings.base_url}/app/"
        ]
        w.poll()  # once
        assert len(w.rows(
            "SELECT 1 FROM messages WHERE text LIKE '%is waiting for you%'"
        )) == 1  # fmt: skip
        # the operator's Start starts it
        r = w.api("POST", f"/api/tasks/{task}/queue")
        assert r.status_code == 200, r.text
        w.spec(task)
    finally:
        w.stop()


def test_i4_the_operators_own_label_still_starts(tmp_path, monkeypatch):
    w = NativeOrchestratorWorld(
        tmp_path, monkeypatch, linear={"require_own_label": False}
    )
    try:
        w.native_repo()
        w.issue("Fee retry", team="1ALL", description="D")  # labelled by me
        w.poll()
        task = w.last_task()
        w.spec(task)  # the session started
    finally:
        w.stop()


# --- 091 final fix (minor): the operator's ask does not leak into spawned work -----


def test_minor_native_ask_reaches_only_the_call_that_set_it(native_world):
    """open_task's reviewers and plan "skip" ride to the admission through a
    context variable; a task spawned while it is set (a helper, a pump)
    copies the context, and an admission it makes later must not take the
    operator's ask."""
    import asyncio

    from switchboard.compose import admit

    w = native_world
    w.native_repo(reviewers=["okudrenko"])

    def one(title: str) -> str:
        got = admit.admit_composed(
            w.core, w.config, title=title, repo="app", goal="g",
            started_by="operator", origin="orchestrator", draft=True,
        )  # fmt: skip
        assert got.error is None, got.error
        return got.task.id

    async def go() -> tuple[str, str]:
        token = admit.ask_native(("jpaterson",), True)
        try:
            spawned = asyncio.create_task(asyncio.sleep(0, result=None))
            await spawned
            later = asyncio.create_task(_later())
            asked = one("asked")
        finally:
            admit.NATIVE_ASK.reset(token)
        return asked, await later

    async def _later() -> str:
        await asyncio.sleep(0)
        return one("spawned")

    asked, spawned = w.call(go)
    assert (w.native(asked).reviewers, w.native(asked).direct) == (("jpaterson",), True)
    assert (w.native(spawned).reviewers, w.native(spawned).direct) == (
        ("okudrenko",),
        False,
    )
