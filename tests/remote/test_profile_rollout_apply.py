"""INFRA-513: the INFRA-355 acceptance journey on a fixture instance.

Everything goes through the production entry points: ``GET
/console/profiles`` (validate), the existing console prepare/confirm
routes for ``profile-apply``/``profile-revert``/``profile-retry`` (which
execute the ``profile_*`` Hermes commands through ``InstanceProfiles``),
``GET /api/profile-rollout`` and ``/api/profile-rollout/validate`` -- all
on the app ``create_operations_app`` builds from
``build_console_dependencies``. Worker launches go through the production
``SeatPackageBinder`` over the same database, and the effective side is
read back only from the launched packages.

The fixture is INFRA-355's (``tests/remote/test_profile_rollout.py``):
alpha's Builder runs generation 4 on ``opus`` while its configuration
asks for ``fable-next``.
"""

from __future__ import annotations

import html
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode

import httpx
import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.instance_profiles import InstanceProfiles
from hermes_orchestrator.role_packages import RolePackageStore
from hermes_orchestrator.seat_packages import SeatPackageBinder
from tests.remote.test_auth import FakeKeychain
from tests.remote.test_profile_rollout import (
    ALPHA_CELL,
    SECRET_INSTRUCTIONS,
    SECRET_PROFILE_ALIAS,
    Wiring,
    _body,
    _by_seat,
    _get,
    _seed,
    _settings,
    _wire,
    keychain,  # noqa: F401  (pytest fixture)
)

REPO_ROOT = Path(__file__).resolve().parents[2]
ZETA_CELL = "9b8a7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c61"
ZETA_THREAD = "019c2d3e-4f5a-7b60-9c71-3d4e5f6a7b82"


def _hidden(page: str, name: str) -> str:
    match = re.search(rf'name="{name}" value="([^"]*)"', page)
    assert match is not None, name
    return match.group(1)


def _prompt(name: str, *, repo_root: Path, state_dir: Path) -> Path:
    return REPO_ROOT / "prompts" / name


def _binder(database: Database, root: Path) -> SeatPackageBinder:
    return SeatPackageBinder(
        RolePackageStore(database), settings=_settings(root), prompt_resolver=_prompt
    )


def _writes(database: Database) -> tuple[int, int]:
    return (
        database._connection.total_changes,
        int(database.scalar("SELECT count(*) FROM events")),
    )


async def _run(
    client: httpx.AsyncClient, slug: str, csrf: str, fields: dict[str, str]
) -> tuple[str, str]:
    """Prepare and confirm one console action; the result page and the
    confirm form (for replay)."""

    prepared = await client.post(
        f"/console/actions/{slug}/prepare",
        data={"csrf": csrf, "target": "instance", **fields},
    )
    assert prepared.status_code == 200, prepared.text
    phrase = {
        "profile-apply": "PROFILE_APPLY INSTANCE",
        "profile-retry": "PROFILE_RETRY INSTANCE",
        "profile-revert": "PROFILE_REVERT INSTANCE",
    }[slug]
    assert phrase in prepared.text
    confirmed = await client.post(
        f"/console/actions/{slug}/confirm",
        data={
            "confirmation_id": _hidden(prepared.text, "confirmation_id"),
            "confirmation_phrase": phrase,
            "idempotency_key": _hidden(prepared.text, "idempotency_key"),
            "csrf": _hidden(prepared.text, "csrf"),
        },
    )
    assert confirmed.status_code == 200, confirmed.text
    return confirmed.text, prepared.text


