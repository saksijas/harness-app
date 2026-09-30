"""INFRA-355: instance development profile and worker model rollout view.

Driven through the real entry points -- ``GET /api/profile-rollout`` and
``GET /console/profiles`` on the app ``create_operations_app`` builds from
the production ``build_console_dependencies`` wiring -- over a fixture
state database seeded with schema-shaped rows for the whole evidence
chain ``role_reconcile.observe_roles`` walks (cells, worker generations,
lead/orchestrator surfaces, reviewer channels, package snapshots, duo
teams; distinct ids, generations and ISO timestamps) and a real
``Settings`` whose roles put one worker's desired model ahead of the
model it was launched with.
"""

from __future__ import annotations

import dataclasses
import html
import json
import shutil
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from hermes_orchestrator.config import CmuxRuntimeConfig, PolicyConfig, Settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.remote.api import RemoteDependencies, create_operations_app
from hermes_orchestrator.remote.auth import SESSION_COOKIE_NAME
from hermes_orchestrator.remote.serve import build_console_dependencies
from hermes_orchestrator.role_bindings import (
    ProjectRoleBindings,
    RoleBindingOverride,
    RoleBindingsConfig,
)
from hermes_orchestrator.role_topology import topology_from_legacy_defaults
from tests.remote.test_auth import FakeKeychain

REMOTE_SERVICE = "hermes-orchestrator-remote"
CLIENT_ADDRESS = ("127.0.0.1", 9999)
USER_AGENT = "operator-console"
FINGERPRINT = f"{CLIENT_ADDRESS[0]}|{USER_AGENT}"
REPO_ROOT = Path(__file__).resolve().parents[2]

GITHUB_REPOS = {
    "alpha": "acme/alpha-profile-rollout",
    "beta": "acme/beta-profile-rollout",
}

# Distinct, schema-shaped identities.
ALPHA_CELL = "0b7e2f10-1c1d-4a55-9f3a-6f7a1a2b3c01"
BETA_CELL = "5d9c4e21-7a3b-4f6e-8c2d-9e0f1a2b3c02"
DELTA_CELL = "8e1f5a32-2b4c-4d7e-9a3b-0c1d2e3f4a03"
PAUSED_CELL = "3a4b5c6d-7e8f-4a0b-8c1d-2e3f4a5b6c07"
FAILED_CELL = "c0ffee00-0000-4000-8000-000000000004"
ALPHA_OLD_REVIEWER = "reviewer-seat:alpha"
ALPHA_THREAD = "019b0a1c-2d3e-7f40-8a1b-2c3d4e5f6a08"
BETA_THREAD = "019a7f3e-5b2c-7d41-a8e9-3c6b0f1d2e05"
GAMMA_THREAD = "019a8e2d-4c3b-7a52-b9f0-4d7c1e2f3a06"
EPSILON_TEAM_THREAD = "019a0000-1111-7222-8333-444455556666"
EPSILON_CHANNEL_THREAD = "019a9999-8888-7777-8666-555544443333"

# Values that must never reach any rendered surface.
SECRET_INSTRUCTIONS = "sk-live-DO-NOT-RENDER-4242"
SECRET_PROFILE_ALIAS = "max-private-alias-7331"


def _snapshot_json(role: str, runtime: str, model: str) -> str:
    return json.dumps(
        {
            "binding": {
                "capabilities": ["structured-control"],
                "max_slices": 6 if role == "implementer" else None,
                "model": model,
                "runtime": runtime,
            },
            "goal": f"goal text {SECRET_INSTRUCTIONS}",
            "instructions": f"# prompt\n{SECRET_INSTRUCTIONS}",
        },
        sort_keys=True,
    )


