"""041: a Linear link or a request builds on any repo, without blockers (E2E).

The operator sends one chat message linking a Linear issue whose team is
mapped to no repo, on a GitHub repo Switchboard has never seen. The
orchestrator (ScriptedBrain: what the prompt tells the model to do) calls
`add_repo` with the issue's GitHub link and then
`deliver_linear_issue(repo=...)`; Core clones the repo over its own git path,
registers it with an empty validation block, admits the issue there, approves
the plan by itself (`auto_approve_plan: true` in this world) and publishes
exactly one PR. No question is raised.

Ways it can fail, written down before the code:

add_repo
1. A worker's text (any wake that is not the operator's message) registers
   or clones a repo.
2. A repo the daemon's GitHub login cannot push to (a stranger's) is cloned
   and built; or its refusal still leaves a directory, a clone event or a
   changed repos.yaml.
3. The clone reads the daemon's global git config instead of Switchboard's
   remote.gitconfig (the world's decoy would then fail it).
4. The entry pins full_access, yolo or auto_approve_plan (it must inherit),
   lacks `validation` (admission refuses it), or the alias is not the repo
   name.
5. A second add of the same repo (a replayed message) clones again, edits
   the entry or errors instead of answering "already registered".
6. `linear_team` steals a team another repo maps, or is written onto an
   existing entry.
7. A non-GitHub URL is cloned.
8. The add is not audited with the operator's message (no
   `operator_ask.acted`), or no `repo.added` / git-config record.

deliver_linear_issue(repo=) and the poller
9. A repo added earlier in the turn is not seen (a stale repo list).
10. An unknown alias is admitted somewhere, or refused without the fix.
11. The poller routes an unmapped team's issue by itself (it must not), or
    the recorded `linear_team` does not route the next issue.
12. With require_own_label: false an assigned issue with no label is not
    taken, is closed as "label removed", or (default true) is taken.

auto_approve_plan
13. A question is raised (or posted to Telegram) when it is on; none when a
    repo turns it off while switchboard.yaml has it on.
14. The Linear "plan approved" write-back is skipped (or sent twice), or the
    PR is opened twice, on another repo, or from the default branch.
15. It is not flagged SENSITIVE in change_config, or doctor does not WARN.
"""

from pathlib import Path

from switchboard import doctor
from switchboard.core import config_changes
from switchboard.orchestrator import policy
from tests.e2e import m4_harness
from tests.e2e.anyrepo_harness import WIDGET, AnyRepoWorld, err, ok
from tests.e2e.m4_harness import global_config_ls_remote, wf_events
from tests.e2e.m4l_harness import build, op_rows, review, wait_status
from tests.fakes.fake_linear import ME

PLAN_HEAD = "**Switchboard** · plan approved, building now"
ADD_WIDGET = {"github_url": "https://github.com/octo/widget", "linear_team": "OPS"}
NO_INHERIT_KEYS = ("full_access", "yolo", "auto_approve_plan")


def _ops_issue(w: AnyRepoWorld, title: str, *, labelled: bool = False):
    """An OPS issue assigned to the operator, naming its GitHub repo."""
    issue = w.linear_fake.add_issue(
        "OPS",
        title,
        assignee=ME,
        labels=("switchboard",) if labelled else (),
        labelled_by=ME if labelled else None,
        description=f"The code is in https://github.com/{WIDGET}",
    )
    w.linear_fake.issues[issue.id]["attachments"].append(
        {"url": f"https://github.com/{WIDGET}", "title": WIDGET, "subtitle": "GitHub"}
    )
    return issue


def _in_wake(w: AnyRepoWorld, kind: str, tool: str, args: dict) -> dict:
    assert w.brain is not None
    got = w.call(w.brain.call_in_wake, kind, tool, args)
    return {"is_error": bool(got.get("is_error")), "result": got["content"][0]["text"]}


def _stable(data: dict) -> dict:
    """An event's or a gate's fields an artifact may hold: no time, and the
    plan's sha256 (a hash of a plan output naming its random step id) only
    as its length."""
    out = {k: v for k, v in data.items() if k != "at"}
    if "plan_sha256" in out:
        assert len(out["plan_sha256"]) == 64
        out["plan_sha256"] = "<64 hex>"
    return out


