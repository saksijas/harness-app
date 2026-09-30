"""INFRA-560 slice A: the console's read-only board/explain/projects JSON
API, driven against the real app (``create_operations_app``) over a
schema-shaped, migrated database.

Every board/explain response is checked byte-for-byte against
``explain.build_board``/``explain.explain_issue`` computed independently
on a raw ``mode=ro`` sqlite connection opened directly on the same file --
the exact boundary the ``harness board``/``explain issue`` CLI commands
read -- so this proves the route is a thin JSON wrapper over that one
projection, never a second one.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from hermes_orchestrator import explain
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.project_registry import ProjectRegistry
from hermes_orchestrator.remote.api import RemoteDependencies, create_operations_app
from hermes_orchestrator.remote.auth import (
    REMOTE_SERVICE,
    SESSION_COOKIE_NAME,
    TOKEN_ACCOUNT,
    CsrfService,
    LoginRateLimiter,
    RemoteCredentialService,
    SessionService,
)
from hermes_orchestrator.remote.board_api import BoardApi
from hermes_orchestrator.remote.commands import ConfirmationService
from hermes_orchestrator.remote.policy import RemotePolicy
from hermes_orchestrator.remote.task_page import DatabaseTaskEvidenceProvider
from hermes_orchestrator.remote.views import (
    DatabaseProjectionSource,
    ProjectionViewService,
)
from tests import task_evidence_fixtures as fx
from tests.remote.test_auth import FakeKeychain
from tests.remote.test_console import FakeExecutor, FakeStatus, FakeTargets

CLIENT_ADDRESS = ("127.0.0.1", 50124)
# The Host header httpx derives from this base URL must equal
# ``127.0.0.1:<port>`` (``request.scope["server"]``'s own port) for
# ``request_is_local`` to accept the request as local -- see
# ``tests/test_task_edits.py``'s ``BASE_URL`` for the same pattern.
BASE_URL = "http://127.0.0.1:8788"
REMOTE_ADDRESS = ("100.64.0.9", 50125)
REMOTE_USER_AGENT = "tailnet-browser"
# Close after ``fx.full_trace``'s merge (BASE + 55 minutes) so the merged
# board entry stays inside ``build_board``'s default 24h merged window --
# far enough that ``now`` is never mistaken for one of the fixture's own
# minute-offset stamps.
NOW = fx.BASE + timedelta(hours=2)
SLOT_LIMIT = 4
UNKNOWN_PROJECT = "ao-ghost"
UNCONFIGURED_PROJECT = "ao-unconfigured"


@dataclass(frozen=True)
class _ConfiguredProject:
    """The two fields ``project_registry.ConfiguredProject`` compares."""

    repo_path: Path
    integration_branch: str = "main"


@pytest.fixture
def database(tmp_path: Path):
    db = Database.open(tmp_path / "state.db")
    fx.package(db)
    fx.cell(db)
    # A full delivery trace (admit -> claim -> review -> merge), shaped
    # like the live INFRA-510 trace -- lands as a "merged" board entry.
    fx.full_trace(db, "FXD-1")
    # A second, in-flight issue in the same project -- a distinct,
    # non-terminal board entry.
    fx.admit(db, "FXD-2", state="in_development")
    yield db
    db.close()


def _raw_reader(path: Path) -> sqlite3.Connection:
    """A raw ``mode=ro`` connection -- the exact boundary
    ``cli.py``'s ``board``/``explain`` commands read -- used here only to
    compute the expected value independently of ``BoardApi``."""

    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    return connection


@dataclass
class Harness:
    app: object
    database: Database
    board_api: BoardApi | None
    sessions: SessionService
    registry: ProjectRegistry | None = None
    clients: list[httpx.AsyncClient] = field(default_factory=list)

    def client(self) -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(self.app, client=CLIENT_ADDRESS),
            base_url=BASE_URL,
        )
        self.clients.append(client)
        return client

    def remote_session_client(self) -> httpx.AsyncClient:
        """A NON-local caller holding a valid session cookie -- the
        tailnet console's shape (INFRA-356)."""

        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(self.app, client=REMOTE_ADDRESS),
            base_url=BASE_URL,
            headers={"user-agent": REMOTE_USER_AGENT},
        )
        cookie = self.sessions.create(f"{REMOTE_ADDRESS[0]}|{REMOTE_USER_AGENT}")
        client.cookies.set(SESSION_COOKIE_NAME, cookie.value)
        self.clients.append(client)
        return client

    async def aclose(self) -> None:
        for client in self.clients:
            await client.aclose()