SNAPSHOTS = {
    "hash-orch-sol": ("portfolio-orchestrator-v1", "orchestrator", "hermes",
                      "gpt-5.6-sol"),
    "hash-impl-fable": ("project-implementer-v1", "implementer", "claude-code",
                        "fable"),
    "hash-impl-opus": ("project-implementer-v1", "implementer", "claude-code",
                       "opus"),
    "hash-merger-opus": ("bounded-merger-v1", "merger", "claude-code", "opus"),
    "hash-merger-sol": ("bounded-merger-v1", "merger", "codex", "gpt-5.6-sol"),
}


def _insert(connection, table: str, **values: object) -> None:
    columns = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    connection.execute(
        f"INSERT INTO {table}({columns}) VALUES ({marks})", tuple(values.values())
    )


def _package(connection, seat_id: str, generation: int, content_hash: str,
             bound_at: str) -> None:
    _insert(connection, "seat_package_bindings", seat_id=seat_id,
            generation=generation, content_hash=content_hash, bound_at=bound_at)


def _cell(connection, cell_id: str, project_key: str, lane: str, state: str) -> None:
    _insert(connection, "project_cells", cell_id=cell_id, project_key=project_key,
            state=state, profile_alias=SECRET_PROFILE_ALIAS,
            session_id=f"session-{cell_id[:8]}",
            created_at="2026-09-21T00:00:00+00:00",
            updated_at="2026-09-22T00:00:00+00:00", lane_role=lane)


def _worker(connection, cell_id: str, generation: int, state: str,
            bound_at: str) -> None:
    _insert(connection, "worker_bindings",
            binding_id=f"wb-{cell_id[:8]}-{generation}", cell_id=cell_id,
            generation=generation, session_id=f"session-{cell_id[:8]}-{generation}",
            profile_alias=SECRET_PROFILE_ALIAS, state=state, bound_at=bound_at)


def _surface(connection, role: str, generation: int, state: str, created_at: str,
             *, cell_id: str | None = None, project_key: str | None = None,
             lane: str = "development") -> None:
    _insert(connection, "cmux_surface_bindings",
            binding_id=f"sb-{role}-{cell_id or 'orch'}-{generation}", role=role,
            project_key=project_key, cell_id=cell_id,
            session_id=f"session-{(cell_id or 'orch')[:8]}-{generation}",
            profile_alias=SECRET_PROFILE_ALIAS, workspace_uuid="ws-fixture",
            surface_uuid=f"surface-{generation}", generation=generation,
            state=state, created_at=created_at, updated_at=created_at,
            lane_role=lane)


def _channel(connection, project_key: str, thread_id: str, generation: int,
             state: str) -> None:
    _insert(connection, "reviewer_channels", project_key=project_key,
            thread_id=thread_id, generation=generation, state=state,
            created_at="2026-09-10T00:00:00+00:00",
            updated_at="2026-09-23T00:00:00+00:00")


def _team(connection, project_key: str, generation: int, state: str,
          fable_cell: str | None, thread: str | None,
          sol_generation: int | None) -> None:
    _insert(connection, "project_teams", project_key=project_key,
            generation=generation, state=state,
            repo_path=f"/fixture/{project_key}", integration_branch="main",
            fable_cell_id=fable_cell, fable_profile_alias=SECRET_PROFILE_ALIAS,
            sol_thread_id=thread, sol_generation=sol_generation,
            sol_model="gpt-5.6-sol", created_at="2026-09-21T00:00:00+00:00",
            updated_at="2026-09-22T12:00:00+00:00")


