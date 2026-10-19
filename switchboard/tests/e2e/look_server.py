"""The one browser world of the Look (Pair Tasks 16, 17, 21 to 25; ruling L11).

`uv run python -m tests.e2e.look_server --port 8765`: the Phase 2e world
(tests/e2e/p2e_server.py: the M2b world, the built dashboard, a fake agent
runtime, the real API, every account cooling down) plus one seed route per
Look task, each fenced `# Pair Task <n>`. Each seed runs once per server; a
second call returns the same ids (the desktop project reuses the phone's
call). Driven by web-ui/playwright.look.config.ts (`pnpm e2e:look`).

Pair Task 16: `POST /_test/card_world` -> `{phone|desktop: {approval,
building, merged, draft}}`: per browser project, one Deliver task at its plan
approval (Needs you), one building in cycle 2 (Working) whose agent's last
message is hostile (markup, Markdown, three lines) and which has news (an
unread item), one whose PR merged (Done) and one manual draft (Idle). Written
with raw SQL in the shapes the writers store (tests/e2e/p2e_tasks.py).

Pair Task 24: `POST /_test/settings_world` -> `{task, escalated_task}`: Chat's
Decisions tab (two tasks the orchestrator made, one with a hostile title, one
question it handed over with a hostile note, and a dashboard task that must
not be listed) and Settings -> Integrations (the app repo reads `github:
octo/app` through a fake gh that finds it unprotected; two MCP servers, one
with a hostile name, pinned or committed; the default branch defines `db`).
Pair Task 22: `POST /_test/issues_world` -> `{linked: task id}`: the Issues
page's sources (see `seed_issues`): GitHub o/app#12 (mine), #13 (a PR), #14
(a hostile title), #15 (already a task) and Linear ENG-1 (mine).
Pair Task 23: `POST /_test/worktrees_world` -> `{phone|desktop: {live, idle,
leftover, clean}}`: per browser project, four tasks with real git worktrees
of the world's repo: one with a running run (no Clean up), one resting and
dirty, one cancelled whose worktree is still on disk (a leftover) and one
resting that the spec cleans up.
Pair Task 21: `POST /_test/feed_world` -> `{phone|desktop: {running,
runningTitle, unread, unreadTitle}}`: per browser project, one manual task
with a live run and a worktree (pinned in Running) and one whose agent
finished its turn with a hostile last message (an unread thread).
"""

import argparse
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any  # Pair Task 21

import uvicorn
from fastapi import APIRouter, FastAPI

from switchboard.config import RepoConfig
from switchboard.core import (
    mcp_pins,  # Pair Task 24
    worktrees,
)
from switchboard.core.github import GitHubAuth, run_cmd
from switchboard.core.mcp_pins import ServerDef  # Pair Task 24
from switchboard.core.service import Core
from switchboard.doctor import CommandResult  # Pair Task 24
from switchboard.github_issues.api import IssuesApi
from switchboard.linear.client import LinearClient
from switchboard.web import integrations_api  # Pair Task 24
from tests.e2e import p2e_server
from tests.e2e.m2b_deliveries import AT
from tests.e2e.m4_harness import FAKE_GH
from tests.e2e.p2e_tasks import BRIEF, _Seed
from tests.fakes.fake_linear import ME, FakeLinear
from tests.test_worktrees import git  # Pair Task 24

WHOS = ("phone", "desktop")

# Pair Task 16
HOSTILE = "<img src=x onerror=alert(1)> one\n\n**two**\nthree"


