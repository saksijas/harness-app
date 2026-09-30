"""INFRA-615: the dashboard projection (and so the sidebar) drops an
archived project and brings it back on restore; the archive JSON route
keeps the existing auth + CSRF gate and refuses live work with zero
writes."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.remote.test_project_api import csrf_token, post_json
from tests.remote.test_project_console import Harness

KEY = "fixture-configured"
NOW = "2026-09-29T00:00:00+00:00"


@pytest.fixture
def harness(tmp_path: Path):
    value = Harness(tmp_path)
    try:
        yield value
    finally:
        value.database.close()


def _counts(harness: Harness) -> tuple[int, ...]:
    return tuple(
        harness.count(table)
        for table in (
            "project_registrations",
            "project_operations",
            "events",
            "project_pauses",
        )
    )


async def _snapshot_keys(client) -> set[str]:
    response = await client.get("/dashboard/snapshot.json")
    assert response.status_code == 200, response.text
    return {project["project_key"] for project in response.json()["projects"]}


async def _archive(client, harness: Harness, token: str):
    preview = harness.registry.archive_preview(KEY)
    return await post_json(
        client,
        f"/dashboard/api/projects/{KEY}/archive",
        {
            "expected_revision": preview.revision,
            "preview_digest": preview.digest,
            "idempotency_key": "archive-key-0000000615",
        },
        token,
    )


@pytest.mark.asyncio
async def test_archive_drops_the_project_from_the_snapshot_and_restore_returns_it(
    harness: Harness,
) -> None:
    async with harness.client() as client:
        assert KEY in await _snapshot_keys(client)
        token = await csrf_token(client)

        archived = await _archive(client, harness, token)
        assert archived.status_code == 200, archived.text
        assert KEY not in await _snapshot_keys(client)
        # The Projects page still lists it, so it can be restored.
        projects = await client.get("/dashboard/api/projects")
        assert projects.status_code == 200, projects.text
        [listed] = [item for item in projects.json()["projects"] if item["key"] == KEY]
        assert listed["state"] == "archived"

        restored = await post_json(
            client,
            f"/dashboard/api/projects/{KEY}/restore",
            {
                "expected_revision": archived.json()["revision"],
                "idempotency_key": "restore-key-000000615",
            },
            token,
        )
        assert restored.status_code == 200, restored.text
        assert KEY in await _snapshot_keys(client)


@pytest.mark.asyncio
async def test_archive_preview_names_active_work_and_archive_refuses_it(
    harness: Harness,
) -> None:
    with harness.database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, profile_alias, "
            "session_id, created_at, updated_at, lane_role) VALUES ('cell-9', ?, "
            "'active', 'p', 's-9', ?, ?, 'development')",
            (KEY, NOW, NOW),
        )
        # The seat is working: it holds a claim (an idle seat never blocks).
        connection.execute(
            "INSERT INTO work_claims(claim_id, project_key, issue_id, cell_id, "
            "role, state, opened_at, updated_at) VALUES ('claim-9', ?, "
            "'DEMO-9', 'cell-9', 'development', 'active', ?, ?)",
            (KEY, NOW, NOW),
        )
    async with harness.client() as client:
        preview = await client.get(f"/dashboard/api/projects/{KEY}/archive-preview")
        assert preview.status_code == 200, preview.text
        body = preview.json()
        assert [item["identity"] for item in body["active_work"]] == ["claim-9"]
        assert [cell["cell_id"] for cell in body["live_cells"]] == ["cell-9"]
        assert body["open_pull_requests"] == []
        assert f"project archive {KEY}" in body["next_command"]

        token = await csrf_token(client)
        before = _counts(harness)
        refused = await _archive(client, harness, token)
        assert refused.status_code == 409
        assert refused.json()["code"] == "active_work"
        assert _counts(harness) == before
        assert KEY in await _snapshot_keys(client)


@pytest.mark.asyncio
async def test_archive_without_auth_or_csrf_is_refused_with_zero_writes(
    harness: Harness,
) -> None:
    before = _counts(harness)
    # A remote client with no session: unauthenticated.
    async with harness.client(
        client=("100.64.0.9", 40001), base_url="http://console.tailnet.example"
    ) as client:
        response = await client.post(
            f"/dashboard/api/projects/{KEY}/archive",
            json={
                "expected_revision": 0,
                "preview_digest": "x",
                "idempotency_key": "archive-key-0000000616",
            },
        )
        assert response.status_code in (401, 403), response.text
    # A local client without the CSRF token.
    async with harness.client() as client:
        response = await client.post(
            f"/dashboard/api/projects/{KEY}/archive",
            json={
                "expected_revision": 0,
                "preview_digest": "x",
                "idempotency_key": "archive-key-0000000617",
            },
        )
        assert response.status_code == 403
        assert response.json()["code"] == "csrf_rejected"
    assert _counts(harness) == before
    assert harness.registry.registration(KEY) is None