def _build_harness(
    database: Database,
    *,
    wire_board: bool = True,
    wire_registry: bool = True,
    project_keys: tuple[str, ...] = (fx.PROJECT,),
    jobs_config_dir: Path | None = None,
    state_dir: Path | None = None,
    task_evidence: DatabaseTaskEvidenceProvider | None = None,
) -> Harness:
    keychain = FakeKeychain()
    keychain.create(REMOTE_SERVICE, "session-signing", "signing-secret-for-tests")
    keychain.create(REMOTE_SERVICE, TOKEN_ACCOUNT, "application-value-for-tests")
    events = EventStore(database)
    executor = FakeExecutor()
    confirmations = ConfirmationService(
        database=database,
        events=events,
        policy=RemotePolicy(),
        targets=FakeTargets(),
        executor=executor,
    )
    projection = ProjectionViewService(
        DatabaseProjectionSource(
            database,
            slot_limit=lambda _key: SLOT_LIMIT,
            project_keys=lambda: project_keys,
        )
    )
    registry = None
    if wire_registry:
        registry = ProjectRegistry(
            database,
            events=events,
            configured=lambda: {
                fx.PROJECT: _ConfiguredProject(repo_path=Path("/repo"))
            },
        )
    board_api = None
    if wire_board:
        board_api = BoardApi(
            database=database,
            slot_limit=lambda _key: SLOT_LIMIT,
            project_keys=lambda: project_keys,
            registry=registry,
            jobs_config_dir=jobs_config_dir,
            state_dir=state_dir,
            now=lambda: NOW,
        )
    sessions = SessionService(keychain=keychain)
    dependencies = RemoteDependencies(
        sessions=sessions,
        csrf=CsrfService(keychain=keychain),
        policy=RemotePolicy(),
        status=FakeStatus(),
        confirmations=confirmations,
        credentials=RemoteCredentialService(keychain=keychain),
        login_limiter=LoginRateLimiter(),
        projection=projection,
        board=board_api,
        task_evidence=task_evidence,
    )
    return Harness(
        app=create_operations_app(dependencies),
        database=database,
        board_api=board_api,
        sessions=sessions,
        registry=registry,
    )


@pytest.fixture
def harness(database: Database):
    built = _build_harness(database)
    yield built


# --- GET /dashboard/api/board ------------------------------------------


@pytest.mark.asyncio
async def test_board_matches_explain_build_board(harness: Harness, tmp_path: Path):
    client = harness.client()
    try:
        response = await client.get(
            "/dashboard/api/board", params={"project": fx.PROJECT}
        )
    finally:
        await harness.aclose()
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["project"] == fx.PROJECT

    reader = _raw_reader(tmp_path / "state.db")
    try:
        expected = explain.build_board(
            reader, fx.PROJECT, now=NOW, slot_limit=SLOT_LIMIT
        ).as_dict()
    finally:
        reader.close()
    # Round-trip through JSON: ``.as_dict()`` carries tuples the wire
    # response necessarily renders as arrays; the comparison is over the
    # same JSON-native shape both sides actually agree on.
    assert body["board"] == json.loads(json.dumps(expected))
    # Both delivery-trace issues are actually represented somewhere on
    # the board -- proof this is the real projection, not an empty stub.
    issue_ids = {
        entry["issue_id"]
        for section in expected["sections"].values()
        for entry in section
    }
    assert {"FXD-1", "FXD-2"} <= issue_ids


@pytest.mark.asyncio
async def test_board_missing_project_param_is_400(harness: Harness):
    client = harness.client()
    try:
        response = await client.get("/dashboard/api/board")
    finally:
        await harness.aclose()
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_project"


@pytest.mark.asyncio
async def test_board_unknown_project_is_404(harness: Harness):
    client = harness.client()
    try:
        response = await client.get(
            "/dashboard/api/board", params={"project": UNKNOWN_PROJECT}
        )
    finally:
        await harness.aclose()
    assert response.status_code == 404
    assert response.json()["code"] == "unknown_project"


@pytest.mark.asyncio
async def test_board_unwired_is_503(database: Database):
    harness = _build_harness(database, wire_board=False)
    client = harness.client()
    try:
        response = await client.get(
            "/dashboard/api/board", params={"project": fx.PROJECT}
        )
    finally:
        await harness.aclose()
    assert response.status_code == 503
    assert response.json()["code"] == "board_unavailable"