def _launch_lane(
    database: Database,
    binder: SeatPackageBinder,
    cell_id: str,
    project_key: str,
    generation: int,
) -> None:
    """A new Builder generation as the launch path commits it: the worker
    generation and its surface, then the package bound for it."""

    stamp = datetime.now(UTC).isoformat()
    with database.transaction() as c:
        c.execute(
            "INSERT OR IGNORE INTO project_cells(cell_id, project_key, state, "
            "profile_alias, session_id, created_at, updated_at, lane_role) "
            "VALUES (?, ?, 'active', ?, ?, ?, ?, 'development')",
            (
                cell_id,
                project_key,
                SECRET_PROFILE_ALIAS,
                f"session-{cell_id[:8]}",
                stamp,
                stamp,
            ),
        )
        c.execute(
            "UPDATE worker_bindings SET state = 'retired' WHERE cell_id = ?", (cell_id,)
        )
        c.execute(
            "UPDATE cmux_surface_bindings SET state = 'stale' WHERE cell_id = ?",
            (cell_id,),
        )
        c.execute(
            "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
            "session_id, profile_alias, state, bound_at) VALUES "
            "(?, ?, ?, ?, ?, 'active', ?)",
            (
                f"wb-{cell_id[:8]}-{generation}",
                cell_id,
                generation,
                f"session-{cell_id[:8]}-{generation}",
                SECRET_PROFILE_ALIAS,
                stamp,
            ),
        )
        c.execute(
            "INSERT INTO cmux_surface_bindings(binding_id, role, project_key, "
            "cell_id, session_id, profile_alias, workspace_uuid, surface_uuid, "
            "generation, state, created_at, updated_at, lane_role) VALUES "
            "(?, 'lead', ?, ?, ?, ?, 'ws-fixture', ?, ?, 'active', ?, ?, "
            "'development')",
            (
                f"sb-lead-{cell_id}-{generation}",
                project_key,
                cell_id,
                f"session-{cell_id[:8]}-{generation}",
                SECRET_PROFILE_ALIAS,
                f"surface-{generation}",
                generation,
                stamp,
                stamp,
            ),
        )
        assert (
            binder.bind_seat_in(c, cell_id, generation, project_key, "implementer")
            is not None
        )


@pytest.fixture
def wiring(tmp_path: Path, keychain: FakeKeychain):  # noqa: F811
    database = Database.open(tmp_path / "state.db")
    _seed(database)
    try:
        yield _wire(database, tmp_path, keychain)
    finally:
        database.close()


@pytest.mark.asyncio
async def test_validate_writes_nothing_and_types_every_refusal(
    wiring: Wiring,
) -> None:
    before = _writes(wiring.database)
    page = await _get(
        wiring, "/console/profiles?scope=future_workers&implementer_model=sonnet"
    )
    assert page.status_code == 200
    assert 'data-valid="true"' in page.text
    assert _hidden(page.text, "expected_revision") == "base"
    assert _hidden(page.text, "implementer_model") == "sonnet"

    for query, code in (
        ("scope=future_workers&implementer_model=gpt+5+%3Cx%3E", "invalid_model"),
        ("scope=new_duo_pairs&implementer_model=fable-next", "unknown_model"),
    ):
        refused = await _get(wiring, f"/console/profiles?{query}")
        assert refused.status_code == 200
        assert 'data-valid="false"' in refused.text
        assert code in refused.text
        assert "rollout-apply" not in refused.text
        assert "&lt;x&gt;" not in refused.text and "<x>" not in refused.text

    # INFRA-516: the orchestrator scope validates against the orchestrator
    # role; this fixture configures none, so it refuses, typed.
    orchestrator = await _get(
        wiring,
        "/console/profiles?scope=orchestrator_replacement&implementer_model=sonnet",
    )
    assert orchestrator.status_code == 200
    assert 'data-valid="false"' in orchestrator.text
    assert "orchestrator_unconfigured (orchestrator)" in orchestrator.text
    assert 'name="expected_generation"' not in orchestrator.text

    api = await _get(
        wiring,
        "/api/profile-rollout/validate?scope=new_duo_pairs&implementer_model=opus",
    )
    assert api.json() == {
        "scope": "new_duo_pairs",
        "implementer_model": "opus",
        "valid": True,
        "revision_id": api.json()["revision_id"],
        "expected_revision": "base",
        "expected_generation": None,
        "issues": [],
    }
    extra = await _get(wiring, "/api/profile-rollout/validate?scope=x&runtime=codex")
    assert extra.status_code == 400
    assert _writes(wiring.database) == before


