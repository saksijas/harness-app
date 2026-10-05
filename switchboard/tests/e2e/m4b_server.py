"""The real daemon for the M4b browser flow (web-ui/e2e/m4b.spec.ts, Task 20).

`uv run python -m tests.e2e.m4b_server --port 8768` (Playwright starts it on
a free port): Task 15's `StackWorld` (tests/e2e/m4b_harness.py) builds its
world in a throwaway dir - M4's world (the bare "GitHub" remote `octo/app`
behind Switchboard's own remote gitconfig, the fake `gh` on PATH in
read-only mode, the accounts, the injected clock) plus the three-PR stack
#11 <- #12 <- #13 on the bare remote with `refs/pull/<n>/head`. #12's title
carries HTML on purpose. This module serves that app with the built
dashboard under uvicorn. The stack-review engine (intake, snapshot, kind,
freshness), the HTTP API and the dashboard are the real ones; nothing is
seeded with SQL. Requests come from the browser only (`POST
/api/stack-reviews`, `/check`, `/rerun`).

The world is `BrowserWorld`'s behaviour (synchronous `call` on the server's
loop, the dashboard dir, `build()` without a TestClient) on a `StackWorld`.

Fakes sit only at the external boundaries: the reviewer runtimes
(FakeRuntime, driven through /_test/agent/*), the orchestrator's model
(`ScriptedBrain`, unused here), gh (read-only: any write is recorded in
`forbidden`), the GitHub remote, Telegram.

Test controls (test server only, never in the product):
`GET /_test/health`;
`POST /_test/agent/verdict {summary?, packets?}` - the open review step's
reviewer writes `verdict.json` (`StackAgents.stack_verdict`); each item of
`packets` is a set of overrides of the harness's `lock_packet()` (a valid
`Important` packet on #12's `core/lock.py`, placeholders resolved) ->
`{kind, pr}` of the step;
`POST /_test/agent/finish` - that run's turn ends; the engine's kicked work
is settled -> `{workflow, open}`;
`POST /_test/push {number}` - a new commit on PR `number`'s branch, pushed,
its pull ref moved (GitHub has it) -> `{head}`;
`POST /_test/restack {number}` - PR `number`'s branch rebased onto its base
branch's new tip and force-pushed, its pull ref moved (what the author does
after changing a PR below it) -> `{head}`;
`GET /_test/gh` -> `{pr_view, forbidden}` (how many `gh pr view` calls so
far, and the refused writes);
`POST /_test/clock {seconds}` - the injected wall clock moves on;
`POST /_test/finish {steps}` -> `{match, rendered}`.

/_test/finish turns the browser's transcript plus the server's facts
(`StackWorld.stack_facts`: every snapshot with its freshness, changes,
digest, PR rows, findings and verdicts; the steps and checkouts of the
current workflow; gh call shapes; forbidden gh calls; whether the remote
holds only the refs the test wrote) into
tests/e2e/artifacts/m4b_browser.e2e.json (ids, SHAs and digests aliased in
order of first appearance, 7-character SHA prefixes and 12-character digest
prefixes too, the temp dir <tmp>, keys sorted); with
SWITCHBOARD_UPDATE_ARTIFACTS=1 it rewrites the file, otherwise it compares.

Failure modes the flow exposes (web-ui/e2e/m4b.spec.ts, in order):
1. the order suggestion not reachable on a phone (the wrong_order refusal
   without its "Use #11, #12, #13" button, or the button sending instead of
   only rewriting the links);
2. Review not admitting (no navigation to the review page, PR #11 not
   "reviewing");
3. the page not updating live as each reviewer finishes; a finding's text
   or a PR title (HTML on purpose) becoming elements; a page wider than the
   phone;
4. the export sheet not starting with the stack's heading, or Copy failing;
5. Check now hammering GitHub (more than one `gh pr view` per PR, or a
   second check inside 10 s), a moved head not reported as "stale: #12
   changed", or the export sheet missing the stale block;
6. Rerun not superseding: a rerun on a stack that is not restacked must be
   refused with its reason and fix (and write nothing); after the restack,
   snapshot 2 must run and History must list snapshot 1 as stale;
7. any write to GitHub (a forbidden gh call, a ref Switchboard moved).
"""