def seed_cards(core: Core) -> dict[str, dict[str, str]]:
    """{who: {approval, building, merged, draft}} (see the module doc)."""
    out: dict[str, dict[str, str]] = {}
    for who in WHOS:
        ids = {
            "approval": core.create_task(
                f"Add login for {who}", "app", body=BRIEF, workflow="deliver"
            ).id,
            "building": core.create_task(
                f"Build the export for {who}", "app", body=BRIEF, workflow="deliver"
            ).id,
            "merged": core.create_task(
                f"Ship the invoice for {who}", "app", body=BRIEF, workflow="deliver"
            ).id,
            "draft": core.create_task(f"Tidy the README for {who}", "app").id,
        }
        status = {"approval": "active", "building": "active", "merged": "done"}
        with core.tx():
            for name, tid in ids.items():
                core.conn.execute(
                    "UPDATE tasks SET status = ? WHERE id = ?",
                    (status.get(name, "draft"), tid),
                )
            # at its plan approval
            g = _Seed(core, f"look_gate_{who}")
            gwf = g.workflow(ids["approval"], "waiting_operator", cycles=0)
            gout = g.plan(gwf)
            gate = g.step(gwf, "plan_gate", "running")
            g.ex(
                "INSERT INTO workflow_questions (id, workflow_id, step_id, kind,"
                " body_json, status, created_at) VALUES (?, ?, ?, 'approval', ?,"
                " 'pending', ?)",
                f"q_look_gate_{who}", gwf, gate,
                json.dumps({
                    "gate": "plan", "plan_output_id": gout, "version": 1,
                    "summary_plain": "Add a login page with a password field.",
                    "actions": ["approve", "request_changes", "cancel"],
                }),
                AT,
            )  # fmt: skip
            # building in cycle 2: two reviews asked for changes
            b = _Seed(core, f"look_build_{who}")
            bwf = b.workflow(ids["building"], "active", cycles=2)
            b.approved_plan(bwf)
            for n in (1, 2):
                cand = b.built(bwf, n, "initial" if n == 1 else "correction")
                b.validation(cand, b.step(bwf, "validate", "succeeded"), failed=False)
                b.verdict(cand, b.step(bwf, "review", "succeeded"), approved=False)
            b.correction(ids["building"], bwf, "review")
            run = core.conn.execute(
                "SELECT id FROM runs WHERE task_id = ?", (ids["building"],)
            ).fetchone()["id"]
            b.ex(
                "INSERT INTO events (at, subject_type, subject_id, kind, data_json)"
                " VALUES (?, 'run', ?, 'run.message', ?)",
                AT, run, json.dumps({"text": HOSTILE}),
            )  # fmt: skip
            b.ex(
                "INSERT INTO attention_items(id, task_id, event_kind, key, decision,"
                " blocking, seeded, silent, created_at) VALUES (?, ?,"
                " 'run.turn_finished', ?, 'unread', 0, 0, 0, ?)",
                f"at_look_{who}", ids["building"], f"turn:look_{who}", AT,
            )  # fmt: skip
            # merged
            m = _Seed(core, f"look_merged_{who}")
            mwf = m.workflow(ids["merged"], "delivered", cycles=0)
            number = 51 if who == "phone" else 52
            url = m.delivered(ids["merged"], mwf, number)
            m.watch(ids["merged"], url, number, state="stopped",
                    stop_reason="merged", pr_state="MERGED")  # fmt: skip
        out[who] = ids
    return out


# end Pair Task 16

# Pair Task 24
HOSTILE_NOTE = "Core cannot <img src=x onerror=alert(1)> run **pnpm** here"
HOSTILE_SERVER = "<img src=x onerror=alert(1)>docs"


def fake_gh(argv: list[str]) -> CommandResult:
    """The daemon's `gh api <path>`: the repo can be pushed to and its default
    branch has no protection (a 404) and no ruleset."""
    path = argv[argv.index("api") + 1]
    if path == "repos/octo/app":
        return CommandResult(0, "true\n", "")
    if path.endswith("/rules/branches/main"):
        return CommandResult(0, "[]", "")
    return CommandResult(1, "", "gh: Not Found (HTTP 404)")


