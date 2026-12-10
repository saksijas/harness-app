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

Pair Task 17: `POST /_test/board_world` -> `{phone|desktop: {approval,
building, child, merged, draft, focus}}`: per browser project, the board's
tasks with times of now (a Done card lives 24 hours): one at its plan
approval (Needs you), one building with a review helper child folded under
it, one merged with news (Done, unread), one manual draft (Idle) and one
Deliver task at its plan gate with no question yet (`focus`).
`POST /_test/board_ask {task_id}` raises that task's plan approval through
the engine's listener path (Telegram's `workflow_question`), and
`GET /_test/pushes?task_id=` says whether Telegram holds or sent it: the
first board_world call wires the real TelegramChannel to the Telegram fake
(tests/telegram_fakes.FakeApi) as app.py does, so the other Look pages still
see Telegram off.

Pair Task 24: `POST /_test/settings_world` -> `{task, escalated_task}`: Chat's
Decisions tab (two tasks the orchestrator made, one with a hostile title, one
question it handed over with a hostile note, and a dashboard task that must
not be listed) and Settings -> Integrations (the app repo reads `github:
octo/app` through a fake gh that finds it unprotected; two MCP servers, one
with a hostile name, pinned or committed; the default branch defines `db`).
Pair Task 22: `POST /_test/issues_world` -> `{linked: task id}`: the Issues
page's sources (see `seed_issues`): GitHub octo/app#12 (mine), #13 (a PR), #14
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
Pair Task 25: `POST /_test/nav_world` -> the same shape, a second pair of
tasks (so the nav spec's unread count and running pulse are its own).
CLI Chat Task 2: `POST /_test/cli_chat_world` -> `{marker, turns, tables:
{small, wide}, crew: {phone|desktop: {running, needs_you, idle}}, decisions:
{plan, permission, text}, eta: {done: [workflow ids], live: workflow id}}`:
the CLI-style Chat's world, seeded after chat_world (the route calls it
first). Web turns from the one starting `CLI chat:` (Markdown, a 3x3 and an
8-column table, hostile text, one long word, two user lines in a row); per
browser project a running run, one waiting on a question and a queued task;
three open decisions (a plan approval with a hostile title, a permission
request, a free-text question); and Deliver history with fixed step times
from AT (plan 6, build 18, review 9 minutes; three merged, one building).
CLI Chat Task 4: the same route then seeds `seed_cli_rows` (ids under
`rows: {phone, lead, prose, notice}`): a user line sent from Telegram, two
orchestrator replies in a row (the second one long paragraph) and a notice,
so the look-B rows have a Telegram group, a grouped reply and a notice line.
CLI Chat Task 6: then `seed_cli_ready` (ids under `ready: {long, short}`, their
task titles under `ready_titles`): two live deliveries (PRs #81 and #82, still
watched), one with a title long enough to be cut even at 2560px and one short
("Notebooks"), so Chat shows two PR-ready cards.
plan view: `POST /_test/plan_world` -> `{phone|desktop: {task, question}}`:
per browser project, one composed task whose build agent asked for approval
twice (two kept plan versions, as `request_plan_approval` records them) and
whose second plan question is pending. The v2 plan has headings, a wide
table, a code block and hostile markup (`PLAN_V2`).
workspace Task 5: `POST /_test/workspace_world` -> `{phone|desktop: {running,
waiting, idle, failed, flip, <name>Run, <name>Title}}`: per browser project,
five tasks with real git worktrees of the world's repo and one session each:
one running (skip permissions on), one waiting on a question with an ended
run before it, one idle whose last message is hostile, one failed, and one
running that the spec turns idle through `POST /_test/workspace_flip
{run_id}` (Core.set_run_status: a run.status event, as a turn end writes).
workspace Task 6: `POST /_test/workspace_transcript_world` -> `{phone|desktop:
{task, run, longTask, longRun}}`: per browser project, a resting task whose
run's transcript holds a step prompt, a 300-line recap (headings, a list, a
box diagram, file references), a Read, an Edit, a Bash call with 20 KB of
output (served as a preview) and a closing line; and one whose run said 2000
messages. `POST /_test/workspace_say {run_id, text}` appends an assistant
row, as the runtime's message callback writes it.
051 Task 4: `POST /_test/chat_sessions_world` -> `{phone|desktop: {past,
pastTitle, older, olderTitle}}`: two past chat sessions each; cs_legacy stays
current.
047 Task 8: `POST /_test/jam_world` -> `{phone|desktop: {jam, jamTitle,
jamRun, archived, archivedTitle, archivedRun, output}}`: per browser project,
an idle jam with a few turns (hostile text in one), a published spec at v2 and
a note, and an archived jam (rows only).
050 Task 3: `POST /_test/situation_world` -> `{phone|desktop: {task, run,
title}}`: per browser project, a manual task whose run failed after its
Bash call `uv run pytest -q` exited 1, its failure question waiting.
049 Task 12: `POST /_test/mcp_install_world` -> `{phone|desktop: {id,
name}}`: per browser project, an orchestrator install of an https MCP
server waiting for its `Authorization` header; the daemon's probe is a
fake that lists `search` (read-only) and `create_issue`.
052 Task 7: `POST /_test/crew_world` turns crew on with the fake crew
(drained, a two-PR captain queue); `POST /_test/crew_off` turns it off.
056 Task 7: `POST /_test/spend_world` seeds today's usage, a daily cap with
its hold and frugal mode for Agents → Spend and Home's Spend card;
`POST /_test/spend_off` lifts the hold, the cap and the mode.
054 Task 7: `POST /_test/protocol_world` turns crew on with the fake crew
for the Scorecard tile and the Knobs card; `POST /_test/protocol_off` turns
it off.
088 T10: `POST /_test/crew_desk_world` -> `{phone|desktop: {past, open}}`:
the Crew desk (`/app/crew`): crew_platform on for "Mustafa" with a stored
`crew needs` snapshot (every group, a verdict ask with its access and PR
details, Ana's slice, a partial read) and a fake platform whose `rule` drops
the ask (an `open-*` ask's ruling posts no Slack line; an answer starting
"refuse" is refused in crew's words).
088 T18: `POST /_test/crew_view_world` -> `{loops, start: {phone|desktop}}`:
the desk's world plus six policy loops (running, idle near its ceiling,
parked, two stopped `off`, stopped by an error), crew's loops and fleet reads
and the tick log (089: its newest tick failed once); each project starts
its own held loop.
034 Task 7: `POST /_test/gate_world` -> `{gate: {passed, total}}`: one
gate for both projects (the checklist is global): G1 and G2 passed, G3
failed with a note, and interrupts on earlier days (one day over the target).
048 Task 6: `POST /_test/agents_world` -> `{phone|desktop: {run, title, ask,
judge}}`: per browser project, an idle build run with a transcript, an
answered ask about it and a short PR-judge session (rows only).
workspace Task 7: `POST /_test/workspace_control_world` -> `{phone|desktop:
{composed, agent, agentRun, agentTitle}}`: per browser project, a composed
task (admitted as the dashboard admits one, with the slug read stubbed:
the world's repo has no GitHub remote) with one idle build agent: its
child task, a real git worktree, its `compose_agents` row and an idle run
with a session, so the session view offers Take over and Hand back.
workspace Task 8: `POST /_test/workspace_panel_world` -> `{phone|desktop:
{task, run, title}}`: per browser project, a task whose real worktree has
two commits, an uncommitted change with one very long line and an untracked
file, an idle run, and a PR watch with a passing and a failing check: the
worktree panel's Changes, Commits and PR, and a diff wider than a phone.
"""

import argparse
import asyncio  # Pair Task 17
import hashlib  # plan view
import json
import shutil
import subprocess
import tempfile
from datetime import datetime, timedelta  # CLI Chat Task 2
from pathlib import Path
from typing import Any  # Pair Task 17, Pair Task 21

import uvicorn
from fastapi import APIRouter, FastAPI

from switchboard import attention_store  # Pair Task 17
from switchboard.channels.telegram import TelegramChannel  # Pair Task 17
from switchboard.compose import admit, approval, records  # plan view
from switchboard.compose import questions as compose_questions  # plan view
from switchboard.config import RepoConfig
from switchboard.core import (
    mcp_pins,  # Pair Task 24
    worktrees,
)
from switchboard.core.github import GitHubAuth, run_cmd
from switchboard.core.mcp_pins import ServerDef  # Pair Task 24
from switchboard.core.mockups import Staged  # plan view
from switchboard.core.service import Core
from switchboard.core.store import new_id  # plan view
from switchboard.doctor import CommandResult  # Pair Task 24
from switchboard.github_issues.api import IssuesApi
from switchboard.linear.client import LinearClient
from switchboard.web import integrations_api  # Pair Task 24
from switchboard.workflow import questions as wq  # plan view
from switchboard.workflow import transitions  # plan view
from tests.e2e import p2e_server
from tests.e2e.m2b_deliveries import AT
from tests.e2e.m4_harness import FAKE_GH
from tests.e2e.p2e_tasks import BRIEF, _Seed
from tests.fakes.fake_linear import ME, FakeLinear
from tests.telegram_fakes import BASE, CHAT, FakeApi  # Pair Task 17
from tests.test_worktrees import git  # Pair Task 24
from tests.workflow_fixtures import create_history_task  # 031 Task 14

WHOS = ("phone", "desktop")

# Pair Task 16
HOSTILE = "<img src=x onerror=alert(1)> one\n\n**two**\nthree"


def seed_cards(core: Core) -> dict[str, dict[str, str]]:
    """{who: {approval, building, merged, draft}} (see the module doc)."""
    out: dict[str, dict[str, str]] = {}
    for who in WHOS:
        ids = {
            "approval": create_history_task(
                core, f"Add login for {who}", "app", body=BRIEF
            ).id,
            "building": create_history_task(
                core, f"Build the export for {who}", "app", body=BRIEF
            ).id,
            "merged": create_history_task(
                core, f"Ship the invoice for {who}", "app", body=BRIEF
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


# Pair Task 17
def _plan_gate_question(core: Core, wf: str, step: str, out: str, qid: str) -> None:
    core.conn.execute(
        "INSERT INTO workflow_questions (id, workflow_id, step_id, kind,"
        " body_json, status, created_at) VALUES (?, ?, ?, 'approval', ?,"
        " 'pending', ?)",
        (
            qid, wf, step,
            json.dumps({
                "gate": "plan", "plan_output_id": out, "version": 1,
                "summary_plain": "Add a login page with a password field.",
                "actions": ["approve", "request_changes", "cancel"],
            }),
            core.now(),
        ),
    )  # fmt: skip


def seed_board(core: Core, whos: tuple[str, ...] = WHOS) -> dict[str, dict[str, str]]:
    """{who: {approval, building, child, merged, draft, focus}} (see the
    module doc). Times are the world's now."""
    out: dict[str, dict[str, str]] = {}
    for who in whos:
        new = core.create_task

        def old(title: str) -> str:  # 031 Task 14: a Deliver task is history
            return create_history_task(core, title, "app", body=BRIEF).id

        ids = {
            "approval": old(f"Approve the login for {who}"),
            "building": old(f"Build the report for {who}"),
            "merged": old(f"Ship the receipts for {who}"),
            "draft": new(f"Tidy the docs for {who}", "app").id,
            "focus": old(f"Plan the search for {who}"),
        }  # fmt: skip
        ids["child"] = new(f"Review helper for {who}", "app", body="Review it.").id
        status = {"approval": "active", "building": "active", "merged": "done",
                  "focus": "active", "child": "active"}  # fmt: skip
        now = core.now()
        with core.tx():
            for name, tid in ids.items():
                core.conn.execute(
                    "UPDATE tasks SET status = ? WHERE id = ?",
                    (status.get(name, "draft"), tid),
                )
            g = _Seed(core, f"board_gate_{who}")
            gwf = g.workflow(ids["approval"], "waiting_operator", cycles=0)
            gout = g.plan(gwf)
            gate = g.step(gwf, "plan_gate", "running")
            _plan_gate_question(core, gwf, gate, gout, f"q_board_gate_{who}")
            b = _Seed(core, f"board_build_{who}")
            bwf = b.workflow(ids["building"], "active", cycles=2)
            b.approved_plan(bwf)
            for n in (1, 2):
                cand = b.built(bwf, n, "initial" if n == 1 else "correction")
                b.validation(cand, b.step(bwf, "validate", "succeeded"), failed=False)
                b.verdict(cand, b.step(bwf, "review", "succeeded"), approved=False)
            b.correction(ids["building"], bwf, "review")
            core.conn.execute(
                "UPDATE tasks SET parent_id = ? WHERE id = ?",
                (ids["building"], ids["child"]),
            )
            core.conn.execute(
                "INSERT INTO helper_requests(id, parent_task_id, parent_run_id,"
                " kind, brief, state, child_task_id, created_at, updated_at)"
                " VALUES (?, ?, 'r_none', 'review', 'Review it.', 'running', ?, ?, ?)",
                (f"h_board_{who}", ids["building"], ids["child"], now, now),
            )
            m = _Seed(core, f"board_merged_{who}")
            mwf = m.workflow(ids["merged"], "delivered", cycles=0)
            number = 61 if who == "phone" else 62
            url = m.delivered(ids["merged"], mwf, number)
            m.watch(ids["merged"], url, number, state="stopped",
                    stop_reason="merged", pr_state="MERGED")  # fmt: skip
            core.conn.execute(
                "UPDATE pr_watches SET updated_at = ? WHERE task_id = ?",
                (now, ids["merged"]),
            )
            core.conn.execute(
                "INSERT INTO attention_items(id, task_id, event_kind, key, decision,"
                " blocking, seeded, silent, created_at) VALUES (?, ?,"
                " 'pr.merged', ?, 'unread', 0, 0, 0, ?)",
                (f"at_board_{who}", ids["merged"], f"merged:board_{who}", now),
            )
            f = _Seed(core, f"board_focus_{who}")
            fwf = f.workflow(ids["focus"], "waiting_operator", cycles=0)
            f.plan(fwf)
            f.step(fwf, "plan_gate", "running")
        out[who] = ids
    return out


async def board_ask(core: Core, manager: Any, task_id: str) -> str:
    """The `focus` task's plan approval, raised as the engine raises one:
    the question row, then the listeners' `workflow_question`."""
    row = core.conn.execute(
        "SELECT w.id AS wf, s.id AS step, o.id AS out FROM workflows w"
        " JOIN workflow_steps s ON s.workflow_id = w.id AND s.kind = 'plan_gate'"
        " JOIN step_outputs o ON o.step_id IN (SELECT id FROM workflow_steps"
        "  WHERE workflow_id = w.id AND kind = 'plan')"
        " WHERE w.task_id = ?",
        (task_id,),
    ).fetchone()
    qid = f"q_focus_{task_id}"
    with core.tx():
        _plan_gate_question(core, row["wf"], row["step"], row["out"], qid)
    await manager._notify("workflow_question", {"question_id": qid})
    return qid


# end Pair Task 17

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
        "task": create_history_task(
            core, "Add dark mode <img src=x onerror=alert(1)>", "app",
            body=BRIEF, mode="deliver", origin="orchestrator",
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
    app.state.snapshots["integrations.github"].clear()  # 083 S2: read again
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
# 053: the repo's one slug, shared with seed_settings (which set it to
# octo/app after this world set o/app: the Issues page lost its GitHub rows
# once its cache refreshed, whenever settings_world was seeded in between)
ISSUES_SLUG = "octo/app"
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
    hands them out. octo/app#12 and ENG-1 are mine and free to start; #13 is a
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
    task = create_history_task(core, "Tidy the README", "app", body=BRIEF)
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


# workspace Task 5
WS_NAMES = ("running", "waiting", "idle", "failed", "flip")


def seed_workspace(core: Core, state: Path, fake: Any) -> dict[str, dict[str, str]]:
    """{who: {<name>, <name>Run, <name>Title}} (see the module doc). The
    running runs keep a session (an id, and one in the fake runtime) and fresh
    activity, so the heartbeat reads them as live (as seed_worktrees)."""
    repo = RepoConfig(alias="app", path=state / "repo")
    core.set_kv("jobs.workspace_sweep.last_run", core.clock().isoformat())
    status = {
        "running": "running",
        "waiting": "waiting",
        "idle": "idle",
        "failed": "failed",
        "flip": "running",
    }
    out: dict[str, dict[str, str]] = {}
    for who in WHOS:
        ids: dict[str, str] = {}
        for name in WS_NAMES:
            title = f"{name.capitalize()} work for {who}"
            tid = core.create_task(title, "app").id
            path, branch = worktrees.ensure_worktree(repo, state / "worktrees", tid)
            core.set_task_worktree(tid, str(path), branch)
            now = core.now()
            runs = [(f"r_look_ws_{name}_{who}", status[name])]
            if name == "waiting":
                runs.insert(0, (f"r_look_ws_{name}_old_{who}", "done"))
            with core.tx():
                core.conn.execute(
                    "UPDATE tasks SET status = 'active' WHERE id = ?", (tid,)
                )
                for rid, st in runs:
                    core.conn.execute(
                        "INSERT INTO runs (id, task_id, runtime, role, account,"
                        " worktree, branch, status, session_id, last_activity_at,"
                        " created_at) VALUES (?, ?, 'claude', 'build', 'claude-a',"
                        " NULL, ?, ?, ?, ?, ?)",
                        (rid, tid, branch, st, f"sess-{rid}", now, now),
                    )
            rid = runs[-1][0]
            if status[name] == "running":
                fake._live.add(rid)
            ids.update({name: tid, f"{name}Run": rid, f"{name}Title": title})
        core.record_event(
            "run", ids["runningRun"], "run.runtime.skip_permissions", on=True
        )
        core.record_run_message(ids["runningRun"], "Writing the failing test now.")
        core.record_run_message(ids["idleRun"], HOSTILE)
        core.raise_question(ids["waitingRun"], "free_text", {"text": "Which table?"})
        out[who] = ids
    return out


# end workspace Task 5


# workspace Task 6
DIAGRAM = (
    "┌──────────┐     ┌──────────┐",
    "│  daemon  │ ──▶ │  sqlite  │",
    "└──────────┘     └──────────┘",
)
RECAP_LINES = 280


def recap_text() -> str:
    """The seeded recap: what look-workspace.spec.ts checks line by line."""
    lines = ["# Recap", "", "## Plan", "", "- write the test", "- make it pass", ""]
    lines += [*DIAGRAM, ""]
    lines += ["See src/app.py:12 and /etc/passwd:1.", ""]
    lines += [f"Line {n} of the recap." for n in range(1, RECAP_LINES + 1)]
    return "\n".join(lines)


def seed_transcripts(core: Core, state: Path) -> dict[str, dict[str, str]]:
    """{who: {task, run, longTask, longRun}} (see the module doc)."""
    from switchboard.core import transcript

    repo = RepoConfig(alias="app", path=state / "repo")
    core.set_kv("jobs.workspace_sweep.last_run", core.clock().isoformat())
    out: dict[str, dict[str, str]] = {}
    for who in WHOS:
        ids: dict[str, str] = {}
        for name, title in (("task", "Transcript"), ("longTask", "Long transcript")):
            tid = core.create_task(f"{title} work for {who}", "app").id
            path, branch = worktrees.ensure_worktree(repo, state / "worktrees", tid)
            core.set_task_worktree(tid, str(path), branch)
            rid = f"r_look_tr_{name}_{who}"
            now = core.now()
            with core.tx():
                core.conn.execute(
                    "UPDATE tasks SET status = 'active' WHERE id = ?", (tid,)
                )
                core.conn.execute(
                    "INSERT INTO runs (id, task_id, runtime, role, account,"
                    " worktree, branch, status, session_id, last_activity_at,"
                    " created_at) VALUES (?, ?, 'claude', 'build', 'claude-a',"
                    " NULL, ?, 'idle', ?, ?, ?)",
                    (rid, tid, branch, f"sess-{rid}", now, now),
                )
            ids[name] = tid
            ids[name.replace("Task", "Run").replace("task", "run")] = rid
        run = ids["run"]
        # workspace Task 9: the recap's `src/app.py:12` is a real file
        app_py = Path(core.get_task(ids["task"]).worktree or "") / "src" / "app.py"
        app_py.parent.mkdir(parents=True, exist_ok=True)
        app_py.write_text("".join(f"line {n}\n" for n in range(1, 41)))
        # end workspace Task 9

        def add(kind: str, body: Any, **kw: Any) -> None:
            text = kind in ("user", "assistant", "system")
            made = transcript.text_body(body) if text else transcript.tool_body(body)
            transcript.append(core, run, kind, made, **kw)  # noqa: B023

        add("user", "Build the login page.", source="step")
        add("assistant", recap_text())
        add("tool_use", {"file_path": "src/app.py"}, tool="Read", tool_id="t1")
        add("tool_result", "1: import os", tool_id="t1", is_error=False)
        edit = {"file_path": "src/app.py", "old_string": "x = 1", "new_string": "x = 2"}
        add("tool_use", edit, tool="Edit", tool_id="t2")
        add("tool_result", "The file was updated.", tool_id="t2", is_error=False)
        add("tool_use", {"command": "pytest -q"}, tool="Bash", tool_id="t3")
        output = "".join(f"test_{n} passed\n" for n in range(1300)) + "END OF OUTPUT"
        add("tool_result", output, tool_id="t3", is_error=False)
        add("assistant", "Done. The tests pass.")
        for n in range(1, 2001):
            transcript.append(
                core, ids["longRun"], "assistant", transcript.text_body(f"Entry {n}")
            )
        out[who] = ids
    return out


# end workspace Task 6


# 047 Task 8: the Jam place (web-ui/e2e/look-jam.spec.ts)
JAM_HOSTILE = "<script>alert(1)</script> [click](javascript:alert(1))"


# 051 Task 4
def seed_chat_sessions(core: Core) -> dict[str, dict[str, str]]:
    """{who: {past, pastTitle, older, olderTitle}}: per browser project, two
    past chat sessions (one from yesterday with a hostile reply, one from
    three days ago), then the current session is cs_legacy again, so every
    other Look spec still reads the chat it seeded. Rows only."""
    from datetime import timedelta

    from switchboard.core import chat_sessions as cs

    out: dict[str, dict[str, str]] = {}
    for who in WHOS:
        ids: dict[str, str] = {}
        for name, title, days in (
            ("past", f"Release plan {who}", 1),
            ("older", f"Queue cleanup {who}", 3),
        ):
            s = cs.new(core)
            core.record_message("user_to_orch", "web", title)
            core.record_message(
                "orch_to_user", "web", "Two tasks are open. <script>alert(1)</script>"
            )
            at = core.clock() - timedelta(days=days)
            with core.tx():
                core.conn.execute(
                    "UPDATE chat_sessions SET started_at = ?, last_at = ? WHERE id = ?",
                    (at.isoformat(timespec="seconds"),) * 2 + (s.id,),
                )
            ids[name], ids[f"{name}Title"] = s.id, title
        out[who] = ids
    cs.switch(core, cs.LEGACY_ID)
    return out


# end 051 Task 4


# 034 Task 7
def seed_gate(core: Core) -> dict[str, dict[str, str]]:
    """The gate's rows for the Look: three results and a week of interrupts
    (raw attention rows on earlier days; no task, so no open-interrupt
    clash with the other worlds)."""
    from datetime import timedelta

    from switchboard.core import gate

    pr = "https://github.com/octo/app/pull/34"
    gate.record(core, "G1", "pass", note="PR opened, jam resumed",
                evidence_url=pr, by="operator", via="web")  # fmt: skip
    gate.record(core, "G2", "pass", evidence_url=pr, by="orchestrator",
                via="chat", message_id="m_look")  # fmt: skip
    gate.record(core, "G3", "fail", note="Ask on a live builder never answered",
                by="operator", via="telegram")  # fmt: skip
    now = core.clock()
    with core.tx():
        for back, count in ((1, 4), (2, 7), (4, 1)):
            for n in range(count):
                at = (now - timedelta(days=back)).isoformat(timespec="seconds")
                core.conn.execute(
                    "INSERT INTO attention_items(id, task_id, event_kind, key,"
                    " decision, blocking, seeded, silent, closed_at, created_at)"
                    " VALUES (?, NULL, 'core.notice', ?, 'interrupt', 0, 0, 0,"
                    " ?, ?)",
                    (f"at_look_{back}_{n}", f"look:gate:{back}:{n}", at, at),
                )
    v = gate.view(core)
    return {"gate": {"passed": str(v.passed), "total": str(v.total)}}


# end 034 Task 7


# 048 Task 6
# 050 Task 3
def seed_situation(core: Core) -> dict[str, dict[str, str]]:
    """{who: {task, run, title}}: per browser project, a manual task whose
    run failed (`crash`) after its Bash call `uv run pytest -q` exited 1,
    with the failure question waiting. Rows only."""
    from switchboard.core import transcript

    out: dict[str, dict[str, str]] = {}
    for who in WHOS:
        title = f"Fix the login test {who}"
        task = core.create_task(title, "app", body="Make tests/test_login.py pass.")
        rid = f"r_look_failed_{who}"
        now = core.now()
        with core.tx():
            core.conn.execute(
                "INSERT INTO runs (id, task_id, runtime, role, account, worktree,"
                " branch, status, session_id, last_activity_at, created_at)"
                " VALUES (?, ?, 'claude', 'build', 'claude-a', NULL, ?,"
                " 'running', ?, ?, ?)",
                (rid, task.id, f"sb/{task.id}", f"sess-{rid}", now, now),
            )
            core.conn.execute(
                "UPDATE tasks SET status = 'active' WHERE id = ?", (task.id,)
            )
        transcript.append(
            core, rid, "tool_use",
            transcript.tool_body({"command": "uv run pytest -q"}), tool="Bash",
            tool_id=f"tu_{who}",
        )  # fmt: skip
        transcript.append(
            core, rid, "tool_result",
            transcript.tool_body("FAILED tests/test_login.py::test_ok\nExit code 1"),
            tool_id=f"tu_{who}", is_error=True,
        )  # fmt: skip
        core.set_run_status(rid, "failed", error_kind="crash")
        core.raise_question(
            rid, "failure",
            {"error_kind": "crash", "detail": "the CLI exited with 1",
             "actions": ["retry", "requeue", "stop"]},
        )  # fmt: skip
        out[who] = {"task": task.id, "run": rid, "title": title}
    return out


# end 050 Task 3


# 049 Task 12
def seed_mcp_installs(installer: Any) -> dict[str, dict[str, str]]:
    """{who: {id, name}}: per browser project, a drafted orchestrator
    install of an https server that needs its Authorization header. The
    probe is a fake (no network): it lists one read-only and one write tool."""
    from switchboard.core import mcp_pins
    from switchboard.core.mcp_install_draft import Draft

    async def probe(d: Any) -> list[dict[str, Any]]:
        return [
            {"name": "search", "read_only": True},
            {"name": "create_issue", "read_only": False},
        ]

    installer._prober = probe
    out: dict[str, dict[str, str]] = {}
    for who in WHOS:
        name = f"sentry-{who}"
        d = mcp_pins.ServerDef(
            name, "http", None, (), "https://mcp.sentry.dev/mcp", {}, None,
            {"Authorization": ""},
        )  # fmt: skip
        draft = Draft(name, "@orchestrator", mcp_pins.canonical(d), None, False)
        row = installer.start(draft, "m_look")
        out[who] = {"id": row.id, "name": name}
    return out


# end 049 Task 12


# 056 Task 7: Agents → Spend and Home's Spend card
def seed_spend(core: Core) -> None:
    """Today's usage: three priced build runs, an unpriced Codex review and
    an orchestrator chat turn (rows only; their runs ended)."""
    import itertools

    from switchboard.core import agent_sessions

    n = itertools.count()
    for title, cost, runtime, account in (
        ("Add login with a very long title that wraps on a phone", 4.2, "claude",
         "claude-a"),
        ("Tidy the queue", 1.1, "claude", "claude-a"),
        ("Fix the flaky test", 0.6, "claude", "claude-b"),
        ("Review the login", None, "codex", "codex-a"),
    ):  # fmt: skip
        task = core.create_task(title, "app")
        run = core.create_run(task.id, runtime, "build", account, "/w", "b")
        with core.tx():
            core.conn.execute(
                "INSERT INTO run_usage(id, run_id, task_id, runtime, account,"
                " segment, seq, input_tokens, output_tokens, cache_read_tokens,"
                " cache_write_tokens, reasoning_tokens, cost_usd, cost_source,"
                " raw_json, recorded_at) VALUES (?,?,?,?,?,'s',?,?,?,?,?,0,?,?,"
                " '{}',?)",
                (f"u_look_spend_{next(n)}", run.id, task.id, runtime, account,
                 next(n), 40_000, 9_000, 1_200_000, 3_000, cost,
                 "none" if cost is None else "reported", core.now()),
            )  # fmt: skip
            core.conn.execute("UPDATE runs SET status = 'done' WHERE id = ?", (run.id,))
    chat = agent_sessions.start(
        core, kind="orchestrator", label="Orchestrator chat", account="claude-b"
    )
    agent_sessions.add_usage(
        core, chat, agent_sessions.Usage(20_000, 2_000, 400_000, 0), 1.9
    )


# end 056 Task 7


def seed_agents(core: Core) -> dict[str, dict[str, str]]:
    """{who: {run, title, ask, judge}}: per browser project, an idle build run
    whose transcript holds a step prompt, a tool call and a closing line; an
    answered ask about it; and a short PR-judge session. Rows only."""
    from switchboard.core import agent_sessions, transcript

    out: dict[str, dict[str, str]] = {}
    for who in WHOS:
        title = f"Tidy the queue module {who}"
        task = core.create_task(title, "app")
        rid = f"r_look_agent_{who}"
        now = core.now()
        with core.tx():
            core.conn.execute(
                "INSERT INTO runs (id, task_id, runtime, role, account, worktree,"
                " branch, status, session_id, last_activity_at, created_at)"
                " VALUES (?, ?, 'claude', 'build', 'claude-a', NULL, '', 'idle',"
                " ?, ?, ?)",
                (rid, task.id, f"sess-{rid}", now, now),
            )
        transcript.append(
            core, rid, "user", transcript.text_body("Tidy core/queue.py."),
            source="step",
        )  # fmt: skip
        transcript.append(
            core, rid, "tool_use",
            transcript.tool_body({"file_path": "core/queue.py"}), tool="Read",
            tool_id=f"tu_{who}",
        )  # fmt: skip
        transcript.append(
            core, rid, "tool_result", transcript.tool_body("def push(): ..."),
            tool_id=f"tu_{who}",
        )  # fmt: skip
        transcript.append(
            core, rid, "assistant",
            transcript.text_body("Split `push` in two and added a test."),
        )  # fmt: skip
        ask = agent_sessions.start(
            core, kind="ask", label="Ask: What did you change?", parent_id=rid,
            task_id=task.id, repo="app", account="claude-a",
        )  # fmt: skip
        agent_sessions.append(
            core, ask, "user", transcript.text_body("What did you change?"),
            source="operator",
        )  # fmt: skip
        agent_sessions.append(
            core, ask, "assistant",
            transcript.text_body("It split `push` into `enqueue` and `notify`."),
        )  # fmt: skip
        agent_sessions.finish(core, ask, status="done")
        judge = agent_sessions.start(
            core, kind="judge", label=f"PR judge octo/app#{7 if who == 'phone' else 8}",
            short=True,
        )  # fmt: skip
        agent_sessions.finish(core, judge, status="done")
        out[who] = {"run": rid, "title": title, "ask": ask, "judge": judge}
    return out


# end 048 Task 6


def seed_jams(core: Core) -> dict[str, dict[str, str]]:
    """{who: {jam, title, run, archived, archivedTitle, output}}: per browser
    project, an idle jam whose run said a few turns (one with hostile text)
    and has a spec at v2 (published, with a PR link) and a note at v1; and an
    archived jam. Rows only: no checkout, no runtime."""
    from switchboard.core import transcript
    from switchboard.jams import store as jam_store

    out: dict[str, dict[str, str]] = {}
    for who in WHOS:
        ids: dict[str, str] = {}
        named = (("jam", f"Queue priorities {who}"), ("archived", f"Old idea {who}"))
        for name, title in named:
            task = core.create_task(title, "app", mode="plan", origin="jam")
            with core.tx():
                jam = jam_store.insert_jam_tx(
                    core, jam_id=None, task_id=task.id, repo="app", title=title,
                    base_sha="9f3c2b1a77d04e5f8a6b1c2d3e4f5a6b7c8d9e0f",
                )  # fmt: skip
            ids[name] = jam.jam_id
            ids[f"{name}Title"] = title
            rid = f"r_look_jam_{name}_{who}"
            now = core.now()
            with core.tx():
                core.conn.execute(
                    "INSERT INTO runs (id, task_id, runtime, role, account,"
                    " worktree, branch, status, session_id, last_activity_at,"
                    " created_at) VALUES (?, ?, 'claude', 'plan', 'claude-a',"
                    " NULL, '', 'idle', ?, ?, ?)",
                    (rid, task.id, f"sess-{rid}", now, now),
                )
            ids[f"{name}Run"] = rid
            for kind, body, source in (
                ("user", "Should the queue have priorities?", "operator"),
                ("assistant", "Two levels would do. " + JAM_HOSTILE, None),
                ("user", "Write it up.", "operator"),
                ("assistant", "| level | use |\n|---|---|\n| high | deploys |", None),
            ):
                made = transcript.text_body(body)
                transcript.append(core, rid, kind, made, source=source)
            if name == "archived":
                with core.tx():
                    jam_store.archive_tx(core, jam.jam_id)
                continue
            with core.tx():
                v1 = jam_store.add_output_tx(
                    core, jam_id=jam.jam_id, kind="spec", title="Queue priorities",
                    slug="queue-priorities",
                    markdown="# Queue priorities\n\n## 1. Intent\n\nTwo levels.\n",
                )  # fmt: skip
                jam_store.add_output_tx(
                    core, jam_id=jam.jam_id, kind="spec", title="Queue priorities",
                    slug="queue-priorities", output_id=v1.output_id,
                    markdown=(
                        "# Queue priorities\n\n## 1. Intent\n\nTwo levels, high "
                        "and normal.\n\n<img src=x onerror=alert(2)>\n"
                    ),
                )  # fmt: skip
                jam_store.set_published_tx(
                    core, v1.output_id, 2, pr_url="https://github.com/octo/app/pull/7",
                    branch=f"sb/jam-{jam.jam_id}-{v1.output_id}",
                    path="docs/superpowers/specs/2026-11-03-queue-priorities-design.md",
                )  # fmt: skip
                jam_store.add_output_tx(
                    core, jam_id=jam.jam_id, kind="note", title="Why priorities",
                    slug="why-priorities", markdown="# Why\n\nDeploys first.\n",
                )  # fmt: skip
            ids["output"] = v1.output_id
        out[who] = ids
    return out


# end 047 Task 8


# workspace Task 7
def seed_control(app: FastAPI, state: Path) -> dict[str, dict[str, str]]:
    """{who: {composed, agent, agentRun, agentTitle}} (see the module doc)."""
    from switchboard.compose import admit
    from switchboard.workflow import intake

    core: Core = app.state.core
    config = app.state.manager.config
    repo = RepoConfig(alias="app", path=state / "repo")
    core.set_kv("jobs.workspace_sweep.last_run", core.clock().isoformat())
    out: dict[str, dict[str, str]] = {}
    for who in WHOS:
        # the world's repo has no GitHub slug; admission only records it
        slug_for, intake.slug_for = intake.slug_for, lambda _repo: "octo/app"
        try:
            got = admit.admit_composed(
                core, config, title=f"Composed work for {who}", repo="app",
                goal="Build it, tested", started_by="operator", origin="dashboard",
            )  # fmt: skip
        finally:
            intake.slug_for = slug_for
        assert got.error is None and got.task is not None, got.error
        parent = got.task.id
        title = f"Agent work for {who}"
        child = core.create_task(title, "app").id
        path, branch = worktrees.ensure_worktree(repo, state / "worktrees", child)
        core.set_task_worktree(child, str(path), branch)
        rid = f"r_look_ctl_{who}"
        now = core.now()
        with core.tx():
            core.conn.execute(
                "UPDATE tasks SET status = 'active', parent_id = ? WHERE id = ?",
                (parent, child),
            )
            core.conn.execute(
                "INSERT INTO runs (id, task_id, runtime, role, account, worktree,"
                " branch, status, session_id, last_activity_at, created_at)"
                " VALUES (?, ?, 'claude', 'build', 'claude-a', NULL, ?, 'idle',"
                " ?, ?, ?)",
                (rid, child, branch, f"sess-{rid}", now, now),
            )
            core.conn.execute(
                "INSERT INTO compose_agents (agent_id, task_id, run_id, ordinal,"
                " capability, runtime, state, brief_digest, created_at)"
                " VALUES (?, ?, ?, 1, 'build', 'claude', 'idle', 'd', ?)",
                (child, parent, rid, now),
            )
        # a session in the fake runtime: a sent message starts a turn there,
        # and the heartbeat reads the run as live (as seed_worktrees)
        app.state.manager.runtimes["claude"]._live.add(rid)
        core.record_run_message(rid, "Waiting for the next step.")
        out[who] = {
            "composed": parent, "agent": child, "agentRun": rid, "agentTitle": title,
        }  # fmt: skip
    return out


# end workspace Task 7


# workspace Task 8
PANEL_LONG = "x = " + "1234567890" * 30  # one line wider than any phone


def seed_panel(app: FastAPI, state: Path) -> dict[str, dict[str, str]]:
    """{who: {task, run, title}} (see the module doc)."""
    from types import SimpleNamespace

    from tests.e2e.m4_harness import commit_files

    core: Core = app.state.core
    # commit_files dates commits by a harness Clock: Core's clock, as one
    clock: Any = SimpleNamespace(
        git_date=lambda: core.clock().strftime("%Y-%m-%dT%H:%M:%S+0000")
    )
    repo = RepoConfig(alias="app", path=state / "repo")
    core.set_kv("jobs.workspace_sweep.last_run", core.clock().isoformat())
    out: dict[str, dict[str, str]] = {}
    for who in WHOS:
        title = f"Panel work for {who}"
        tid = core.create_task(title, "app").id
        path, branch = worktrees.ensure_worktree(repo, state / "worktrees", tid)
        core.set_task_worktree(tid, str(path), branch)
        commit_files(path, {"src/app.py": "x = 1\n"}, "Add the app", clock)
        commit_files(path, {"src/app.py": "x = 2\n", "README.md": "# App\n"},
                     "Change the app", clock)  # fmt: skip
        (path / "src" / "app.py").write_text(f"x = 3\n{PANEL_LONG}\n")
        (path / "notes.txt").write_text("a new file\n")
        rid = f"r_look_panel_{who}"
        now = core.now()
        with core.tx():
            core.conn.execute("UPDATE tasks SET status = 'active' WHERE id = ?", (tid,))
            core.conn.execute(
                "INSERT INTO runs (id, task_id, runtime, role, account, worktree,"
                " branch, status, session_id, last_activity_at, created_at)"
                " VALUES (?, ?, 'claude', 'build', 'claude-a', NULL, ?, 'idle',"
                " ?, ?, ?)",
                (rid, tid, branch, f"sess-{rid}", now, now),
            )
            # 053: PRs 90 and 91 (80 and 81 took seed_cli_ready's octo/app#81
            # when cli_chat_world was seeded first: a UNIQUE error, a 500)
            core.conn.execute(
                "INSERT INTO pr_watches (id, url, slug, number, task_id, origin,"
                " state, pr_state, checks, checks_json, next_poll_at, deadline_at,"
                " created_at, updated_at) VALUES (?, ?, 'octo/app', ?, ?, 'manual',"
                " 'watching', 'OPEN', 'failing', ?, ?, ?, ?, ?)",
                (
                    f"pw_look_panel_{who}",
                    f"https://example.com/octo/app/pull/{90 + len(out)}",
                    90 + len(out), tid,
                    '[["test", "pass"], ["lint", "fail"]]', now, now, now, now,
                ),
            )  # fmt: skip
        core.record_run_message(rid, "Changed the app; tests next.")
        out[who] = {"task": tid, "run": rid, "title": title}
    return out


# end workspace Task 8


# Pair Task 21
def seed_feed(app: FastAPI, tag: str = "") -> dict[str, dict[str, str]]:
    """{who: {running, runningTitle, unread, unreadTitle}} (see the module doc).
    The running run has a session id and a session in the fake runtime, so
    the heartbeat does not read it as never started or gone (and restart it)
    while the spec runs; its activity is now, so it is not silent either."""
    core: Core = app.state.core
    fake = app.state.manager.runtimes["claude"]
    out: dict[str, dict[str, str]] = {}
    sfx = f"-{tag}" if tag else ""  # Pair Task 25: a second world of the same shape
    for who in WHOS:
        titles = {
            "running": f"Compile the {tag} bundle for {who}"
            if tag
            else f"Running export for {who}",
            "unread": f"Index the {tag} corpus for {who}"
            if tag
            else f"Finished search for {who}",
        }
        ids = {k: core.create_task(t, "app").id for k, t in titles.items()}
        core.set_task_worktree(
            ids["running"], f"/w/feed-{who}{sfx}", f"sb/feed-{who}{sfx}"
        )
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
                        f"r_look_feed_{name}_{who}{sfx}", tid, f"sb/{tid}",
                        "running" if name == "running" else "idle",
                        f"sess-look-feed-{name}-{who}{sfx}", now, now,
                    ),
                )  # fmt: skip
        fake._live.add(f"r_look_feed_running_{who}{sfx}")
        now = core.now()
        with core.tx():
            run = f"r_look_feed_unread_{who}{sfx}"
            core.conn.execute(
                "INSERT INTO events (at, subject_type, subject_id, kind, data_json)"
                " VALUES (?, 'run', ?, 'run.message', ?)",
                (AT, run, json.dumps({"text": HOSTILE})),
            )
            core.conn.execute(
                "INSERT INTO attention_items(id, task_id, event_kind, key, decision,"
                " blocking, seeded, silent, created_at) VALUES (?, ?,"
                " 'run.turn_finished', ?, 'unread', 0, 0, 0, ?)",
                (f"at_look_feed_{who}{sfx}", ids["unread"], f"turn:{run}:1", AT),
            )
        out[who] = {
            **ids,
            "runningTitle": titles["running"],
            "unreadTitle": titles["unread"],
        }
    return out


# end Pair Task 21


# Pair Task 26
CHATTER = (
    ("user_to_orch", "Can you add a login page?"),
    ("orch_to_user", "Yes. I will plan it first and ask you before anything is built."),
    ("user_to_orch", "Also tidy the docs."),
    ("orch_to_user", "Done, the docs task is a draft."),
    ("user_to_orch", "What is the report build doing?"),
    ("orch_to_user", "It is in its second round after a review asked for changes."),
    ("user_to_orch", "Ok."),
    ("orch_to_user", "Two plans are waiting for your approval."),
)
LONG_COMMAND = "pytest -q " + " ".join(f"tests/test_module_{n}.py" for n in range(30))
LONG_TITLE = "Overhaul " + "internationalisation-and-localisation-" * 4 + "end"


def seed_chat(core: Core) -> dict[str, dict[str, str]]:
    """Plain chat messages first (so the thread reads messages, then the
    plan approvals), then three more plan approvals: two plain, and one whose
    task title is one very long word run (a phone must not scroll sideways).
    {long: {task, title}}."""
    for direction, text in CHATTER:
        core.record_message(direction, "web", text)
    made: dict[str, dict[str, str]] = {}
    titles = {
        "a": "Add the export button",
        "b": "Rework the settings page",
        "long": LONG_TITLE,
    }
    for key, title in titles.items():
        task = create_history_task(core, title, "app", body=BRIEF).id
        with core.tx():
            core.conn.execute(
                "UPDATE tasks SET status = 'active' WHERE id = ?", (task,)
            )
            g = _Seed(core, f"chat_{key}")
            wf = g.workflow(task, "waiting_operator", cycles=0)
            out = g.plan(wf)
            gate = g.step(wf, "plan_gate", "running")
            _plan_gate_question(core, wf, gate, out, f"q_chat_{key}")
        made[key] = {"task": task, "title": title, "question": f"q_chat_{key}"}
    # two runs' permission requests (approval cards in the thread), asked last:
    # a short command and one far too long for any row
    edit = {
        "file_path": "/work/app/src/app.py",
        "old_string": "x = 1",
        "new_string": "x = 2",
    }
    for key, title, tool, given in (
        ("grant", "Push the branch for chat", "Bash", {"command": "git push"}),
        ("longgrant", "Run the long script", "Bash", {"command": LONG_COMMAND}),
        ("editgrant", "Edit the app for chat", "Edit", edit),
        # fix 4: a bare file name (no "/") is still an edit
        ("bareedit", "Edit a bare file", "Edit", {**edit, "file_path": "a.py"}),
    ):
        task = core.create_task(title, "app").id
        now = core.now()
        run = f"r_chat_{key}"
        with core.tx():
            core.conn.execute(
                "UPDATE tasks SET status = 'active' WHERE id = ?", (task,)
            )
            core.conn.execute(
                "INSERT INTO runs (id, task_id, runtime, role, account, status,"
                " last_activity_at, created_at)"
                " VALUES (?, ?, 'claude', 'planner', 'claude-a', 'running', ?, ?)",
                (run, task, now, now),
            )
        question = core.raise_question(
            run, "permission", {"tool": tool, "input": given}
        )
        made[key] = {"task": task, "title": title, "question": question.id}
    return made


# end Pair Task 26


# CLI Chat Task 2
CLI_MARKER = "CLI chat:"
CLI_LONG_WORD = "Overhaul" + "internationalisationandlocalisation" * 4
CLI_HOSTILE_TITLE = "CLI decision: plan <img src=x onerror=alert(1)> **export**"
CLI_SMALL_TABLE = (
    "**The export is about half done.**\n\n"
    "| Phase | Tasks | Done |\n|---|---|---|\n"
    "| Plan | 2 | ✅ 100% |\n| Build | 5 | 🔄 60% |\n| Review | 1 | 0% |"
)
CLI_LONG_PATH = "src/components/" + "ExportButtonWithAVeryLongName" * 3 + ".tsx"
CLI_WIDE_TABLE = (
    "Every column:\n\n"
    "| Task | Stage | Elapsed | Left | Branch | Account | PR | Note |\n"
    "|---|---|---|---|---|---|---|---|\n"
    f"| Export | build 2/5 | 24m | ~18 min | {CLI_LONG_PATH} | claude-a | #71 |"
    " on track |\n"
    "| Docs | plan 1/5 | 6m | no estimate yet | sb/docs | claude-a | — |"
    " <img src=x onerror=alert(1)> |"
)
CLI_TURNS = (
    ("user_to_orch", f"{CLI_MARKER} where are we on the export? progress and ETA"),
    ("orch_to_user", "About half done; the build is running."),
    ("user_to_orch", "What changed today?"),
    ("orch_to_user", "**Three things changed.**\n\n- the CSV writer, in"
     " `export/csv.py`\n- the button\n- the tests\n\n```\n"
     "uv run pytest -q tests/test_export.py\n```"),
    ("user_to_orch", "Show it as a table."),
    ("orch_to_user", CLI_SMALL_TABLE),
    ("user_to_orch", "Now every column, please."),
    ("orch_to_user", CLI_WIDE_TABLE),
    ("user_to_orch", "Did the agent say anything odd?"),
    ("orch_to_user", "It wrote this, shown as text:\n" + HOSTILE),
    ("user_to_orch", f"Rename the task to {CLI_LONG_WORD}"),
    ("orch_to_user", f"Renamed it to {CLI_LONG_WORD}."),
    ("user_to_orch", "One more thing."),
    ("user_to_orch", "Make the button blue."),
    ("orch_to_user", "\n  **Done.** The button is blue, and the tests pass.\n\n"),
)  # fmt: skip
CLI_MINUTES = {"plan": 6, "build": 18, "review": 9}  # every other step takes 0


def _at(minutes: float) -> str:
    return (datetime.fromisoformat(AT) + timedelta(minutes=minutes)).isoformat()


def _retime(core: Core, wf: str, start: float, running: str | None = None) -> None:
    """The workflow's steps back to back from AT + `start` minutes, each taking
    CLI_MINUTES (0 if not listed); `running` is the open step's kind."""
    at = start
    for row in core.conn.execute(
        "SELECT id, kind FROM workflow_steps WHERE workflow_id = ? ORDER BY seq", (wf,)
    ).fetchall():
        took = CLI_MINUTES.get(row["kind"], 0)
        end = None if row["kind"] == running else _at(at + took)
        core.conn.execute(
            "UPDATE workflow_steps SET created_at = ?, started_at = ?, finished_at = ?"
            " WHERE id = ?",
            (_at(at), _at(at), end, row["id"]),
        )
        at += took


def _cli_run(core: Core, run: str, task: str, now: str, session: bool = False) -> None:
    core.conn.execute(
        "INSERT INTO runs (id, task_id, runtime, role, account, branch, status,"
        " session_id, last_activity_at, created_at) VALUES (?, ?, 'claude', 'build',"
        " 'claude-a', ?, 'running', ?, ?, ?)",
        (run, task, f"sb/{task}", f"sess-{run}" if session else None, now, now),
    )  # fmt: skip


def seed_cli_chat(core: Core, fake: Any = None) -> dict[str, Any]:
    """The CLI Chat world (see the module doc). `fake`: the fake runtime, which
    keeps the running runs' sessions (else the heartbeat restarts them)."""
    turns = [core.record_message(d, "web", text).id for d, text in CLI_TURNS]
    texts = [text for _, text in CLI_TURNS]
    out: dict[str, Any] = {
        "marker": CLI_MARKER,
        "turns": turns,
        "tables": {
            "small": turns[texts.index(CLI_SMALL_TABLE)],
            "wide": turns[texts.index(CLI_WIDE_TABLE)],
        },
        "crew": {},
    }
    # crew, per browser project: running (with a recent step), needs you, idle
    for who in WHOS:
        ids = {
            "running": core.create_task(f"CLI crew: run the tests for {who}", "app").id,
            "needs_you": core.create_task(f"CLI crew: ask about {who}", "app").id,
            "idle": core.create_task(f"CLI crew: up next for {who}", "app",
                                     queued=True).id,
        }  # fmt: skip
        now = core.now()
        with core.tx():
            for name in ("running", "needs_you"):
                core.conn.execute(
                    "UPDATE tasks SET status = 'active' WHERE id = ?", (ids[name],)
                )
                _cli_run(core, f"r_cli_{name}_{who}", ids[name], now, session=True)
        if fake is not None:
            fake._live.add(f"r_cli_running_{who}")
        core.record_run_tool(f"r_cli_running_{who}", "Bash", "uv run pytest -q")
        core.raise_question(
            f"r_cli_needs_you_{who}", "routine",
            {"question": f"Which test file should I start with for {who}?"},
        )  # fmt: skip
        out["crew"][who] = ids
    # decisions: a plan approval (hostile title), a permission, a free text
    plan = create_history_task(core, CLI_HOSTILE_TITLE, "app", body=BRIEF).id
    allow = core.create_task("CLI decision: allow the build", "app").id
    text = core.create_task("CLI decision: pick the docs branch", "app").id
    now = core.now()
    with core.tx():
        for tid in (plan, allow, text):
            core.conn.execute("UPDATE tasks SET status = 'active' WHERE id = ?", (tid,))
        g = _Seed(core, "cli_plan")
        wf = g.workflow(plan, "waiting_operator", cycles=0)
        gout = g.plan(wf)
        gate = g.step(wf, "plan_gate", "running")
        _plan_gate_question(core, wf, gate, gout, "q_cli_plan")
        _cli_run(core, "r_cli_permission", allow, now)
        _cli_run(core, "r_cli_text", text, now)
    out["decisions"] = {
        "plan": "q_cli_plan",
        # 053: a "command" request, so it never joins seed_chat's manual "run"
        # request in one group (that hid "Run the long script" from Chat
        # whenever this world was seeded before look-chat ran)
        "permission": core.raise_question(
            "r_cli_permission", "permission",
            {"tool": "Bash", "input": {"command": 'sh -c "pnpm run build"'}},
        ).id,
        "text": core.raise_question(
            "r_cli_text", "routine", {"question": "Which branch should the docs go to?"}
        ).id,
    }  # fmt: skip
    # timed history: three merged deliveries an hour apart, then one building
    done: list[str] = []
    for n in (1, 2, 3):
        tid = create_history_task(
            core, f"CLI history {n}: ship the export", "app", body=BRIEF
        ).id
        with core.tx():
            core.conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (tid,))
            m = _Seed(core, f"cli_done_{n}")
            mwf = m.workflow(tid, "delivered", cycles=0)
            url = m.delivered(tid, mwf, 70 + n)
            m.watch(tid, url, 70 + n, state="stopped", stop_reason="merged",
                    pr_state="MERGED")  # fmt: skip
            _retime(core, mwf, 60 * (n - 1))
        done.append(mwf)
    tid = create_history_task(
        core, "CLI history 4: build the export", "app", body=BRIEF
    ).id
    with core.tx():
        core.conn.execute("UPDATE tasks SET status = 'active' WHERE id = ?", (tid,))
        b = _Seed(core, "cli_live")
        live = b.workflow(tid, "active", cycles=0)
        b.approved_plan(live)
        b.run(tid, b.step(live, "build", "running"), "build")
        _retime(core, live, 180, running="build")
    out["eta"] = {"done": done, "live": live}
    return out


