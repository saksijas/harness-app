"""The API's OpenAPI schema, exported without running a server.

The dashboard's TypeScript types are generated from the committed
web-ui/openapi.json (`pnpm run gen:api`); tests/test_openapi.py fails when
that file no longer matches the code, so an API change cannot silently break
the dashboard.
"""

import json
import tempfile
from pathlib import Path
from typing import Any

from switchboard.config import Config, Settings

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "web-ui" / "openapi.json"


def export_schema() -> dict[str, Any]:
    """Build the app on a throwaway config (no server, no lifespan)."""
    from switchboard.app import build

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        config = Config(
            settings=Settings(
                db_path=root / "schema.db",
                worktree_root=root / "worktrees",
                tailscale_login="schema@example.com",
                dashboard_dir=root / "no-dashboard",
            ),
            accounts=[],
            repos=[],
        )
        app, manager = build(config, runtimes={}, environ={})
        try:
            return app.openapi()
        finally:
            manager.core.conn.close()


def render_schema() -> str:
    return json.dumps(export_schema(), indent=2, sort_keys=True) + "\n"