def seed_settings(app: FastAPI, state: Path) -> dict[str, str]:
    core: Core = app.state.core
    config = app.state.manager.config
    made = {
        "task": core.create_task(
            "Add dark mode <img src=x onerror=alert(1)>", "app",
            body=BRIEF, workflow="deliver", mode="deliver", origin="orchestrator",
        ).id,
        "plain": core.create_task("Tidy the README", "app", origin="orchestrator").id,
        "dashboard": core.create_task("My own task", "app", origin="dashboard").id,
    }  # fmt: skip
    mine = core.create_task("Rename the queue", "app", origin="dashboard")
    run = core.create_run(mine.id, "claude", "manual", "claude-a", "", "sb/look-t24")
    q = core.raise_question(run.id, "routine", {"question": "may I rename it?"})
    with core.tx():
        core._event(
            "question", q.id, "question.escalated", by="orchestrator", note=HOSTILE_NOTE
        )
    made["escalated_task"] = mine.id
    # Integrations: the repo's GitHub slug through the fake gh; MCP pins and a
    # committed .mcp.json on the default branch
    repo = config.repos[0]
    repo.github = "octo/app"
    config.settings.gh_config_dir = state / "gh"
    integrations_api.RUNNER = fake_gh
    (repo.path / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "db": {"type": "http", "url": "https://db.example.com/mcp"},
    }}))  # fmt: skip
    git("add", ".mcp.json", cwd=repo.path)
    git(
        "-c", "user.email=t@t", "-c", "user.name=t",
        "commit", "-m", "mcp", cwd=repo.path,
    )  # fmt: skip
    servers = [
        ServerDef(name=n, transport="http", command=None, args=(), env={}, cwd=None,
                  url=f"https://{i}.example.com/mcp")
        for i, n in enumerate((HOSTILE_SERVER, "analytics"))
    ]  # fmt: skip
    mcp_pins.pin(core, "app", "claude", servers, "test", roots=())
    core.record_run_tool(run.id, "mcp__analytics__query", "q")
    return made


# end Pair Task 24


# Pair Task 22
ISSUES_SLUG = "o/app"
ISSUES_KEY = "lin_api_" + "L" * 40
HOSTILE_ISSUE = "<img src=x onerror=alert(1)> Use **bold** and `code`"


def _gh_issue(
    number: int, title: str, *, assignee: str | None = None, pr: bool = False
) -> dict:
    at = "2026-10-19T09:00:00Z"
    kind = "pull" if pr else "issues"
    issue = {
        "number": number,
        "node_id": f"I_look_{number}",
        "html_url": f"https://github.com/{ISSUES_SLUG}/{kind}/{number}",
        "title": title,
        "body": "",
        "state": "open",
        "state_reason": None,
        "user": {"login": "reporter"},
        "labels": [],
        "assignees": [{"login": assignee}] if assignee else [],
        "created_at": at,
        "updated_at": f"2026-10-19T09:{number:02d}:00Z",
    }
    if pr:
        issue["pull_request"] = {"url": issue["html_url"]}
    return {f"{ISSUES_SLUG}#{number}": {"issue": issue, "comments": [], "events": []}}