@pytest.mark.asyncio
async def test_acceptance_journey_change_model_launch_new_duo_and_revert(
    wiring: Wiring,
    tmp_path: Path,
    keychain: FakeKeychain,  # noqa: F811
) -> None:
    database = wiring.database
    binder = _binder(database, tmp_path)
    client = wiring.client()
    try:
        # 1. Change the Builder model for future workers.
        page = await client.get(
            "/console/profiles?scope=future_workers&implementer_model=sonnet"
        )
        csrf = _hidden(page.text, "csrf")
        result, prepared = await _run(
            client,
            "profile-apply",
            csrf,
            {
                "scope": "future_workers",
                "implementer_model": "sonnet",
                "expected_revision": "base",
            },
        )
        assert "accepted" in result
        # Replaying the same confirmation converges on the same apply.
        replay = await client.post(
            "/console/actions/profile-apply/confirm",
            data={
                "confirmation_id": _hidden(prepared, "confirmation_id"),
                "confirmation_phrase": "PROFILE_APPLY INSTANCE",
                "idempotency_key": _hidden(prepared, "idempotency_key"),
                "csrf": _hidden(prepared, "csrf"),
            },
        )
        assert replay.status_code == 200 and "accepted" in replay.text
        assert database.scalar("SELECT count(*) FROM profile_rollouts") == 1
    finally:
        await client.aclose()

    body = await _body(wiring)
    revision = body["desired_revision"]
    assert revision and revision.startswith("pr-")
    [rollout] = body["rollouts"]
    assert (rollout["status"], rollout["current"], rollout["adopted_workers"]) == (
        "pending",
        True,
        0,
    )
    assert rollout["implementer_model"] == "sonnet"
    alpha = _by_seat(body)[ALPHA_CELL]
    # Desired moved; the running generation 4 is NOT labelled as running it.
    assert alpha["desired"] == {"runtime": "claude-code", "model": "sonnet"}
    assert alpha["desired_revision"] == revision
    assert alpha["effective"] == {"runtime": "claude-code", "model": "opus"}
    assert alpha["effective_revision"] is None
    assert alpha["adoption"] == "not_adopted"
    page = html.unescape((await _get(wiring, "/console/profiles")).text)
    assert (
        "not adopted — still running opus on revision base configuration (no "
        f"profile revision); desired sonnet on revision {revision} is not "
        "running on this worker"
    ) in page
    assert "running claude-code / sonnet" not in page

    # 2. Pending adoption survives a restart of the instance.
    database.close()
    reopened = Database.open(tmp_path / "state.db")
    try:
        restarted = _wire(reopened, tmp_path, keychain)
        after = await _body(restarted)
        assert after["rollouts"] == body["rollouts"]
        assert _by_seat(after)[ALPHA_CELL]["adoption"] == "not_adopted"

        # 3. The next Builder generation launches on the revision; effective
        #    is what that launch recorded.
        binder = _binder(reopened, tmp_path)
        _launch_lane(reopened, binder, ALPHA_CELL, "alpha", 5)
        launched = await _body(restarted)
        alpha = _by_seat(launched)[ALPHA_CELL]
        assert alpha["generation"] == 5
        assert alpha["effective"] == {"runtime": "claude-code", "model": "sonnet"}
        assert alpha["effective_revision"] == revision
        assert alpha["adoption"] == "adopted"
        [rollout] = launched["rollouts"]
        assert (rollout["status"], rollout["adopted_workers"]) == ("adopted", 1)

        # 4. Start a new duo pair on a selected revision.
        client = restarted.client()
        try:
            page = await client.get(
                "/console/profiles?scope=new_duo_pairs&implementer_model=haiku"
            )
            result, _ = await _run(
                client,
                "profile-apply",
                _hidden(page.text, "csrf"),
                {
                    "scope": "new_duo_pairs",
                    "implementer_model": "haiku",
                    "expected_revision": _hidden(page.text, "expected_revision"),
                },
            )
            assert "accepted" in result
        finally:
            await client.aclose()
        duo_revision = (await _body(restarted))["new_duo_revision"]
        assert duo_revision and duo_revision != revision
        with reopened.transaction() as c:
            # Commissioning zeta: Builder first, then its reviewer channel.
            binder.bind_seat_in(c, ZETA_CELL, 1, "zeta", "implementer")
        _launch_lane(reopened, binder, ZETA_CELL, "zeta", 1)
        stamp = datetime.now(UTC).isoformat()
        with reopened.transaction() as c:
            c.execute(
                "INSERT INTO reviewer_channels(project_key, thread_id, "
                "generation, state, created_at, updated_at) VALUES "
                "('zeta', ?, 1, 'ready', ?, ?)",
                (ZETA_THREAD, stamp, stamp),
            )
            binder.bind_seat_in(c, ZETA_THREAD, 1, "zeta", "merger")
            c.execute(
                "INSERT INTO project_teams(project_key, generation, state, "
                "repo_path, integration_branch, fable_generation, "
                "fable_cell_id, sol_thread_id, sol_generation, created_at, "
                "updated_at) VALUES ('zeta', 1, 'ready', '/fixture/zeta', "
                "'main', 1, ?, ?, 1, ?, ?)",
                (ZETA_CELL, ZETA_THREAD, stamp, stamp),
            )
        duos = {duo["project_key"]: duo for duo in (await _body(restarted))["duos"]}
        zeta = duos["zeta"]
        assert zeta["implementer"]["effective"]["model"] == "haiku"
        assert zeta["implementer"]["effective_revision"] == duo_revision
        assert zeta["reviewer"]["effective_revision"] == duo_revision
        assert zeta["implementer"]["adoption"] == "adopted"
        assert zeta["reviewer"]["adoption"] == "adopted"
        # The existing alpha duo was not touched by the new-duo apply.
        assert duos["alpha"]["implementer"]["effective_revision"] == revision
        current = {
            item["scope"]: item
            for item in (await _body(restarted))["rollouts"]
            if item["current"]
        }
        assert current["new_duo_pairs"]["status"] == "adopted"
        assert current["new_duo_pairs"]["adopted_duos"] == 1

        # 5. A stale apply refuses with zero owner writes.
        client = restarted.client()
        try:
            page = await client.get("/console/profiles")
            rollouts_before = reopened.scalar("SELECT count(*) FROM profile_rollouts")
            result, _ = await _run(
                client,
                "profile-apply",
                _hidden(page.text, "csrf"),
                {
                    "scope": "future_workers",
                    "implementer_model": "haiku",
                    "expected_revision": "base",
                },
            )
            assert "rejected" in result
            assert (
                reopened.scalar("SELECT count(*) FROM profile_rollouts")
                == rollouts_before
            )

            # 6. Revert future workers; the relaunched Builder keeps its
            #    recorded revision and is not relabelled.
            page = await client.get("/console/profiles")
            result, _ = await _run(
                client,
                "profile-revert",
                _hidden(page.text, "csrf"),
                {"rollout_id": str(rollout["rollout_id"])},
            )
            assert "accepted" in result
            page = await client.get("/console/profiles")
            result, _ = await _run(
                client,
                "profile-retry",
                _hidden(page.text, "csrf"),
                {"rollout_id": str(current["new_duo_pairs"]["rollout_id"])},
            )
            assert "accepted" in result
        finally:
            await client.aclose()
        reverted = await _body(restarted)
        assert reverted["desired_revision"] is None
        statuses = {item["rollout_id"]: item["status"] for item in reverted["rollouts"]}
        assert statuses[rollout["rollout_id"]] == "reverted"
        alpha = _by_seat(reverted)[ALPHA_CELL]
        assert alpha["desired"]["model"] == "fable-next"
        assert alpha["desired_revision"] is None
        assert alpha["effective_revision"] == revision
        assert alpha["adoption"] == "not_adopted"

        # 7. No secret, session, prompt or key reaches either surface.
        api = await _get(restarted, "/api/profile-rollout")
        page = await _get(restarted, "/console/profiles")
        for text in (api.text, page.text):
            assert SECRET_INSTRUCTIONS not in text
            assert SECRET_PROFILE_ALIAS not in text
            assert "session-" not in text
            assert "console-" not in text  # minted idempotency keys
            assert "/fixture/" not in text
    finally:
        reopened.close()