# --- GET /dashboard/api/explain/{issue_id} ------------------------------


@pytest.mark.asyncio
async def test_explain_matches_explain_explain_issue(harness: Harness, tmp_path: Path):
    client = harness.client()
    try:
        response = await client.get("/dashboard/api/explain/FXD-1")
    finally:
        await harness.aclose()
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["issue_id"] == "FXD-1"

    reader = _raw_reader(tmp_path / "state.db")
    try:
        expected = explain.explain_issue(
            reader, "FXD-1", now=NOW, slot_limit=SLOT_LIMIT
        ).as_dict()
    finally:
        reader.close()
    assert body["explain"] == json.loads(json.dumps(expected))


@pytest.mark.asyncio
async def test_explain_unknown_issue_is_404(harness: Harness):
    client = harness.client()
    try:
        response = await client.get("/dashboard/api/explain/GHOST-1")
    finally:
        await harness.aclose()
    assert response.status_code == 404
    assert response.json()["code"] == "unknown_issue"


@pytest.mark.asyncio
async def test_explain_unwired_is_503(database: Database):
    harness = _build_harness(database, wire_board=False)
    client = harness.client()
    try:
        response = await client.get("/dashboard/api/explain/FXD-1")
    finally:
        await harness.aclose()
    assert response.status_code == 503
    assert response.json()["code"] == "board_unavailable"


# --- GET /dashboard/api/projects[/{key}/archive-preview] ----------------


@pytest.mark.asyncio
async def test_projects_lists_the_configured_project(harness: Harness):
    client = harness.client()
    try:
        response = await client.get("/dashboard/api/projects")
    finally:
        await harness.aclose()
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    keys = {project["key"] for project in body["projects"]}
    assert fx.PROJECT in keys
    listed = next(p for p in body["projects"] if p["key"] == fx.PROJECT)
    assert listed["name"] == fx.PROJECT
    assert listed["state"] == "active"
    assert listed["configured"] is True
    assert listed["operations"] == []


@pytest.mark.asyncio
async def test_projects_no_registry_is_503(database: Database):
    harness = _build_harness(database, wire_registry=False)
    client = harness.client()
    try:
        response = await client.get("/dashboard/api/projects")
    finally:
        await harness.aclose()
    assert response.status_code == 503
    assert response.json()["code"] == "projects_unavailable"


@pytest.mark.asyncio
async def test_projects_unwired_board_is_503(database: Database):
    harness = _build_harness(database, wire_board=False)
    client = harness.client()
    try:
        response = await client.get("/dashboard/api/projects")
    finally:
        await harness.aclose()
    assert response.status_code == 503
    assert response.json()["code"] == "board_unavailable"


@pytest.mark.asyncio
async def test_archive_preview_for_configured_project(harness: Harness):
    client = harness.client()
    try:
        response = await client.get(
            f"/dashboard/api/projects/{fx.PROJECT}/archive-preview"
        )
    finally:
        await harness.aclose()
    assert response.status_code == 200
    body = response.json()
    assert body["project_key"] == fx.PROJECT
    assert body["configured"] is True
    assert isinstance(body["effects"], list) and body["effects"]


@pytest.mark.asyncio
async def test_archive_preview_unknown_project_is_404(harness: Harness):
    client = harness.client()
    try:
        response = await client.get(
            f"/dashboard/api/projects/{UNCONFIGURED_PROJECT}/archive-preview"
        )
    finally:
        await harness.aclose()
    assert response.status_code == 404
    assert response.json()["code"] == "unknown_project"


@pytest.mark.asyncio
async def test_archive_preview_no_registry_is_503(database: Database):
    harness = _build_harness(database, wire_registry=False)
    client = harness.client()
    try:
        response = await client.get(
            f"/dashboard/api/projects/{fx.PROJECT}/archive-preview"
        )
    finally:
        await harness.aclose()
    assert response.status_code == 503
    assert response.json()["code"] == "projects_unavailable"


# --- GET /dashboard/snapshot.json (INFRA-560: no inline evidence) -------


