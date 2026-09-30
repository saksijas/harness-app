"""INFRA-537: account-switch moves a Reviewer seat (``reviewer-seat:<project>``).

A Reviewer seat has no ``project_cells`` row by design (see the
``reviewer_seats`` module docstring). ``account_switch`` now reads its
cell-shaped identity from the seat's deterministic cell id and its ACTIVE
``worker_bindings`` row, and proves the lead pane binding and the profile
lease exactly as it does for a Builder.

The fixtures are written through the real writers: the Reviewer seat by
``ReviewerSeatRegistry.register``, its pane by ``CmuxSurfaceBindings.
bind_lead(lane_role='review')``, and the Builder by the shared
``_seed_switchable_cell``. Every fake is a non-secret double from
``tests/test_account_switch.py``.
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator import account_switch as account_switch_module
from hermes_orchestrator.account_switch import (
    AccountSwitch,
    AccountSwitchRefused,
    _prove_seat,
    _switch_id_for,
    main,
    open_switch_for_cell,
)
from hermes_orchestrator.cmux import CmuxSurfaceRef
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.profiles import ProfileRegistry
from hermes_orchestrator.reviewer_seats import (
    REVIEWER_SEAT_CELL_PREFIX,
    ReviewerSeatRefused,
    ReviewerSeatRegistry,
    reviewer_seat_cell_id,
)
from tests.test_account_switch import (
    DEST_TOKEN,
    NOW,
    PR2_LEAD_REF,
    SEAT_TOKEN,
    FakeBarrier,
    FakeCredentialStore,
    _assert_no_new_writes,
    _dest_credential,
    _event_count,
    _make_switch,
    _seat_credential,
    _seed_capacity_observation,
    _seed_switchable_cell,
    _succeeding_barrier,
)
from tests.test_account_switch import database as _database_fixture
from tests.test_account_switch import registry as _registry_fixture

database = _database_fixture
registry = _registry_fixture

PROJECT = "pr2"
REVIEWER_CELL = reviewer_seat_cell_id(PROJECT)
REVIEWER_SESSION = "7e57a1b2-0c3d-4e5f-8a9b-0c1d2e3f4a5b"
REVIEWER_SESSION_2 = "7e57a1b2-0c3d-4e5f-8a9b-0c1d2e3f4a5c"
REVIEWER_REF = CmuxSurfaceRef(
    workspace_uuid="workspace7-0000-4000-8000-000000000007",
    surface_uuid="surface7-00000-4000-8000-000000000007",
)
BUILDER_CELL = "b0b0b0b0-605a-4d73-a383-632cbe954e00"
BUILDER_SESSION = "b1b1b1b1-2659-4d51-ab5c-c9090711ca2e"


def _seed_builder(database: Database) -> int:
    """The project's Builder on ``max-c``: a real cell row, so the
    Reviewer's registration sees a Builder account to stay away from."""

    return _seed_switchable_cell(
        database,
        cell_id=BUILDER_CELL,
        project_key=PROJECT,
        profile_alias="max-c",
        session_id=BUILDER_SESSION,
        ref=PR2_LEAD_REF,
        binding_ids="builder-binding",
    )


def _seed_reviewer(
    database: Database, *, session_id: str = REVIEWER_SESSION, alias: str = "max-a"
) -> int:
    """A managed Reviewer seat, shaped as the review lane leaves it: the
    registration (``worker_bindings``), the ``review`` lead pane binding
    and the ``review`` profile lease. No ``project_cells`` row."""

    seat = ReviewerSeatRegistry(
        database, EventStore(database), now=lambda: NOW
    ).register(PROJECT, session_id=session_id, profile_alias=alias)
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO profile_leases("
            "profile_alias, project_key, state, acquired_at, lane_role) "
            "VALUES (?, ?, 'active', ?, 'review')",
            (alias, PROJECT, NOW.isoformat()),
        )
    from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings

    CmuxSurfaceBindings(
        database=database,
        events=EventStore(database),
        now=lambda: NOW,
        ids=lambda: "reviewer-binding",
    ).bind_lead(
        project_key=PROJECT,
        cell_id=REVIEWER_CELL,
        session_id=session_id,
        profile_alias=alias,
        ref=REVIEWER_REF,
        lane_role="review",
    )
    return seat.generation


def _world(
    database: Database, registry: ProfileRegistry
) -> tuple[int, int, FakeCredentialStore, Path]:
    builder_generation = _seed_builder(database)
    reviewer_generation = _seed_reviewer(database)
    _seed_capacity_observation(
        database, "max-b", state="available", observed_at=NOW - timedelta(minutes=5)
    )
    seat_config = registry.get("max-a").config_dir
    store = FakeCredentialStore(
        {
            seat_config: _seat_credential(),
            registry.get("max-b").config_dir: _dest_credential(),
        }
    )
    return builder_generation, reviewer_generation, store, seat_config