def _tasks(w: AnyRepoWorld) -> list[list[str]]:
    rows = w.call(
        lambda: w.core.conn.execute(
            "SELECT id, repo FROM tasks ORDER BY rowid"
        ).fetchall()
    )
    return [[r[0], r[1]] for r in rows]


# --- 1. the 041 E2E -------------------------------------------------------------


def test_anyrepo_linear_unmapped(tmp_path: Path, monkeypatch) -> None:
    w = AnyRepoWorld(tmp_path, monkeypatch)
    w.start()
    try:
        _linear_unmapped(w)
    finally:
        w.stop()
    w.write_artifact("anyrepo_linear_unmapped")


def _linear_unmapped(w: AnyRepoWorld) -> None:
    assert "add_repo" in policy.TOOL_NAMES and "add_repo" in policy.USER_WAKE_TOOLS
    assert w.entry("widget") is None
    issue = _ops_issue(w, "Widget: answer 409 for a locked queue")
    calls = [
        ("add_repo", ADD_WIDGET),
        ("deliver_linear_issue", {"issue": "OPS-1", "repo": "widget", "start": True}),
    ]
    msg, (added, delivered) = w.say(f"build {issue.url}", calls)

    # add_repo: cloned over Switchboard's own git path, one new entry
    got = ok(added)
    assert got["alias"] == "widget" and got["added"] is True
    assert got["github"] == WIDGET and got["default_branch"] == "main"
    assert got["linear_team"] == "OPS" and got["root_steps"] == []
    entry = w.entry("widget")
    assert entry is not None
    assert entry["github"] == WIDGET and entry["linear_team"] == "OPS"
    assert entry["default_branch"] == "main"
    assert entry["validation"] == {"commands": []}
    assert Path(entry["path"]) == w.repos_root / "widget"
    assert not any(k in entry for k in NO_INHERIT_KEYS), entry
    assert (w.repos_root / "widget" / "README.md").read_text() == "widget\n"
    assert global_config_ls_remote(WIDGET) != 0  # the decoy: failure mode 3
    assert [e["slug"] for e in w.events("repo.added", "widget")] == [WIDGET]
    trusted = w.events("repo.git_config_trusted", "widget")
    assert [e["by"] for e in trusted] == ["repo_add"]
    audit = w.asked("add_repo")
    assert len(audit) == 1 and audit[0]["message_id"] == msg
    assert audit[0]["detail"]["slug"] == WIDGET

    # deliver_linear_issue(repo=widget): admitted there, started
    d = ok(delivered)
    assert d["issue"] == "OPS-1" and d["started"] is True
    [[task_id, repo]] = _tasks(w)
    assert repo == "widget"
    w.checkpoint(
        "1 one message: add_repo, then deliver_linear_issue(repo=widget)",
        calls=[[c["tool"], c["args"], c["is_error"]] for c in (added, delivered)],
        added=got,
        delivered=d,
        entry=entry,
        audit=[[a["action"], a["message_id"], a["detail"]] for a in audit],
    )

    # plan -> (no gate question) build -> review -> publish
    seen: set[str] = set()
    _, prun = m4_harness.open_run(w, "plan", seen)
    w.agents.plan(prun)
    w.agents.finish(prun)
    auto = wf_events(w, "workflow.plan_auto_approved")
    assert len(auto) == 1 and auto[0]["source"] == "inherited"
    build(w, seen)
    review(w, seen)
    wait_status(w, "delivered")
    w.pump()

    assert w.task_questions(task_id) == 0
    assert w.question_messages() == 0
    # Telegram heard only the PR (no plan gate, no question)
    [sent] = w.telegram_texts()
    assert sent.startswith("PR opened for OPS-1"), sent
    [pr] = w.prs()
    assert pr["repo"] == WIDGET and pr["base"] == "main"
    assert pr["head"].startswith("sb/") and pr["head"] != "main"
    assert m4_harness.git(
        "--git-dir", str(w.bare), "branch", "--list", "sb/*", cwd=w.tmp
    ) == ""  # nothing went to octo/app
    milestones = [[o["kind"], o["milestone"]] for o in op_rows(w)]
    assert milestones.count(["comment", "plan_approved"]) == 1
    assert milestones.count(["comment", "pr_opened"]) == 1
    # the plan comment as the outbox renders it after the build ("plan
    # approved"; at the gate it says "building now")
    assert w.linear_fake.comment_heads(issue.id) == [
        "**Switchboard** · plan approved",
        f"**Switchboard** · pull request opened: {pr['url']}",
    ]
    warns = doctor.auto_approve_plan_checks(w.config)
    assert [c.name for c in warns] == [
        "auto_approve_plan app",
        "auto_approve_plan widget",
    ]
    assert all(c.ok and c.warn for c in warns)
    w.checkpoint(
        "2 delivered: one PR on octo/widget, no question",
        pr=[pr["number"], pr["repo"], pr["head"], pr["base"], pr["isDraft"]],
        questions=w.task_questions(task_id),
        auto_approved=[_stable(e) for e in auto],
        doctor=[[c.name, c.warn, c.detail] for c in warns],
    )


