"""The committed OpenAPI schema (web-ui/openapi.json) matches the code.

The dashboard's TypeScript client is generated from that file. If an API
change does not regenerate it, this test fails, so a backend change cannot
silently break the UI. Fix: `uv run switchboard openapi --out
web-ui/openapi.json`, then `cd web-ui && pnpm run gen:api` and `pnpm run check`.
"""

from switchboard.cli import main
from switchboard.openapi import SCHEMA_PATH, export_schema, render_schema


def test_committed_schema_is_current() -> None:
    assert SCHEMA_PATH.is_file(), f"missing {SCHEMA_PATH}"
    assert SCHEMA_PATH.read_text() == render_schema(), (
        "web-ui/openapi.json is stale: run `uv run switchboard openapi --out "
        "web-ui/openapi.json` and `cd web-ui && pnpm run gen:api`"
    )


def test_schema_covers_the_dashboard_api_but_not_pages() -> None:
    paths = export_schema()["paths"]
    assert "/api/overview" in paths and "/api/events/stream" in paths
    assert all(p.startswith("/api/") for p in paths), sorted(paths)
    # 086 T8: web push is built (off unless configured); exactly its routes
    assert sorted(p for p in paths if "push" in p) == [
        "/api/push/config",
        "/api/push/subscribe",
    ]


def test_cli_writes_the_schema(tmp_path, capsys) -> None:
    out = tmp_path / "openapi.json"
    assert main(["openapi", "--out", str(out)]) == 0
    assert out.read_text() == render_schema()
    assert main(["openapi"]) == 0
    assert capsys.readouterr().out == render_schema()


def test_me_does_not_ask_the_browser_for_the_tailscale_header() -> None:
    # Tailscale Serve adds Tailscale-User-Login; the browser never sends it, so
    # no route may declare it required (the generated client would demand it).
    for path, item in export_schema()["paths"].items():
        for method, op in item.items():
            for param in op.get("parameters", []):
                if param["name"].lower() == "tailscale-user-login":
                    assert not param.get("required"), (method, path)