import argparse
import asyncio
import json
import os
import tempfile
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import uvicorn
import yaml
from fastapi import APIRouter, FastAPI, HTTPException

from switchboard.app import build
from switchboard.config import load_config
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.workflow import records
from tests.e2e.m4_harness import ScriptedBrain
from tests.e2e.m4_server import DIST, BrowserWorld
from tests.e2e.m4b_harness import (
    DEFAULT_STACK,
    StackAgents,
    StackWorld,
    lock_packet,
)

ARTIFACT_NAME = "m4b_browser"
REVIEW_KINDS = ("review_pr", "review_combined")

# #12's title carries HTML on purpose: it must stay text on every page.
HOSTILE_TITLE = (
    "Add the queue lock <img src=x onerror=\"window.sbPwned='title'\">"
    " <script>window.sbPwned='title'</script>"
)
BROWSER_STACK = tuple(
    {**s, "title": HOSTILE_TITLE} if s["number"] == 12 else s for s in DEFAULT_STACK
)
# What the operator's teammate pushes to #12 after the review.
PUSHED_LOCK = '''import threading


def new_lock() -> threading.Lock:
    """One lock per queue."""
    return threading.Lock()
'''


class StackBrowserWorld(StackWorld):
    """`StackWorld` served by uvicorn: `BrowserWorld`'s synchronous `call`
    (the controls run on the daemon's own loop) and its `make_app`."""

    call = BrowserWorld.call

    def make_app(self) -> FastAPI:
        settings_path = self.cfg / "switchboard.yaml"
        settings = yaml.safe_load(settings_path.read_text())
        settings["dashboard_dir"] = str(DIST)
        settings_path.write_text(yaml.safe_dump(settings))
        self.config = load_config(self.cfg)
        self.runtimes = self._runtimes(self.config)

        def brain_factory(tools: OrchestratorTools) -> ScriptedBrain:
            self.brain = ScriptedBrain(tools, self)
            return self.brain

        app, manager = build(
            self.config,
            self.runtimes,
            telegram_api=self.telegram,
            brain_factory=brain_factory,
            environ={},
            telegram_min_interval=0.0,
            check_runner=self.check_runner,
            monotonic=self.tick,
        )
        self.app, self.manager = app, manager
        self.core = manager.core
        self.engine = app.state.engine
        return app