# end CLI Chat Task 2


# CLI Chat Task 4
CLI_ROWS_PHONE = "CLI rows: sent from my phone"
CLI_ROWS_LEAD = "CLI rows: the lead reply of a group."
CLI_ROWS_PROSE = (
    "This reply is one long paragraph that must wrap at the measure. " * 12
).strip()
CLI_ROWS_NOTICE = 'CLI rows: agent "Export build" finished · 13m 23s'


def seed_cli_rows(core: Core) -> dict[str, str]:
    """After seed_cli_chat: a Telegram user line, two web replies in a row
    (they group) and a notice as app.py's send_notice records it without
    Telegram (`orch_to_user`; `/api/conversation` leaves `core_to_user` out).
    The replies are on web, so the Telegram fake pushes nothing."""
    return {
        "phone": core.record_message("user_to_orch", "telegram", CLI_ROWS_PHONE).id,
        "lead": core.record_message("orch_to_user", "web", CLI_ROWS_LEAD).id,
        "prose": core.record_message("orch_to_user", "web", CLI_ROWS_PROSE).id,
        "notice": core.record_message(
            "orch_to_user", "web", CLI_ROWS_NOTICE, kind="notice"
        ).id,
    }


# end CLI Chat Task 4


# CLI Chat Task 6
CLI_READY_LONG = (
    "Look-B message rows and borderless decisions in the CLI chat thread, with a"
    " title long enough to be cut at every width: the time gutter, the markers,"
    " the slim decision rows, the dim monospace status lines, the prompt marker"
    " and the PR-ready cards, which keep their buttons on the title's line"
)
CLI_READY_SHORT = "Notebooks"