# --- 2. add_repo's refusals -------------------------------------------------------


def test_anyrepo_add_refusals(tmp_path: Path, monkeypatch) -> None:
    w = AnyRepoWorld(tmp_path, monkeypatch)
    w.start()
    try:
        _add_refusals(w)
    finally:
        w.stop()
    w.write_artifact("anyrepo_add_refusals")


def _add_refusals(w: AnyRepoWorld) -> None:
    before = w.repos_yaml()
    root = w.under_repos_root()

    # (a) no push rights: refused, nothing written or cloned (mode 2)
    _, [stranger] = w.say(
        "add https://github.com/octo/stranger please",
        [("add_repo", {"github_url": "https://github.com/octo/stranger"})],
    )
    why = err(stranger)
    assert "push" in why and "octo/stranger" in why
    assert w.repos_yaml() == before and w.under_repos_root() == root
    assert w.events("repo.clone_started") == [] and w.asked("add_repo") == []
    w.record("a no push rights: refused", error=why, repos_root=root)

    # (b) a worker's wake: refused, nothing written (mode 1)
    refused = []
    for kind in ("events", "routine_question", "run_idle"):
        got = _in_wake(w, kind, "add_repo", {"github_url": WIDGET})
        refused.append([kind, err(got)])
    assert w.repos_yaml() == before and w.under_repos_root() == root
    assert w.events("repo.clone_started") == [] and w.asked("add_repo") == []
    w.record("b non-user wakes: refused", refused=refused)

    # (e) not GitHub: refused (mode 7)
    bad = []
    for url in (
        "https://gitlab.com/octo/widget",
        "https://github.com.evil.example/octo/widget",
        "git@github.com:octo/widget.git",
    ):
        _, [got] = w.say(f"add {url}", [("add_repo", {"github_url": url})])
        bad.append([url, err(got)])
    assert w.repos_yaml() == before and w.under_repos_root() == root
    w.record("e not a GitHub repo: refused", refused=bad)

    # (d) linear_team ENG is app's: added without it, with a note (mode 6)
    _, [eng] = w.say(
        "add https://github.com/octo/widget/tree/main for ENG",
        [("add_repo", {"github_url": "https://github.com/octo/widget/tree/main",
                       "linear_team": "ENG"})],
    )  # fmt: skip
    got = ok(eng)
    assert got["added"] is True and got["linear_team"] is None
    assert "ENG" in got["note"] and "app" in got["note"]
    entry = w.entry("widget")
    assert entry is not None and "linear_team" not in entry
    assert w.entry("app")["linear_team"] == "ENG"
    w.record("d linear_team taken: added without it", result=got, entry=entry)

    # (c) the same repo again: added false, nothing changed (mode 5)
    after = w.repos_yaml()
    _, [again] = w.say(
        "add octo/widget.git with OPS",
        [("add_repo", {"github_url": "octo/widget.git", "linear_team": "OPS"})],
    )
    got = ok(again)
    assert got == {**got, "alias": "widget", "added": False}
    assert w.repos_yaml() == after
    assert len(w.events("repo.clone_started")) == 1
    assert len(w.events("repo.added")) == 1
    w.record("c already registered: added false", result=got)


# --- 3. the next issue of the team routes by itself -----------------------------


def test_anyrepo_next_issue_routes(tmp_path: Path, monkeypatch) -> None:
    w = AnyRepoWorld(tmp_path, monkeypatch, linear={"require_own_label": False})
    w.start()
    try:
        _next_issue_routes(w)
    finally:
        w.stop()
    w.write_artifact("anyrepo_next_issue_routes")


