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
"""

import argparse
import json
import tempfile
from pathlib import Path

import uvicorn
from fastapi import APIRouter, FastAPI

from switchboard.core import mcp_pins  # Pair Task 24
from switchboard.core.mcp_pins import ServerDef  # Pair Task 24
from switchboard.core.service import Core
from switchboard.doctor import CommandResult  # Pair Task 24
from switchboard.web import integrations_api  # Pair Task 24
from tests.e2e import p2e_server
from tests.e2e.m2b_deliveries import AT
from tests.e2e.p2e_tasks import BRIEF, _Seed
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