def seed_cli_ready(core: Core) -> dict[str, str]:
    """Two live deliveries (p2e_home_world.seed's shape: the PR watch still
    watching, so `delivered(live_only=True)` keeps them), each a PR-ready card
    in Chat: {long, short}. Delivered now (the card's time is the workflow's
    updated_at), so the cards sit in today's open day, at the thread's end."""
    out: dict[str, str] = {}
    for name, title, number in (
        ("long", CLI_READY_LONG, 81), ("short", CLI_READY_SHORT, 82),
    ):  # fmt: skip
        tid = create_history_task(core, title, "app", body=BRIEF).id
        with core.tx():
            core.conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (tid,))
            s = _Seed(core, f"cli_ready_{name}")
            wf = s.workflow(tid, "delivered", cycles=0)
            url = s.delivered(tid, wf, number)
            s.watch(tid, url, number)
            core.conn.execute(
                "UPDATE workflows SET updated_at = ? WHERE id = ?", (core.now(), wf)
            )
        out[name] = tid
    return out


# end CLI Chat Task 6


# plan view
PLAN_PATH = "docs/superpowers/specs/2026-11-04-login.md"
PLAN_V1 = "# Add login\n\nOne step: a login form.\n"
PLAN_V2 = (
    "# Add login\n\n## Steps\n\n1. A login form.\n2. A session cookie.\n\n"
    "## Files\n\n| file | change | test | owner | risk | notes |"
    " step | size |\n|---|---|---|---|---|---|---|---|\n"
    "| web/login_page_component_with_a_long_name.tsx | new | e2e | web |"
    " low | the form and its validation messages | 1 | 120 lines |\n"
    "| api/session_cookie_middleware_long_name.py | new | e2e | api |"
    " medium | signed, http-only, same-site strict | 2 | 80 lines |\n\n"
    "```python\ndef login(user: str, password: str) -> Session:\n"
    "    return sessions.open(check(user, password))\n```\n\n"
    "## Hostile\n\n<script>alert(1)</script> <img src=x onerror=alert(2)>"
    " [click](javascript:alert(3))\n"
)


