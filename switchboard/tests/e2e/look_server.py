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

Pair Task 23: `POST /_test/worktrees_world` -> `{phone|desktop: {live, idle,
leftover, clean}}`: per browser project, four tasks with real git worktrees
of the world's repo: one with a running run (no Clean up), one resting and
dirty, one cancelled whose worktree is still on disk (a leftover) and one
resting that the spec cleans up.
"""

import argparse
import json
import subprocess
import tempfile
from pathlib import Path

import uvicorn
from fastapi import APIRouter, FastAPI

from switchboard.config import RepoConfig
from switchboard.core import worktrees
from switchboard.core.service import Core
from tests.e2e import p2e_server
from tests.e2e.m2b_deliveries import AT
from tests.e2e.p2e_tasks import BRIEF, _Seed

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


# Pair Task 23
def seed_worktrees(core: Core, state: Path) -> dict[str, dict[str, str]]:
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
        with core.tx():
            core.conn.execute(
                "INSERT INTO runs (id, task_id, runtime, role, account, worktree,"
                " branch, status, last_activity_at, created_at)"
                " VALUES (?, ?, 'claude', 'build', 'claude-a', NULL, ?, 'running',"
                " ?, ?)",
                (f"r_look_wt_{who}", ids["live"], f"sb/{ids['live']}", AT, AT),
            )
        (Path(core.get_task(ids["idle"]).worktree or "") / tracked).write_text(
            "dirty\n"
        )
        out[who] = ids
    return out


# end Pair Task 23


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

    # Pair Task 23
    trees: dict[str, dict[str, str]] = {}

    @control.post("/worktrees_world")
    async def worktrees_world() -> dict[str, dict[str, str]]:
        if not trees:
            trees.update(seed_worktrees(core, state))
        return trees

    # end Pair Task 23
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
