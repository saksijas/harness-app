"""INFRA-515: profile rollout operation 5 -- replace selected workers.

Every write goes through a production entry point on a migrated temp
database: the ``/console/profiles`` page and the console prepare/confirm
routes for ``profile-apply``/``profile-retry``/``profile-revert`` (the
``profile_*`` Hermes commands over ``InstanceProfiles``), and
``InstanceProfiles.drive_workers`` -- the daemon maintenance step. The
owners (``request_checkpoint`` -> ``rotate-lead``, and
``ReviewSeatRecovery.replace``) are faked only at the
``WorkerReplacer`` boundary; a replacement is modelled by launching the
next generation through the production ``SeatPackageBinder``, so
adoption is always read back from the launched package.

The fixture is INFRA-355's: alpha's Builder runs generation 4
(``session-0b7e2f10-4``), alpha's Reviewer channel is at generation 8,
beta's Builder at generation 2.
"""

from __future__ import annotations

import asyncio
import html
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from hermes_orchestrator.db import Database
from hermes_orchestrator.instance_profiles import (
    InstanceProfiles,
    OwnerAnswer,
    ProfileRefused,
    WorkerTarget,
    parse_worker_tokens,
)
from hermes_orchestrator.remote.api import create_operations_app
from tests.remote.test_auth import FakeKeychain
from tests.remote.test_profile_rollout import (
    ALPHA_CELL,
    ALPHA_THREAD,
    BETA_CELL,
    BETA_THREAD,
    GAMMA_THREAD,
    Wiring,
    _body,
    _get,
    _seed,
    _wire,
    keychain,  # noqa: F401  (pytest fixture)
)
from tests.remote.test_profile_rollout_apply import (
    _binder,
    _hidden,
    _launch_lane,
    _package,
    _profiles,
    _rollout_item,
    _writes,
)

ALPHA_BUILDER = f"alpha|implementer|{ALPHA_CELL}|4"
ALPHA_REVIEWER = f"alpha|merger|{ALPHA_THREAD}|8"
BETA_BUILDER = f"beta|implementer|{BETA_CELL}|2"
SONNET = {"implementer": {"model": "sonnet"}}


@pytest.fixture
def wiring(tmp_path: Path, keychain: FakeKeychain):  # noqa: F811
    database = Database.open(tmp_path / "state.db")
    _seed(database)
    try:
        yield _wire(database, tmp_path, keychain, cmux=True)
    finally:
        database.close()


class Owners:
    """The ``WorkerReplacer`` port, faked at its external boundary: it
    records every exact target it is asked to replace and runs
    ``effect`` (a replacement, a crash, a refusal code)."""

    def __init__(self, effect: Callable[[WorkerTarget], str | None]) -> None:
        self.calls: list[WorkerTarget] = []
        self.effect = effect

    async def replace(self, target: WorkerTarget) -> OwnerAnswer:
        self.calls.append(target)
        return OwnerAnswer(self.effect(target))


def _launches(database: Database, root: Path) -> Callable[[WorkerTarget], None]:
    """An owner that replaces the worker: its next generation launches
    through the production binder (which runs launch-time selection)."""

    binder = _binder(database, root)

    def effect(target: WorkerTarget) -> None:
        _launch_lane(
            database, binder, target.seat_id, target.project_key, target.generation + 1
        )

    return effect


def _drive(profiles: InstanceProfiles, owners: Owners) -> list[tuple[str, Any]]:
    return asyncio.run(_adrive(profiles, owners))


async def _adrive(profiles: InstanceProfiles, owners: Owners) -> list[tuple[str, Any]]:
    steps = await profiles.drive_workers(owners)
    return [(step.status, step.code) for step in steps]


def _rows(database: Database) -> list[dict[str, Any]]:
    return [
        dict(row)
        for row in database.execute(
            "SELECT * FROM profile_rollouts ORDER BY rollout_id"
        ).fetchall()
    ]


async def _apply_from_page(
    client: httpx.AsyncClient, workers: list[str]
) -> tuple[httpx.Response, str]:
    """Open the page on the selected_workers scope, tick ``workers`` and
    prepare + confirm; the confirm response and the prepared page."""

    page = await client.get(
        "/console/profiles?scope=selected_workers&implementer_model=sonnet"
    )
    assert page.status_code == 200
    prepared = await client.post(
        "/console/actions/profile-apply/prepare",
        data={
            "csrf": _hidden(page.text, "csrf"),
            "target": "instance",
            "scope": "selected_workers",
            "implementer_model": "sonnet",
            "expected_revision": "",
            "workers": workers,
        },
    )
    assert prepared.status_code == 200, prepared.text
    assert "PROFILE_APPLY INSTANCE" in prepared.text
    return await _confirm(client, prepared.text), prepared.text