def _switch(
    database: Database,
    registry: ProfileRegistry,
    store: FakeCredentialStore,
    barrier: FakeBarrier | None = None,
) -> AccountSwitch:
    return _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=barrier
        or _succeeding_barrier(
            registry.get("max-a").config_dir, registry.get("max-b").config_dir
        ),
    )


def _table_snapshot(database: Database) -> dict[str, Any]:
    return {
        "cells": [
            tuple(row)
            for row in database.execute(
                "SELECT cell_id, state, profile_alias, session_id "
                "FROM project_cells ORDER BY cell_id"
            ).fetchall()
        ],
        "workers": [
            tuple(row)
            for row in database.execute(
                "SELECT cell_id, generation, session_id, profile_alias, state "
                "FROM worker_bindings ORDER BY cell_id, generation"
            ).fetchall()
        ],
        "leases": [
            tuple(row)
            for row in database.execute(
                "SELECT profile_alias, project_key, lane_role, state "
                "FROM profile_leases ORDER BY profile_alias"
            ).fetchall()
        ],
    }


def _begun_payload(database: Database, switch_id: str) -> dict[str, Any]:
    row = database.execute(
        "SELECT payload_json FROM events WHERE aggregate_id = ? "
        "AND event_type = 'account_switch.begun'",
        (switch_id,),
    ).fetchone()
    return json.loads(str(row["payload_json"]))


def _begin_only(
    switch: AccountSwitch, *, generation: int, nonce: str = "crash-nonce"
) -> str:
    """``execute``'s prove + fence, stopping right after
    ``account_switch.begun`` -- a crash before any store write."""

    linkage = _prove_seat(
        switch._database,
        cell_id=REVIEWER_CELL,
        session_id=REVIEWER_SESSION,
        worker_generation=generation,
        source_alias="max-a",
    )
    switch_id = _switch_id_for(
        cell_id=REVIEWER_CELL,
        session_id=REVIEWER_SESSION,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
    )
    switch._begin(
        switch_id,
        cell_id=REVIEWER_CELL,
        session_id=REVIEWER_SESSION,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
        nonce=nonce,
        linkage=linkage,
    )
    return switch_id


def test_the_reviewer_seat_prefix_matches_reviewer_seats() -> None:
    """The prefix is duplicated because ``account_switch`` is a leaf."""

    assert account_switch_module._REVIEWER_SEAT_CELL_PREFIX == REVIEWER_SEAT_CELL_PREFIX


def test_cli_begin_moves_a_reviewer_seat_to_completed(
    database: Database,
    registry: ProfileRegistry,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, generation, store, seat_config = _world(database, registry)
    before = _table_snapshot(database)

    exit_code = main(
        [
            "begin",
            "--cell-id",
            REVIEWER_CELL,
            "--session-id",
            REVIEWER_SESSION,
            "--worker-generation",
            str(generation),
            "--source-alias",
            "max-a",
            "--destination-alias",
            "max-b",
        ],
        factory=lambda _args: _switch(database, registry, store),
    )

    assert exit_code == 0
    printed = json.loads(capsys.readouterr().out.strip())
    assert printed["ok"] is True and printed["phase"] == "completed"
    assert printed["cell_id"] == REVIEWER_CELL
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN
    linkage = _begun_payload(database, printed["switch_id"])["linkage"]
    assert linkage["cell_id"] == REVIEWER_CELL
    assert linkage["project_key"] == PROJECT
    assert linkage["lane_role"] == "review"
    assert linkage["lease_lane_role"] == "review"
    assert linkage["cmux_lane_role"] == "review"
    assert linkage["session_id"] == REVIEWER_SESSION
    assert linkage["worker_generation"] == generation
    assert linkage["surface_uuid"] == REVIEWER_REF.surface_uuid
    # No cell row appears, and the seat's registration, the Builder and
    # every lease are exactly as they were: the switch rewrote only the
    # seat's credential store.
    assert _table_snapshot(database) == before
    assert open_switch_for_cell(database, REVIEWER_CELL) is None

    event_count = _event_count(database)
    replay = main(
        ["resume", "--switch-id", printed["switch_id"]],
        factory=lambda _args: _switch(database, registry, store),
    )
    assert replay == 0
    assert json.loads(capsys.readouterr().out.strip())["replay"] is True
    _assert_no_new_writes(database, event_count_before=event_count)


@pytest.mark.asyncio
async def test_builder_switch_is_unchanged_beside_a_reviewer_seat(
    database: Database, registry: ProfileRegistry
) -> None:
    """Builder regression: the Builder's switch still proves its cell row,
    journals its ``development`` linkage and moves ``handoff_required``
    to ``active``; the Reviewer seat is untouched."""

    builder_generation, reviewer_generation, _, _ = _world(database, registry)
    builder_config = registry.get("max-c").config_dir
    store = FakeCredentialStore(
        {
            builder_config: _seat_credential(),
            registry.get("max-b").config_dir: _dest_credential(),
        }
    )
    switch = _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=_succeeding_barrier(builder_config, registry.get("max-b").config_dir),
    )

    outcome = await switch.execute(
        cell_id=BUILDER_CELL,
        session_id=BUILDER_SESSION,
        worker_generation=builder_generation,
        source_alias="max-c",
        destination_alias="max-b",
    )

    assert outcome.ok is True and outcome.phase == "completed"
    linkage = _begun_payload(database, outcome.switch_id)["linkage"]
    assert linkage["cell_id"] == BUILDER_CELL
    assert linkage["lane_role"] == "development"
    assert linkage["lease_lane_role"] == "development"
    state = database.scalar(
        "SELECT state FROM project_cells WHERE cell_id = ?", (BUILDER_CELL,)
    )
    assert state == "active"
    reviewer = database.execute(
        "SELECT generation, session_id, profile_alias FROM worker_bindings "
        "WHERE cell_id = ? AND state = 'active'",
        (REVIEWER_CELL,),
    ).fetchone()
    assert tuple(reviewer) == (reviewer_generation, REVIEWER_SESSION, "max-a")


