"""The real daemon for the chat attachments' browser checks
(web-ui/e2e/attachments.spec.ts).

`uv run python -m tests.e2e.attachments_server --port 8765`: the M2b world
(tests/e2e/m2b_server.py: the built dashboard, a fake agent runtime, the real
API and its Tailscale and same-origin checks, the orchestrator on with a
scripted brain) plus controls:

`POST /_test/attachments_world` -> `{mark}`: forgets the staged uploads and
remembers where this project's attachments start, so phone and desktop begin
the same.

`GET /_test/attachments_state` -> `{rows: [[name, kind, size, sent]],
on_disk: n}`: the attachments recorded since the mark, for the browser steps
to compare with what the page showed.

`POST /_test/finish_attachments {project, steps}` -> `{match, rendered}` for
tests/e2e/artifacts/attachments_browser.e2e.json
(SWITCHBOARD_UPDATE_ARTIFACTS=1 rewrites that project's entry, otherwise it
compares).
"""

import argparse
import json
import os
import tempfile
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import APIRouter, FastAPI

from switchboard.core import attachments
from tests.e2e import m2b_server

ARTIFACT = Path(__file__).parent / "artifacts" / "attachments_browser.e2e.json"


def make_app(port: int, state: Path) -> FastAPI:
    app = m2b_server.make_app(port, state)
    core = app.state.core
    root = app.state.engine.config.settings.attachments_dir
    control = APIRouter(prefix="/_test")
    mark = {"rowid": 0}

    @control.post("/attachments_world")
    async def attachments_world() -> dict[str, int]:
        staged = [
            r["id"]
            for r in core.conn.execute(
                "SELECT id FROM attachments WHERE message_id IS NULL"
            )
        ]
        for att_id in staged:
            core.delete_staged(att_id)
            attachments.discard(root, att_id)
        row = core.conn.execute("SELECT COALESCE(MAX(rowid), 0) FROM attachments")
        mark["rowid"] = int(row.fetchone()[0])
        return {"mark": mark["rowid"]}

    @control.get("/attachments_state")
    async def attachments_state() -> dict[str, Any]:
        rows = core.conn.execute(
            "SELECT name, kind, size, message_id FROM attachments WHERE rowid > ?"
            " ORDER BY rowid",
            (mark["rowid"],),
        ).fetchall()
        return {
            "rows": [
                [r["name"], r["kind"], r["size"], r["message_id"] is not None]
                for r in rows
            ],
            "on_disk": len(list(root.iterdir())) if root.exists() else 0,
        }

    @control.post("/finish_attachments")
    async def finish_attachments(body: dict[str, Any]) -> dict[str, Any]:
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
    state = Path(tempfile.mkdtemp(prefix="sb-attachments-"))  # left afterwards
    uvicorn.run(
        make_app(args.port, state),
        host="127.0.0.1",
        port=args.port,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