def _blob(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def seed_plan(core: Core, state_dir: Path) -> dict[str, dict[str, str]]:
    """Per browser project: a composed task (written as admit_composed does)
    whose plan was recorded twice (approval.record_plan_tx, at two made-up
    commits) and whose second plan question (raise_plan_tx) is pending."""
    out = {}
    for n, who in enumerate(WHOS):
        task_id, agent = new_id("t"), new_id("a")
        with core.tx():
            core._insert_task(
                task_id, f"Add login ({who})", "app", body="Add login, tested",
                linear_id=None, runtime="claude", queued=False, mode="deliver",
                persona_id=None, workflow="composed", origin="dashboard",
            )  # fmt: skip
            core.conn.execute(
                "UPDATE tasks SET started_by = 'operator', status = 'active'"
                " WHERE id = ?",
                (task_id,),
            )
            wf = transitions.create_workflow_tx(
                core, task_id=task_id, personas={}, cycle_cap=2,
                branch=f"sb/{task_id}", base_ref="main", repo_slug="octo/app",
                kind="composed",
            )  # fmt: skip
            admit._admit_tx(core, wf, by="operator", via="dashboard", message_id=None)
            core.conn.execute(
                "INSERT INTO composed_tasks (task_id, workflow_id, goal, branch,"
                " turn_cap, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (task_id, wf, "Add login, tested", f"sb/{task_id}",
                 records.MAX_TURNS, core.now()),
            )  # fmt: skip
        qid = ""
        for v, text in enumerate((PLAN_V1, PLAN_V2), 1):
            data = text.encode()
            commit = f"{n}{v}".ljust(40, "c")
            ref = f"{agent}:{PLAN_PATH}"
            with core.tx():
                approval.record_plan_tx(
                    core, task_id, plan_ref=ref, path=PLAN_PATH, commit=commit,
                    blob=_blob(data), data=data, state_dir=state_dir,
                )  # fmt: skip
                if v == 1:  # v1 asked; the operator's comment led to v2
                    q1 = compose_questions.raise_plan_tx(
                        core, task_id, plan_ref=ref, plan_commit=commit,
                        plan_blob=_blob(data), summary=("Add login", ""),
                        staged=Staged([], {}),
                    )  # fmt: skip
                    wq.answer_tx(
                        core, wq.get(core, q1),
                        {"action": "comment", "text": "Add a session cookie"},
                        by="operator", via="web",
                    )  # fmt: skip
                else:
                    qid = compose_questions.raise_plan_tx(
                        core, task_id, plan_ref=ref, plan_commit=commit,
                        plan_blob=_blob(data),
                        summary=("Add login", "a form and a session cookie"),
                        staged=Staged([], {}),
                    )  # fmt: skip
        out[who] = {"task": task_id, "question": qid}
    return out


