"""INFRA-515: the daemon step that drives ``selected_workers`` rollouts
through the production ``cli._ProfileWorkerReplacer``.

``cli._drive_profile_worker_rollouts`` runs for real over a migrated
temp database seeded with INFRA-355's fixture; only the owners' own
composition points are replaced -- ``_open_rotation_collaborators``
(the ``ProjectCellService`` whose ``request_rotation`` is
``request_checkpoint``), ``_compose_lead_rotation`` (the ``rotate-lead``
``LeadRotation``) and ``_review_seat_lane_recovery`` (whose ``replace``
installs through ``replace_reviewer_member``). A rotation is modelled by
launching the next generation through the production binder.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hermes_orchestrator import cli
from hermes_orchestrator.cells import (
    RotationAlreadyInFlight,
    RotationRequestRefused,
    StaleRotationSession,
)
from hermes_orchestrator.config import Settings
from hermes_orchestrator.db import Database
from hermes_orchestrator.handoffs import HandoffService
from hermes_orchestrator.instance_profiles import parse_worker_tokens
from tests.remote.test_profile_rollout import (
    ALPHA_CELL,
    ALPHA_THREAD,
    BETA_CELL,
    _seed,
    _settings,
)
from tests.remote.test_profile_rollout_apply import (
    _binder,
    _launch_lane,
    _package,
    _profiles,
)

ALPHA_SESSION = "session-0b7e2f10-4"


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    opened = Database.open(tmp_path / "state.db")
    _seed(opened)
    try:
        yield opened
    finally:
        opened.close()


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    # Only alpha is a configured project; beta's workers are not.
    return _settings(tmp_path).model_copy(update={"projects": {"alpha": object()}})


def _runtime(database: Database, *, review_lane: bool = True) -> Any:
    return SimpleNamespace(
        database=database,
        cmux_seater=object() if review_lane else None,
        profile_pool=object() if review_lane else None,
    )


def _apply(database: Database, root: Path, workers: str, key: str) -> int:
    [rollout] = (
        _profiles(database, root)
        .apply_workers(
            document={"implementer": {"model": "sonnet"}},
            workers=parse_worker_tokens(workers),
            idempotency_key=key,
            requested_by="operator-test",
        )
        .rollouts
    )
    return rollout.rollout_id


def _drive(settings: Settings, runtime: Any) -> list[tuple[str, str | None]]:
    steps = asyncio.run(cli._drive_profile_worker_rollouts(settings, runtime))
    return [(step.status, step.code) for step in steps]  # type: ignore[attr-defined]


def _row(database: Database, rollout_id: int) -> tuple[str, str | None]:
    row = database.execute(
        "SELECT state, failure_reason FROM profile_rollouts WHERE rollout_id = ?",
        (rollout_id,),
    ).fetchone()
    return str(row["state"]), row["failure_reason"]


class Cells:
    """``ProjectCellService.request_rotation``'s external behaviour: the
    first request files the checkpoint (its ``handoff_requests`` row), a
    repeat for the same session is ``already_in_flight`` -- or a scripted
    refusal. The real service is driven in
    ``test_profile_worker_real_owners``."""

    def __init__(self, database: Database) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.refusal: Exception | None = None
        self._handoffs = HandoffService(database)

    def request_rotation(
        self, cell_id: str, kind: str, reason: str | None = None, *, session_id: Any
    ) -> bool:
        self.calls.append((cell_id, kind, reason, session_id))
        if self.refusal is not None:
            raise self.refusal
        if len(self.calls) > 1:
            raise RotationAlreadyInFlight(cell_id=cell_id, kind="session")
        assert reason is not None
        self._handoffs.request(cell_id, reason)
        return True


def _submit_handoff(database: Database, cell_id: str) -> None:
    stamp = datetime.now(UTC).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO handoffs(handoff_id, cell_id, state, document_json, "
            "markdown, created_at, updated_at) "
            "VALUES (?, ?, 'submitted', '{}', '', ?, ?)",
            (f"handoff-{cell_id[:8]}", cell_id, stamp, stamp),
        )


def test_a_builder_is_checkpointed_then_rotated_then_recorded_done(
    database: Database,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rollout_id = _apply(database, tmp_path, f"alpha|implementer|{ALPHA_CELL}|4", "b1")
    cells = Cells(database)
    rotations: list[str] = []
    binder = _binder(database, tmp_path)

    class Rotation:
        async def rotate(self, cell_id: str) -> Any:
            rotations.append(cell_id)
            _launch_lane(database, binder, cell_id, "alpha", 5)
            return SimpleNamespace(ok=True, pending=False, phase="complete")

    composed: list[dict[str, Any]] = []

    def compose(*args: Any, **kwargs: Any) -> Rotation:
        composed.append(kwargs)
        return Rotation()

    monkeypatch.setattr(
        cli, "_open_rotation_collaborators", lambda settings, runtime: (cells, None)
    )
    monkeypatch.setattr(cli, "_compose_lead_rotation", compose)
    runtime = _runtime(database)

    # Tick 1: the checkpoint is requested, bound to the targeted session;
    # the incumbent has not submitted its handoff, so no rotation yet.
    assert _drive(settings, runtime) == [("replacing", "awaiting_checkpoint")]
    assert cells.calls == [(ALPHA_CELL, "session", "profile_rollout", ALPHA_SESSION)]
    assert rotations == []

    # Tick 2 (after the incumbent submitted): the in-flight request is
    # continued and rotate-lead's LeadRotation runs for exactly that cell.
    _submit_handoff(database, ALPHA_CELL)
    assert _drive(settings, runtime) == [("replacing", None)]
    assert rotations == [ALPHA_CELL]
    assert composed == [{"project_key": "alpha", "cell_id": ALPHA_CELL}]

    # Tick 3: the new generation is observed on the revision.
    assert _drive(settings, runtime) == [("done", None)]
    assert _row(database, rollout_id) == ("done", None)
    assert len(cells.calls) == 2 and rotations == [ALPHA_CELL]
    assert _package(database, ALPHA_CELL, 5)["model"] == "sonnet"
    # Converged: nothing more is asked of any owner.
    assert _drive(settings, runtime) == []
    assert len(cells.calls) == 2


@pytest.mark.parametrize(
    ("refusal", "expected"),
    [
        (RotationRequestRefused("no"), ("failed", "rotation_request_refused")),
        (KeyError(ALPHA_CELL), ("failed", "unknown_cell")),
        (
            StaleRotationSession(
                cell_id=ALPHA_CELL,
                expected_session_id=ALPHA_SESSION,
                actual_session_id="session-other",
            ),
            ("replacing", "session_moved"),
        ),
    ],
)
def test_builder_owner_refusals_map_to_row_outcomes(
    database: Database,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refusal: Exception,
    expected: tuple[str, str | None],
) -> None:
    rollout_id = _apply(database, tmp_path, f"alpha|implementer|{ALPHA_CELL}|4", "b2")
    cells = Cells(database)
    cells.refusal = refusal
    monkeypatch.setattr(
        cli, "_open_rotation_collaborators", lambda settings, runtime: (cells, None)
    )
    assert _drive(settings, _runtime(database)) == [expected]
    assert _row(database, rollout_id)[0] == expected[0].replace("replacing", "pending")


def test_a_worker_of_an_unconfigured_project_fails_visibly(
    database: Database, settings: Settings, tmp_path: Path
) -> None:
    rollout_id = _apply(database, tmp_path, f"beta|implementer|{BETA_CELL}|2", "b3")
    assert _drive(settings, _runtime(database)) == [
        ("failed", "project_not_configured")
    ]
    assert _row(database, rollout_id) == ("failed", "project_not_configured")


def test_a_reviewer_is_replaced_through_the_review_lane_recovery(
    database: Database,
    settings: Settings,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rollout_id = _apply(database, tmp_path, f"alpha|merger|{ALPHA_THREAD}|8", "r1")
    calls: list[tuple[Any, ...]] = []
    statuses = iter(["relaunched", "seat_unmanaged"])

    class Recovery:
        async def replace(
            self, project_key: str, *, session_id: Any, generation: int
        ) -> Any:
            calls.append((project_key, session_id, generation))
            return SimpleNamespace(status=next(statuses), detail=None)

    composed: list[tuple[str, ...]] = []

    def compose(settings: Any, database: Any, **kwargs: Any) -> Recovery:
        composed.append(tuple(kwargs["project_keys"]))
        return Recovery()

    monkeypatch.setattr(cli, "_review_seat_lane_recovery", compose)
    runtime = _runtime(database)

    assert _drive(settings, runtime) == [("replacing", "relaunched")]
    assert _drive(settings, runtime) == [("failed", "seat_unmanaged")]
    assert calls == [("alpha", None, 8), ("alpha", None, 8)]
    assert composed == [("alpha",), ("alpha",)]
    assert _row(database, rollout_id) == ("failed", "seat_unmanaged")


def test_a_reviewer_without_a_review_lane_fails_visibly(
    database: Database, settings: Settings, tmp_path: Path
) -> None:
    rollout_id = _apply(database, tmp_path, f"alpha|merger|{ALPHA_THREAD}|8", "r2")
    assert _drive(settings, _runtime(database, review_lane=False)) == [
        ("failed", "review_lane_unavailable")
    ]
    assert _row(database, rollout_id) == ("failed", "review_lane_unavailable")