def _seed(database: Database) -> None:
    with database.transaction() as c:
        for content_hash, (package_id, role, runtime, model) in SNAPSHOTS.items():
            _insert(c, "role_package_snapshots", content_hash=content_hash,
                    package_id=package_id, role=role,
                    canonical_json=_snapshot_json(role, runtime, model),
                    created_at="2026-09-20T00:00:00+00:00")

        # Orchestrator: generation 38 live; its package is resolved just
        # before the surface opens, as the real launch does.
        _surface(c, "orchestrator", 37, "stale", "2026-09-22T14:56:54.030708+00:00")
        _surface(c, "orchestrator", 38, "active", "2026-09-22T19:29:57.019569+00:00")
        _package(c, "orchestrator", 37, "hash-orch-sol",
                 "2026-09-22T14:56:53.054078+00:00")
        _package(c, "orchestrator", 38, "hash-orch-sol",
                 "2026-09-22T19:29:55.029360+00:00")

        # alpha Builder: generation 3 ran fable, live generation 4 was
        # launched on opus (package bound 3 ms after the generation).
        # Desired for alpha is fable-next -- ahead of effective.
        _cell(c, ALPHA_CELL, "alpha", "development", "active")
        _worker(c, ALPHA_CELL, 3, "retired", "2026-09-22T04:22:38.786269+00:00")
        _worker(c, ALPHA_CELL, 4, "active", "2026-09-23T04:36:54.027171+00:00")
        _surface(c, "lead", 4, "active", "2026-09-23T04:36:55.000000+00:00",
                 cell_id=ALPHA_CELL, project_key="alpha")
        _package(c, ALPHA_CELL, 3, "hash-impl-fable",
                 "2026-09-22T04:22:38.789736+00:00")
        _package(c, ALPHA_CELL, 4, "hash-impl-opus",
                 "2026-09-23T04:36:54.030654+00:00")
        # alpha harness lane is paused: listed with its state, not walked.
        _cell(c, PAUSED_CELL, "alpha", "harness", "paused")

        # alpha's reviewer switched kinds: the seat reviewer's generation 7
        # package is history; the live channel and the team name a Codex
        # thread at generation 8.
        _package(c, ALPHA_OLD_REVIEWER, 7, "hash-merger-opus",
                 "2026-09-22T23:27:38.182378+00:00")
        _channel(c, "alpha", ALPHA_THREAD, 8, "ready")
        _package(c, ALPHA_THREAD, 8, "hash-merger-sol",
                 "2026-09-23T01:00:00.000000+00:00")
        _team(c, "alpha", 4, "superseded", None, ALPHA_OLD_REVIEWER, 7)
        _team(c, "alpha", 5, "ready", ALPHA_CELL, ALPHA_THREAD, 8)

        # beta Builder: live generation 2 began 2026-09-20 but its only
        # package row was written two days later -- the back-fill from
        # the then-current configuration.
        _cell(c, BETA_CELL, "beta", "development", "active")
        _worker(c, BETA_CELL, 2, "active", "2026-09-20T10:00:00.000000+00:00")
        _surface(c, "lead", 2, "active", "2026-09-20T10:00:01.000000+00:00",
                 cell_id=BETA_CELL, project_key="beta")
        _package(c, BETA_CELL, 2, "hash-impl-fable",
                 "2026-09-22T22:39:15.217688+00:00")
        _channel(c, "beta", BETA_THREAD, 2, "ready")
        _package(c, BETA_THREAD, 2, "hash-merger-sol",
                 "2026-09-22T21:10:00.500000+00:00")
        _team(c, "beta", 2, "ready", BETA_CELL, BETA_THREAD, 2)
        _cell(c, FAILED_CELL, "beta", "harness", "failed")

        # delta Builder: live generation 2 has NO package row; only the
        # previous generation's (opus) does.
        _cell(c, DELTA_CELL, "delta", "development", "active")
        _worker(c, DELTA_CELL, 1, "retired", "2026-09-18T00:00:00.000000+00:00")
        _worker(c, DELTA_CELL, 2, "active", "2026-09-22T00:00:00.000000+00:00")
        _surface(c, "lead", 2, "active", "2026-09-22T00:00:01.000000+00:00",
                 cell_id=DELTA_CELL, project_key="delta")
        _package(c, DELTA_CELL, 1, "hash-impl-opus",
                 "2026-09-18T00:00:00.002000+00:00")

        # gamma: reviewer channel uncertain -- not running.
        _channel(c, "gamma", GAMMA_THREAD, 1, "uncertain")
        _package(c, GAMMA_THREAD, 1, "hash-merger-sol",
                 "2026-09-13T18:07:31.852390+00:00")
        _team(c, "gamma", 1, "sol_bound", None, GAMMA_THREAD, 1)

        # epsilon: the team still names a thread the live channel replaced.
        _channel(c, "epsilon", EPSILON_CHANNEL_THREAD, 2, "ready")
        _package(c, EPSILON_CHANNEL_THREAD, 2, "hash-merger-sol",
                 "2026-09-22T00:00:00.000000+00:00")
        _team(c, "epsilon", 1, "sol_bound", None, EPSILON_TEAM_THREAD, 1)