# end plan view


# 088 T10: the Crew desk's world
DESK_ME = "Mustafa"
HEAD7 = "abc1234def5678abc1234def5678abc1234def56"


class DeskPlatform:
    """`crew needs` answers the asks still open; `crew rule` closes one (an
    `open-*` ask's ruling reaches Linear but not Slack)."""

    def __init__(self, items: list[Any], unread: list[str]) -> None:
        self.items = items
        self.unread = unread

    def doc(self) -> Any:
        from switchboard.core.crew_platform import NeedsDoc

        return NeedsDoc.model_validate({
            "asOf": "2026-11-17T15:00:00Z", "since": "2026-11-16T22:00:00Z",
            "nextSitting": "2026-11-17T22:00:00Z",
            "items": [i.model_dump(by_alias=True) for i in self.items],
            "unread": self.unread,
        })  # fmt: skip

    async def needs(self, person: Any, open_: bool = True) -> Any:
        return self.doc()

    async def rule(self, ask_id: str, answer: str, default: bool = False,
                   subject: Any = None) -> Any:  # fmt: skip  # 088 T11: R2's call
        from switchboard.core.crew_platform import RuleResult

        if answer.startswith("refuse"):  # crew refuses: the ask stays
            return RuleResult(reason="already ruled: keep SQLite (Mustafa, in writing)")
        self.items = [i for i in self.items if i.ask_id != ask_id]
        slack = None if ask_id.startswith("open-") else "1731855600.000100"
        return RuleResult(linear="c-1", slack=slack, ruling="r-1", line="line")

    # 088 T18: Start on a held loop asks crew for its prompt
    async def launch_prompt(self, key: str, person: str, skill: str) -> str:
        return f"You are crew loop {person.lower()}-{key}. Follow {skill}."

    # end 088 T18