async def _confirm(client: httpx.AsyncClient, prepared: str) -> httpx.Response:
    return await client.post(
        "/console/actions/profile-apply/confirm",
        data={
            "confirmation_id": _hidden(prepared, "confirmation_id"),
            "confirmation_phrase": "PROFILE_APPLY INSTANCE",
            "idempotency_key": _hidden(prepared, "idempotency_key"),
            "csrf": _hidden(prepared, "csrf"),
        },
    )


async def _console(client: httpx.AsyncClient, slug: str, rollout_id: int) -> str:
    phrase = {
        "profile-retry": "PROFILE_RETRY INSTANCE",
        "profile-revert": "PROFILE_REVERT INSTANCE",
    }[slug]
    page = await client.get("/console/profiles")
    prepared = await client.post(
        f"/console/actions/{slug}/prepare",
        data={
            "csrf": _hidden(page.text, "csrf"),
            "target": "instance",
            "rollout_id": str(rollout_id),
        },
    )
    assert prepared.status_code == 200, prepared.text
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
    return confirmed.text


async def _local_get(wiring: Wiring, path: str) -> httpx.Response:
    """A request provably from this host (loopback client, the listener's
    own ``127.0.0.1:<port>`` authority): the /dashboard/api shape."""

    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(
            create_operations_app(wiring.dependencies),
            client=("127.0.0.1", 50224),
        ),
        base_url="http://127.0.0.1:8789",
    )
    try:
        return await client.get(path)
    finally:
        await client.aclose()


def _worker_view(body: dict, seat_id: str) -> dict:
    [view] = [item for item in body["rollouts"] if item["target_seat_id"] == seat_id]
    return view


@pytest.mark.asyncio
async def test_selecting_a_worker_replaces_exactly_it_and_converges(
    wiring: Wiring, tmp_path: Path
) -> None:
    database = wiring.database
    client = wiring.client()
    try:
        page = html.unescape(
            (
                await client.get(
                    "/console/profiles?scope=selected_workers&implementer_model=sonnet"
                )
            ).text
        )
        # The control is enabled and offers every live Builder/Reviewer.
        assert 'value="selected_workers"' in page
        for token in (ALPHA_BUILDER, ALPHA_REVIEWER, BETA_BUILDER):
            assert f'name="workers" value="{token}"' in page
        # An uncertain (not running) Reviewer cannot be selected.
        assert GAMMA_THREAD not in page.split("Workers to replace")[1]

        confirmed, prepared = await _apply_from_page(client, [ALPHA_BUILDER])
        assert confirmed.status_code == 200 and "accepted" in confirmed.text

        # Replaying the confirmation converges on the same apply: no write.
        before = database.scalar("SELECT count(*) FROM profile_rollouts")
        events = database.scalar(
            "SELECT count(*) FROM events WHERE aggregate_type = 'profile_rollout'"
        )
        replay = await _confirm(client, prepared)
        assert replay.status_code == 200 and "accepted" in replay.text
        assert database.scalar("SELECT count(*) FROM profile_rollouts") == before
        assert (
            database.scalar(
                "SELECT count(*) FROM events WHERE aggregate_type = 'profile_rollout'"
            )
            == events
        )
    finally:
        await client.aclose()

    # One schema-shaped row, bound to the exact worker and its session.
    [row] = _rows(database)
    assert row["scope"] == "selected_workers"
    assert (row["action"], row["state"], row["failure_reason"]) == (
        "apply",
        "pending",
        None,
    )
    assert row["revision_id"].startswith("pr-")
    assert row["previous_revision_id"] is None
    assert (
        row["target_project_key"],
        row["target_role"],
        row["target_seat_id"],
        row["target_generation"],
        row["target_session_id"],
    ) == ("alpha", "implementer", ALPHA_CELL, 4, "session-0b7e2f10-4")
    assert row["request_key"] and row["idempotency_key"] == (
        f"{row['request_key']}#{ALPHA_BUILDER}"
    )
    assert row["reverts_rollout_id"] is None
    revision = row["revision_id"]

    body = await _body(wiring)
    view = _worker_view(body, ALPHA_CELL)
    assert (view["status"], view["current"], view["target_generation"]) == (
        "pending",
        True,
        4,
    )
    # The broadcast desired revision is untouched by a worker rollout.
    assert body["desired_revision"] is None

    # The daemon step asks the owner to replace exactly that worker, and
    # only it; nothing is recorded until the replacement is observed.
    profiles = _profiles(database, tmp_path)
    owners = Owners(lambda target: None)
    assert await _adrive(profiles, owners) == [("replacing", None)]
    assert owners.calls == [
        WorkerTarget("alpha", "implementer", ALPHA_CELL, 4, "session-0b7e2f10-4")
    ]
    assert _rows(database)[0]["state"] == "pending"

    # The owner replaces it: generation 5 launches on the row's revision.
    owners.effect = _launches(database, tmp_path)
    assert await _adrive(profiles, owners) == [("replacing", None)]
    package = _package(database, ALPHA_CELL, 5)
    assert (package["model"], package["profile_revision"]) == ("sonnet", revision)
    assert await _adrive(profiles, owners) == [("done", None)]
    assert len(owners.calls) == 2

    # Converged: a repeat pass calls no owner and writes nothing.
    writes = _writes(database)
    assert await _adrive(profiles, owners) == []
    assert _writes(database) == writes and len(owners.calls) == 2

    view = _worker_view(await _body(wiring), ALPHA_CELL)
    assert view["status"] == "done"
    # The local-only /dashboard/api twin (what /dashboard renders).
    dashboard = await _local_get(wiring, "/dashboard/api/profile-rollout")
    assert dashboard.status_code == 200, dashboard.text
    assert _worker_view(dashboard.json(), ALPHA_CELL)["status"] == "done"
    item = _rollout_item(
        (await _get(wiring, "/console/profiles")).text, view["rollout_id"]
    )
    assert 'data-status="done"' in item and f'data-worker="{ALPHA_CELL}"' in item

    # Non-selected workers are untouched: beta's next Builder launches on
    # its own configuration, not the selected revision.
    _launch_lane(database, _binder(database, tmp_path), BETA_CELL, "beta", 3)
    assert "profile_revision" not in _package(database, BETA_CELL, 3)
    assert (
        database.scalar(
            "SELECT count(*) FROM seat_package_bindings WHERE seat_id IN (?, ?)",
            (ALPHA_THREAD, BETA_THREAD),
        )
        == 2
    )