def _next_issue_routes(w: AnyRepoWorld) -> None:
    # assigned, no label, team OPS mapped to nothing yet: unroutable (mode 11)
    issue = _ops_issue(w, "Widget: count queued tasks")
    w.poll()
    w.poll()  # waiting rows are re-read: never closed as "label removed"
    rows = w.linear_rows()
    assert [r[:2] for r in rows] == [["OPS-1", "unroutable"]], rows
    assert _tasks(w) == []
    w.checkpoint("1 unlabelled, assigned, unmapped team: unroutable")

    _, [added] = w.say(
        "add https://github.com/octo/widget for OPS", [("add_repo", ADD_WIDGET)]
    )
    assert ok(added)["linear_team"] == "OPS"
    w.poll()
    rows = w.linear_rows()
    assert [r[:4] for r in rows] == [["OPS-1", "admitted", None, "widget"]], rows
    [[_, repo]] = _tasks(w)
    assert repo == "widget"
    seen: set[str] = set()
    _, prun = m4_harness.open_run(w, "plan", seen)
    w.agents.plan(prun)
    w.agents.finish(prun)
    m4_harness.open_run(w, "build", seen)  # no gate question in between
    assert len(wf_events(w, "workflow.plan_auto_approved")) == 1
    assert w.question() is None
    w.pump()
    assert w.linear_fake.comment_heads(issue.id) == [PLAN_HEAD]
    w.checkpoint("2 add_repo(linear_team=OPS): the poller admits it to widget")


def test_anyrepo_next_issue_needs_label_by_default(tmp_path: Path, monkeypatch) -> None:
    w = AnyRepoWorld(tmp_path, monkeypatch)
    w.start()
    try:
        _, [added] = w.say(
            "add https://github.com/octo/widget for OPS", [("add_repo", ADD_WIDGET)]
        )
        assert ok(added)["linear_team"] == "OPS"
        _ops_issue(w, "Widget: count queued tasks")
        w.poll()
        assert w.linear_rows() == [] and _tasks(w) == []  # mode 12
        w.checkpoint("require_own_label: true: an unlabelled issue is not taken")
    finally:
        w.stop()
    w.write_artifact("anyrepo_next_issue_label_default")


# --- 4. the setting's scope -----------------------------------------------------


def test_anyrepo_auto_approve_scope(tmp_path: Path, monkeypatch) -> None:
    w = AnyRepoWorld(tmp_path, monkeypatch)
    w.edit_repo(auto_approve_plan=False)  # app: off, over switchboard.yaml's on
    w.start()
    try:
        _auto_approve_scope(w)
    finally:
        w.stop()
    w.write_artifact("anyrepo_auto_approve_scope")


def _auto_approve_scope(w: AnyRepoWorld) -> None:
    assert config_changes.sensitive_keys(["auto_approve_plan"]) == (
        "auto_approve_plan",
    )  # mode 15
    assert doctor.auto_approve_plan_checks(w.config) == []

    # the repo's own `false` wins: the plan gate is asked as before (mode 13)
    w.admit("Queue answers 409", "Make POST /queue on a locked task answer 409.")
    seen: set[str] = set()
    _, prun = m4_harness.open_run(w, "plan", seen)
    w.agents.plan(prun)
    w.agents.finish(prun)
    gate = w.wait(w.question, "the plan gate")
    assert gate["body"]["gate"] == "plan"
    assert wf_events(w, "workflow.plan_auto_approved") == []
    w.record(
        "1 app has auto_approve_plan: false: the gate is asked",
        gate=_stable(gate["body"]),
    )

    # an unknown alias: refused with the add_repo fix, nothing admitted (mode 10)
    _ops_issue(w, "Widget: count queued tasks")
    tasks = _tasks(w)
    _, [got] = w.say(
        "deliver OPS-1 on nope",
        [("deliver_linear_issue", {"issue": "OPS-1", "repo": "nope", "start": True})],
    )
    why = err(got)
    assert "nope" in why and "add_repo" in why
    assert _tasks(w) == tasks and w.linear_rows() == []
    w.record("2 deliver_linear_issue(repo=nope): refused", error=why)