def _topology_with_tier():
    """The legacy-default topology with the implementer template put on the
    ``opus`` tier and a profile constraint, as the committed roles.yaml
    does, so tier/effort display and constraint redaction are exercised."""

    topology = topology_from_legacy_defaults(["alpha", "beta"])
    templates = dict(topology.templates)
    templates["implementer"] = dataclasses.replace(
        templates["implementer"], model_tier="opus", profile_constraint="max-*"
    )
    return dataclasses.replace(topology, templates=templates)


def _settings(root: Path) -> Settings:
    config = root / "config"
    config.mkdir(parents=True, exist_ok=True)
    shutil.copy(REPO_ROOT / "config" / "model-tiers.yaml", config / "model-tiers.yaml")
    return Settings(
        repo_root=root,
        state_dir=root / "state",
        projects={},
        policy=PolicyConfig(),
        roles=RoleBindingsConfig(
            projects={
                "alpha": ProjectRoleBindings(
                    implementer=RoleBindingOverride(model="fable-next"),
                    merger=RoleBindingOverride(runtime="claude-code", model="opus"),
                ),
                "beta": ProjectRoleBindings(
                    implementer=RoleBindingOverride(model="fable"),
                ),
            }
        ),
        topology=_topology_with_tier(),
    )


@dataclass
class Wiring:
    dependencies: RemoteDependencies
    database: Database
    cookie: str

    def client(self, *, cookie: bool = True) -> httpx.AsyncClient:
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(
                create_operations_app(self.dependencies), client=CLIENT_ADDRESS
            ),
            base_url="http://testserver",
            headers={"user-agent": USER_AGENT},
        )
        if cookie:
            client.cookies.set(SESSION_COOKIE_NAME, self.cookie)
        return client


def _wire(
    database: Database,
    root: Path,
    keychain: FakeKeychain,
    *,
    settings: bool = True,
    cmux: bool = False,
) -> Wiring:
    """``cmux``: configure ``config/cmux.yaml`` -- the precondition of the
    daemon's selected-workers driver, so a selected-workers apply is
    accepted (INFRA-515)."""

    kwargs: dict[str, object] = {}
    if settings:
        base = _settings(root)
        kwargs["settings"] = (
            base.model_copy(update={"cmux": CmuxRuntimeConfig(cli=["cmux"])})
            if cmux
            else base
        )
    dependencies = build_console_dependencies(
        database=database,
        github_repos=GITHUB_REPOS,
        playbook_path=root / "playbooks.yaml",
        secret_store=keychain,
        **kwargs,
    )
    cookie = dependencies.sessions.create(FINGERPRINT).value
    return Wiring(dependencies=dependencies, database=database, cookie=cookie)


@pytest.fixture
def keychain() -> FakeKeychain:
    store = FakeKeychain()
    store.create(REMOTE_SERVICE, "session-signing", "signing-secret-for-tests")
    return store


@pytest.fixture
def wiring(tmp_path: Path, keychain: FakeKeychain) -> Iterator[Wiring]:
    database = Database.open(tmp_path / "state.db")
    _seed(database)
    try:
        yield _wire(database, tmp_path, keychain)
    finally:
        database.close()


async def _get(wiring: Wiring, path: str, *, cookie: bool = True) -> httpx.Response:
    client = wiring.client(cookie=cookie)
    try:
        return await client.get(path)
    finally:
        await client.aclose()