@pytest.mark.asyncio
async def test_two_workers_get_distinct_rows_and_only_they_are_driven(
    wiring: Wiring, tmp_path: Path
) -> None:
    database = wiring.database
    client = wiring.client()
    try:
        confirmed, _ = await _apply_from_page(client, [ALPHA_BUILDER, ALPHA_REVIEWER])
        assert "accepted" in confirmed.text
    finally:
        await client.aclose()
    rows = _rows(database)
    assert [row["target_seat_id"] for row in rows] == [ALPHA_CELL, ALPHA_THREAD]
    assert len({row["rollout_id"] for row in rows}) == 2
    assert len({row["idempotency_key"] for row in rows}) == 2
    assert len({row["request_key"] for row in rows}) == 1
    # The Reviewer's channel names no seat session in this fixture.
    assert [row["target_session_id"] for row in rows] == ["session-0b7e2f10-4", None]
    events = database.execute(
        "SELECT aggregate_id FROM events WHERE event_type = "
        "'profile_rollout.applied' ORDER BY sequence"
    ).fetchall()
    assert [str(event[0]) for event in events] == [
        str(row["rollout_id"]) for row in rows
    ]

    owners = Owners(lambda target: None)
    await _adrive(_profiles(database, tmp_path), owners)
    assert sorted((t.role, t.seat_id) for t in owners.calls) == [
        ("implementer", ALPHA_CELL),
        ("merger", ALPHA_THREAD),
    ]


def test_a_crash_midway_converges_after_a_restart(
    wiring: Wiring, tmp_path: Path
) -> None:
    database = wiring.database
    profiles = _profiles(database, tmp_path)
    applied = profiles.apply_workers(
        document=SONNET,
        workers=parse_worker_tokens(ALPHA_BUILDER),
        idempotency_key="crash-1",
        requested_by="operator-test",
    )
    [rollout] = applied.rollouts

    # An owner that RAISES is recorded, never swallowed: failed with the
    # typed code and the exception as the row's note (retryable).
    def crash(target: WorkerTarget) -> None:
        raise RuntimeError("cmux socket went away")

    assert _drive(profiles, Owners(crash)) == [("failed", "owner_error")]
    [row] = _rows(database)
    assert (row["state"], row["failure_reason"], row["owner_note"]) == (
        "failed",
        "owner_error",
        "RuntimeError: cmux socket went away",
    )
    assert profiles.retry(rollout.rollout_id, requested_by="operator-test").code == (
        "retried"
    )
    assert _rows(database)[0]["owner_note"] is None

    # A crash of the daemon AFTER the owner replaced the worker but before
    # the row was recorded: generation 5 launched, then the process died
    # (nothing after the owner call ran).
    _launches(database, tmp_path)(
        WorkerTarget("alpha", "implementer", ALPHA_CELL, 4, "session-0b7e2f10-4")
    )
    assert _rows(database)[0]["state"] == "pending"

    # Restart: a fresh database handle and service rebuild everything
    # from the rows; the replacement is observed, the owner is not asked
    # again.
    database.close()
    reopened = Database.open(tmp_path / "state.db")
    try:
        restarted = _profiles(reopened, tmp_path)
        owners = Owners(lambda target: None)
        assert _drive(restarted, owners) == [("done", None)]
        assert owners.calls == []
        [row] = _rows(reopened)
        assert (row["rollout_id"], row["state"]) == (rollout.rollout_id, "done")
        # The apply replays across the restart with zero writes.
        writes = _writes(reopened)
        again = restarted.apply_workers(
            document=SONNET,
            workers=parse_worker_tokens(ALPHA_BUILDER),
            idempotency_key="crash-1",
            requested_by="operator-test",
        )
        assert again.code == "replayed"
        assert _writes(reopened) == writes
    finally:
        reopened.close()