def seed_issues(app: FastAPI) -> dict[str, str]:
    """The Issues page's world: the repo `app` gets a GitHub slug and a Linear
    team; GitHub is the fake gh (the real `IssuesApi` and `run_cmd` against
    tests/fakes/fake_gh.py and a state file), Linear is the fake Linear behind
    the real `LinearClient`. `app.state.issues_sources` (the API's test seam)
    hands them out. o/app#12 and ENG-1 are mine and free to start; #13 is a
    PR; #14's title is hostile; #15 already has a task."""
    core: Core = app.state.core
    config = app.state.engine.config
    repo = config.repos[0]
    repo.github, repo.linear_team = ISSUES_SLUG, "ENG"
    root = Path(tempfile.mkdtemp(prefix="sb-look-issues-"))
    gh_dir = root / "ghdir"
    gh_dir.mkdir()
    gh = root / "gh"
    shutil.copy(FAKE_GH, gh)
    gh.chmod(0o755)
    issues: dict = {}
    for row in (
        _gh_issue(12, "Fix the login", assignee="me"),
        _gh_issue(13, "Add the export", pr=True),
        _gh_issue(14, HOSTILE_ISSUE, assignee="ana"),
        _gh_issue(15, "Tidy the README"),
    ):
        issues.update(row)
    (gh_dir / "fake_state.json").write_text(
        json.dumps({"login": "me", "issues": issues, "calls": [], "prs": []})
    )
    fake = FakeLinear(clock=core.clock)
    fake.add_user("me", "Mustafa", me=True)
    fake.add_team("ENG")
    fake.label("switchboard")
    fake.add_issue("ENG", "Plan the migration", assignee=ME, labels=("switchboard",),
                   labelled_by=ME, creator=ME)  # fmt: skip
    task = core.create_task("Tidy the README", "app", body=BRIEF, workflow="deliver")
    with core.tx():
        core.conn.execute(
            "UPDATE tasks SET github_issue = ? WHERE id = ?",
            (f"{ISSUES_SLUG}#15", task.id),
        )

    def sources() -> tuple[IssuesApi, LinearClient, list[str]]:
        return (
            IssuesApi(GitHubAuth(str(gh), gh_dir), run_cmd),
            LinearClient(ISSUES_KEY, transport=fake.transport(key=ISSUES_KEY)),
            [],
        )

    app.state.issues_sources = sources
    return {"linked": task.id}


# end Pair Task 22


