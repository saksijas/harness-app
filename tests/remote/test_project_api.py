"""INFRA-560 slice B: the ``/dashboard/api/projects...`` JSON twins of the
``/console/projects`` HTML forms, at their real HTTP entry point.

Same production wiring as ``test_project_console.py`` (real
``build_console_dependencies`` over a real migrated database; only the
macOS-Keychain store and the worker-start effect are substituted) -- these
routes call the exact same ``ProjectRegistry`` methods the HTML forms call,
so a request's outcome (durable writes, refusal, zero writes) is proven the
same way: count rows before and after, and read the registry directly.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest

from hermes_orchestrator.config import load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.remote.api import create_operations_app
from hermes_orchestrator.remote.auth import (
    REMOTE_SERVICE,
    SESSION_COOKIE_NAME,
    TOKEN_ACCOUNT,
)
from hermes_orchestrator.remote.serve import build_console_dependencies
from tests.remote.test_auth import FakeKeychain
from tests.remote.test_project_console import USER_AGENT as HARNESS_USER_AGENT
from tests.remote.test_project_console import Harness
from tests.test_project_registry import make_repo, write_live_config

ORIGIN = "http://127.0.0.1:8787"
LOCAL_CLIENT = ("127.0.0.1", 51234)
USER_AGENT = "infra-560-b-tests/1.0"


@pytest.fixture
def harness(tmp_path: Path):
    value = Harness(tmp_path)
    try:
        yield value
    finally:
        value.database.close()


async def csrf_token(client: httpx.AsyncClient) -> str:
    response = await client.get("/dashboard/api/csrf")
    assert response.status_code == 200, response.text
    return str(response.json()["csrf"])


async def post_json(
    client: httpx.AsyncClient, path: str, body: dict, token: str
) -> httpx.Response:
    return await client.post(path, json=body, headers={"x-csrf-token": token})


def register_body(**overrides) -> dict:
    body = {
        "project_key": "fixture-demo",
        "repo_path": overrides.pop("repo_path", ""),
        "integration_branch": "main",
        "idempotency_key": "register-key-0000000001",
    }
    body.update(overrides)
    return body


@pytest.mark.asyncio
async def test_register_success_returns_operation_revision_and_project(
    harness: Harness,
) -> None:
    async with harness.client() as client:
        token = await csrf_token(client)
        response = await post_json(
            client,
            "/dashboard/api/projects",
            register_body(repo_path=str(harness.repo)),
            token,
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["revision"] == 1
        assert body["observed"] is True
        assert body["project"]["project_key"] == "fixture-demo"
        assert body["project"]["state"] == "active"
        assert body["project"]["source"] == "dashboard"
        op_id = body["operation_id"]
    assert harness.count("project_registrations") == 1
    assert harness.count("project_operations") == 1
    stored = harness.registry.operation(op_id)
    assert stored is not None and stored.state == "observed"


@pytest.mark.asyncio
async def test_register_response_reads_back_the_normalized_project_key(
    harness: Harness,
) -> None:
    async with harness.client() as client:
        token = await csrf_token(client)
        response = await post_json(
            client,
            "/dashboard/api/projects",
            register_body(repo_path=str(harness.repo), project_key=" fixture-demo "),
            token,
        )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["revision"] == 1
    assert body["project"]["project_key"] == "fixture-demo"


@pytest.mark.asyncio
async def test_duplicate_register_is_refused_with_zero_writes(
    harness: Harness,
) -> None:
    async with harness.client() as client:
        token = await csrf_token(client)
        body = register_body(repo_path=str(harness.repo))
        first = await post_json(client, "/dashboard/api/projects", body, token)
        assert first.status_code == 200, first.text

        before = (
            harness.count("project_registrations"),
            harness.count("project_operations"),
            harness.count("events"),
        )
        second = await post_json(
            client,
            "/dashboard/api/projects",
            register_body(
                repo_path=str(harness.repo),
                idempotency_key="register-key-0000000002",
            ),
            token,
        )
        assert second.status_code == 409
        payload = second.json()
        assert payload["code"] == "duplicate_project"
        assert payload["message"]
        after = (
            harness.count("project_registrations"),
            harness.count("project_operations"),
            harness.count("events"),
        )
        assert after == before


@pytest.mark.asyncio
async def test_replay_of_the_same_idempotency_key_returns_the_same_operation(
    harness: Harness,
) -> None:
    async with harness.client() as client:
        token = await csrf_token(client)
        body = register_body(repo_path=str(harness.repo))
        first = await post_json(client, "/dashboard/api/projects", body, token)
        assert first.status_code == 200, first.text
        first_body = first.json()

        before_ops = harness.count("project_operations")
        second = await post_json(client, "/dashboard/api/projects", body, token)
        assert second.status_code == 200, second.text
        assert second.json() == first_body
        assert harness.count("project_operations") == before_ops

        # ``_op_response``'s documented meaning: ``operation_id``/``observed``
        # are the operation's own, ``revision``/``project`` are the
        # project's CURRENT registration. After a later archive, a replay
        # of the register answers the SAME operation with the LATER state.
        preview = harness.registry.archive_preview("fixture-demo")
        archived = await post_json(
            client,
            "/dashboard/api/projects/fixture-demo/archive",
            {
                "expected_revision": preview.revision,
                "preview_digest": preview.digest,
                "idempotency_key": "archive-key-0000000009",
            },
            token,
        )
        assert archived.status_code == 200, archived.text
        replayed = await post_json(client, "/dashboard/api/projects", body, token)
        assert replayed.status_code == 200, replayed.text
        replayed_body = replayed.json()
        assert replayed_body["operation_id"] == first_body["operation_id"]
        assert replayed_body["observed"] is True
        assert replayed_body["revision"] == archived.json()["revision"]
        assert replayed_body["revision"] == first_body["revision"] + 1
        assert replayed_body["project"]["state"] == "archived"


@pytest.mark.asyncio
async def test_stale_expected_revision_on_archive_is_refused_with_zero_writes(
    harness: Harness,
) -> None:
    preview = harness.registry.archive_preview("fixture-configured")
    async with harness.client() as client:
        token = await csrf_token(client)
        before = (
            harness.count("project_registrations"),
            harness.count("project_operations"),
            harness.count("events"),
        )
        response = await post_json(
            client,
            "/dashboard/api/projects/fixture-configured/archive",
            {
                "expected_revision": preview.revision + 5,
                "preview_digest": preview.digest,
                "idempotency_key": "archive-key-0000000001",
            },
            token,
        )
        assert response.status_code == 409
        payload = response.json()
        assert payload["code"] == "stale_revision"
        after = (
            harness.count("project_registrations"),
            harness.count("project_operations"),
            harness.count("events"),
        )
        assert after == before


@pytest.mark.asyncio
async def test_start_with_no_starter_wired_reports_start_unavailable(
    tmp_path: Path,
) -> None:
    """INFRA-353's ``_UnavailableStarter``: without a worker-start effect
    wired in, a start is committed (accepted) but its effect always reports
    ``start_unavailable`` -- never a simulated success."""

    configured_repo = make_repo(tmp_path / "repo")
    keychain = FakeKeychain()
    keychain.create(REMOTE_SERVICE, "session-signing", "signing-for-tests")
    keychain.create(REMOTE_SERVICE, TOKEN_ACCOUNT, "app-value-for-tests")
    write_live_config(tmp_path, {"fixture-configured": (configured_repo, "main")})
    settings = load_settings(tmp_path, tmp_path / "state")
    database = Database.open(tmp_path / "state.db")
    try:
        dependencies = build_console_dependencies(
            database=database,
            github_repos={"fixture-configured": "owner/fixture-configured"},
            playbook_path=tmp_path / "playbooks.yaml",
            secret_store=keychain,
            settings=settings,
        )
        app = create_operations_app(dependencies)
        registry = dependencies.projects.registry  # type: ignore[union-attr]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app, client=LOCAL_CLIENT),
            base_url=ORIGIN,
            headers={"user-agent": USER_AGENT},
            follow_redirects=False,
        ) as client:
            token = await csrf_token(client)
            response = await post_json(
                client,
                "/dashboard/api/projects/fixture-configured/start",
                {"issue_id": "", "idempotency_key": "start-key-00000000001"},
                token,
            )
            assert response.status_code == 200, response.text
            body = response.json()
            assert body["observed"] is False
            op_id = body["operation_id"]
            for _ in range(50):
                await asyncio.sleep(0)
        op = registry.operation(op_id)
        assert op is not None
        assert op.state == "failed"
        assert op.result.get("code") == "start_unavailable"
    finally:
        database.close()


@pytest.mark.asyncio
async def test_archive_then_restore_does_not_start_workers(
    harness: Harness,
) -> None:
    preview = harness.registry.archive_preview("fixture-configured")
    async with harness.client() as client:
        token = await csrf_token(client)
        archived = await post_json(
            client,
            "/dashboard/api/projects/fixture-configured/archive",
            {
                "expected_revision": preview.revision,
                "preview_digest": preview.digest,
                "idempotency_key": "archive-key-0000000002",
            },
            token,
        )
        assert archived.status_code == 200, archived.text
        archived_body = archived.json()
        assert archived_body["project"]["state"] == "archived"
        assert archived_body["revision"] == 1

        restored = await post_json(
            client,
            "/dashboard/api/projects/fixture-configured/restore",
            {
                "expected_revision": 1,
                "idempotency_key": "restore-key-0000000001",
            },
            token,
        )
        assert restored.status_code == 200, restored.text
        restored_body = restored.json()
        assert restored_body["project"]["state"] == "active"
        assert restored_body["revision"] == 2
    assert harness.starter.calls == []


@pytest.mark.asyncio
async def test_operation_resume_json_redrives_an_interrupted_start(
    harness: Harness,
) -> None:
    """A start committed (``accepted``) but never driven -- the console
    crashed, or another process wrote it directly -- is exactly what a
    resume must recover: the same operation, driven once, no duplicate
    effect."""

    op = harness.registry.request_start(
        "fixture-configured",
        issue_id=None,
        idempotency_key="start-key-00000000002",
        actor="t",
    )
    assert op.state == "accepted"
    assert harness.starter.calls == []

    async with harness.client() as client:
        token = await csrf_token(client)
        response = await post_json(
            client,
            f"/dashboard/api/projects/operations/{op.operation_id}/resume",
            {},
            token,
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["operation_id"] == op.operation_id
        await harness.settle()

    assert harness.starter.calls == [("fixture-configured", None)]
    assert harness.count("project_operations") == 1
    redriven = harness.registry.operation(op.operation_id)
    assert redriven is not None and redriven.state == "observed"


@pytest.mark.asyncio
async def test_missing_or_invalid_csrf_token_is_refused_with_zero_writes(
    harness: Harness,
) -> None:
    async with harness.client() as client:
        before = harness.count("project_registrations")
        missing = await client.post(
            "/dashboard/api/projects", json=register_body(repo_path=str(harness.repo))
        )
        assert missing.status_code == 403
        assert missing.json()["code"] == "csrf_rejected"

        invalid = await post_json(
            client,
            "/dashboard/api/projects",
            register_body(
                repo_path=str(harness.repo),
                idempotency_key="register-key-0000000003",
            ),
            "not-a-real-token",
        )
        assert invalid.status_code == 403
        assert invalid.json()["code"] == "csrf_rejected"
        assert harness.count("project_registrations") == before


@pytest.mark.asyncio
async def test_remote_session_cannot_write_via_json_api(harness: Harness) -> None:
    """INFRA-356's locality gate carries over unchanged to the JSON API: a
    validly-authenticated, validly-CSRF-tokened *remote* session still
    cannot mutate -- registration and start probe host git paths and spawn
    host processes."""

    remote_client = ("100.64.0.9", 40001)
    fingerprint = f"{remote_client[0]}|{HARNESS_USER_AGENT}"
    cookie = harness.dependencies.sessions.create(fingerprint)
    async with harness.client(
        client=remote_client, base_url="http://console.tailnet.example"
    ) as client:
        client.cookies.set(SESSION_COOKIE_NAME, cookie.value)
        token = await csrf_token(client)
        response = await post_json(
            client,
            "/dashboard/api/projects/fixture-configured/start",
            {"issue_id": "", "idempotency_key": "start-key-00000000003"},
            token,
        )
        assert response.status_code == 403
        assert response.json()["code"] == "forbidden_intent"
    assert harness.count("project_operations") == 0


@pytest.mark.asyncio
async def test_malformed_json_body_is_refused_invalid_request(
    harness: Harness,
) -> None:
    async with harness.client() as client:
        token = await csrf_token(client)
        before = harness.count("project_registrations")
        response = await post_json(
            client,
            "/dashboard/api/projects",
            register_body(repo_path=str(harness.repo), extra_field="not-allowed"),
            token,
        )
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_request"
        assert harness.count("project_registrations") == before


# -- M5: zero-write tests for reserved keys, malformed idempotency keys, --
# -- and a stale archive preview -------------------------------------------


def _counts(harness: Harness) -> tuple[int, int, int]:
    return (
        harness.count("project_registrations"),
        harness.count("project_operations"),
        harness.count("events"),
    )


@pytest.mark.asyncio
async def test_reserved_project_key_is_refused_with_zero_writes(
    harness: Harness,
) -> None:
    async with harness.client() as client:
        token = await csrf_token(client)
        before = _counts(harness)
        response = await post_json(
            client,
            "/dashboard/api/projects",
            register_body(repo_path=str(harness.repo), project_key="new"),
            token,
        )
        assert response.status_code == 400
        assert response.json()["code"] == "reserved_project_key"
        assert _counts(harness) == before


@pytest.mark.asyncio
async def test_invalid_idempotency_key_is_refused_with_zero_writes(
    harness: Harness,
) -> None:
    async with harness.client() as client:
        token = await csrf_token(client)
        before = _counts(harness)
        response = await post_json(
            client,
            "/dashboard/api/projects",
            register_body(repo_path=str(harness.repo), idempotency_key=""),
            token,
        )
        assert response.status_code == 400
        assert response.json()["code"] == "invalid_idempotency_key"
        assert _counts(harness) == before


@pytest.mark.asyncio
async def test_preview_stale_on_archive_is_refused_with_zero_writes(
    harness: Harness,
) -> None:
    preview = harness.registry.archive_preview("fixture-configured")
    async with harness.client() as client:
        token = await csrf_token(client)
        before = _counts(harness)
        response = await post_json(
            client,
            "/dashboard/api/projects/fixture-configured/archive",
            {
                "expected_revision": preview.revision,
                "preview_digest": "stale-digest-not-the-current-one",
                "idempotency_key": "archive-key-0000000099",
            },
            token,
        )
        assert response.status_code == 409
        assert response.json()["code"] == "preview_stale"
        assert _counts(harness) == before