@pytest.mark.asyncio
async def test_a_builder_cell_without_its_row_still_refuses(
    database: Database, registry: ProfileRegistry
) -> None:
    """Builder regression: only the ``reviewer-seat:`` namespace reads a
    seat without a cell row. A Builder id whose row is gone refuses
    exactly as before, with zero writes."""

    generation = _seed_builder(database)
    with database.transaction() as connection:
        connection.execute(
            "DELETE FROM project_cells WHERE cell_id = ?", (BUILDER_CELL,)
        )
    store = FakeCredentialStore()
    switch = _switch(database, registry, store, FakeBarrier())
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as refused:
        await switch.execute(
            cell_id=BUILDER_CELL,
            session_id=BUILDER_SESSION,
            worker_generation=generation,
            source_alias="max-c",
            destination_alias="max-b",
        )

    assert refused.value.reason == "identity_mismatch"
    assert "no project cell" in str(refused.value)
    _assert_no_new_writes(database, event_count_before=before)
    assert store.write_calls == [] and store.preserve_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("session_id", "generation_delta", "source_alias", "reason"),
    [
        ("0dd5e55e-0000-4000-8000-000000000000", 0, "max-a", "identity_mismatch"),
        (REVIEWER_SESSION, 0, "max-d", "identity_mismatch"),
        (REVIEWER_SESSION, 1, "max-a", "stale_generation"),
    ],
)
async def test_a_mismatched_reviewer_identity_refuses_with_zero_writes(
    database: Database,
    registry: ProfileRegistry,
    session_id: str,
    generation_delta: int,
    source_alias: str,
    reason: str,
) -> None:
    _, generation, store, seat_config = _world(database, registry)
    switch = _switch(database, registry, store)
    before = _event_count(database)
    tables = _table_snapshot(database)

    with pytest.raises(AccountSwitchRefused) as refused:
        await switch.execute(
            cell_id=REVIEWER_CELL,
            session_id=session_id,
            worker_generation=generation + generation_delta,
            source_alias=source_alias,
            destination_alias="max-b",
        )

    assert refused.value.reason == reason
    _assert_no_new_writes(database, event_count_before=before)
    assert _table_snapshot(database) == tables
    assert store.write_calls == [] and store.preserve_calls == []
    assert store.read(seat_config)["accessToken"] == SEAT_TOKEN


@pytest.mark.asyncio
async def test_a_reviewer_seat_with_no_active_binding_refuses(
    database: Database, registry: ProfileRegistry
) -> None:
    _, generation, store, _ = _world(database, registry)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE worker_bindings SET state = 'retired' WHERE cell_id = ?",
            (REVIEWER_CELL,),
        )
    switch = _switch(database, registry, store)
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as refused:
        await switch.execute(
            cell_id=REVIEWER_CELL,
            session_id=REVIEWER_SESSION,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )

    assert refused.value.reason == "identity_mismatch"
    assert "no active worker binding" in str(refused.value)
    _assert_no_new_writes(database, event_count_before=before)