# ---------------------------------------------------------------------------
# Correction 3e61578c


def _package(database: Database, seat_id: str, generation: int) -> dict:
    row = database.execute(
        "SELECT canonical_json FROM role_package_snapshots JOIN "
        "seat_package_bindings USING (content_hash) "
        "WHERE seat_id = ? AND generation = ?",
        (seat_id, generation),
    ).fetchone()
    assert row is not None
    return json.loads(str(row[0]))["binding"]


def _commission_zeta(database: Database, binder: SeatPackageBinder) -> None:
    """zeta's Builder launches (commissioning a new duo), then its team is
    recorded, so later zeta launches are replacements, not a new pair."""

    _launch_lane(database, binder, ZETA_CELL, "zeta", 1)
    stamp = datetime.now(UTC).isoformat()
    with database.transaction() as c:
        c.execute(
            "INSERT INTO project_teams(project_key, generation, state, "
            "repo_path, integration_branch, fable_generation, fable_cell_id, "
            "created_at, updated_at) VALUES ('zeta', 1, 'fable_bound', "
            "'/fixture/zeta', 'main', 1, ?, ?, ?)",
            (ZETA_CELL, stamp, stamp),
        )


async def _console(
    client: httpx.AsyncClient, slug: str, fields: dict[str, str]
) -> str:
    # The page's csrf field only renders unconditionally once a rollout
    # exists (its per-item forms) or a validation query is present (the
    # apply form): the first apply on an empty instance needs the
    # validation query to see a csrf token at all.
    query = ""
    if "scope" in fields and "implementer_model" in fields:
        query = "?" + urlencode(
            {"scope": fields["scope"], "implementer_model": fields["implementer_model"]}
        )
    page = await client.get(f"/console/profiles{query}")
    result, _ = await _run(client, slug, _hidden(page.text, "csrf"), fields)
    return result