# ask cards: the verdict PR as the card shows it (a description long enough
# to start cut, with "Show more")
PR7_URL = "https://github.com/jo-solutions/platform/pull/7"
PR7_FILES = [
    {"path": "packages/sizer/src/cap.ts", "additions": 10, "deletions": 3},
    {"path": "packages/sizer/src/cap.test.ts", "additions": 2, "deletions": 0},
]
PR7_BODY = (
    "Caps the loan-to-value ratio at 80% in the sizer.\n\n"
    "Why: NEW-9. A deal above 80% LTV was sized as if the cap did not exist,"
    " so the offer could exceed what the lender funds.\n\n"
    "What changed:\n"
    "- `capLtv` clamps the ratio before the amount is computed.\n"
    "- The sizer's result carries `capped: true` when the clamp applied.\n"
    "- A deal at exactly 80% is not marked capped.\n\n"
    "How it was checked:\n"
    "- Unit cases at 79.9%, 80% and 95%.\n"
    "- The parity oracle's 40 recorded deals give the same amounts, except"
    " the three above the cap, which now match the lender's sheet.\n\n"
    "Not in this PR: the portal's copy for a capped offer (NEW-12)."
)


def seed_crew_desk(manager: Any) -> dict[str, dict[str, str]]:
    from switchboard.config import CrewPlatformSettings
    from switchboard.core import crew_platform_store, crew_verdicts
    from switchboard.core.crew_platform import NeedItem

    config = manager.config
    config.settings.crew_platform = CrewPlatformSettings(
        enabled=True, repo=config.repos[0].alias, person=DESK_ME
    )

    def ask(kind: str, ask_id: str | None, title: str | None, question: str,
            **kw: Any) -> NeedItem:  # fmt: skip
        n = 100 + len(items)
        return NeedItem.model_validate({
            "person": DESK_ME, "issue": f"NEW-{n}", "kind": kind, "question": question,
            "askId": ask_id, "title": title, "ageHours": 5.0,
            "url": f"https://linear.app/jo/issue/NEW-{n}", **kw,
        })  # fmt: skip

    items: list[NeedItem] = []
    items.append(
        ask(
            "T2",
            "t2-ledger",
            "the ledger's database",
            # ask cards: crew's options tail (the card shows them as radios)
            "Postgres 16 or keep SQLite for the ledger?"
            " · options: Postgres 16 | keep SQLite",
        )
    )
    items.append(
        ask(
            "T2",
            "v7",
            "the LTV cap verdict",
            "Verdict on #7",
            pr=7,
            subject="NEW-9 #7 at abc1234 money-path",
        )
    )
    out: dict[str, dict[str, str]] = {}
    for who in ("phone", "desktop"):
        items.append(
            ask(
                "T1-past",
                f"past-{who}",
                f"the {who} retry budget",
                "Retry a failed sync 3 or 5 times?",
                default="3",
                byDate="2026-11-17",
            )
        )
        items.append(
            ask(
                "T1",
                f"open-{who}",
                f"the {who} cache window",
                "Cache the rates for 10 or 30 minutes?",
                default="10",
                byDate="2026-11-17",
            )
        )
        out[who] = {
            "past": f"the {who} retry budget (NEW-{100 + len(items) - 2})",
            "open": f"the {who} cache window (NEW-{100 + len(items) - 1})",
        }
    items.append(
        ask(
            "T1-unreadable",
            "unread-1",
            "the export format",
            "CSV or Parquet for the nightly export? · options: CSV | Parquet",
            default="CSV",
        )
    )
    items.append(
        ask(
            "alarm",
            None,
            None,
            "michael-planner stopped: host: credential SLACK_USER_TOKEN",
        )
    )
    items.append(
        ask(
            "decided",
            None,
            "the queue's retry order",
            "michael-planner decided: oldest first",
        )
    )
    items.append(
        ask(
            "T2", "ana-1", "the onboarding copy", "Short or long welcome?", person="Ana"
        )
    )
    platform = DeskPlatform(items, ["the alarms: Linear timed out"])
    manager.crew_platform = platform
    # A ruling's refresh re-reads the verdict access and PR details through
    # manager.gh_runner: answer those calls here (no git, gh or network), and
    # hand every other call to the real runner.
    real = manager.gh_runner

    async def desk_gh(argv: list[str], env: Any, timeout: float) -> Any:
        from switchboard.core.github import CmdResult

        if crew_verdicts.CLASSES_REF in argv:
            return CmdResult(0, json.dumps({"classes": [
                {"key": "money-path", "people": ["saksijas"]}]}), "")  # fmt: skip
        if argv[1:3] == ["api", "user"]:
            return CmdResult(0, "saksijas\n", "")
        if argv[1:3] == ["pr", "view"] and argv[2:4] == ["view", "7"]:
            return CmdResult(0, json.dumps({
                "title": "Sizer: cap the LTV at 80%", "headRefOid": HEAD7,
                "additions": 12, "deletions": 3, "changedFiles": 2,
                "body": PR7_BODY, "url": PR7_URL, "author": {"login": "ana-dev"},
                "files": PR7_FILES}), "")  # fmt: skip
        return await real(argv, env, timeout)

    manager.gh_runner = desk_gh
    core = manager.core
    crew_platform_store.save_snapshot(core, core.now(), platform.doc(), None)
    crew_verdicts.save_access(core, {"money-path": ["saksijas"]}, "saksijas")
    with core.tx():
        core.set_kv_tx(
            crew_verdicts.PRS_KV,
            json.dumps(
                {
                    "7": {
                        "title": "Sizer: cap the LTV at 80%",
                        "head_sha": HEAD7,
                        "additions": 12,
                        "deletions": 3,
                        "changed_files": 2,
                        # ask cards: what the card shows of the PR
                        "body": PR7_BODY,
                        "url": PR7_URL,
                        "author": "ana-dev",
                        "files": PR7_FILES,
                    }
                }
            ),
        )
    return out