@pytest.mark.asyncio
async def test_a_failed_worker_is_shown_and_retried_against_the_live_worker(
    wiring: Wiring, tmp_path: Path
) -> None:
    database = wiring.database
    profiles = _profiles(database, tmp_path)
    [rollout] = profiles.apply_workers(
        document=SONNET,
        workers=parse_worker_tokens(ALPHA_BUILDER),
        idempotency_key="fail-1",
        requested_by="operator-test",
    ).rollouts

    refused = Owners(lambda target: "rotation_request_refused")
    assert await _adrive(profiles, refused) == [("failed", "rotation_request_refused")]
    # A failed row is never driven again until it is retried.
    writes = _writes(database)
    assert await _adrive(profiles, refused) == []
    assert _writes(database) == writes and len(refused.calls) == 1

    body = await _body(wiring)
    view = _worker_view(body, ALPHA_CELL)
    assert (view["status"], view["failure_reason"]) == (
        "failed",
        "rotation_request_refused",
    )
    item = _rollout_item(
        (await _get(wiring, "/console/profiles")).text, rollout.rollout_id
    )
    assert 'data-status="failed"' in item and "(rotation_request_refused)" in item
    assert "/console/actions/profile-retry/prepare" in item
    assert "/console/actions/profile-revert/prepare" in item

    # Meanwhile the Builder rotated by other means onto generation 5 (a
    # failed row is not a launch candidate, so 5 is not on the revision).
    _launch_lane(database, _binder(database, tmp_path), ALPHA_CELL, "alpha", 5)
    assert "profile_revision" not in _package(database, ALPHA_CELL, 5)

    client = wiring.client()
    try:
        assert "accepted" in await _console(client, "profile-retry", rollout.rollout_id)
    finally:
        await client.aclose()
    [row] = _rows(database)
    # Re-armed and re-bound to the worker holding the role NOW.
    assert (row["state"], row["failure_reason"]) == ("pending", None)
    assert (row["target_generation"], row["target_session_id"]) == (
        5,
        "session-0b7e2f10-5",
    )
    # Retrying a pending row is unchanged, with zero writes.
    writes = _writes(database)
    assert (
        profiles.retry(rollout.rollout_id, requested_by="operator-test").code
        == "unchanged"
    )
    assert _writes(database) == writes

    owners = Owners(_launches(database, tmp_path))
    assert await _adrive(profiles, owners) == [("replacing", None)]
    assert [(t.generation, t.session_id) for t in owners.calls] == [
        (5, "session-0b7e2f10-5")
    ]
    assert await _adrive(profiles, owners) == [("done", None)]
    assert _package(database, ALPHA_CELL, 6)["profile_revision"] == (
        rollout.revision_id
    )


@pytest.mark.asyncio
async def test_revert_takes_the_worker_out_of_selection_and_is_idempotent(
    wiring: Wiring, tmp_path: Path
) -> None:
    database = wiring.database
    profiles = _profiles(database, tmp_path)
    [rollout] = profiles.apply_workers(
        document=SONNET,
        workers=parse_worker_tokens(ALPHA_BUILDER),
        idempotency_key="revert-1",
        requested_by="operator-test",
    ).rollouts
    client = wiring.client()
    try:
        assert "accepted" in await _console(
            client, "profile-revert", rollout.rollout_id
        )
    finally:
        await client.aclose()
    rows = _rows(database)
    assert [(r["action"], r["reverts_rollout_id"]) for r in rows] == [
        ("apply", None),
        ("revert", rollout.rollout_id),
    ]
    assert rows[1]["target_seat_id"] == ALPHA_CELL
    assert rows[1]["request_key"] is None

    # Nothing is owed any more: the driver calls no owner.
    owners = Owners(lambda target: None)
    assert await _adrive(profiles, owners) == [] and owners.calls == []
    # A second revert replays; reverting the revert row is unchanged.
    writes = _writes(database)
    assert (
        profiles.revert(rollout.rollout_id, requested_by="operator-test").code
        == "replayed"
    )
    assert (
        profiles.revert(rows[1]["rollout_id"], requested_by="operator-test").code
        == "unchanged"
    )
    assert _writes(database) == writes
    # The worker's next launch follows its broadcast configuration.
    _launch_lane(database, _binder(database, tmp_path), ALPHA_CELL, "alpha", 5)
    assert "profile_revision" not in _package(database, ALPHA_CELL, 5)
    page = (await _get(wiring, "/console/profiles")).text
    assert "/console/actions/profile-revert/prepare" not in _rollout_item(
        page, rows[1]["rollout_id"]
    )


