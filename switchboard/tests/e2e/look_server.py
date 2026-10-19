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

Pair Task 22: `POST /_test/issues_world` -> `{linked: task id}`: the Issues
page's sources (see `seed_issues`): GitHub o/app#12 (mine), #13 (a PR), #14
(a hostile title), #15 (already a task) and Linear ENG-1 (mine).
"""

import argparse
import json
import shutil
import tempfile
from pathlib import Path

import uvicorn
from fastapi import APIRouter, FastAPI

from switchboard.core.github import GitHubAuth, run_cmd
from switchboard.core.service import Core
from switchboard.github_issues.api import IssuesApi
from switchboard.linear.client import LinearClient
from tests.e2e import p2e_server
from tests.e2e.m2b_deliveries import AT
from tests.e2e.m4_harness import FAKE_GH
from tests.e2e.p2e_tasks import BRIEF, _Seed
from tests.fakes.fake_linear import ME, FakeLinear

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

    # Pair Task 22
    issues: dict[str, str] = {}

    @control.post("/issues_world")
    async def issues_world() -> dict[str, str]:
        if not issues:
            issues.update(seed_issues(app))
        return issues

    # end Pair Task 22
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