# end 088 T10


# 088 T18: the crew view's world (Loops, Fleet, Tick log, the loop detail)
VIEW_LOOPS = {  # policy key -> (role, ceiling, crew's record)
    "b1": ("builder", 300000, {"started_at": "2026-11-17T12:00:00Z"}),
    "b2": ("builder", 300000, {"started_at": "2026-11-17T13:00:00Z"}),
    "reviewer-1": ("reviewer", 200000, {
        "code": "parked: requests", "started_at": "2026-11-17T12:00:00Z",
        "stopped_at": "2026-11-17T14:30:00Z"}),
    "planner1": ("planner", 200000, {
        "code": "off", "started_at": "2026-11-17T09:00:00Z",
        "stopped_at": "2026-11-17T11:00:00Z"}),
    "qa1": ("qa", 200000, {
        "code": "error: rate limited 3 times", "started_at": "2026-11-17T09:00:00Z",
        "stopped_at": "2026-11-17T10:00:00Z"}),
    "qa2": ("qa", 200000, {
        "code": "off", "started_at": "2026-11-17T09:00:00Z",
        "stopped_at": "2026-11-17T11:30:00Z"}),
}  # fmt: skip
VIEW_FLEET = {
    "asOf": "2026-11-17T15:00:00Z",
    "people": [
        {"person": "Michael", "loops": [
            {"name": "michael-b2", "role": "builder", "state": "live",
             "since": "2026-11-17T08:00:00Z", "host": "RAPTOR", "work": "NEW-12",
             "last": "pull NEW-12", "lastAt": "2026-11-17T14:59:00Z"},
            {"name": "michael-planner", "role": "planner", "state": "stopped",
             "host": "RAPTOR", "last": "host: credential SLACK_USER_TOKEN"},
        ]},
        {"person": "Mustafa", "loops": [
            {"name": "mustafa-b1", "role": "builder", "state": "live",
             "host": "MAC", "work": "#3001", "last": "opened #3001",
             "lastAt": "2026-11-17T14:50:00Z"},
            {"name": "mustafa-reviewer-1", "role": "reviewer", "state": "parked",
             "host": "MAC", "last": "parked: requests"},
        ]},
    ],
    "lines": ["fleet (roster thread):"],
}  # fmt: skip
VIEW_TICKS = [
    "keep b1",
    "keep b2: rotate at 280k",
    "hold reviewer-1: parked (requests) until 16:00",
    "hold planner1: off (Mustafa)",
    "hold qa1: error: rate limited 3 times",
    "hold qa2: off (Mustafa)",
]


class ViewPlatform:
    """crew's `loops` and `status --fleet` answers for one refresh."""

    async def loops(self, person: str, loops: dict[str, str]) -> Any:
        from switchboard.core.crew_platform import LoopsDoc

        return LoopsDoc.model_validate({"host": "MAC", "loops": {
            k: {"name": f"{person.lower()}-{k}", "role": role, "ceiling": ceiling,
                "record": rec}
            for k, (role, ceiling, rec) in VIEW_LOOPS.items()}})  # fmt: skip

    async def fleet(self) -> Any:
        from switchboard.core.crew_platform import FleetDoc

        return FleetDoc.model_validate(VIEW_FLEET)


async def seed_crew_view(manager: Any) -> dict[str, Any]:
    """Six policy loops for "Mustafa": b1 running (a transcript, 123k of
    300k context), b2 idle near its ceiling, reviewer-1 parked, planner1 and
    qa2 stopped (`off`, each project starts one) and qa1 stopped by an
    error; crew's loops and fleet reads stored; the tick's lines. Rows only
    (no worktree, no launch)."""
    from switchboard.config import CrewLoopSpec
    from switchboard.core import crew_view, transcript
    from switchboard.jobs.crew_platform_jobs import TICK_SUBJECT

    core = manager.core
    cp = manager.config.settings.crew_platform
    cp.loops = {
        "builder": CrewLoopSpec(count=2, account="claude-a"),
        "reviewer": CrewLoopSpec(count=1),
        "planner": CrewLoopSpec(count=1),
        "qa": CrewLoopSpec(count=2),
    }
    fake = manager.runtimes["claude"]
    now = core.now()
    for name, status, tokens in (("b1", "running", 123456), ("b2", "idle", 262000)):
        task = core.create_task(f"crew loop mustafa-{name}", "app")
        rid = f"r_look_loop_{name}"
        with core.tx():
            core.conn.execute(
                "UPDATE tasks SET status = 'active' WHERE id = ?", (task.id,)
            )
            core.conn.execute(
                "INSERT INTO runs (id, task_id, runtime, role, account, branch,"
                " status, session_id, last_activity_at, created_at) VALUES"
                " (?, ?, 'claude', 'build', 'claude-a', ?, ?, ?, ?, ?)",
                (rid, task.id, f"crew/mustafa-{name}", status, f"sess-{rid}",
                 now, now),
            )  # fmt: skip
            core.conn.execute(
                "INSERT INTO crew_loops (id, name, role, task_id, run_id, account,"
                " status, context_tokens, started_at, prompt) VALUES"
                " (?, ?, 'builder', ?, ?, 'claude-a', 'busy', ?, ?, 'go')",
                (f"cl_look_{name}", f"mustafa-{name}", task.id, rid, tokens, now),
            )  # fmt: skip
        if status == "running":
            fake._live.add(rid)
        transcript.append(
            core, rid, "user", transcript.text_body("You are crew loop mustafa-"
            f"{name}. Follow .claude/skills/crew-builder/SKILL.md."), source="step",
        )  # fmt: skip
        transcript.append(
            core, rid, "assistant",
            transcript.text_body("Pulled NEW-12, building the retry budget."),
        )  # fmt: skip
    await crew_view.refresh(core, manager.config, ViewPlatform(), manager)
    for n, line in enumerate(VIEW_TICKS):
        core.record_event(
            *TICK_SUBJECT, "crew.tick", line=line, step=line.split()[0], tick=f"t{n}"
        )
    # 089: the newest tick also failed once (the Supervisor's "Tick failed")
    core.record_event(
        *TICK_SUBJECT, "crew.tick", line="error: cannot reach Linear", step="error",
        tick=f"t{len(VIEW_TICKS) - 1}",
    )  # fmt: skip
    start = {"phone": "mustafa-planner1", "desktop": "mustafa-qa2"}
    return {"loops": [f"mustafa-{k}" for k in VIEW_LOOPS], "start": start}


# end 088 T18