def _rollout_item(page: str, rollout_id: int) -> str:
    match = re.search(
        rf'<li class="rollout" data-rollout="{rollout_id}"[^>]*>.*?</li>',
        page,
        re.S,
    )
    assert match is not None, rollout_id
    return match.group(0)


def _profiles(database: Database, root: Path) -> InstanceProfiles:
    """The service the ``profile_*`` Hermes commands compose, for documents
    the console form cannot express (a per-project override)."""

    settings = _settings(root)
    return InstanceProfiles(
        database,
        roles=settings.roles,
        known_projects=tuple(settings.roles.projects),
        model_tiers_path=root / "config" / "model-tiers.yaml",
    )


@pytest.mark.asyncio
async def test_reverting_a_new_duo_rollout_re_pins_its_duos(
    wiring: Wiring, tmp_path: Path
) -> None:
    """Packet 1 (b): a duo pinned to a reverted new_duo_pairs rollout
    follows the revert (the console revert is the clearing path): its
    replacement resolves what a newly commissioned duo would."""

    database = wiring.database
    binder = _binder(database, tmp_path)
    client = wiring.client()
    try:
        assert "accepted" in await _console(
            client,
            "profile-apply",
            {
                "scope": "future_workers",
                "implementer_model": "sonnet",
                "expected_revision": "base",
            },
        )
        assert "accepted" in await _console(
            client,
            "profile-apply",
            {
                "scope": "new_duo_pairs",
                "implementer_model": "haiku",
                "expected_revision": "base",
            },
        )
        body = await _body(wiring)
        future_revision = body["desired_revision"]
        duo_revision = body["new_duo_revision"]
        _commission_zeta(database, binder)
        assert _package(database, ZETA_CELL, 1)["profile_revision"] == duo_revision
        [duo] = [
            item
            for item in body["rollouts"]
            if item["scope"] == "new_duo_pairs" and item["current"]
        ]
        assert "accepted" in await _console(
            client, "profile-revert", {"rollout_id": str(duo["rollout_id"])}
        )
    finally:
        await client.aclose()

    pin = database.execute(
        "SELECT r.reverts_rollout_id, p.revision_id FROM profile_duo_pins p "
        "JOIN profile_rollouts r USING (rollout_id) WHERE p.project_key = 'zeta'"
    ).fetchone()
    assert tuple(pin) == (duo["rollout_id"], None)
    _launch_lane(database, binder, ZETA_CELL, "zeta", 2)
    package = _package(database, ZETA_CELL, 2)
    assert (package["model"], package["profile_revision"]) == (
        "sonnet",
        future_revision,
    )
    zeta = {item["project_key"]: item for item in (await _body(wiring))["duos"]}[
        "zeta"
    ]
    assert zeta["implementer"]["desired_revision"] == future_revision
    assert zeta["implementer"]["adoption"] == "adopted"