async def _body(wiring: Wiring) -> dict:
    response = await _get(wiring, "/api/profile-rollout")
    assert response.status_code == 200
    return response.json()


def _by_seat(body: dict) -> dict[str, dict]:
    return {item["seat_id"]: item for item in body["workers"]}


@pytest.mark.asyncio
async def test_desired_ahead_of_the_live_generation_is_not_adopted(
    wiring: Wiring,
) -> None:
    alpha = _by_seat(await _body(wiring))[ALPHA_CELL]
    assert alpha["desired"] == {"runtime": "claude-code", "model": "fable-next"}
    # The LIVE generation (4, opus), never the older fable generation.
    assert alpha["generation"] == 4
    assert alpha["effective"] == {"runtime": "claude-code", "model": "opus"}
    assert alpha["observation"] == "launched_package"
    assert alpha["adoption"] == "not_adopted"
    assert alpha["lifecycle_state"] == "active"
    assert alpha["effective_revision"] is None
    assert datetime.fromisoformat(alpha["package_bound_at"]) == datetime.fromisoformat(
        "2026-09-23T04:36:54.030654+00:00"
    )


@pytest.mark.asyncio
async def test_live_generation_without_a_package_row_is_unobserved(
    wiring: Wiring,
) -> None:
    delta = _by_seat(await _body(wiring))[DELTA_CELL]
    assert delta["generation"] == 2
    assert delta["effective"] is None  # generation 1's opus is NOT shown
    assert delta["observation"] == "no_package_for_generation"
    assert delta["adoption"] == "unobserved"


@pytest.mark.asyncio
async def test_back_filled_package_is_unobserved(wiring: Wiring) -> None:
    beta = _by_seat(await _body(wiring))[BETA_CELL]
    # The back-filled row happens to equal desired; it must not read adopted.
    assert beta["desired"]["model"] == "fable"
    assert beta["effective"] is None
    assert beta["observation"] == "backfilled_package"
    assert beta["adoption"] == "unobserved"


@pytest.mark.asyncio
async def test_orchestrator_with_no_active_surface_is_not_running(
    wiring: Wiring,
) -> None:
    assert _by_seat(await _body(wiring))["orchestrator"]["adoption"] == "adopted"
    with wiring.database.transaction() as connection:
        connection.execute(
            "UPDATE cmux_surface_bindings SET state = 'lost' "
            "WHERE role = 'orchestrator' AND generation = 38"
        )
    orchestrator = _by_seat(await _body(wiring))["orchestrator"]
    assert orchestrator["effective"] is None
    assert orchestrator["observation"] == "not_running"
    assert orchestrator["adoption"] == "not_running"
    assert orchestrator["lifecycle_state"] == "lost"


@pytest.mark.asyncio
async def test_reviewer_that_switched_kinds_uses_the_team_thread(
    wiring: Wiring,
) -> None:
    body = await _body(wiring)
    workers = _by_seat(body)
    # The old seat reviewer's package is history, not a current worker.
    assert ALPHA_OLD_REVIEWER not in workers
    duos = {duo["project_key"]: duo for duo in body["duos"]}
    assert set(duos) == {"alpha", "beta", "gamma", "epsilon"}

    alpha = duos["alpha"]
    assert alpha["team_generation"] == 5
    assert alpha["implementer"]["seat_id"] == ALPHA_CELL
    reviewer = alpha["reviewer"]
    assert reviewer["seat_id"] == ALPHA_THREAD
    assert reviewer["generation"] == 8
    assert reviewer["effective"] == {"runtime": "codex", "model": "gpt-5.6-sol"}
    assert reviewer["desired"] == {"runtime": "claude-code", "model": "opus"}
    assert reviewer["adoption"] == "not_adopted"
    assert reviewer["lifecycle_state"] == "ready"

    assert duos["beta"]["reviewer"]["adoption"] == "adopted"
    assert duos["gamma"]["implementer"] is None
    assert duos["gamma"]["reviewer"]["adoption"] == "not_running"
    epsilon = duos["epsilon"]["reviewer"]
    assert epsilon["seat_id"] == EPSILON_TEAM_THREAD
    assert epsilon["observation"] == "team_reviewer_mismatch"
    assert epsilon["effective"] is None