@pytest.mark.asyncio
async def test_snapshot_json_carries_no_inline_evidence(harness: Harness):
    client = harness.client()
    try:
        response = await client.get("/dashboard/snapshot.json")
    finally:
        await harness.aclose()
    assert response.status_code == 200
    body = response.json()
    assert "revision" in body
    assert "cursor" in body
    tasks = [task for project in body["projects"] for task in project["tasks"]]
    assert tasks, "fixture must carry at least one task"
    for task in tasks:
        assert "plan" in task
        # Every task in this fixture is issue-bound: no evidence
        # placeholder at all -- the evidence read owns them.
        assert task["issue_id"]
        for key in (
            "evidence",
            "evidence_available",
            "evidence_unavailable",
            "history",
            "history_available",
            "history_unavailable",
        ):
            assert key not in task, key
    # Small: no inline evidence/history arrays bulking up the payload.
    assert len(response.content) < 20_000


class _RaisingTaskEvidence(DatabaseTaskEvidenceProvider):
    """Every method raises: proves ``snapshot.json`` reaches none of
    them (INFRA-560 retired the inline-evidence machinery that used
    to)."""

    def read(self, project_key: str, issue_id: str):
        raise AssertionError("snapshot.json must not read task evidence")


@pytest.mark.asyncio
async def test_snapshot_json_never_calls_the_evidence_provider(database: Database):
    provider = _RaisingTaskEvidence(database, github_repos={fx.PROJECT: "acme/repo"})
    harness = _build_harness(database, task_evidence=provider)
    client = harness.client()
    try:
        response = await client.get("/dashboard/snapshot.json")
    finally:
        await harness.aclose()
    assert response.status_code == 200


# --- INFRA-560: every board read is LOCAL-ONLY ----------------------------

_LOCAL_ONLY_READS = (
    f"/dashboard/api/board?project={fx.PROJECT}",
    "/dashboard/api/explain/FXD-1",
    "/dashboard/api/projects",
    f"/dashboard/api/projects/{fx.PROJECT}/archive-preview",
    "/dashboard/api/jobs",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", _LOCAL_ONLY_READS)
async def test_a_remote_cookie_session_is_refused_every_board_read(
    harness: Harness, path: str
):
    """The bodies carry account/session ids and unscreened free text: a
    valid session cookie from a NON-local caller is refused 403
    ``forbidden_intent`` before any read; the same request from the local
    browser is answered."""

    try:
        remote = await harness.remote_session_client().get(path)
        local = await harness.client().get(path)
    finally:
        await harness.aclose()
    assert remote.status_code == 403, remote.text
    assert remote.json() == {"code": "forbidden_intent"}
    assert local.status_code == 200, local.text


@pytest.mark.asyncio
async def test_a_remote_session_is_refused_even_with_no_board_wired(
    database: Database,
):
    # Locality is checked before the wiring: a remote caller learns
    # nothing about what is wired.
    harness = _build_harness(database, wire_board=False)
    try:
        response = await harness.remote_session_client().get("/dashboard/api/jobs")
    finally:
        await harness.aclose()
    assert response.status_code == 403
    assert response.json() == {"code": "forbidden_intent"}


@pytest.mark.asyncio
async def test_explain_of_an_issue_outside_the_configured_projects_is_404(
    database: Database,
):
    # FXD-1 exists, but in a project this console is not configured for:
    # it is an unknown issue here, never another project's explanation.
    harness = _build_harness(database, project_keys=("some-other-project",))
    try:
        response = await harness.client().get("/dashboard/api/explain/FXD-1")
    finally:
        await harness.aclose()
    assert response.status_code == 404
    assert response.json() == {"code": "unknown_issue"}


@pytest.mark.asyncio
async def test_projects_operation_rows_carry_only_the_allowlisted_result_keys(
    harness: Harness,
):
    """A start result's ``detail`` can echo start-lane output: the project
    list carries only ``issue``/``code``/``effect`` of each result, and
    lists operations newest first (console.js's ``operationFacts`` reads
    the first entry as the latest)."""

    from hermes_orchestrator.project_registry import StartOutcome

    assert harness.registry is not None
    older = harness.registry.request_start(
        fx.PROJECT, issue_id="FXD-2", idempotency_key="start-key-0000000001",
        actor="test",
    )
    harness.registry.record_start_result(
        older.operation_id,
        StartOutcome(
            observed=True,
            code="started",
            detail={"stdout": "secret-looking start-lane output"},
        ),
    )
    newer = harness.registry.request_start(
        fx.PROJECT, issue_id=None, idempotency_key="start-key-0000000002",
        actor="test",
    )
    try:
        response = await harness.client().get("/dashboard/api/projects")
    finally:
        await harness.aclose()
    assert response.status_code == 200
    listed = next(
        p for p in response.json()["projects"] if p["key"] == fx.PROJECT
    )
    operations = listed["operations"]
    assert [op["operation_id"] for op in operations] == [
        newer.operation_id,
        older.operation_id,
    ]
    assert operations[0]["state"] == "accepted"
    assert operations[0]["observed"] is False
    assert operations[1]["observed"] is True
    for op in operations:
        assert set(op["result"]) <= {"issue", "code", "effect"}
    assert operations[1]["result"]["code"] == "started"
    assert "secret-looking" not in response.text
    assert "stdout" not in response.text


# --- GET /dashboard/api/jobs (INFRA-560 slice D) -------------------------


def _seed_job_rows(database: Database) -> None:
    with database.transaction() as connection:
        for name in ("census", "retired-job"):
            connection.execute(
                "INSERT INTO background_jobs "
                "(name, kind, schedule, run_count, updated_at) "
                "VALUES (?, 'scheduled', 'every:900s', 0, ?)",
                (name, NOW.isoformat()),
            )


@pytest.mark.asyncio
async def test_jobs_lists_read_job_rows_and_marks_unconfigured_ones(
    database: Database, tmp_path: Path
):
    from hermes_orchestrator import background_jobs

    _seed_job_rows(database)
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "jobs.yaml").write_text(
        "jobs:\n  - name: census\n    command: [/bin/true]\n"
        "    interval_seconds: 900\n    timeout_seconds: 60\n"
    )
    state_dir = tmp_path / "state"
    harness = _build_harness(
        database, jobs_config_dir=config_dir, state_dir=state_dir
    )
    try:
        response = await harness.client().get("/dashboard/api/jobs")
    finally:
        await harness.aclose()
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    configured, _error = background_jobs.configured_job_names(config_dir)
    with database.read_snapshot() as reader:
        expected = [
            row.as_dict()
            for row in background_jobs.read_job_rows(
                reader, state_dir=state_dir, configured=configured
            )
        ]
    assert body == {"jobs": expected, "jobs_error": None}
    by_name = {row["name"]: row for row in body["jobs"]}
    assert by_name["census"]["configured"] is True
    assert by_name["retired-job"]["configured"] is False