@pytest.mark.asyncio
async def test_a_failed_pinned_revision_is_shown_and_retried_from_the_page(
    wiring: Wiring, tmp_path: Path
) -> None:
    """Packet 2: a pinned (no longer current) revision that fails at launch
    is shown as failed with a Retry control; the console retry clears it
    and the duo's next launch adopts it."""

    database = wiring.database
    binder = _binder(database, tmp_path)
    tiers = tmp_path / "config" / "model-tiers.yaml"
    original = tiers.read_text(encoding="utf-8")
    client = wiring.client()
    try:
        assert "accepted" in await _console(
            client,
            "profile-apply",
            {
                "scope": "new_duo_pairs",
                "implementer_model": "haiku",
                "expected_revision": "base",
            },
        )
        pinned = (await _body(wiring))["new_duo_revision"]
        _commission_zeta(database, binder)
        assert _package(database, ZETA_CELL, 1)["profile_revision"] == pinned
        assert "accepted" in await _console(
            client,
            "profile-apply",
            {
                "scope": "new_duo_pairs",
                "implementer_model": "sonnet",
                "expected_revision": pinned,
            },
        )
        [first] = [
            item
            for item in (await _body(wiring))["rollouts"]
            if item["revision_id"] == pinned
        ]
        assert first["current"] is False

        # The pinned model leaves config/model-tiers.yaml: zeta's
        # replacement launches base and records the pinned rollout failed.
        tiers.write_text(original.replace('model: "haiku"', 'model: "haiku-9"'))
        _launch_lane(database, binder, ZETA_CELL, "zeta", 2)
        assert "profile_revision" not in _package(database, ZETA_CELL, 2)
        [shown] = [
            item
            for item in (await _body(wiring))["rollouts"]
            if item["rollout_id"] == first["rollout_id"]
        ]
        assert (shown["status"], shown["failure_reason"], shown["pinned_duos"]) == (
            "failed",
            "unknown_model",
            1,
        )
        item = _rollout_item(
            (await client.get("/console/profiles")).text, first["rollout_id"]
        )
        assert 'data-status="failed"' in item and "(unknown_model)" in item
        assert "1 duo(s) pinned" in item
        assert "/console/actions/profile-retry/prepare" in item
        assert "/console/actions/profile-revert/prepare" not in item

        # Fixing the tiers alone does not relabel it; the retry does.
        tiers.write_text(original)
        _launch_lane(database, binder, ZETA_CELL, "zeta", 3)
        assert "profile_revision" not in _package(database, ZETA_CELL, 3)
        assert "accepted" in await _console(
            client, "profile-retry", {"rollout_id": str(first["rollout_id"])}
        )
    finally:
        await client.aclose()
    [cleared] = [
        item
        for item in (await _body(wiring))["rollouts"]
        if item["rollout_id"] == first["rollout_id"]
    ]
    assert cleared["status"] != "failed" and cleared["failure_reason"] is None
    _launch_lane(database, binder, ZETA_CELL, "zeta", 4)
    package = _package(database, ZETA_CELL, 4)
    assert (package["model"], package["profile_revision"]) == ("haiku", pinned)
    zeta = {item["project_key"]: item for item in (await _body(wiring))["duos"]}[
        "zeta"
    ]
    assert zeta["implementer"]["effective_revision"] == pinned
    assert zeta["implementer"]["adoption"] == "adopted"


