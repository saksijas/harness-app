"""The real daemon for the M4L browser flow (web-ui/e2e/m4l.spec.ts, Task 15).

`uv run python -m tests.e2e.m4l_server --port 8767` (Playwright starts it on
a free port): Task 10's `LinearWorld` (tests/e2e/m4l_harness.py) builds its
world in a throwaway dir - M4's world (the bare "GitHub" remote `octo/app`,
the fake `gh`, the accounts, repos.yaml with a validation command, the
injected clock) plus Linear: `linear_config_dir` with a key file, the repo
`app` mapped to the team ENG, and `FakeLinear` (users Mustafa, the key's
user, and Ana; teams ENG and OPS; the label `switchboard`) reached only
through the transport injected into `build()`. This module serves that app
with the built dashboard under uvicorn. The delivery engine, the Linear
intake, the outbox and the API are the real ones; nothing is seeded with SQL.

M4's `m4_server` defines its test controls inline in its `make_app`, so they
are copied here (agent plan/build/review/finish), not imported. The world is
`BrowserWorld`'s behaviour (synchronous `call` on the server's loop, the
dashboard dir) on a `LinearWorld`, with Linear's `build` keywords. The
daemon's Linear loop does not run (`linear_autopoll=False`): Linear acts
only when the browser flow says so, as the agents do.

Fakes sit only at the external boundaries: Linear (FakeLinear), the agent
runtimes (FakeRuntime, driven through /_test/agent/*), the orchestrator's
model (`ScriptedBrain`), gh, the GitHub remote, the validation sandbox
(DirectCheckRunner), Telegram.

Test controls (test server only, never in the product):
`GET /_test/health`;
`POST /_test/linear/issue {title, labelled_by, description}` -> `{identifier}`
(an issue in team ENG assigned to the operator, carrying the `switchboard`
label added by `labelled_by`: "me" or "ana");
`POST /_test/linear/poll` (one forced poll on the daemon's loop, then the
engine's kicked work) -> the poll status;
`POST /_test/linear/pump` (the outbox only, what a kick does) -> the ops;
`POST /_test/finish {steps}` -> `{match, rendered}`.

/_test/finish turns the browser's transcript plus the server's facts (M4's
harness snapshot, Linear's rows and ops, Linear as the fake has it - states,
comment first lines, attachments, the request names in order - and the
brief's source) into tests/e2e/artifacts/m4l_browser.e2e.json (Linear UUIDs
aliased `uuid<n>`, ids, SHAs and digests as M4 aliases them, the temp dir
<tmp>, keys sorted); with SWITCHBOARD_UPDATE_ARTIFACTS=1 it rewrites the
file, otherwise it compares.

Failure modes the flow exposes (web-ui/e2e/m4l.spec.ts, in order):
1. Settings not saying whom the key signs in as after Poll now, or the
   Linear card widening the phone;
2. the inbox item not appearing live after a poll (SSE `linear.*`
   invalidation), not naming who labelled it, or the issue's title (HTML on
   purpose) rendered as markup instead of text;
3. Start not admitting (no navigation to the task, a refusal), or the task
   page not naming the issue;
4. any Linear text rendered as HTML, or any page wider than the phone.

031 Task 14: Start admits a composed task; the plan gate, the build and the
PR of a Deliver task (and their Linear write-backs) went with Deliver, as did
the agent controls (`/_test/agent/*`). A composed task's own Linear flow is
tests/e2e/test_compose_intake.py's.
"""

import argparse
import json
import os
import tempfile
from pathlib import Path
from typing import Any

import pytest
import uvicorn
import yaml
from fastapi import APIRouter, FastAPI, HTTPException

from switchboard.app import build
from switchboard.config import load_config
from switchboard.linear import records as lrecords
from switchboard.orchestrator.tools import OrchestratorTools
from switchboard.workflow import records
from tests.e2e.browser_world import DIST, BrowserWorld  # 031 Task 14
from tests.e2e.legacy_wakes import LEGACY_WAKES  # 057
from tests.e2e.m4_harness import ScriptedBrain
from tests.e2e.m4l_harness import _UUID, KEY, LinearWorld