# Pair Task 23
def seed_worktrees(
    core: Core,
    state: Path,
    fake: Any = None,  # Pair Task 21: fake
) -> dict[str, dict[str, str]]:
    """{who: {live, idle, leftover, clean}} (see the module doc)."""
    repo = RepoConfig(alias="app", path=state / "repo")
    tracked = subprocess.run(
        ["git", "-C", str(repo.path), "ls-files"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()[0]
    # The periodic workspace sweep would remove the leftovers (a job that never
    # ran is due at once): stamp it as just run, so they stay for the spec.
    core.set_kv("jobs.workspace_sweep.last_run", core.clock().isoformat())
    out: dict[str, dict[str, str]] = {}
    for who in WHOS:
        ids: dict[str, str] = {}
        status = {
            "live": "active",
            "idle": "active",
            "leftover": "cancelled",
            "clean": "active",
        }
        titles = {
            "live": f"Live build for {who}",
            "idle": f"Resting build for {who}",
            "leftover": f"Closed build for {who}",
            "clean": f"Throwaway build for {who}",
        }
        for name, title in titles.items():
            tid = core.create_task(title, "app").id
            path, branch = worktrees.ensure_worktree(repo, state / "worktrees", tid)
            core.set_task_worktree(tid, str(path), branch)
            with core.tx():
                core.conn.execute(
                    "UPDATE tasks SET status = ? WHERE id = ?", (status[name], tid)
                )
            ids[name] = tid
        # Pair Task 21: the live run keeps a session (an id, and one in the
        # fake runtime) and fresh activity, or the heartbeat restarts it as
        # never started, gone or silent before the desktop project runs
        now = core.now()
        with core.tx():
            core.conn.execute(
                "INSERT INTO runs (id, task_id, runtime, role, account, worktree,"
                " branch, status, session_id, last_activity_at, created_at)"
                " VALUES (?, ?, 'claude', 'build', 'claude-a', NULL, ?, 'running',"
                " ?, ?, ?)",
                (
                    f"r_look_wt_{who}", ids["live"], f"sb/{ids['live']}",
                    f"sess-look-wt-{who}", now, now,
                ),
            )  # fmt: skip
        if fake is not None:
            fake._live.add(f"r_look_wt_{who}")
        # end Pair Task 21
        (Path(core.get_task(ids["idle"]).worktree or "") / tracked).write_text(
            "dirty\n"
        )
        out[who] = ids
    return out


# end Pair Task 23


# Pair Task 21
def seed_feed(app: FastAPI) -> dict[str, dict[str, str]]:
    """{who: {running, runningTitle, unread, unreadTitle}} (see the module doc).
    The running run has a session id and a session in the fake runtime, so
    the heartbeat does not read it as never started or gone (and restart it)
    while the spec runs; its activity is now, so it is not silent either."""
    core: Core = app.state.core
    fake = app.state.manager.runtimes["claude"]
    out: dict[str, dict[str, str]] = {}
    for who in WHOS:
        titles = {
            "running": f"Running export for {who}",
            "unread": f"Finished search for {who}",
        }
        ids = {k: core.create_task(t, "app").id for k, t in titles.items()}
        core.set_task_worktree(ids["running"], f"/w/feed-{who}", f"sb/feed-{who}")
        now = core.now()  # active just now: the heartbeat reads it as live
        with core.tx():
            for name, tid in ids.items():
                core.conn.execute(
                    "UPDATE tasks SET status = 'active' WHERE id = ?", (tid,)
                )
                core.conn.execute(
                    "INSERT INTO runs (id, task_id, runtime, role, account, worktree,"
                    " branch, status, session_id, last_activity_at, created_at)"
                    " VALUES (?, ?, 'claude', 'build', 'claude-a', NULL,"
                    " ?, ?, ?, ?, ?)",
                    (
                        f"r_look_feed_{name}_{who}", tid, f"sb/{tid}",
                        "running" if name == "running" else "idle",
                        f"sess-look-feed-{name}-{who}", now, now,
                    ),
                )  # fmt: skip
        fake._live.add(f"r_look_feed_running_{who}")
        now = core.now()
        with core.tx():
            run = f"r_look_feed_unread_{who}"
            core.conn.execute(
                "INSERT INTO events (at, subject_type, subject_id, kind, data_json)"
                " VALUES (?, 'run', ?, 'run.message', ?)",
                (AT, run, json.dumps({"text": HOSTILE})),
            )
            core.conn.execute(
                "INSERT INTO attention_items(id, task_id, event_kind, key, decision,"
                " blocking, seeded, silent, created_at) VALUES (?, ?,"
                " 'run.turn_finished', ?, 'unread', 0, 0, 0, ?)",
                (f"at_look_feed_{who}", ids["unread"], f"turn:{run}:1", AT),
            )
        out[who] = {
            **ids,
            "runningTitle": titles["running"],
            "unreadTitle": titles["unread"],
        }
    return out


# end Pair Task 21


def make_app(port: int, state: Path) -> FastAPI:
    app = p2e_server.make_app(port, state)
    core = app.state.core
    control = APIRouter(prefix="/_test")

    # Pair Task 16
    cards: dict[str, dict[str, str]] = {}

    @control.post("/card_world")
    async def card_world() -> dict[str, dict[str, str]]:
        if not cards:
            cards.update(seed_cards(core))
        return cards

    # end Pair Task 16

    # Pair Task 24
    settings_ids: dict[str, str] = {}

    @control.post("/settings_world")
    async def settings_world() -> dict[str, str]:
        if not settings_ids:
            settings_ids.update(seed_settings(app, state))
        return settings_ids

    # end Pair Task 24
    # Pair Task 22
    issues: dict[str, str] = {}

    @control.post("/issues_world")
    async def issues_world() -> dict[str, str]:
        if not issues:
            issues.update(seed_issues(app))
        return issues

    # end Pair Task 22
    # Pair Task 23
    trees: dict[str, dict[str, str]] = {}

    @control.post("/worktrees_world")
    async def worktrees_world() -> dict[str, dict[str, str]]:
        if not trees:
            # Pair Task 21: the fake runtime holds the live run's session
            fake = app.state.manager.runtimes["claude"]
            trees.update(seed_worktrees(core, state, fake))
        return trees

    # end Pair Task 23
    # Pair Task 21
    feeds: dict[str, dict[str, str]] = {}

    @control.post("/feed_world")
    async def feed_world() -> dict[str, dict[str, str]]:
        if not feeds:
            feeds.update(seed_feed(app))
        return feeds

    # end Pair Task 21
    app.include_router(control)
    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    state = Path(tempfile.mkdtemp(prefix="sb-look-"))  # left in place afterwards
    app = make_app(args.port, state)
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