def test_refusals_write_nothing(wiring: Wiring, tmp_path: Path) -> None:
    database = wiring.database
    profiles = _profiles(database, tmp_path)

    def refused(workers: str, key: str, document: object = SONNET) -> str:
        writes = _writes(database)
        with pytest.raises(ProfileRefused) as caught:
            profiles.apply_workers(
                document=document,
                workers=parse_worker_tokens(workers),
                idempotency_key=key,
                requested_by="operator-test",
            )
        assert _writes(database) == writes
        return caught.value.code

    # Not the generation that holds the role now.
    assert refused(f"alpha|implementer|{ALPHA_CELL}|3", "k-1") == "stale_worker"
    # A different seat than the one holding the role.
    assert refused(f"alpha|implementer|{BETA_CELL}|2", "k-2") == "stale_worker"
    # A Reviewer channel that is not running.
    assert refused(f"gamma|merger|{GAMMA_THREAD}|1", "k-3") == "stale_worker"
    assert (
        refused(ALPHA_BUILDER, "k-4", {"implementer": {"model": "no-such"}})
        == "invalid_profile"
    )
    for raw in (
        "",
        "alpha|implementer|x",
        f"alpha|orchestrator|{ALPHA_CELL}|4",
        f"{ALPHA_BUILDER},{ALPHA_BUILDER}",
    ):
        with pytest.raises(ProfileRefused) as caught:
            parse_worker_tokens(raw)
        assert caught.value.code == "invalid_worker_selection"

    profiles.apply_workers(
        document=SONNET,
        workers=parse_worker_tokens(ALPHA_BUILDER),
        idempotency_key="k-5",
        requested_by="operator-test",
    )
    # Competing mutation: a second selection of an in-flight worker.
    assert refused(ALPHA_BUILDER, "k-6") == "worker_rollout_in_flight"
    # The same key for a different request.
    assert refused(BETA_BUILDER, "k-5") == "idempotency_key_conflict"
    # A key a broadcast apply already used.
    profiles.apply(
        scope="future_workers",
        document=SONNET,
        expected_revision=None,
        idempotency_key="k-7",
        requested_by="operator-test",
    )
    assert refused(BETA_BUILDER, "k-7") == "idempotency_key_conflict"


def test_a_competing_revert_wins_over_the_driver(
    wiring: Wiring, tmp_path: Path
) -> None:
    """The driver's record is a compare-and-set: an operator revert that
    lands while the owner is working leaves the driver's refusal
    unrecorded."""

    database = wiring.database
    profiles = _profiles(database, tmp_path)
    [rollout] = profiles.apply_workers(
        document=SONNET,
        workers=parse_worker_tokens(ALPHA_BUILDER),
        idempotency_key="race-1",
        requested_by="operator-test",
    ).rollouts

    def reverted_meanwhile(target: WorkerTarget) -> str:
        profiles.revert(rollout.rollout_id, requested_by="operator-test")
        return "rotation_request_refused"

    assert _drive(profiles, Owners(reverted_meanwhile)) == [("waiting", None)]
    first, second = _rows(database)
    assert (first["state"], first["failure_reason"]) == ("pending", None)
    assert second["action"] == "revert"


@pytest.mark.asyncio
async def test_the_console_refuses_a_malformed_selection_before_any_write(
    wiring: Wiring,
) -> None:
    database = wiring.database
    client = wiring.client()
    try:
        page = await client.get(
            "/console/profiles?scope=selected_workers&implementer_model=sonnet"
        )
        csrf = _hidden(page.text, "csrf")
        for fields in (
            {"scope": "selected_workers", "expected_revision": "", "workers": []},
            {
                "scope": "selected_workers",
                "expected_revision": "base",
                "workers": [ALPHA_BUILDER],
            },
            {
                "scope": "future_workers",
                "expected_revision": "base",
                "workers": [ALPHA_BUILDER],
            },
        ):
            writes = database.scalar("SELECT count(*) FROM profile_rollouts")
            response = await client.post(
                "/console/actions/profile-apply/prepare",
                data={
                    "csrf": csrf,
                    "target": "instance",
                    "implementer_model": "sonnet",
                    **fields,
                },
            )
            assert response.status_code == 400, fields
            assert "invalid_parameters" in response.text
            assert database.scalar("SELECT count(*) FROM profile_rollouts") == writes
        # A malformed worker token is parsed once, by the apply handler
        # (``invalid_worker_selection``): rejected at confirm, no write.
        writes = database.scalar("SELECT count(*) FROM profile_rollouts")
        confirmed, _ = await _apply_from_page(client, ["alpha|implementer|nope"])
        assert "<strong>rejected</strong>" in confirmed.text
        assert database.scalar("SELECT count(*) FROM profile_rollouts") == writes
    finally:
        await client.aclose()


# -- correction df7c9fc7 ------------------------------------------------


