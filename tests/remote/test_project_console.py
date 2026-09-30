"""INFRA-353: the ``/console/projects`` pages at their real HTTP entry point.

The app is built by the production ``build_console_dependencies`` with a
real ``Settings`` (one configured fixture project) over a real migrated
database; the only substituted boundaries are the macOS-Keychain store
(``FakeKeychain``) and the worker-start effect (``GatedStarter``, standing
in for the ``start-lane`` subprocess). Requests go through
``httpx.ASGITransport`` from a loopback client with a loopback ``Host``, so
the INFRA-356 local-session path is exercised exactly as a browser on this
host drives it; one case uses a relayed cookie session to prove writes are
local-only.
"""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path

import httpx
import pytest

from hermes_orchestrator.config import load_settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.project_registry import StartOutcome, pid_alive
from hermes_orchestrator.remote.api import create_operations_app
from hermes_orchestrator.remote.auth import (
    REMOTE_SERVICE,
    SESSION_COOKIE_NAME,
    TOKEN_ACCOUNT,
)
from hermes_orchestrator.remote.project_console import (
    CliLaneStarter,
    parse_start_lane_output,
)
from hermes_orchestrator.remote.serve import build_console_dependencies
from tests.remote.test_auth import FakeKeychain
from tests.test_project_registry import make_repo, write_live_config

ORIGIN = "http://127.0.0.1:8787"
LOCAL_CLIENT = ("127.0.0.1", 51234)
USER_AGENT = "infra-353-tests/1.0"