def make_app(port: int, state: Path) -> FastAPI:
    app = p2e_server.make_app(port, state)
    core = app.state.core
    control = APIRouter(prefix="/_test")
    # 053: the seeds leave many runs running, past max_concurrent_runs and
    # each account's max_runs, so a composed agent's idle run had no room and
    # the operator's message to it was held (look-workspace's composer).
    # Room for every turn, from start-up, whatever was seeded first; nothing
    # else starts (every account is cooling down, p2e_tasks.cool_all).
    room = app.state.manager.config
    room.settings.max_concurrent_runs = 1000
    for account in room.accounts:
        account.max_runs = 1000

    # Pair Task 17
    board_ids: dict[str, dict[str, str]] = {}
    telegram = FakeApi()
    channels: list[TelegramChannel] = []
    loops: list[asyncio.Task[None]] = []

    @control.post("/board_world")
    async def board_world() -> dict[str, dict[str, str]]:
        if not board_ids:
            board_ids.update(seed_board(core))
            # The Telegram fake, wired as app.py wires the real channel, but
            # only from here on (the other Look pages read "Telegram isn't set
            # up"): the gate's listener, the daemon's Presence, the stream's
            # blur and the send loop.
            channel = TelegramChannel(
                app.state.manager, telegram, chat_id=CHAT, base_url=BASE,
                min_interval=0.0, presence=attention_store.presence_of(core),
            )  # fmt: skip
            app.state.manager.listeners.append(channel.listener)
            app.state.streams.on_blur = lambda ids: [channel.flush_held(t) for t in ids]
            loops.append(asyncio.create_task(channel.send_loop()))
            channels.append(channel)
        return board_ids

    @control.post("/board_ask")
    async def ask(body: dict[str, Any]) -> dict[str, str]:
        qid = await board_ask(core, app.state.manager, body["task_id"])
        return {"question_id": qid}

    @control.get("/pushes")
    async def pushes(task_id: str) -> dict[str, Any]:
        channel = channels[0]
        sent = core.conn.execute(
            "SELECT COUNT(*) AS n FROM attention_items WHERE task_id = ?"
            " AND sent_at IS NOT NULL",
            (task_id,),
        ).fetchone()["n"]
        return {
            "held": task_id in channel._held,
            "sent": int(sent),
            "messages": len(telegram.sent),
            "focused": sorted(t for t in channel.presence._streams.values() if t),
        }

    # end Pair Task 17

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
    # workspace Task 5
    spaces: dict[str, dict[str, str]] = {}

    @control.post("/workspace_world")
    async def workspace_world() -> dict[str, dict[str, str]]:
        if not spaces:
            fake = app.state.manager.runtimes["claude"]
            spaces.update(seed_workspace(core, state, fake))
        return spaces

    @control.post("/workspace_flip")
    async def workspace_flip(body: dict[str, Any]) -> dict[str, str]:
        app.state.manager.runtimes["claude"]._live.discard(body["run_id"])
        return {"status": core.set_run_status(body["run_id"], "idle").status}

    # end workspace Task 5
    # workspace Task 6
    transcripts: dict[str, dict[str, str]] = {}

    @control.post("/workspace_transcript_world")
    async def workspace_transcript_world() -> dict[str, dict[str, str]]:
        if not transcripts:
            transcripts.update(seed_transcripts(core, state))
        return transcripts

    # 047 Task 8
    jam_rows: dict[str, dict[str, str]] = {}

    @control.post("/jam_world")
    async def jam_world() -> dict[str, dict[str, str]]:
        if not jam_rows:
            jam_rows.update(seed_jams(core))
        return jam_rows

    # end 047 Task 8
    # 051 Task 4
    chat_session_rows: dict[str, dict[str, str]] = {}

    @control.post("/chat_sessions_world")
    async def chat_sessions_world() -> dict[str, dict[str, str]]:
        if not chat_session_rows:
            chat_session_rows.update(seed_chat_sessions(core))
        return chat_session_rows

    # end 051 Task 4

    # 048 Task 6
    agent_rows: dict[str, dict[str, str]] = {}

    @control.post("/agents_world")
    async def agents_world() -> dict[str, dict[str, str]]:
        if not agent_rows:
            agent_rows.update(seed_agents(core))
        return agent_rows

    # end 048 Task 6
    # 050 Task 3
    situation_rows: dict[str, dict[str, str]] = {}

    @control.post("/situation_world")
    async def situation_world() -> dict[str, dict[str, str]]:
        if not situation_rows:
            situation_rows.update(seed_situation(core))
        return situation_rows

    # end 050 Task 3
    # 049 Task 12
    mcp_rows: dict[str, dict[str, str]] = {}

    @control.post("/mcp_install_world")
    async def mcp_install_world() -> dict[str, dict[str, str]]:
        if not mcp_rows:
            mcp_rows.update(seed_mcp_installs(app.state.manager.mcp_installer))
        return mcp_rows

    # end 049 Task 12
    # 052 Task 7: crew on with the fake crew (tests/fakes/fake_crew.py, its
    # CREW_HOME under the state dir), drained, with a two-PR captain queue;
    # `/_test/crew_off` turns it off again so later specs see Home as before.
    @control.post("/crew_world")
    async def crew_world() -> dict[str, str]:
        from switchboard.core.crew_link import CrewLink
        from tests.crew_fixtures import FakeCrew

        fake = FakeCrew(state / "crew")
        fake.set(
            drain={"by": "saksijas", "at": "2026-11-03T20:00:00+00:00",
                   "reason": "night"},
            stop_all=None,
            captain=[
                {"number": 45, "repo": "octo/app",
                 "reason": "migration: switchboard/src/switchboard/core/migrations.py"},
                {"number": 47, "repo": "octo/app", "reason": "stacked on crew/12"},
            ],
        )  # fmt: skip
        app.state.manager.crew = CrewLink(core, fake.settings)
        return {"bin": str(fake.bin)}

    @control.post("/crew_off")
    async def crew_off() -> dict[str, bool]:
        app.state.manager.crew = None
        return {"off": True}

    # end 052 Task 7
    # 054 Task 7: crew on (the fake crew, its own CREW_HOME) for Home's
    # Scorecard and Settings -> Advanced -> Knobs: one knob moved by crew (a
    # kept trial, 054 v1.2), one on trial, one pinned, the rest at their
    # defaults. `/_test/protocol_off` turns crew off
    # and puts the crew settings back, so later specs see Home as before.
    protocol_saved: dict[str, Any] = {}

    @control.post("/protocol_world")
    async def protocol_world() -> dict[str, str]:
        from switchboard.core import knobs
        from switchboard.core.crew_link import CrewLink
        from tests.crew_fixtures import FakeCrew

        fake = FakeCrew(state / "protocol-crew")
        manager = app.state.manager
        protocol_saved.setdefault("crew", manager.config.settings.crew)
        manager.config.settings.crew = fake.settings
        manager.crew = CrewLink(core, fake.settings)

        def trial(old: Any, new: Any, **over: Any) -> dict[str, Any]:
            return {"outcome": "running", "old_value": old, "new_value": new,
                    "signal": None, "started_at": "2026-11-03T23:00:00+00:00",
                    "trial_until": "2026-11-04T23:00:00+00:00", "ended_at": None,
                    "numbers": None, "reason": None, **over}  # fmt: skip

        kept = {"day": "2026-11-04", "trial": {"tokens_per_merged_pr": 700},
                "baseline": {"tokens_per_merged_pr": 1000}}  # fmt: skip
        trials = {
            "tasks.retry_limit": trial(3, 2, outcome="kept", numbers=kept,
                                       ended_at="2026-11-04T23:00:00+00:00"),
        }  # fmt: skip
        for key in knobs.KNOBS:
            v = knobs.config_value(manager.config.settings, key)
            got = 2 if key == "tasks.retry_limit" else v
            if key == "helpers.max_per_task" and isinstance(v, int) and v > 1:
                got, trials[key] = v - 1, trial(v, v - 1)
            at = "2026-11-03T22:40:00+00:00"
            core.set_kv(knobs.CACHE + key, json.dumps(
                {"value": got, "at": at, "trial": trials.get(key)}))  # fmt: skip
        core.set_kv(knobs.PIN + "pr_watch.judge_model", "1")
        return {"bin": str(fake.bin)}

    @control.post("/protocol_off")
    async def protocol_off() -> dict[str, bool]:
        manager = app.state.manager
        manager.crew = None
        if "crew" in protocol_saved:
            manager.config.settings.crew = protocol_saved.pop("crew")
        return {"off": True}

    # end 054 Task 7
    # 056 Task 7: `POST /_test/spend_world` seeds today's usage once, sets a
    # daily cap of $5 with its hold (Core's own: crew is off here) and the
    # frugal mode from Home; `POST /_test/spend_off` lifts all three, so the
    # specs after it see no hold and no cap.
    spend_seeded: dict[str, bool] = {}

    @control.post("/spend_world")
    async def spend_world() -> dict[str, bool]:
        from switchboard.core import spend, spend_watch

        if not spend_seeded:
            seed_spend(core)
            spend_seeded["done"] = True
        app.state.manager.config.settings.budget.daily_usd = 5.0
        used = spend.period_usd(core, "day", core.clock())
        core.set_kv(spend_watch.STATE_KEY, json.dumps({
            "kind": "daily", "period": spend_watch.period_of("daily", core.clock()),
            "used": round(used, 2), "cap": 5.0, "at": core.now(), "drained": False,
        }))  # fmt: skip
        spend.set_mode(core, "frugal", by="operator", via="web")
        return {"seeded": True}

    @control.post("/spend_off")
    async def spend_off() -> dict[str, bool]:
        from switchboard.core import spend, spend_watch

        app.state.manager.config.settings.budget.daily_usd = 0.0
        core.set_kv(spend_watch.STATE_KEY, None)
        spend.set_mode(core, None, by="operator", via="web")
        return {"off": True}

    # end 056 Task 7

    # 034 Task 7
    gate_rows: dict[str, dict[str, str]] = {}

    @control.post("/gate_world")
    async def gate_world() -> dict[str, dict[str, str]]:
        if not gate_rows:
            gate_rows.update(seed_gate(core))
        return gate_rows

    # end 034 Task 7

    @control.post("/workspace_say")
    async def workspace_say(body: dict[str, Any]) -> dict[str, int]:
        from switchboard.core import transcript

        made = transcript.text_body(str(body["text"]))
        return {"seq": transcript.append(core, body["run_id"], "assistant", made)}

    # end workspace Task 6
    # workspace Task 7
    controls: dict[str, dict[str, str]] = {}

    @control.post("/workspace_control_world")
    async def workspace_control_world() -> dict[str, dict[str, str]]:
        if not controls:
            controls.update(seed_control(app, state))
        return controls

    # end workspace Task 7
    # workspace Task 8
    panels: dict[str, dict[str, str]] = {}

    @control.post("/workspace_panel_world")
    async def workspace_panel_world() -> dict[str, dict[str, str]]:
        if not panels:
            panels.update(seed_panel(app, state))
        return panels

    # end workspace Task 8
    # Pair Task 25
    navs: dict[str, dict[str, str]] = {}

    @control.post("/nav_world")
    async def nav_world() -> dict[str, dict[str, str]]:
        if not navs:
            navs.update(seed_feed(app, "nav"))
        return navs

    # end Pair Task 25

    # Pair Task 26
    chat_ids: dict[str, dict[str, str]] = {}

    @control.post("/chat_world")
    async def chat_world() -> dict[str, dict[str, str]]:
        """Call before board_world: the chatter is recorded first."""
        if not chat_ids:
            chat_ids.update(seed_chat(core))
            await board_world()
        return chat_ids

    # end Pair Task 26
    # CLI Chat Task 2
    cli_ids: dict[str, Any] = {}

    @control.post("/cli_chat_world")
    async def cli_chat_world() -> dict[str, Any]:
        """After chat_world (called first), so its turns come last."""
        await chat_world()
        if not cli_ids:
            fake = app.state.manager.runtimes["claude"]
            cli_ids.update(seed_cli_chat(core, fake))
            cli_ids["rows"] = seed_cli_rows(core)  # CLI Chat Task 4
            cli_ids["ready"] = seed_cli_ready(core)  # CLI Chat Task 6
            cli_ids["ready_titles"] = {"long": CLI_READY_LONG, "short": CLI_READY_SHORT}
        return cli_ids

    # end CLI Chat Task 2
    # plan view
    plans: dict[str, dict[str, str]] = {}

    @control.post("/plan_world")
    async def plan_world() -> dict[str, dict[str, str]]:
        if not plans:
            settings = app.state.manager.config.settings
            plans.update(seed_plan(core, settings.db_path.parent))
        return plans

    # end plan view
    # 088 T10
    desk: dict[str, dict[str, str]] = {}

    @control.post("/crew_desk_world")
    async def crew_desk_world() -> dict[str, dict[str, str]]:
        if not desk:
            desk.update(seed_crew_desk(app.state.manager))
        return desk

    # end 088 T10
    # 088 T18
    view: dict[str, Any] = {}

    @control.post("/crew_view_world")
    async def crew_view_world() -> dict[str, Any]:
        if not desk:
            desk.update(seed_crew_desk(app.state.manager))
        if not view:
            view.update(await seed_crew_view(app.state.manager))
        return view

    # end 088 T18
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