def _hermes_command(
    database: Database, root: Path, *, cmux: bool = True, bindings: bool = True
) -> Any:
    """The ``hermes-orchestrator hermes-command`` composition: the strict
    ``HermesCommandService`` over ``cli._hermes_handlers`` (the handlers
    the CLI entry point passes), with settings from config/."""

    from types import SimpleNamespace

    from hermes_orchestrator.cli import _hermes_handlers
    from hermes_orchestrator.config import CmuxRuntimeConfig
    from hermes_orchestrator.events import EventStore
    from hermes_orchestrator.hermes_tools import HermesCommandService
    from hermes_orchestrator.lead_outbox import LeadCorrectionOutbox
    from hermes_orchestrator.queue import QueueService
    from hermes_orchestrator.subagent_packets import SubagentPackets
    from tests.remote.test_profile_rollout import _settings

    settings = _settings(root)
    if cmux:
        settings = settings.model_copy(
            update={"cmux": CmuxRuntimeConfig(cli=["cmux"])}
        )
    events = EventStore(database)
    queue = QueueService(database, events, {"alpha", "beta"})
    # The runtime attributes ``_hermes_handlers`` composes at build time;
    # the profile handlers read ``database``, and a selected apply needs
    # the daemon's driver (cmux settings and composed cmux bindings).
    runtime = SimpleNamespace(
        database=database,
        cells=None,
        queue=queue,
        resets=None,
        cmux_bindings=object() if bindings else None,
    )
    handlers = _hermes_handlers(
        settings,
        runtime,  # type: ignore[arg-type]
        LeadCorrectionOutbox(
            database=database,
            events=events,
            project_for_issue=lambda issue_id: "alpha",
        ),
        SubagentPackets(database, events=events),
    )
    return HermesCommandService(queue, handlers=handlers)


def _shape(row: dict[str, Any]) -> tuple[Any, ...]:
    """A row's state and binding, independent of which worker it is."""

    return (
        row["action"],
        row["state"],
        row["failure_reason"],
        row["owner_note"],
        row["revision_id"],
        row["target_role"],
    )


@pytest.mark.asyncio
async def test_the_cli_retries_and_reverts_a_worker_row_as_the_console_does(
    wiring: Wiring, tmp_path: Path
) -> None:
    """Packet 4: ``hermes-command profile_retry``/``profile_revert`` run
    the console's own handlers over the same owner. alpha's failed row is
    re-armed and reverted on the console, beta's through the CLI: the
    rows and events come out identical, and a CLI replay writes nothing."""

    database = wiring.database
    profiles = _profiles(database, tmp_path)
    alpha, beta = profiles.apply_workers(
        document=SONNET,
        workers=parse_worker_tokens(f"{ALPHA_BUILDER},{BETA_BUILDER}"),
        idempotency_key="cli-1",
        requested_by="operator-test",
    ).rollouts
    refused = Owners(lambda target: "rotation_request_refused")
    assert await _adrive(profiles, refused) == [
        ("failed", "rotation_request_refused"),
        ("failed", "rotation_request_refused"),
    ]
    binder = _binder(database, tmp_path)
    _launch_lane(database, binder, ALPHA_CELL, "alpha", 5)
    _launch_lane(database, binder, BETA_CELL, "beta", 3)
    command = _hermes_command(database, tmp_path)

    client = wiring.client()
    try:
        assert "accepted" in await _console(client, "profile-retry", alpha.rollout_id)
    finally:
        await client.aclose()
    result = command.execute(
        {
            "intent": "profile_retry",
            "profile": "instance",
            "rollout_id": beta.rollout_id,
        }
    )
    assert (result.code, result.state["outcome"]) == ("accepted", "retried")
    by_id = {row["rollout_id"]: row for row in _rows(database)}
    assert _shape(by_id[alpha.rollout_id]) == _shape(by_id[beta.rollout_id])
    assert _shape(by_id[beta.rollout_id])[:3] == ("apply", "pending", None)
    # Re-bound to the worker holding each role now.
    assert (by_id[beta.rollout_id]["target_generation"],) == (3,)
    assert (by_id[alpha.rollout_id]["target_generation"],) == (5,)
    retried = database.execute(
        "SELECT aggregate_id, actor FROM events "
        "WHERE event_type = 'profile_rollout.retried' ORDER BY sequence"
    ).fetchall()
    assert [str(row[0]) for row in retried] == [
        str(alpha.rollout_id),
        str(beta.rollout_id),
    ]

    # Replay through the CLI: unchanged, zero writes.
    writes = _writes(database)
    again = command.execute(
        {
            "intent": "profile_retry",
            "profile": "instance",
            "rollout_id": beta.rollout_id,
        }
    )
    assert (again.code, again.state["outcome"]) == ("accepted", "unchanged")
    assert _writes(database) == writes

    client = wiring.client()
    try:
        assert "accepted" in await _console(
            client, "profile-revert", alpha.rollout_id
        )
    finally:
        await client.aclose()
    reverted = command.execute(
        {
            "intent": "profile_revert",
            "profile": "instance",
            "rollout_id": beta.rollout_id,
        }
    )
    assert (reverted.code, reverted.state["outcome"]) == ("accepted", "reverted")
    reverts = [row for row in _rows(database) if row["action"] == "revert"]
    assert [row["reverts_rollout_id"] for row in reverts] == [
        alpha.rollout_id,
        beta.rollout_id,
    ]
    assert _shape(reverts[0]) == _shape(reverts[1])
    assert [row["requested_by"] for row in reverts] == [
        "remote-operator",
        "hermes-command",
    ]
    writes = _writes(database)
    replay = command.execute(
        {
            "intent": "profile_revert",
            "profile": "instance",
            "rollout_id": beta.rollout_id,
        }
    )
    assert (replay.code, replay.state["outcome"]) == ("accepted", "replayed")
    assert _writes(database) == writes
    # Nothing is driven for either worker any more.
    owners = Owners(lambda target: None)
    assert await _adrive(profiles, owners) == [] and owners.calls == []


