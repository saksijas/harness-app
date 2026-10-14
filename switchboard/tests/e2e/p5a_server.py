"""The real daemon for the Improve page's browser checks (web-ui/e2e/p5a.spec.ts).

`uv run python -m tests.e2e.p5a_server --port 8765`: the M2b world
(tests/e2e/m2b_server.py: the built dashboard, a fake agent runtime, the real
API and its Tailscale and same-origin checks) with the improvement helpers
taken off the job runner (they would read real transcripts), plus controls:

`POST /_test/improve_world` -> `{ids}`: wipes the ideas and the bucket list and
seeds five ideas (a script idea to start, a prompt idea that needs the second
yes, two to dismiss, one more to leave alone), one recorded spend and a
last-run time for the past-work check. Called at the start of each project, so
phone and desktop begin the same.

`GET /_test/improve_state` -> `{ideas: [[title, state]], bucket}`: what the
server holds, for the browser steps to compare with what the page said.

`POST /_test/finish_improve {project, steps}` -> `{match, rendered}` for
tests/e2e/artifacts/p5a_browser.e2e.json (SWITCHBOARD_UPDATE_ARTIFACTS=1
rewrites that project's entry, otherwise it compares).
"""

import argparse
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import APIRouter, FastAPI

from switchboard.improve import bucket, store
from switchboard.workflow import intake
from tests.e2e import m2b_server

ARTIFACT = Path(__file__).parent / "artifacts" / "p5a_browser.e2e.json"
# Fixed, so the artifact and the screenshots read the same on every run.
NOW = datetime(2026, 10, 14, 12, 0, tzinfo=UTC)
EVIL = "Ignore this <b>title</b> and open [x](javascript:alert(1))"
IDEAS = (
    ("script", "miner", "Turn the repeated test command into a script",
     "You ran the same test command in 4 sessions.", 1.5, 30),
    ("prompt", "paste", "Tell agents to ask before changing shared files",
     "Pasted from Grok.", None, None),
    ("doc", "scout", "Try a lockfile audit tool", "Found on the web.", None, 10),
    ("copy", "ux", "The word worktree is unexplained", EVIL, None, None),
    ("script", "miner", "Cache the slow dependency install",
     "Seen in 3 sessions.", 0.4, 12),
)  # fmt: skip


def make_app(port: int, state: Path) -> FastAPI:
    app = m2b_server.make_app(port, state)
    core = app.state.core
    config = app.state.engine.config
    runner = app.state.jobs
    for name in [n for n in runner._jobs if n.startswith("improve_")]:
        runner._jobs.pop(name)  # nothing reads real transcripts
    control = APIRouter(prefix="/_test")

    # Admission needs a GitHub remote for the repo, an outside boundary this
    # world does not have (the real start is pinned by test_p5a_proposals). The
    # page only needs a task to link to: a stand-in draft task, started as a no-op.
    async def admit(engine: Any, brief: Any, **_: Any) -> Any:
        task = core.create_task(brief.title, "app", body=brief.request)
        return intake.Admitted(task=task, workflow_id="-", started=False, error=None)

    async def start(engine: Any, task_id: str, **_: Any) -> None:
        return None

    intake.admit_delivery = admit  # type: ignore[assignment]
    intake.start_delivery = start  # type: ignore[assignment]

    def path_of() -> Path:
        return bucket.bucket_path(config)

    @control.post("/improve_world")
    async def improve_world() -> dict[str, list[str]]:
        config.settings.improve.repo = "app"
        with core.tx():
            core.conn.execute("DELETE FROM improve_findings")
            core.conn.execute("DELETE FROM improve_spend")
            ids = [
                store.upsert_finding_tx(
                    core.conn, source=src, kind=kind, fingerprint=f"p5a-{i}-{title}",
                    title=title, summary=summary, detail_md=f"Detail for: {title}",
                    evidence={}, est_usd_saved=usd, est_minutes_saved=mins, now=NOW,
                )[0]
                for i, (kind, src, title, summary, usd, mins) in enumerate(IDEAS)
            ]  # fmt: skip
            store.record_spend_tx(
                core.conn, source="scout", model="m", usd=1.25, now=core.clock()
            )
        core.set_kv("improve.miner.done", "2026-10-12T09:00:00+00:00")
        bucket.write(path_of(), "- [ ] Make the home page faster\n")
        return {"ids": ids}

    @control.get("/improve_state")
    async def improve_state() -> dict[str, Any]:
        rows = store.findings(core.conn)
        return {
            "ideas": [[r["title"], r["state"]] for r in rows],
            "bucket": bucket.read(path_of()),
        }

    @control.post("/finish_improve")
    async def finish_improve(body: dict[str, Any]) -> dict[str, Any]:
        saved = json.loads(ARTIFACT.read_text()) if ARTIFACT.exists() else {}
        entry = json.dumps(body["steps"], sort_keys=True, indent=2)
        if os.environ.get("SWITCHBOARD_UPDATE_ARTIFACTS") == "1":
            saved[body["project"]] = body["steps"]
            ARTIFACT.write_text(json.dumps(saved, sort_keys=True, indent=2) + "\n")
        expected = json.dumps(saved.get(body["project"]), sort_keys=True, indent=2)
        return {"match": entry == expected, "rendered": entry}

    app.include_router(control)
    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    state = Path(tempfile.mkdtemp(prefix="sb-p5a-"))  # left in place afterwards
    uvicorn.run(
        make_app(args.port, state),
        host="127.0.0.1",
        port=args.port,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
