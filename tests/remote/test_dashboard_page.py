"""INFRA-560: ``/dashboard`` is a thin shell over the JSON endpoints.

Served by the real ``build_console_dependencies`` wiring over a migrated,
disposable database (the retired ``/dashboard/mockup`` route no longer
exists under any wiring): the page must stay small,
carry no inlined snapshot island, carry its config block, and every
same-origin asset it references must be served.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import pytest_asyncio

from hermes_orchestrator.db import Database
from hermes_orchestrator.remote.api import create_operations_app
from hermes_orchestrator.remote.auth import RemoteCredentialService
from hermes_orchestrator.remote.serve import build_console_dependencies
from tests.remote.test_auth import FakeKeychain

PAGE_LIMIT_BYTES = 64 * 1024


@pytest_asyncio.fixture
async def client(tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    database = Database.open(tmp_path / "state.db")
    store = FakeKeychain()
    RemoteCredentialService(keychain=store).initialize()
    app = create_operations_app(
        build_console_dependencies(
            database=database,
            github_repos={"demo": "acme/hermes-dashboard-page"},
            secret_store=store,
            playbook_path=tmp_path / "playbooks.yaml",
        )
    )
    value = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 50123)),
        base_url="http://127.0.0.1:8787",
    )
    try:
        yield value
    finally:
        await value.aclose()
        database.close()


async def _page(client: httpx.AsyncClient) -> httpx.Response:
    response = await client.get("/dashboard")
    assert response.status_code == 200, response.text
    return response


@pytest.mark.asyncio
async def test_dashboard_is_a_thin_shell_under_the_size_limit(
    client: httpx.AsyncClient,
) -> None:
    response = await _page(client)
    assert len(response.content) < PAGE_LIMIT_BYTES
    assert 'id="dashboard-snapshot"' not in response.text
    assert "DESIGN MOCKUP" not in response.text
    assert "data-mockup" not in response.text


@pytest.mark.asyncio
async def test_dashboard_carries_its_config_block(client: httpx.AsyncClient) -> None:
    page = (await _page(client)).text
    match = re.search(
        r'<script type="application/json" id="dashboard-config">(.*?)</script>',
        page,
        re.S,
    )
    assert match is not None
    config = json.loads(match.group(1))
    # INFRA-560 slice D: one live mode (the mockup's "mode" key is gone),
    # and the production wiring always wires the jobs read.
    assert "mode" not in config
    assert config["editable"] is True
    assert config["jobs"] is True
    assert config["csrf"]
    for key in ("linear_sync", "projects_console", "profiles_console"):
        assert key in config


@pytest.mark.asyncio
async def test_dashboard_has_no_inline_script_bodies_or_style_attributes(
    client: httpx.AsyncClient,
) -> None:
    page = (await _page(client)).text
    for attributes, body in re.findall(r"<script([^>]*)>(.*?)</script>", page, re.S):
        if body.strip():
            assert 'type="application/json"' in attributes
    assert " style=" not in page
    assert "<style" not in page


@pytest.mark.asyncio
async def test_every_referenced_static_asset_is_served(
    client: httpx.AsyncClient,
) -> None:
    page = (await _page(client)).text
    assets = set(re.findall(r'(?:href|src)="(/static/[^"]+)"', page))
    assert {
        "/static/theme.css",
        "/static/theme.js",
        "/static/console.js",
        "/static/task_editor.js",
    } <= assets
    stylesheets = [asset for asset in assets if asset.endswith(".css")]
    for stylesheet in stylesheets:
        css = (await client.get(stylesheet)).text
        assets.update(re.findall(r"url\(['\"]?(/static/[^'\")]+)", css))
    for asset in sorted(assets):
        response = await client.get(asset)
        assert response.status_code == 200, asset
        assert response.content, asset
    # Only same-origin assets: no absolute URLs in the shell.
    assert not re.search(r'(?:href|src)="(?:https?:)?//', page)