def test_an_outranked_worker_row_settles_and_its_retry_writes_nothing(
    wiring: Wiring, tmp_path: Path
) -> None:
    """Packet 2: a future_workers apply B newer than worker row A wins the
    worker's launch selection, so the driver settles A
    ``rollout_outranked`` without calling the owner, and a retry of A
    (console handler or CLI) is refused with zero writes."""

    database = wiring.database
    profiles = _profiles(database, tmp_path)
    [row_a] = profiles.apply_workers(
        document=SONNET,
        workers=parse_worker_tokens(ALPHA_BUILDER),
        idempotency_key="outrank-a",
        requested_by="operator-test",
    ).rollouts
    broadcast = profiles.apply(
        scope="future_workers",
        document={"implementer": {"model": "opus"}},
        expected_revision=None,
        idempotency_key="outrank-b",
        requested_by="operator-test",
    )
    assert broadcast.rollout.rollout_id > row_a.rollout_id
    owners = Owners(lambda target: None)
    assert _drive(profiles, owners) == [("failed", "rollout_outranked")]
    assert owners.calls == []
    settled = {row["rollout_id"]: row for row in _rows(database)}[row_a.rollout_id]
    assert (settled["state"], settled["failure_reason"]) == (
        "failed",
        "rollout_outranked",
    )
    assert database.scalar(
        "SELECT count(*) FROM events WHERE event_type = 'profile_rollout.failed' "
        "AND aggregate_id = ?",
        (str(row_a.rollout_id),),
    ) == 1

    rows, writes = _rows(database), _writes(database)
    with pytest.raises(ProfileRefused) as caught:
        profiles.retry(row_a.rollout_id, requested_by="operator-test")
    assert caught.value.code == "rollout_outranked"
    result = _hermes_command(database, tmp_path).execute(
        {
            "intent": "profile_retry",
            "profile": "instance",
            "rollout_id": row_a.rollout_id,
        }
    )
    assert result.code == "rejected"
    assert result.state["refusal"]["code"] == "rollout_outranked"
    assert "hermes-command" in result.state["refusal"]["clear"]
    assert _rows(database) == rows and _writes(database) == writes
    # The failed row is no candidate: the worker's next launch follows B.
    _launch_lane(database, _binder(database, tmp_path), ALPHA_CELL, "alpha", 5)
    assert _package(database, ALPHA_CELL, 5)["profile_revision"] == (
        broadcast.rollout.revision_id
    )


def test_a_worker_row_key_collision_refuses_the_typed_conflict(
    wiring: Wiring, tmp_path: Path
) -> None:
    """Packet 5(g): a broadcast apply that took ``<request>#<token>``
    verbatim, and a selected request whose row key would be it (and the
    reverse), refuse ``idempotency_key_conflict`` with zero writes --
    never an IntegrityError."""

    database = wiring.database
    profiles = _profiles(database, tmp_path)
    row_key = f"col-1#{ALPHA_BUILDER}"
    profiles.apply(
        scope="future_workers",
        document=SONNET,
        expected_revision=None,
        idempotency_key=row_key,
        requested_by="operator-test",
    )
    # A no-op apply journals its key too.
    noop_key = f"col-2#{ALPHA_BUILDER}"
    assert (
        profiles.apply(
            scope="future_workers",
            document=SONNET,
            expected_revision=_rows(database)[0]["revision_id"],
            idempotency_key=noop_key,
            requested_by="operator-test",
        ).code
        == "unchanged"
    )
    for request in ("col-1", "col-2"):
        rows, writes = _rows(database), _writes(database)
        with pytest.raises(ProfileRefused) as caught:
            profiles.apply_workers(
                document=SONNET,
                workers=parse_worker_tokens(ALPHA_BUILDER),
                idempotency_key=request,
                requested_by="operator-test",
            )
        assert caught.value.code == "idempotency_key_conflict"
        assert _rows(database) == rows and _writes(database) == writes

    # The reverse: a broadcast apply reusing an existing worker row key.
    [row] = profiles.apply_workers(
        document=SONNET,
        workers=parse_worker_tokens(BETA_BUILDER),
        idempotency_key="col-3",
        requested_by="operator-test",
    ).rollouts
    rows, writes = _rows(database), _writes(database)
    with pytest.raises(ProfileRefused) as caught:
        profiles.apply(
            scope="new_duo_pairs",
            document=SONNET,
            expected_revision=None,
            idempotency_key=f"col-3#{BETA_BUILDER}",
            requested_by="operator-test",
        )
    assert caught.value.code == "idempotency_key_conflict"
    assert _rows(database) == rows and _writes(database) == writes
    assert row.target is not None


