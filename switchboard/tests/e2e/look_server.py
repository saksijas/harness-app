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
"""

import argparse
import json
import tempfile
from pathlib import Path

import uvicorn
from fastapi import APIRouter, FastAPI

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