@pytest.mark.asyncio
async def test_non_active_cells_are_listed_with_their_state(wiring: Wiring) -> None:
    workers = _by_seat(await _body(wiring))
    paused = workers[PAUSED_CELL]
    assert paused["lifecycle_state"] == "paused"
    assert paused["role"] == "harness"
    assert paused["observation"] == "cell_not_walked"
    assert paused["adoption"] == "unobserved"
    assert FAILED_CELL not in workers


@pytest.mark.asyncio
async def test_profile_templates_and_missing_owner_operations(wiring: Wiring) -> None:
    body = await _body(wiring)
    assert body["topology_loaded"] is True
    assert body["topology_invalid"] is False
    assert body["desired_revision"] is None
    assert body["new_duo_revision"] is None
    assert body["rollouts"] == []
    assert body["scope_revisions"] == [
        {"scope": "future_workers", "revision_id": None, "rollout_id": None,
         "status": None},
        {"scope": "new_duo_pairs", "revision_id": None, "rollout_id": None,
         "status": None},
    ]
    templates = {item["template"]: item for item in body["templates"]}
    assert templates["implementer"] == {
        "template": "implementer",
        "role": "implementer",
        "runtime": "claude-code",
        "model": "fable",
        "model_tier": "opus",
        "effort": "medium",  # config/model-tiers.yaml's opus tier
        "provider": None,
    }
    assert templates["merger"]["effort"] is None
    assert [scope["name"] for scope in body["scopes"]] == [
        "future_workers",
        "new_duo_pairs",
        "selected_workers",
        "orchestrator_replacement",
    ]
    # INFRA-513/515/516: every scope is delivered, the orchestrator
    # replacement included.
    assert [scope["available"] for scope in body["scopes"]] == [
        True, True, True, True
    ]
    assert [scope["needs"] for scope in body["scopes"]] == [None] * 4
    operations = {item["name"]: item for item in body["operations"]}
    for name in ("validate", "retry", "revert", "rollout_status",
                 "desired_revision", "effective_revision"):
        assert operations[name]["available"] is True
        assert operations[name]["needs"] is None


@pytest.mark.asyncio
async def test_no_profile_secret_or_prompt_text_reaches_either_surface(
    wiring: Wiring,
) -> None:
    api = await _get(wiring, "/api/profile-rollout")
    page = await _get(wiring, "/console/profiles")
    assert page.status_code == 200
    for text in (api.text, page.text):
        assert SECRET_INSTRUCTIONS not in text
        assert SECRET_PROFILE_ALIAS not in text
        assert "session-" not in text
        assert "/fixture/" not in text
        assert "max-*" not in text


@pytest.mark.asyncio
async def test_console_page_never_labels_the_old_worker_as_running_desired(
    wiring: Wiring,
) -> None:
    response = await _get(wiring, "/console/profiles")
    assert response.status_code == 200
    page = html.unescape(response.text)
    assert (
        "not adopted — still running opus; desired fable-next is not running "
        "on this worker"
    ) in page
    assert "running claude-code / fable-next" not in page
    assert "not observed — no package recorded for the live generation" in page
    assert "back-filled later from configuration" in page
    assert "not observed — cell is not active" in page
    # INFRA-513/515/516: every scope is enabled, the orchestrator
    # replacement included.
    assert '<input type="radio" name="scope" value="future_workers">' in page
    assert '<input type="radio" name="scope" value="new_duo_pairs">' in page
    assert '<input type="radio" name="scope" value="selected_workers">' in page
    assert "profile-driven worker replacement" not in page
    assert (
        '<input type="radio" name="scope" value="orchestrator_replacement">'
    ) in page
    assert "unavailable: needs INFRA-281" not in page
    assert (
        "Future workers desired revision: base configuration (no profile "
        "revision)"
    ) in page
    assert "No rollouts recorded." in page
    status = await _get(wiring, "/console")
    assert 'href="/console/profiles"' in status.text