def make_app(state: Path) -> FastAPI:
    if not (DIST / "index.html").is_file():
        raise SystemExit(f"build the dashboard first (npm run build): {DIST}")
    w = StackBrowserWorld(state, pytest.MonkeyPatch(), stack=BROWSER_STACK)
    app = w.make_app()
    agents = StackAgents(w)
    control = APIRouter(prefix="/_test")

    def adopt() -> str:
        """The newest stack review and its newest workflow become the
        world's current ones (the browser made them)."""
        row = w.core.conn.execute(
            "SELECT id FROM stack_reviews ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        if row is None:
            raise HTTPException(409, "no stack review yet")
        w.current_review = row["id"]
        wf = w.core.conn.execute(
            "SELECT id FROM workflows ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        w.wf_id = wf["id"]
        return wf["id"]

    async def open_review_step() -> tuple[Any, Any]:
        """The review's open reviewer step and its run; waits for the
        engine to start it (up to 60 s)."""
        for _ in range(3000):
            step = records.open_step(w.core, adopt())
            if step and step.kind in REVIEW_KINDS and step.state == "running":
                run = records.run_for_step(w.core, step.id)
                if run is not None:
                    return step, run
            await asyncio.sleep(0.02)
        raise HTTPException(409, "no open review step")

    def open_state() -> dict[str, Any]:
        wf = adopt()
        step = records.open_step(w.core, wf)
        return {
            "workflow": records.get_workflow(w.core, wf).status,
            "open": None
            if step is None
            else [step.kind, (step.input or {}).get("pr_number"), step.state],
        }

    def restack(number: int) -> str:
        r = w.remote
        spec = r.specs[number]
        r._src("checkout", "-q", spec["branch"])
        r._src("rebase", "-q", spec["base"])
        sha = r._src("rev-parse", "HEAD")
        r._push(f"+refs/heads/{spec['branch']}:refs/heads/{spec['branch']}")
        r._set_pull(number, sha)
        r._settled()
        return sha

    async def telegram_posted() -> list[str]:
        """Every recorded Telegram message posted; their first lines."""
        for _ in range(3000):
            rows = w.core.conn.execute(
                "SELECT external_id FROM messages WHERE direction ="
                " 'core_to_user' AND channel = 'telegram'"
            ).fetchall()
            if all(r[0] is not None for r in rows) and len(w.telegram.sent) == len(
                rows
            ):
                return w.telegram_texts()
            await asyncio.sleep(0.02)
        raise HTTPException(409, "Telegram messages not posted")

    @control.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @control.post("/agent/verdict")
    async def verdict(body: dict[str, Any]) -> dict[str, Any]:
        step, run = await open_review_step()
        agents.stack_verdict(
            run,
            packets=[lock_packet(**over) for over in body.get("packets", [])],
            summary=body.get("summary", "Reviewed."),
        )
        return {"kind": step.kind, "pr": (step.input or {}).get("pr_number")}

    @control.post("/agent/finish")
    async def finish_turn() -> dict[str, Any]:
        _, run = await open_review_step()
        await w.manager.turn_finished(run.id, "done")
        await w.engine.settle()
        return open_state()

    @control.post("/push")
    async def push(body: dict[str, Any]) -> dict[str, Any]:
        n = int(body["number"])
        head = w.remote.push_to(n, {"core/lock.py": PUSHED_LOCK}, "b: lock per queue")
        return {"head": head}

    @control.post("/restack")
    async def restack_(body: dict[str, Any]) -> dict[str, Any]:
        return {"head": restack(int(body["number"]))}

    @control.get("/gh")
    async def gh() -> dict[str, Any]:
        calls = w.gh_state().get("calls", [])
        return {
            "pr_view": sum(1 for c in calls if c[:2] == ["pr", "view"]),
            "forbidden": w.forbidden_gh_calls(),
        }

    @control.post("/clock")
    async def clock(body: dict[str, Any]) -> dict[str, Any]:
        w.clock.advance(timedelta(seconds=float(body["seconds"])))
        return {"now": w.clock().isoformat()}

    @control.post("/finish")
    async def finish(body: dict[str, Any]) -> dict[str, Any]:
        await w.engine.settle()
        adopt()
        texts = await telegram_posted()
        facts = {**w.stack_facts(), "telegram": texts}
        # Aliases in a fixed order: the server's facts first, then each
        # browser step; short prefixes as the dashboard and export show them.
        w.aliases.scan(facts)
        for real, name in list(w.aliases.seen.items()):
            if name.startswith("sha"):
                w.transcript.alias(real[:7], f"{name}:7")
            elif name.startswith("dig"):
                w.transcript.alias(real.removeprefix("sha256:")[:12], f"{name}:12")
        for step in body["steps"]:
            w.aliases.scan(step)
            w.transcript.add(step.pop("step"), **step)
        w.transcript.add("server facts", **facts)
        rendered = json.dumps(w.transcript.steps, sort_keys=True, indent=2) + "\n"
        artifact = Path(__file__).parent / "artifacts" / f"{ARTIFACT_NAME}.e2e.json"
        if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
            artifact.write_text(rendered)
        expected = artifact.read_text() if artifact.exists() else ""
        return {"match": rendered == expected, "rendered": rendered}

    app.include_router(control)
    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8768)
    args = parser.parse_args()
    # A fresh world per run, left in place afterwards (nothing is deleted).
    state = Path(tempfile.mkdtemp(prefix="sb-m4b-"))
    app = make_app(state)
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