@pytest.mark.asyncio
async def test_jobs_names_an_absent_or_invalid_jobs_yaml(
    database: Database, tmp_path: Path
):
    _seed_job_rows(database)
    absent_dir = tmp_path / "absent"
    absent_dir.mkdir()
    invalid_dir = tmp_path / "invalid"
    invalid_dir.mkdir()
    (invalid_dir / "jobs.yaml").write_text("jobs:\n  - name: census\n    bogus: 1\n")
    bodies = []
    for config_dir in (absent_dir, invalid_dir):
        harness = _build_harness(database, jobs_config_dir=config_dir)
        try:
            response = await harness.client().get("/dashboard/api/jobs")
        finally:
            await harness.aclose()
        assert response.status_code == 200
        bodies.append(response.json())
    for body in bodies:
        assert body["jobs_error"] and "jobs.yaml" in body["jobs_error"]
        assert all(row["configured"] is False for row in body["jobs"])
    assert "absent" in bodies[0]["jobs_error"]


@pytest.mark.asyncio
async def test_jobs_with_no_rows_is_an_empty_list(harness: Harness):
    try:
        response = await harness.client().get("/dashboard/api/jobs")
    finally:
        await harness.aclose()
    assert response.status_code == 200
    assert response.json() == {"jobs": [], "jobs_error": None}


@pytest.mark.asyncio
async def test_jobs_unwired_is_503(database: Database):
    harness = _build_harness(database, wire_board=False)
    try:
        response = await harness.client().get("/dashboard/api/jobs")
    finally:
        await harness.aclose()
    assert response.status_code == 503
    assert response.json() == {"code": "board_unavailable"}


@pytest.mark.asyncio
async def test_jobs_read_failure_is_503_jobs_failed(
    harness: Harness, monkeypatch
):
    from hermes_orchestrator import background_jobs

    def boom(*_args, **_kwargs):
        raise RuntimeError("read failed")

    monkeypatch.setattr(background_jobs, "read_job_rows", boom)
    try:
        response = await harness.client().get("/dashboard/api/jobs")
    finally:
        await harness.aclose()
    assert response.status_code == 503
    assert response.json() == {"code": "jobs_failed"}