@pytest.mark.asyncio
async def test_current_rollouts_render_beyond_the_history_window(
    wiring: Wiring, tmp_path: Path
) -> None:
    """Packet 3: each scope's current rollout is read by id; the 20-row
    limit bounds the history only."""

    profiles = _profiles(wiring.database, tmp_path)
    duo = profiles.apply(
        scope="new_duo_pairs",
        document={"implementer": {"model": "haiku"}},
        expected_revision=None,
        idempotency_key="duo-1",
        requested_by="operator-test",
    ).rollout
    expected: str | None = None
    for index in range(22):
        expected = profiles.apply(
            scope="future_workers",
            document={"implementer": {"model": ("sonnet", "opus")[index % 2]}},
            expected_revision=expected,
            idempotency_key=f"future-{index}",
            requested_by="operator-test",
        ).rollout.revision_id
    assert len(profiles.rollouts()) == 20
    assert duo.rollout_id not in {item.rollout_id for item in profiles.rollouts()}

    body = await _body(wiring)
    assert body["new_duo_revision"] == duo.revision_id
    current = {item["scope"]: item for item in body["rollouts"] if item["current"]}
    assert current["new_duo_pairs"]["rollout_id"] == duo.rollout_id
    assert current["new_duo_pairs"]["status"] == "pending"
    page = (await _get(wiring, "/console/profiles")).text
    item = _rollout_item(page, duo.rollout_id)
    assert "/console/actions/profile-retry/prepare" in item
    assert "/console/actions/profile-revert/prepare" in item
    assert f'name="rollout_id" value="{duo.rollout_id}"' in item


@pytest.mark.asyncio
async def test_roles_status_and_the_page_agree_on_a_revision_only_change(
    wiring: Wiring, tmp_path: Path
) -> None:
    """Packet 5: a worker on the desired model but a different profile
    revision is not adopted -- in ``roles status`` and on the page."""

    from hermes_orchestrator.role_reconcile import reconcile_roles

    database = wiring.database
    binder = _binder(database, tmp_path)
    profiles = _profiles(database, tmp_path)
    first = profiles.apply(
        scope="future_workers",
        document={"implementer": {"model": "sonnet"}},
        expected_revision=None,
        idempotency_key="future-1",
        requested_by="operator-test",
    ).rollout
    _launch_lane(database, binder, ALPHA_CELL, "alpha", 5)
    second = profiles.apply(
        scope="future_workers",
        document={
            "implementer": {"model": "sonnet"},
            "projects": {"beta": {"implementer": {"model": "haiku"}}},
        },
        expected_revision=first.revision_id,
        idempotency_key="future-2",
        requested_by="operator-test",
    ).rollout
    assert second.revision_id != first.revision_id

    alpha = _by_seat(await _body(wiring))[ALPHA_CELL]
    assert alpha["desired"]["model"] == alpha["effective"]["model"] == "sonnet"
    assert (alpha["desired_revision"], alpha["effective_revision"]) == (
        second.revision_id,
        first.revision_id,
    )
    assert alpha["adoption"] == "not_adopted"

    view = reconcile_roles(
        database,
        _settings(tmp_path).topology,
        project_keys=["alpha"],
        now=datetime.now(UTC),
    )
    [row] = [
        item
        for item in view.roles
        if item.project_key == "alpha" and item.lane_role == "development"
    ]
    assert row.status != "adopted"
    assert row.desired["model"] == "sonnet"
    assert row.desired["profile_revision"] == second.revision_id
    assert "model:" not in row.reason
    assert (
        f"profile_revision: desired {second.revision_id} observed "
        f"{first.revision_id}"
    ) in row.reason