def test_a_selected_apply_without_a_driver_is_refused_before_any_write(
    wiring: Wiring, tmp_path: Path
) -> None:
    """Packet 5(a): without config/cmux.yaml the daemon composes no
    selected-workers driver, so the apply is refused
    ``worker_replacement_unavailable`` and no row is left pending."""

    database = wiring.database
    rows, writes = _rows(database), _writes(database)
    result = _hermes_command(database, tmp_path, cmux=False).execute(
        {
            "intent": "profile_apply",
            "profile": "instance",
            "scope": "selected_workers",
            "implementer_model": "sonnet",
            "workers": ALPHA_BUILDER,
            "idempotency_key": "nodriver-1",
        }
    )
    assert result.code == "rejected"
    assert result.state["refusal"]["code"] == "worker_replacement_unavailable"
    assert _rows(database) == rows and _writes(database) == writes
    # cmux settings without composed cmux bindings compose no daemon
    # driver either, so the apply is refused the same way.
    unbound = _hermes_command(database, tmp_path, bindings=False).execute(
        {
            "intent": "profile_apply",
            "profile": "instance",
            "scope": "selected_workers",
            "implementer_model": "sonnet",
            "workers": ALPHA_BUILDER,
            "idempotency_key": "nodriver-1",
        }
    )
    assert unbound.code == "rejected"
    assert unbound.state["refusal"]["code"] == "worker_replacement_unavailable"
    assert _rows(database) == rows and _writes(database) == writes
    # With the driver configured, the same CLI apply records the row.
    applied = _hermes_command(database, tmp_path).execute(
        {
            "intent": "profile_apply",
            "profile": "instance",
            "scope": "selected_workers",
            "implementer_model": "sonnet",
            "workers": ALPHA_BUILDER,
            "idempotency_key": "nodriver-1",
        }
    )
    assert (applied.code, applied.state["outcome"]) == ("accepted", "applied")
    assert [row["state"] for row in _rows(database)] == ["pending"]


@pytest.mark.asyncio
async def test_the_console_without_a_driver_refuses_a_selected_apply(
    tmp_path: Path, keychain: FakeKeychain  # noqa: F811
) -> None:
    database = Database.open(tmp_path / "state.db")
    _seed(database)
    try:
        client = _wire(database, tmp_path, keychain).client()
        try:
            confirmed, _ = await _apply_from_page(client, [ALPHA_BUILDER])
        finally:
            await client.aclose()
        assert "<strong>rejected</strong>" in confirmed.text
        assert _rows(database) == []
    finally:
        database.close()


@pytest.mark.asyncio
async def test_the_confirm_page_lists_the_workers_and_a_revert_names_rotate_lead(
    wiring: Wiring, tmp_path: Path
) -> None:
    """Packets 5(h), 5(d), 5(e): the confirm page names the selected
    workers; a worker row's revert button says it only drops the
    override; the revert result renders its ``next_command``."""

    database = wiring.database
    client = wiring.client()
    try:
        page = await client.get(
            "/console/profiles?scope=selected_workers&implementer_model=sonnet"
        )
        prepared = await client.post(
            "/console/actions/profile-apply/prepare",
            data={
                "csrf": _hidden(page.text, "csrf"),
                "target": "instance",
                "scope": "selected_workers",
                "implementer_model": "sonnet",
                "expected_revision": "",
                "workers": [ALPHA_BUILDER, BETA_BUILDER],
            },
        )
        assert prepared.status_code == 200
        text = html.unescape(prepared.text)
        assert f"replaces alpha implementer (seat {ALPHA_CELL}, generation 4)" in text
        assert f"beta implementer (seat {BETA_CELL}, generation 2)" in text
        assert "accepted" in (await _confirm(client, prepared.text)).text
        [alpha, _beta] = _rows(database)
        item = _rollout_item(
            (await client.get("/console/profiles")).text, alpha["rollout_id"]
        )
        assert "drop this worker's override (relaunches nothing)" in item
        assert "Revert to" not in item
        # The checkpoint was filed and the cell waits for its rotation.
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO handoff_requests(request_id, cell_id, reason, "
                "state, requested_at) VALUES ('hr-1', ?, 'profile_rollout', "
                "'requested', ?)",
                (ALPHA_CELL, alpha["created_at"]),
            )
            connection.execute(
                "UPDATE project_cells SET state = 'handoff_required' "
                "WHERE cell_id = ?",
                (ALPHA_CELL,),
            )
        result = await _console(client, "profile-revert", alpha["rollout_id"])
        assert "accepted" in result
        assert f"hermes-orchestrator rotate-lead --cell {ALPHA_CELL}" in result
    finally:
        await client.aclose()