@pytest.mark.asyncio
async def test_reads_write_nothing_and_survive_a_restart(
    tmp_path: Path, keychain: FakeKeychain
) -> None:
    path = tmp_path / "state.db"
    database = Database.open(path)
    _seed(database)
    try:
        wiring = _wire(database, tmp_path, keychain)
        events_before = database.scalar("SELECT count(*) FROM events")
        changes_before = database._connection.total_changes
        first = await _body(wiring)
        await _get(wiring, "/console/profiles")
        second = await _body(wiring)
        assert database._connection.total_changes == changes_before
        assert database.scalar("SELECT count(*) FROM events") == events_before
        assert first == second
    finally:
        database.close()

    reopened = Database.open(path)
    try:
        after_restart = await _body(_wire(reopened, tmp_path, keychain))
    finally:
        reopened.close()
    assert after_restart == first
    assert _by_seat(after_restart)[ALPHA_CELL]["adoption"] == "not_adopted"


@pytest.mark.asyncio
async def test_unrecognized_launched_values_render_as_a_placeholder(
    wiring: Wiring,
) -> None:
    with wiring.database.transaction() as connection:
        connection.execute(
            "UPDATE role_package_snapshots SET canonical_json = ? "
            "WHERE content_hash = 'hash-impl-opus'",
            (_snapshot_json("implementer", "claude-code", "opus <script>"),),
        )
    alpha = _by_seat(await _body(wiring))[ALPHA_CELL]
    assert alpha["effective"]["model"] == "unrecognized"
    assert alpha["adoption"] == "unobserved"
    assert "<script>" not in (await _get(wiring, "/console/profiles")).text


@pytest.mark.asyncio
async def test_refusals_are_static_codes(wiring: Wiring) -> None:
    anonymous = await _get(wiring, "/api/profile-rollout", cookie=False)
    assert anonymous.status_code == 401
    assert anonymous.json() == {"code": "unauthorized"}

    unwired = dataclasses.replace(
        wiring,
        dependencies=dataclasses.replace(wiring.dependencies, profile_rollout=None),
    )
    api = await _get(unwired, "/api/profile-rollout")
    assert api.status_code == 503
    assert api.json() == {"code": "profile_rollout_unavailable"}
    page = await _get(unwired, "/console/profiles")
    assert page.status_code == 503
    assert "profile_rollout_unavailable" in page.text

    class Broken:
        def snapshot(self):
            raise RuntimeError("internal detail must not render")

    broken = dataclasses.replace(
        wiring,
        dependencies=dataclasses.replace(wiring.dependencies, profile_rollout=Broken()),
    )
    failed = await _get(broken, "/api/profile-rollout")
    assert failed.status_code == 503
    assert failed.json() == {"code": "profile_rollout_failed"}
    failed_page = await _get(broken, "/console/profiles")
    assert failed_page.status_code == 503
    assert "internal detail" not in failed_page.text


@pytest.mark.asyncio
async def test_composition_without_settings_resolves_legacy_defaults(
    tmp_path: Path, keychain: FakeKeychain
) -> None:
    database = Database.open(tmp_path / "state.db")
    _seed(database)
    try:
        body = await _body(_wire(database, tmp_path, keychain, settings=False))
    finally:
        database.close()
    assert body["topology_loaded"] is False
    assert body["templates"] == []
    alpha = _by_seat(body)[ALPHA_CELL]
    assert alpha["desired"]["model"] == "fable"  # legacy implementer default
    assert alpha["adoption"] == "not_adopted"