@pytest.mark.asyncio
async def test_a_reviewer_register_refuses_while_a_switch_is_open(
    database: Database, registry: ProfileRegistry
) -> None:
    """``reviewer-seat register`` during an open switch would move the
    seat under the frozen linkage and strand the switch (resume and
    abandon both re-prove it). It refuses ``account_switch_in_progress``
    with zero writes, naming resume/abandon; once ``abandon`` closes the
    switch, the same registration succeeds."""

    _, generation, store, seat_config = _world(database, registry)
    switch_id = _begin_only(_switch(database, registry, store), generation=generation)
    seats = ReviewerSeatRegistry(database, EventStore(database), now=lambda: NOW)
    before = _event_count(database)
    tables = _table_snapshot(database)

    with pytest.raises(ReviewerSeatRefused) as refused:
        seats.register(
            PROJECT,
            session_id=REVIEWER_SESSION_2,
            profile_alias="max-a",
            expected_generation=generation,
        )

    assert refused.value.reason == "account_switch_in_progress"
    assert switch_id in str(refused.value)
    assert "account-switch resume" in str(refused.value)
    assert "account-switch abandon" in str(refused.value)
    _assert_no_new_writes(database, event_count_before=before)
    assert _table_snapshot(database) == tables

    abandoned = await _switch(database, registry, store).abandon(
        switch_id, by="test", reason="reviewer seat must relaunch"
    )
    assert abandoned.phase == "abandoned"
    assert open_switch_for_cell(database, REVIEWER_CELL) is None
    assert store.read(seat_config)["accessToken"] == SEAT_TOKEN

    moved = seats.register(
        PROJECT,
        session_id=REVIEWER_SESSION_2,
        profile_alias="max-a",
        expected_generation=generation,
    )
    assert moved.generation == generation + 1
    assert moved.session_id == REVIEWER_SESSION_2


@pytest.mark.asyncio
async def test_a_reviewer_switch_can_be_abandoned(
    database: Database, registry: ProfileRegistry
) -> None:
    """``abandon`` re-proves the Reviewer linkage and closes the switch;
    a second ``abandon`` is a zero-write replay and a fresh ``begin`` on
    the same seat is accepted."""

    _, generation, store, seat_config = _world(database, registry)
    switch_id = _begin_only(_switch(database, registry, store), generation=generation)

    outcome = await _switch(database, registry, store).abandon(
        switch_id, by="test", reason="operator gave up"
    )

    assert outcome.phase == "abandoned" and outcome.replay is False
    assert open_switch_for_cell(database, REVIEWER_CELL) is None
    assert store.write_calls == []
    assert store.read(seat_config)["accessToken"] == SEAT_TOKEN
    before = _event_count(database)
    replay = await _switch(database, registry, store).abandon(
        switch_id, by="test", reason="operator gave up"
    )
    assert replay.replay is True
    _assert_no_new_writes(database, event_count_before=before)

    retried = await _switch(database, registry, store).execute(
        cell_id=REVIEWER_CELL,
        session_id=REVIEWER_SESSION,
        worker_generation=generation,
        source_alias="max-a",
        destination_alias="max-b",
    )
    assert retried.ok is True and retried.phase == "completed"


@pytest.mark.asyncio
async def test_a_replayed_reviewer_begin_and_resume_converge(
    database: Database, registry: ProfileRegistry
) -> None:
    """Crash right after ``begun``: a second ``begin`` refuses
    ``switch_in_progress`` naming the open switch with zero writes;
    ``resume`` completes it once; a further ``resume`` is a zero-write
    replay."""

    _, generation, store, seat_config = _world(database, registry)
    switch_id = _begin_only(_switch(database, registry, store), generation=generation)
    assert open_switch_for_cell(database, REVIEWER_CELL) is not None

    before = _event_count(database)
    with pytest.raises(AccountSwitchRefused) as refused:
        await _switch(database, registry, store).execute(
            cell_id=REVIEWER_CELL,
            session_id=REVIEWER_SESSION,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="max-b",
        )
    assert refused.value.reason == "switch_in_progress"
    assert switch_id in str(refused.value)
    _assert_no_new_writes(database, event_count_before=before)

    outcome = await _switch(database, registry, store).resume(switch_id)
    assert outcome.ok is True and outcome.phase == "completed"
    assert outcome.replay is False
    assert store.read(seat_config)["accessToken"] == DEST_TOKEN
    assert open_switch_for_cell(database, REVIEWER_CELL) is None
    completed = database.scalar(
        "SELECT count(*) FROM events WHERE aggregate_id = ? "
        "AND event_type = 'account_switch.completed'",
        (switch_id,),
    )
    assert completed == 1

    before = _event_count(database)
    replay = await _switch(database, registry, store).resume(switch_id)
    assert replay.ok is True and replay.replay is True
    _assert_no_new_writes(database, event_count_before=before)