class GatedStarter:
    """Records every start and reports what the test tells it to."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None]] = []
        self.outcomes: list[StartOutcome | None] = []
        self.gate: asyncio.Event | None = None
        self.spawn_pid: int | None = None

    async def start(self, project_key: str, issue_id: str | None, *, on_spawn):
        self.calls.append((project_key, issue_id))
        if self.spawn_pid is not None:
            on_spawn(self.spawn_pid)
        if self.gate is not None:
            await self.gate.wait()
        if self.outcomes:
            return self.outcomes.pop(0)
        return StartOutcome(observed=True, code="already_running")


class Harness:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.repo = make_repo(tmp_path / "repos" / "demo", branches=("main", "dev"))
        self.configured_repo = make_repo(tmp_path / "repos" / "configured")
        self.database = Database.open(tmp_path / "state.db")
        self.keychain = FakeKeychain()
        self.keychain.create(REMOTE_SERVICE, "session-signing", "signing-for-tests")
        self.keychain.create(REMOTE_SERVICE, TOKEN_ACCOUNT, "app-value-for-tests")
        self.starter = GatedStarter()
        write_live_config(
            tmp_path, {"fixture-configured": (self.configured_repo, "main")}
        )
        settings = load_settings(tmp_path, tmp_path / "state")
        self.dependencies = build_console_dependencies(
            database=self.database,
            github_repos={"fixture-configured": "owner/fixture-configured"},
            playbook_path=tmp_path / "playbooks.yaml",
            secret_store=self.keychain,
            settings=settings,
            project_starter=self.starter,
        )
        self.app = create_operations_app(self.dependencies)
        self.registry = self.dependencies.projects.registry  # type: ignore[union-attr]

    def client(self, **kwargs) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(
                self.app, client=kwargs.pop("client", LOCAL_CLIENT)
            ),
            base_url=kwargs.pop("base_url", ORIGIN),
            headers={"user-agent": USER_AGENT},
            follow_redirects=False,
            **kwargs,
        )

    def count(self, table: str) -> int:
        return int(self.database.scalar(f"SELECT count(*) FROM {table}"))

    async def settle(self) -> None:
        for _ in range(50):
            await asyncio.sleep(0)


@pytest.fixture
def harness(tmp_path: Path):
    value = Harness(tmp_path)
    try:
        yield value
    finally:
        value.database.close()


def hidden(html: str, name: str) -> str:
    match = re.search(rf'name="{name}" value="([^"]*)"', html)
    assert match is not None, f"no hidden {name!r} field"
    return match.group(1)


async def register_form(client: httpx.AsyncClient) -> dict[str, str]:
    page = await client.get("/console/projects/new")
    assert page.status_code == 200
    return {
        "csrf": hidden(page.text, "csrf"),
        "idempotency_key": hidden(page.text, "idempotency_key"),
    }


async def detail_form(
    client: httpx.AsyncClient, project_key: str, action: str
) -> dict[str, str]:
    page = await client.get(f"/console/projects/{project_key}")
    assert page.status_code == 200, page.text
    form = re.search(
        rf'action="/console/projects/{project_key}/{action}">(.*?)</form>',
        page.text,
        re.S,
    )
    assert form is not None, f"no {action} form"
    fields = dict(re.findall(r'name="([a-z_]+)" value="([^"]*)"', form.group(1)))
    return fields


@pytest.mark.asyncio
async def test_empty_list_then_new_project_then_reload_is_not_a_duplicate(
    harness: Harness,
) -> None:
    write_live_config(harness.tmp, {})  # the empty-list case, read per request
    async with harness.client() as client:
        empty = await client.get("/console/projects")
        assert empty.status_code == 200
        assert "No projects yet" in empty.text

        form = await register_form(client)
        body = {
            **form,
            "project_key": "fixture-demo",
            "repo_path": str(harness.repo),
            "integration_branch": "main",
            "linear_project": "demo-linear",
            "profile_alias": "",
        }
        first = await client.post("/console/projects/new", data=body)
        assert first.status_code == 303
        location = first.headers["location"]
        assert location.startswith("/console/projects/operations/")

        page = await client.get(location)
        assert "Effect observed" in page.text
        assert "workers_started: no" in page.text
        # Reload of the result page is a read of the same operation.
        assert (await client.get(location)).text.count("Effect observed") == 1

        # Re-submitting the very same form (browser resubmit) replays it.
        again = await client.post("/console/projects/new", data=body)
        assert again.status_code == 303
        assert again.headers["location"] == location
        assert harness.count("project_registrations") == 1
        assert harness.count("project_operations") == 1

        listing = await client.get("/console/projects")
        assert "fixture-demo" in listing.text
        assert "No projects yet" not in listing.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("repo_path", "/definitely/not/a/repo", "invalid_repository"),
        ("integration_branch", "no-such-branch", "invalid_branch"),
        ("project_key", "new", "reserved_project_key"),
    ],
)
async def test_invalid_repo_or_branch_is_refused_in_the_form(
    harness: Harness, field: str, value: str, code: str
) -> None:
    async with harness.client() as client:
        form = await register_form(client)
        body = {
            **form,
            "project_key": "fixture-demo",
            "repo_path": str(harness.repo),
            "integration_branch": "main",
            "linear_project": "",
            "profile_alias": "",
            field: value,
        }
        refused = await client.post("/console/projects/new", data=body)
        assert refused.status_code == 409
        assert code in refused.text and "Nothing was written" in refused.text
        # The operator's values survive for correction.
        assert value in refused.text
        assert harness.count("project_registrations") == 0
        assert harness.count("project_operations") == 0


@pytest.mark.asyncio
async def test_duplicate_add_is_refused(harness: Harness) -> None:
    async with harness.client() as client:
        for expected in (303, 409):
            form = await register_form(client)
            response = await client.post(
                "/console/projects/new",
                data={
                    **form,
                    "project_key": "fixture-demo",
                    "repo_path": str(harness.repo),
                    "integration_branch": "main",
                    "linear_project": "",
                    "profile_alias": "",
                },
            )
            assert response.status_code == expected
        assert "duplicate_project" in response.text
        assert harness.count("project_registrations") == 1


@pytest.mark.asyncio
async def test_start_shows_accepted_until_the_effect_is_observed(
    harness: Harness,
) -> None:
    harness.starter.gate = asyncio.Event()
    async with harness.client() as client:
        fields = await detail_form(client, "fixture-configured", "start")
        response = await client.post(
            "/console/projects/fixture-configured/start",
            data={**fields, "issue_id": "ENG-5"},
        )
        assert response.status_code == 303
        location = response.headers["location"]
        await harness.settle()

        pending = await client.get(location)
        assert "Request accepted — effect not yet observed" in pending.text
        assert 'http-equiv="refresh"' in pending.text

        # Reload / resubmit while running: same operation, no second start.
        again = await client.post(
            "/console/projects/fixture-configured/start",
            data={**fields, "issue_id": "ENG-5"},
        )
        assert again.headers["location"] == location
        await harness.settle()
        assert harness.starter.calls == [("fixture-configured", "ENG-5")]

        harness.starter.gate.set()
        await harness.settle()
        observed = await client.get(location)
        assert "Effect observed" in observed.text
        assert "code: already_running" in observed.text
        assert harness.count("project_operations") == 1


@pytest.mark.asyncio
async def test_failed_startup_is_shown_and_retry_is_a_new_operation(
    harness: Harness,
) -> None:
    harness.starter.outcomes = [
        StartOutcome(observed=False, code="no live cell in this lane"),
        StartOutcome(observed=True, code="seated", detail={"cell_id": "cell-2"}),
    ]
    async with harness.client() as client:
        fields = await detail_form(client, "fixture-configured", "start")
        first = await client.post(
            "/console/projects/fixture-configured/start",
            data={**fields, "issue_id": ""},
        )
        await harness.settle()
        failed = await client.get(first.headers["location"])
        assert "Effect failed" in failed.text
        assert "no live cell in this lane" in failed.text
        retry_form = re.search(
            r'action="/console/projects/fixture-configured/start">(.*?)</form>',
            failed.text,
            re.S,
        )
        assert retry_form is not None
        retry_fields = dict(
            re.findall(r'name="([a-z_]+)" value="([^"]*)"', retry_form.group(1))
        )
        retried = await client.post(
            "/console/projects/fixture-configured/start", data=retry_fields
        )
        assert retried.headers["location"] != first.headers["location"]
        await harness.settle()
        observed = await client.get(retried.headers["location"])
        assert "Effect observed" in observed.text and "code: seated" in observed.text
        assert harness.count("project_operations") == 2


@pytest.mark.asyncio
async def test_interrupted_start_resumes_the_same_operation(
    harness: Harness,
) -> None:
    # The console died after committing the request: nothing drives it.
    op = harness.registry.request_start(
        "fixture-configured", issue_id=None, idempotency_key="k" * 24, actor="t"
    )
    async with harness.client() as client:
        page = await client.get(f"/console/projects/operations/{op.operation_id}")
        assert "Request accepted — interrupted" in page.text
        resumed = await client.post(
            f"/console/projects/operations/{op.operation_id}/resume",
            data={"csrf": hidden(page.text, "csrf")},
        )
        assert resumed.headers["location"].endswith(op.operation_id)
        await harness.settle()
        done = await client.get(resumed.headers["location"])
        assert "Effect observed" in done.text
    assert harness.starter.calls == [("fixture-configured", None)]
    assert harness.count("project_operations") == 1


@pytest.mark.asyncio
async def test_start_for_an_unconfigured_project_is_refused(harness: Harness) -> None:
    async with harness.client() as client:
        form = await register_form(client)
        await client.post(
            "/console/projects/new",
            data={
                **form,
                "project_key": "fixture-demo",
                "repo_path": str(harness.repo),
                "integration_branch": "main",
                "linear_project": "",
                "profile_alias": "",
            },
        )
        detail = await client.get("/console/projects/fixture-demo")
        assert "workers cannot start" in detail.text
        refused = await client.post(
            "/console/projects/fixture-demo/start",
            data={
                "csrf": hidden(detail.text, "csrf"),
                "idempotency_key": "z" * 24,
                "issue_id": "",
            },
        )
        assert refused.status_code == 409
        assert "not_in_desired_configuration" in refused.text
    assert harness.starter.calls == []
    assert harness.count("project_operations") == 1  # the registration only


@pytest.mark.asyncio
async def test_archive_preview_then_archive_then_restore_without_starting(
    harness: Harness,
) -> None:
    with harness.database.transaction() as connection:
        connection.execute(
            "INSERT INTO project_cells(cell_id, project_key, state, profile_alias, "
            "session_id, created_at, updated_at, lane_role) VALUES ('cell-7', "
            "'fixture-configured', 'active', 'p', 's-7', '2026-09-23T00:00:00+00:00', "
            "'2026-09-23T00:00:00+00:00', 'development')"
        )
        # The seat is working: it holds a claim (an idle seat never blocks).
        connection.execute(
            "INSERT INTO work_claims(claim_id, project_key, issue_id, cell_id, "
            "role, state, opened_at, updated_at) VALUES ('claim-7', "
            "'fixture-configured', 'DEMO-7', 'cell-7', 'development', 'active', "
            "'2026-09-23T00:00:00+00:00', '2026-09-23T00:00:00+00:00')"
        )
    async with harness.client() as client:
        preview = await client.get("/console/projects/fixture-configured/archive")
        assert preview.status_code == 200
        assert "development cell cell-7" in preview.text
        assert "Archive is refused while 1 open Harness pull" in preview.text
        assert "No repository, worktree, branch or Linear" in preview.text
        assert "disabled>Archive project</button>" in preview.text
        form = {
            name: hidden(preview.text, name)
            for name in (
                "csrf",
                "idempotency_key",
                "expected_revision",
                "preview_digest",
            )
        }

        # INFRA-615: a working seat refuses archive with zero writes.
        before = harness.count("project_operations"), harness.count("events")
        refused = await client.post(
            "/console/projects/fixture-configured/archive", data=form
        )
        assert refused.status_code == 409
        assert "active_work" in refused.text
        assert (harness.count("project_operations"), harness.count("events")) == (
            before
        )

        # The claim closes; the idle seat stays live and a fresh preview
        # archives without stopping it.
        with harness.database.transaction() as connection:
            connection.execute(
                "UPDATE work_claims SET state = 'closed' WHERE claim_id = 'claim-7'"
            )
        preview = await client.get("/console/projects/fixture-configured/archive")
        form = {
            name: hidden(preview.text, name)
            for name in (
                "csrf",
                "idempotency_key",
                "expected_revision",
                "preview_digest",
            )
        }
        archived = await client.post(
            "/console/projects/fixture-configured/archive", data=form
        )
        assert archived.status_code == 303
        result = await client.get(archived.headers["location"])
        assert "Effect observed" in result.text
        assert "workers_stopped: no" in result.text

        listing = await client.get("/console/projects")
        active = listing.text.split("<h2>Archived projects</h2>")[0]
        assert "fixture-configured" not in active
        assert "1 archived project(s) hidden" in listing.text
        shown = await client.get("/console/projects?archived=1")
        assert "fixture-configured</a>" in shown.text

        # Replaying the archive form is the same operation.
        again = await client.post(
            "/console/projects/fixture-configured/archive", data=form
        )
        assert again.headers["location"] == archived.headers["location"]

        restore = await detail_form(client, "fixture-configured", "restore")
        restored = await client.post(
            "/console/projects/fixture-configured/restore", data=restore
        )
        assert restored.status_code == 303
        page = await client.get(restored.headers["location"])
        # INFRA-615: restore lifts the pause archive took.
        assert "paused: no" in page.text and "workers_started: no" in page.text
    assert harness.starter.calls == []


@pytest.mark.asyncio
async def test_archive_with_a_stale_preview_rerenders_the_current_one(
    harness: Harness,
) -> None:
    async with harness.client() as client:
        preview = await client.get("/console/projects/fixture-configured/archive")
        form = {
            name: hidden(preview.text, name)
            for name in (
                "csrf",
                "idempotency_key",
                "expected_revision",
                "preview_digest",
            )
        }
        harness.registry.pause(
            "fixture-configured", idempotency_key="p" * 24, actor="elsewhere"
        )
        stale = await client.post(
            "/console/projects/fixture-configured/archive", data=form
        )
        assert stale.status_code == 409
        assert "preview_stale" in stale.text
        assert "The project stays paused (it already is)." in stale.text
    assert harness.registry.registration("fixture-configured") is None


@pytest.mark.asyncio
async def test_pause_and_resume_from_the_project_page(harness: Harness) -> None:
    async with harness.client() as client:
        fields = await detail_form(client, "fixture-configured", "pause")
        paused = await client.post(
            "/console/projects/fixture-configured/pause", data=fields
        )
        assert paused.status_code == 303
        assert harness.count("project_pauses") == 1
        fields = await detail_form(client, "fixture-configured", "resume")
        resumed = await client.post(
            "/console/projects/fixture-configured/resume", data=fields
        )
        assert resumed.status_code == 303
        assert harness.count("project_pauses") == 0
    assert harness.starter.calls == []


@pytest.mark.asyncio
async def test_writes_require_csrf_and_a_local_request(harness: Harness) -> None:
    async with harness.client() as client:
        fields = await detail_form(client, "fixture-configured", "pause")
        missing = await client.post(
            "/console/projects/fixture-configured/pause",
            data={"idempotency_key": fields["idempotency_key"]},
        )
        assert missing.status_code == 403

    remote_client = ("100.64.0.9", 40000)
    fingerprint = f"{remote_client[0]}|{USER_AGENT}"
    cookie = harness.dependencies.sessions.create(fingerprint)
    async with harness.client(
        client=remote_client, base_url="http://console.tailnet.example"
    ) as client:
        client.cookies.set(SESSION_COOKIE_NAME, cookie.value)
        readable = await client.get("/console/projects/fixture-configured")
        assert readable.status_code == 200
        form = re.search(
            r'action="/console/projects/fixture-configured/pause">(.*?)</form>',
            readable.text,
            re.S,
        )
        assert form is not None
        fields = dict(re.findall(r'name="([a-z_]+)" value="([^"]*)"', form.group(1)))
        refused = await client.post(
            "/console/projects/fixture-configured/pause", data=fields
        )
        assert refused.status_code == 403
        assert "forbidden_intent" in refused.text
    assert harness.count("project_pauses") == 0
    assert harness.count("project_operations") == 0


def test_start_lane_output_decides_observed_from_the_last_json_line() -> None:
    retired_then_seated = (
        '{"status": "dead_worker_retired", "cell_id": "c1"}\n'
        '{"status": "seated", "cell_id": "c2", "lane": "development"}\n'
    )
    outcome = parse_start_lane_output(0, retired_then_seated)
    assert outcome.observed and outcome.code == "seated"
    assert outcome.detail["cell_id"] == "c2"
    refused = parse_start_lane_output(
        1, '{"error": "no live cell in this lane and no --issue to start one"}\n'
    )
    assert not refused.observed and refused.code.startswith("no live cell")
    assert parse_start_lane_output(2, "Traceback ...").code == "exit_2"
    # A zero exit that does not name a live worker is not success.
    assert not parse_start_lane_output(0, '{"status": "waiting_for_profile"}').observed


async def _archive(client: httpx.AsyncClient, project_key: str) -> None:
    preview = await client.get(f"/console/projects/{project_key}/archive")
    form = {
        name: hidden(preview.text, name)
        for name in ("csrf", "idempotency_key", "expected_revision", "preview_digest")
    }
    archived = await client.post(f"/console/projects/{project_key}/archive", data=form)
    assert archived.status_code == 303


@pytest.mark.asyncio
async def test_the_console_resume_action_cannot_lift_an_archived_projects_pause(
    harness: Harness,
) -> None:
    """Critique 1: the pre-existing ``/console/actions/resume`` flow reaches
    ``ProjectPauses.resume`` directly; the owner refuses it for an archived
    project, so the wind-down pause survives with zero writes."""

    async with harness.client() as client:
        await _archive(client, "fixture-configured")
        form = await client.get("/console/actions/resume")
        prepared = await client.post(
            "/console/actions/resume/prepare",
            data={"target": "fixture-configured", "csrf": hidden(form.text, "csrf")},
        )
        assert prepared.status_code == 200
        phrase = re.search(r"<strong>([A-Z -]+)</strong>", prepared.text).group(1)
        events_before = harness.count("events")
        confirmed = await client.post(
            "/console/actions/resume/confirm",
            data={
                "csrf": hidden(prepared.text, "csrf"),
                "confirmation_id": hidden(prepared.text, "confirmation_id"),
                "idempotency_key": hidden(prepared.text, "idempotency_key"),
                "confirmation_phrase": phrase,
            },
        )
        assert confirmed.status_code == 200
        assert "rejected" in confirmed.text
    assert harness.count("project_pauses") == 1
    assert (
        harness.database.scalar(
            "SELECT count(*) FROM events WHERE event_type = 'project.resumed'"
        )
        == 0
    )
    # Only the confirmation flow's own audit events were added.
    assert harness.count("events") > events_before


@pytest.mark.asyncio
async def test_an_adopted_project_is_startable_without_a_console_restart(
    harness: Harness,
) -> None:
    """Critique 2 and 6: a dashboard-only project reads "not in desired
    configuration" with the adoption step; once the live projects.yaml
    declares it (what config-adopt does) the same console shows the
    configuration's values and starts it. A later branch change in the
    configuration is flagged as drift."""

    async with harness.client() as client:
        form = await register_form(client)
        await client.post(
            "/console/projects/new",
            data={
                **form,
                "project_key": "fixture-demo",
                "repo_path": str(harness.repo),
                "integration_branch": "main",
                "linear_project": "",
                "profile_alias": "",
            },
        )
        before = await client.get("/console/projects/fixture-demo")
        assert "not in desired configuration" in before.text
        assert "config-adopt" in before.text
        assert "Start workers" not in before.text

        write_live_config(
            harness.tmp,
            {
                "fixture-configured": (harness.configured_repo, "main"),
                "fixture-demo": (harness.repo, "dev"),
            },
        )
        after = await client.get("/console/projects/fixture-demo")
        assert "declared in projects.yaml" in after.text
        assert "Integration branch: dev" in after.text
        assert "Drift" in after.text and "integration_branch = main" in after.text
        listing = await client.get("/console/projects")
        assert "drift" in listing.text

        fields = await detail_form(client, "fixture-demo", "start")
        started = await client.post(
            "/console/projects/fixture-demo/start", data={**fields, "issue_id": ""}
        )
        assert started.status_code == 303
        await harness.settle()
    assert harness.starter.calls == [("fixture-demo", None)]


@pytest.mark.asyncio
async def test_a_live_detached_start_lane_child_is_never_driven_twice(
    harness: Harness,
) -> None:
    """Critique 3: a console killed mid-start leaves its start-lane child
    running; the recorded pid is alive, so neither Resume nor a replayed
    start form launches a second one (``start_in_flight``)."""

    op = harness.registry.request_start(
        "fixture-configured", issue_id=None, idempotency_key="k" * 24, actor="t"
    )
    harness.registry.record_start_driver(op.operation_id, os.getpid())
    async with harness.client() as client:
        page = await client.get(f"/console/projects/operations/{op.operation_id}")
        assert f"start-lane (pid {os.getpid()})" in page.text
        assert "Resume this start" not in page.text
        assert 'http-equiv="refresh"' in page.text
        detail = await client.get("/console/projects/fixture-configured")
        refused = await client.post(
            f"/console/projects/operations/{op.operation_id}/resume",
            data={"csrf": hidden(detail.text, "csrf")},
        )
        assert refused.status_code == 409
        assert "start_in_flight" in refused.text
        replay = await client.post(
            "/console/projects/fixture-configured/start",
            data={
                "csrf": hidden(detail.text, "csrf"),
                "idempotency_key": "k" * 24,
                "issue_id": "",
            },
        )
        assert replay.headers["location"].endswith(op.operation_id)
        await harness.settle()
    assert harness.starter.calls == []
    assert harness.registry.operation(op.operation_id).state == "accepted"


def _script(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "fake-harness"
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return path


@pytest.mark.asyncio
async def test_cli_starter_leads_its_own_process_group_and_reports_the_pid(
    tmp_path: Path,
) -> None:
    script = _script(
        tmp_path,
        'echo \'{"status": "seated", "cell_id": "c1", "lane": "development"}\'\n',
    )
    starter = CliLaneStarter([str(script)])
    spawned: list[tuple[int, int]] = []

    outcome = await starter.start(
        "fixture-configured",
        "ENG-1",
        on_spawn=lambda pid: spawned.append((pid, os.getpgid(pid))),
    )

    assert outcome is not None and outcome.observed and outcome.code == "seated"
    [(pid, group)] = spawned
    assert group == pid  # start_new_session: the child leads its group


@pytest.mark.asyncio
async def test_cli_starter_shutdown_terminates_the_whole_start(tmp_path: Path) -> None:
    grandchild_file = tmp_path / "grandchild.pid"
    script = _script(
        tmp_path,
        f"sleep 60 &\necho $! > {grandchild_file}\nwait\n",
    )
    starter = CliLaneStarter([str(script)])
    task = asyncio.create_task(
        starter.start("fixture-configured", None, on_spawn=lambda pid: None)
    )
    for _ in range(100):
        if grandchild_file.exists() and grandchild_file.read_text().strip():
            break
        await asyncio.sleep(0.05)
    grandchild = int(grandchild_file.read_text())

    starter.shutdown()
    outcome = await asyncio.wait_for(task, timeout=10)

    assert outcome is not None and not outcome.observed
    for _ in range(100):
        if not pid_alive(grandchild):
            break
        await asyncio.sleep(0.05)
    assert not pid_alive(grandchild)