ARTIFACT_NAME = "m4l_browser"


class LinearBrowserWorld(LinearWorld):
    """`LinearWorld` served by uvicorn: `BrowserWorld`'s synchronous `call`
    (the controls run on the daemon's own loop) and its `make_app`, with
    Linear's transport and no Linear loop."""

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
            linear_transport=self.linear_fake.transport(key=KEY),
            linear_autopoll=False,
        )
        self.app, self.manager = app, manager
        self.core = manager.core
        self.engine = app.state.engine
        self.linear = app.state.linear
        return app


def make_app(state: Path) -> FastAPI:
    if not (DIST / "index.html").is_file():
        raise SystemExit(f"build the dashboard first (pnpm run build): {DIST}")
    w = LinearBrowserWorld(state, pytest.MonkeyPatch())
    # 057: legacy wakes; 031 Task 14: composed tasks
    w.edit_settings(compose={"enabled": True, **LEGACY_WAKES})
    app = w.make_app()
    control = APIRouter(prefix="/_test")

    def wf_id() -> str:
        row = w.core.conn.execute(
            "SELECT id FROM workflows ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        if row is None:
            raise HTTPException(409, "no delivery yet")
        w.wf_id = row["id"]
        return row["id"]

    def ops() -> list[list[Any]]:
        return [[o[1], o[2], o[3]] for o in w.linear_ops()]

    @control.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    # --- Linear -----------------------------------------------------------

    @control.post("/linear/issue")
    async def linear_issue(body: dict[str, Any]) -> dict[str, Any]:
        issue = w.issue(
            body["title"],
            labelled_by=body.get("labelled_by", "me"),
            description=body.get("description", ""),
        )
        return {"identifier": issue.identifier}

    @control.post("/linear/poll")
    async def linear_poll() -> dict[str, Any]:
        st = await w.linear.poll_once(force=True)
        await w.engine.settle()
        return {
            "signed_in": st.signed_in,
            "last_error": st.last_error,
            "rows": [[r[0], r[1]] for r in w.linear_rows()],
        }

    @control.post("/linear/pump")
    async def linear_pump() -> dict[str, Any]:
        await w.linear.pump_now()
        await w.engine.settle()
        return {"ops": ops()}

    # --- the artifact -------------------------------------------------------

    @control.post("/finish")
    async def finish(body: dict[str, Any]) -> dict[str, Any]:
        await w.engine.settle()
        wf = wf_id()
        task = w.core.get_task(records.get_workflow(w.core, wf).task_id)
        src = records.task_source(w.core, task.id)
        row = lrecords.issue_for_task(w.core, task.id)
        facts = {
            "task": [task.id, task.title, task.status],
            "brief": [src.brief["source"], src.brief["external_label"]],
            "linear_row": None if row is None else [row.identifier, row.intake],
            "brain_calls": [[c["tool"], c["is_error"]] for c in w.brain_calls],
            **w.snapshot(),
            "linear": w.linear_snapshot(),
            "remote_branch": w.remote_sha(f"sb/{task.id}"),
        }
        # Aliases in a fixed order: Linear UUIDs, then the server's ids,
        # SHAs and digests, then each browser step's; short prefixes as the
        # dashboard shows them.
        for m in _UUID.finditer(json.dumps(facts, default=str)):
            w.aliases._name(m[0], "uuid")
        w.aliases.scan(facts)
        for real, name in list(w.aliases.seen.items()):
            if name.startswith("sha"):
                w.transcript.alias(real[:7], f"{name}:7")
            elif name.startswith("dig"):
                w.transcript.alias(real.removeprefix("sha256:")[:12], f"{name}:12")
        for step in body["steps"]:
            for m in _UUID.finditer(json.dumps(step, default=str)):
                w.aliases._name(m[0], "uuid")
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
    parser.add_argument("--port", type=int, default=8767)
    args = parser.parse_args()
    # A fresh world per run, left in place afterwards (nothing is deleted).
    state = Path(tempfile.mkdtemp(prefix="sb-m4l-"))
    app = make_app(state)
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
