"""INFRA-535 part A: automatic live-seat account rotation.

A1 -- the running seat process's adoption of the destination account is
proven without any pane probe, from the seat session's own transcript
(a successful model request that started after the client's credential
cache expired on the mirror), so ``resume`` of a switch stuck at
``adoption_uncertain`` completes.

A2 -- an out-of-band ``/login`` in the seat settles an open switch:
``completed`` when the login is the destination account frozen at
``destination_verified``, superseded (abandoned) when it is any other
account. Nothing is ever restored over the login.

Every fake is a non-secret double from ``tests/test_account_switch.py``:
temp config dirs, ``FakeCredentialStore``, fake token literals.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.account_switch import (
    AccountSwitch,
    AccountSwitchRefused,
    ClaudeSessionTranscripts,
    _credential_version,
    _identity_fingerprint,
    main,
    open_switch_for_cell,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.profiles import AccountRegistry, ProfileRegistry
from tests.test_account_switch import (
    CANON_A_IDENTITY,
    CANON_A_REFRESH,
    CANON_A_TOKEN,
    CANON_A_UUID,
    CANON_B_REFRESH,
    CANON_B_TOKEN,
    CANON_B_UUID,
    NOW,
    PR2_LEAD_REF,
    SEAT_C_ON_A_TOKEN,
    SEAT_D_ON_B_TOKEN,
    SEAT_REFRESH,
    SEAT_TOKEN,
    FakeBarrier,
    FakeCredentialStore,
    StoreBackedIdentity,
    _alias_bindings,
    _all_event_text,
    _assert_no_new_writes,
    _canonical_registry,
    _credential,
    _event_count,
    _make_switch,
    _payloads,
    _seat_credential,
    _seed_capacity_observation,
    _seed_dispatch_rotation_row,
    _seed_switchable_cell,
    _switch_event_types,
    _token_identities,
    _write_login_artifact,
)
from tests.test_account_switch import database as _database_fixture
from tests.test_account_switch import registry as _registry_fixture

# The shared temp-dir fixtures of tests/test_account_switch.py, under
# their own names here.
database = _database_fixture
registry = _registry_fixture

# The live d46b1c46 shape (PR2 Builder seat): distinct cell, session and
# switch ids; fake values only.
LIVE_CELL_ID = "7b7e97d4-0000-4000-8000-00000000d46b"
LIVE_SESSION_ID = "0c257ebc-0000-4000-8000-00000000d46b"

# The operator's out-of-band logins, written by the native client.
LOGIN_A_TOKEN = "manual-login-a-access-token-FAKE"
LOGIN_A_REFRESH = "manual-login-a-refresh-token-FAKE"
LOGIN_OTHER_TOKEN = "manual-login-other-access-token-FAKE"
LOGIN_OTHER_REFRESH = "manual-login-other-refresh-token-FAKE"
OTHER_UUID = "other-account-uuid-FAKE"

LIVE_SECRETS = (
    LOGIN_A_TOKEN,
    LOGIN_A_REFRESH,
    LOGIN_OTHER_TOKEN,
    LOGIN_OTHER_REFRESH,
    OTHER_UUID,
    CANON_A_TOKEN,
    CANON_A_REFRESH,
    CANON_B_TOKEN,
    CANON_B_REFRESH,
    SEAT_TOKEN,
    SEAT_REFRESH,
    CANON_A_UUID,
    CANON_B_UUID,
)


def _assert_no_live_secret_in_journal(database: Database) -> None:
    text = _all_event_text(database)
    for secret in LIVE_SECRETS:
        assert secret not in text


def _unavailable_barrier() -> FakeBarrier:
    """The production boundary: no exclusive pane ownership, so every
    pane probe answers ``probe_unavailable`` and is never sent."""

    return FakeBarrier(inference_sequence=["probe_unavailable"] * 200)


async def _live_world(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> tuple[AccountRegistry, FakeCredentialStore, StoreBackedIdentity, int]:
    """``tests.test_account_switch._canonical_world`` with the live
    seat's own distinct cell/session ids: seat ``max-a`` holds its own
    complete login; canonical ``a``/``b`` are enrolled; legacy seats
    ``max-c``/``max-d`` run A/B with capacity evidence. A rotation-queue
    row parks the cell, as a capped seat's would be."""

    accounts = _canonical_registry(tmp_path, registry)
    a_dir = accounts.config_dir("canonical", "a")
    b_dir = accounts.config_dir("canonical", "b")
    _write_login_artifact(a_dir, CANON_A_UUID)
    _write_login_artifact(b_dir, CANON_B_UUID)
    _write_login_artifact(registry.get("max-c").config_dir, CANON_A_UUID)
    _write_login_artifact(registry.get("max-d").config_dir, CANON_B_UUID)
    store = FakeCredentialStore(
        {
            registry.get("max-a").config_dir: _seat_credential(),
            registry.get("max-c").config_dir: _credential(
                SEAT_C_ON_A_TOKEN, "seat-c-refresh-FAKE"
            ),
            registry.get("max-d").config_dir: _credential(
                SEAT_D_ON_B_TOKEN, "seat-d-refresh-FAKE"
            ),
            a_dir: _credential(CANON_A_TOKEN, CANON_A_REFRESH),
            b_dir: _credential(CANON_B_TOKEN, CANON_B_REFRESH),
        }
    )
    identity = StoreBackedIdentity(
        store,
        {
            **_token_identities(),
            LOGIN_A_TOKEN: CANON_A_IDENTITY,
            LOGIN_OTHER_TOKEN: CANON_A_IDENTITY.__class__(
                org_id="org-other",
                email="other-login@example.invalid",
                config_directory=None,
            ),
        },
    )
    generation = _seed_switchable_cell(
        database,
        cell_id=LIVE_CELL_ID,
        session_id=LIVE_SESSION_ID,
        profile_alias="max-a",
        ref=PR2_LEAD_REF,
    )
    _seed_dispatch_rotation_row(database, cell_id=LIVE_CELL_ID)
    for alias in ("max-c", "max-d"):
        _seed_capacity_observation(
            database, alias, state="available", observed_at=NOW - timedelta(minutes=5)
        )
    enrol = _switch(database, registry, store, identity, accounts, FakeBarrier())
    for kind, alias in (
        ("canonical", "a"),
        ("canonical", "b"),
        ("seat", "max-c"),
        ("seat", "max-d"),
    ):
        await enrol.verify_alias(kind, alias)
    return accounts, store, identity, generation


def _switch(
    database: Database,
    registry: ProfileRegistry,
    store: FakeCredentialStore,
    identity: StoreBackedIdentity,
    accounts: AccountRegistry,
    barrier: FakeBarrier,
    *,
    nonce: str = "live-nonce",
) -> AccountSwitch:
    return _make_switch(
        database,
        registry,
        credential_store=store,
        barrier=barrier,
        account_identity=identity,
        accounts=accounts,
        nonce=nonce,
    )


async def _uncertain_switch(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> tuple[
    AccountSwitch, str, FakeCredentialStore, StoreBackedIdentity, AccountRegistry
]:
    """Drive a canonical switch (seat ``max-a`` -> canonical ``a``) to the
    live d46b1c46 state: ``store_adopted`` then ``adoption_uncertain``
    (no pane probe, no meter proof, source week unknown)."""

    accounts, store, identity, generation = await _live_world(
        tmp_path, database, registry
    )
    barrier = _unavailable_barrier()
    switch = _switch(database, registry, store, identity, accounts, barrier)
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.execute(
            cell_id=LIVE_CELL_ID,
            session_id=LIVE_SESSION_ID,
            worker_generation=generation,
            source_alias="max-a",
            destination_alias="a",
            destination_kind="canonical",
        )
    assert excinfo.value.reason == "adoption_uncertain"
    switch_id = excinfo.value.switch_id
    assert switch_id is not None
    # Every refusal names the CLI path that clears it.
    detail = str(excinfo.value)
    cli = "hermes-orchestrator account-switch"
    assert f"{cli} resume --switch-id {switch_id}" in detail
    assert f"{cli} abandon --switch-id {switch_id}" in detail
    assert "python -m" not in detail
    types = _switch_event_types(database, switch_id)
    assert "account_switch.store_adopted" in types
    assert types[-1] == "account_switch.adoption_uncertain"
    assert open_switch_for_cell(database, LIVE_CELL_ID) == switch_id
    return switch, switch_id, store, identity, accounts


def _store_adopted_at(database: Database, switch_id: str) -> datetime:
    row = database.execute(
        "SELECT occurred_at FROM events WHERE aggregate_id = ? AND "
        "event_type = 'account_switch.store_adopted' ORDER BY sequence DESC",
        (switch_id,),
    ).fetchone()
    return datetime.fromisoformat(str(row["occurred_at"]))


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _turn(
    session_id: str,
    *,
    prompt_at: datetime,
    answered_at: datetime,
    n: int = 1,
    model: str = "claude-fable-5",
    api_error: bool = False,
    parent_type: str = "user",
    version: str | None = "2.1.282",
) -> list[dict[str, Any]]:
    """One request/response pair in the client's transcript shape: the
    parent (a prompt or tool result) recorded before the request is
    sent, then the assistant entry that answers it."""

    parent: dict[str, Any] = {
        "type": parent_type,
        "uuid": f"parent-{n}",
        "parentUuid": None,
        "sessionId": session_id,
        "timestamp": _iso(prompt_at),
        "message": {"role": "user", "content": "fake prompt"},
    }
    answer: dict[str, Any] = {
        "type": "assistant",
        "uuid": f"answer-{n}",
        "parentUuid": f"parent-{n}",
        "sessionId": session_id,
        "timestamp": _iso(answered_at),
        "message": {"role": "assistant", "model": model, "content": []},
    }
    if version is not None:
        parent["version"] = version
        answer["version"] = version
    if api_error:
        answer["isApiErrorMessage"] = True
    return [parent, answer]


def _write_transcript(
    config_dir: Path,
    session_id: str,
    entries: list[dict[str, Any]],
    *,
    subagent: str | None = None,
) -> Path:
    project = config_dir / "projects" / "-fake-worktree"
    if subagent is None:
        path = project / f"{session_id}.jsonl"
    else:
        path = project / session_id / "subagents" / f"{subagent}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for entry in entries:
            handle.write(json.dumps(entry) + "\n")
    return path


def _log_in(
    store: FakeCredentialStore, seat_dir: Path, token: str, refresh: str, uuid: str
) -> dict[str, Any]:
    """The operator's native ``/login`` in the seat: a COMPLETE
    credential plus the login artifact naming its account."""

    login = _credential(token, refresh)
    store._stores[str(seat_dir)] = dict(login)
    _write_login_artifact(seat_dir, uuid)
    return login


def _cell_state(database: Database, cell_id: str) -> str:
    return str(
        database.scalar("SELECT state FROM project_cells WHERE cell_id = ?", (cell_id,))
    )


def _queue_rows(database: Database, cell_id: str) -> int:
    return int(
        database.scalar(
            "SELECT count(*) FROM rotation_queue WHERE cell_id = ?", (cell_id,)
        )
    )


# --------------------------------------------------------------------------
# A1: adoption proven without a pane probe
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resume_proves_adoption_from_the_seat_session_turn_without_a_pane_probe(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    switch, switch_id, store, _identity, _accounts = await _uncertain_switch(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    adopted_at = _store_adopted_at(database, switch_id)
    barrier = _unavailable_barrier()
    switch._barrier = barrier  # a fresh resume process, same composition

    # A turn whose request started INSIDE the client's 30 s credential
    # cache, answered much later (a long stream): proves nothing.
    _write_transcript(
        seat_dir,
        LIVE_SESSION_ID,
        _turn(
            LIVE_SESSION_ID,
            prompt_at=adopted_at + timedelta(seconds=5),
            answered_at=adopted_at + timedelta(minutes=4),
            n=1,
        ),
    )
    with pytest.raises(AccountSwitchRefused) as still:
        await switch.resume(switch_id)
    assert still.value.reason == "adoption_uncertain"
    assert _payloads(database, switch_id, "account_switch.adopted") == []

    # The seat answers one more prompt after the cache window.
    _write_transcript(
        seat_dir,
        LIVE_SESSION_ID,
        _turn(
            LIVE_SESSION_ID,
            prompt_at=adopted_at + timedelta(seconds=90),
            answered_at=adopted_at + timedelta(seconds=95),
            n=2,
        ),
    )
    probes_before = len(barrier.bounded_calls)
    outcome = await switch.resume(switch_id)

    assert outcome.ok is True and outcome.phase == "completed"
    assert outcome.replay is False
    assert outcome.cell_id == LIVE_CELL_ID
    # Proven before the first poll: no pane probe was attempted.
    assert len(barrier.bounded_calls) == probes_before
    adopted = _payloads(database, switch_id, "account_switch.adopted")
    assert len(adopted) == 1
    assert adopted[0]["proof"] == "running_process_turn_after_store_ttl"
    assert adopted[0]["adoption_scope"] == "running_process"
    assert adopted[0]["running_process_turn_evidence"] is True
    assert adopted[0]["running_process_client_version"] == "2.1.282"
    assert _switch_event_types(database, switch_id)[-1] == "account_switch.completed"
    assert open_switch_for_cell(database, LIVE_CELL_ID) is None
    assert _cell_state(database, LIVE_CELL_ID) == "active"
    assert _queue_rows(database, LIVE_CELL_ID) == 0
    assert store.restore_calls == []
    _assert_no_live_secret_in_journal(database)

    # Replay: a no-op.
    before = _event_count(database)
    replay = await switch.resume(switch_id)
    assert replay.ok is True and replay.replay is True
    _assert_no_new_writes(database, event_count_before=before)


@pytest.mark.asyncio
async def test_a_turn_of_another_session_or_an_error_never_proves_adoption(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    switch, switch_id, _store, _identity, _accounts = await _uncertain_switch(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    later = _store_adopted_at(database, switch_id) + timedelta(minutes=2)
    other_session = "22222222-0000-4000-8000-000000000222"
    # Another session in the same seat directory, an API error, a
    # client-synthesized reply, and a reply whose parent is not a prompt.
    _write_transcript(
        seat_dir,
        other_session,
        _turn(other_session, prompt_at=later, answered_at=later, n=1),
    )
    _write_transcript(
        seat_dir,
        LIVE_SESSION_ID,
        _turn(LIVE_SESSION_ID, prompt_at=later, answered_at=later, n=2, api_error=True)
        + _turn(
            LIVE_SESSION_ID,
            prompt_at=later,
            answered_at=later,
            n=3,
            model="<synthetic>",
        )
        + _turn(
            LIVE_SESSION_ID,
            prompt_at=later,
            answered_at=later,
            n=4,
            parent_type="system",
        ),
    )
    before = _event_count(database)
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.resume(switch_id)
    assert excinfo.value.reason == "adoption_uncertain"
    # The one uncertain event is not repeated.
    _assert_no_new_writes(database, event_count_before=before)


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["2.1.284", "2.0.99", None, "2.1.282; rm"])
async def test_a_turn_from_an_unverified_client_version_never_proves_adoption(
    tmp_path: Path, database: Database, registry: ProfileRegistry, version: str | None
) -> None:
    """Critique item 1: the 30 s credential-cache bound behind the proof
    was read from the 2.1.282 bundle. A qualifying turn recorded by any
    other client version (or none, or a malformed one) is not proven:
    the switch stays ``adoption_uncertain`` and the uncertain event
    records which versions were seen. A later 2.1.282 turn proves it."""

    switch, switch_id, _store, _identity, _accounts = await _uncertain_switch(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    adopted_at = _store_adopted_at(database, switch_id)
    switch._barrier = _unavailable_barrier()
    uncertain_before = len(
        _payloads(database, switch_id, "account_switch.adoption_uncertain")
    )
    _write_transcript(
        seat_dir,
        LIVE_SESSION_ID,
        _turn(
            LIVE_SESSION_ID,
            prompt_at=adopted_at + timedelta(seconds=90),
            answered_at=adopted_at + timedelta(seconds=95),
            n=1,
            version=version,
        ),
    )
    with pytest.raises(AccountSwitchRefused) as still:
        await switch.resume(switch_id)
    assert still.value.reason == "adoption_uncertain"
    assert _payloads(database, switch_id, "account_switch.adopted") == []
    # The uncertain event is written once per open wait; the first one
    # predates this turn, so the seen-version record is checked on the
    # reader directly.
    assert (
        len(_payloads(database, switch_id, "account_switch.adoption_uncertain"))
        == uncertain_before
    )
    recorded = version if version in ("2.1.284", "2.0.99") else None
    assert ClaudeSessionTranscripts().turn_client_versions_after(
        seat_dir, LIVE_SESSION_ID, adopted_at + timedelta(seconds=35)
    ) == (recorded,)

    _write_transcript(
        seat_dir,
        LIVE_SESSION_ID,
        _turn(
            LIVE_SESSION_ID,
            prompt_at=adopted_at + timedelta(seconds=120),
            answered_at=adopted_at + timedelta(seconds=125),
            n=2,
        ),
    )
    outcome = await switch.resume(switch_id)
    assert outcome.ok is True and outcome.phase == "completed"
    adopted = _payloads(database, switch_id, "account_switch.adopted")
    assert adopted[-1]["proof"] == "running_process_turn_after_store_ttl"
    assert adopted[-1]["running_process_client_version"] == "2.1.282"


def test_transcript_reader_counts_subagent_turns_and_rejects_bad_session_ids(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / ".claude-seat"
    after = datetime(2026, 9, 24, 18, 0, tzinfo=UTC)
    _write_transcript(
        config_dir,
        LIVE_SESSION_ID,
        _turn(
            LIVE_SESSION_ID,
            prompt_at=after + timedelta(seconds=1),
            answered_at=after + timedelta(seconds=3),
        ),
        subagent="agent-fake",
    )
    reader = ClaudeSessionTranscripts()
    assert reader.turns_started_after(config_dir, LIVE_SESSION_ID, after) == 1
    assert (
        reader.turns_started_after(
            config_dir, LIVE_SESSION_ID, after + timedelta(seconds=1)
        )
        == 0
    )
    assert reader.turns_started_after(config_dir, "*", after) == 0
    assert reader.turns_started_after(config_dir, "../x", after) == 0
    assert reader.turns_started_after(tmp_path / "absent", LIVE_SESSION_ID, after) == 0


# --------------------------------------------------------------------------
# A2: an out-of-band /login settles the open switch
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_destination_login_settles_a_store_adopted_switch_as_completed(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """The live d46b1c46 case: the switch waits at ``store_adopted`` /
    ``adoption_uncertain`` and the operator logs the seat into the
    destination account by hand. ``resume`` completes it."""

    switch, switch_id, store, _identity, accounts = await _uncertain_switch(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    login = _log_in(store, seat_dir, LOGIN_A_TOKEN, LOGIN_A_REFRESH, CANON_A_UUID)
    stores_after_login = {k: dict(v) for k, v in store._stores.items()}
    store.write_calls.clear()
    store.preserve_calls.clear()

    outcome = await switch.resume(switch_id)

    assert outcome.ok is True
    assert outcome.phase == "completed"
    assert outcome.replay is False
    assert outcome.switch_id == switch_id
    assert "out-of-band login" in outcome.detail
    # The login is kept exactly as found; nothing restored or written.
    assert store._stores == stores_after_login
    assert store.read(seat_dir) == login
    assert store.write_calls == [] and store.preserve_calls == []
    assert store.restore_calls == []
    types = _switch_event_types(database, switch_id)
    assert types[-2:] == [
        "account_switch.superseded_by_login",
        "account_switch.completed",
    ]
    assert "account_switch.abandoned" not in types
    assert "account_switch.rollback_intended" not in types
    marker = _payloads(database, switch_id, "account_switch.superseded_by_login")[-1]
    assert marker["switch_outcome"] == "completed"
    assert marker["context"] == "barrier"
    assert marker["account_uuid_fingerprint"] == _identity_fingerprint(CANON_A_UUID)
    assert marker["live_credential_version"] == _credential_version(LOGIN_A_TOKEN)
    completed = _payloads(database, switch_id, "account_switch.completed")[-1]
    assert completed["settled_by"] == "manual_login"
    assert completed["cell_id"] == LIVE_CELL_ID
    seat_binding = _alias_bindings(database, "seat", "max-a")[-1]
    assert seat_binding["reason"] == "manual_login"
    assert seat_binding["account_uuid_fingerprint"] == _identity_fingerprint(
        CANON_A_UUID
    )
    assert seat_binding["superseded_switch_id"] == switch_id
    assert open_switch_for_cell(database, LIVE_CELL_ID) is None
    assert _cell_state(database, LIVE_CELL_ID) == "active"
    assert _queue_rows(database, LIVE_CELL_ID) == 0
    # Canonical stores untouched.
    assert store.read(accounts.config_dir("canonical", "a")) == _credential(
        CANON_A_TOKEN, CANON_A_REFRESH
    )
    _assert_no_live_secret_in_journal(database)

    # Replay through every entry point is a no-op.
    before = _event_count(database)
    replay = await switch.resume(switch_id)
    assert replay.ok is True and replay.phase == "completed"
    assert replay.replay is True
    with pytest.raises(AccountSwitchRefused) as abandon_after:
        await switch.abandon(switch_id, by="operator", reason="late")
    assert abandon_after.value.reason == "already_completed"
    _assert_no_new_writes(database, event_count_before=before)
    assert store.restore_calls == []


@pytest.mark.asyncio
async def test_other_account_login_settles_the_switch_as_superseded(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    switch, switch_id, store, _identity, _accounts = await _uncertain_switch(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    login = _log_in(store, seat_dir, LOGIN_OTHER_TOKEN, LOGIN_OTHER_REFRESH, OTHER_UUID)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.resume(switch_id)

    assert excinfo.value.reason == "seat_store_changed_by_login"
    assert excinfo.value.terminal == "abandoned"
    assert excinfo.value.switch_id == switch_id
    assert "nothing further is needed" in str(excinfo.value)
    assert store.read(seat_dir) == login
    assert store.restore_calls == []
    types = _switch_event_types(database, switch_id)
    assert types[-2:] == [
        "account_switch.superseded_by_login",
        "account_switch.abandoned",
    ]
    marker = _payloads(database, switch_id, "account_switch.superseded_by_login")[-1]
    assert marker["switch_outcome"] == "abandoned"
    assert marker["account_uuid_fingerprint"] == _identity_fingerprint(OTHER_UUID)
    assert _alias_bindings(database, "seat", "max-a")[-1]["reason"] == "manual_login"
    assert open_switch_for_cell(database, LIVE_CELL_ID) is None
    _assert_no_live_secret_in_journal(database)

    before = _event_count(database)
    replay = await switch.resume(switch_id)
    assert replay.phase == "abandoned" and replay.replay is True
    _assert_no_new_writes(database, event_count_before=before)
    assert store.restore_calls == []


@pytest.mark.asyncio
async def test_abandon_after_a_destination_login_reports_completed_and_restores_nothing(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    switch, switch_id, store, _identity, _accounts = await _uncertain_switch(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    login = _log_in(store, seat_dir, LOGIN_A_TOKEN, LOGIN_A_REFRESH, CANON_A_UUID)

    outcome = await switch.abandon(switch_id, by="operator", reason="moved by /login")

    assert outcome.ok is True and outcome.phase == "completed"
    assert store.read(seat_dir) == login
    assert store.restore_calls == []
    types = _switch_event_types(database, switch_id)
    assert "account_switch.abandoned" not in types
    assert "account_switch.rollback_intended" not in types
    assert types[-1] == "account_switch.completed"


def test_cli_resume_settles_a_destination_login_and_prints_the_receipt(
    tmp_path: Path, registry: ProfileRegistry, capsys: pytest.CaptureFixture[str]
) -> None:
    import asyncio

    db = Database.open(tmp_path / "state.db")
    try:
        _switch_obj, switch_id, store, identity, accounts = asyncio.run(
            _uncertain_switch(tmp_path, db, registry)
        )
        seat_dir = registry.get("max-a").config_dir
        _log_in(store, seat_dir, LOGIN_A_TOKEN, LOGIN_A_REFRESH, CANON_A_UUID)

        def factory(_args: Any) -> AccountSwitch:
            return _switch(
                db, registry, store, identity, accounts, _unavailable_barrier()
            )

        assert main(["resume", "--switch-id", switch_id], factory=factory) == 0
        printed = json.loads(capsys.readouterr().out.strip())
        assert printed["ok"] is True
        assert printed["phase"] == "completed"
        assert printed["switch_id"] == switch_id
        assert printed["cell_id"] == LIVE_CELL_ID
        assert printed["replay"] is False
        for secret in LIVE_SECRETS:
            assert secret not in json.dumps(printed)

        assert main(["resume", "--switch-id", switch_id], factory=factory) == 0
        again = json.loads(capsys.readouterr().out.strip())
        assert again["replay"] is True
    finally:
        db.close()


# --------------------------------------------------------------------------
# Stale or mismatched identity: refused, zero writes
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_moved_seat_refuses_the_login_settle_with_zero_writes(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """The cell now runs a different session than the switch's linkage
    proved: resume refuses before any read of the login, zero writes."""

    switch, switch_id, store, _identity, _accounts = await _uncertain_switch(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    login = _log_in(store, seat_dir, LOGIN_A_TOKEN, LOGIN_A_REFRESH, CANON_A_UUID)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET session_id = ? WHERE cell_id = ?",
            ("99999999-0000-4000-8000-000000000999", LIVE_CELL_ID),
        )
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.resume(switch_id)

    assert excinfo.value.reason == "identity_mismatch"
    _assert_no_new_writes(database, event_count_before=before)
    assert store.read(seat_dir) == login
    assert store.restore_calls == []
    assert open_switch_for_cell(database, LIVE_CELL_ID) == switch_id


@pytest.mark.asyncio
async def test_an_unverifiable_login_refuses_with_zero_writes_and_stays_open(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """A complete credential whose login artifact the seat probe does not
    refresh is never trusted: typed refusal, zero writes, still open."""

    switch, switch_id, store, identity, _accounts = await _uncertain_switch(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    login = _log_in(store, seat_dir, LOGIN_A_TOKEN, LOGIN_A_REFRESH, CANON_A_UUID)
    identity._refresh_login_artifact = False
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.resume(switch_id)

    assert excinfo.value.reason == "seat_store_changed"
    assert excinfo.value.switch_id == switch_id
    detail = str(excinfo.value)
    cli = "hermes-orchestrator account-switch"
    assert f"{cli} resume --switch-id {switch_id}" in detail
    assert f"{cli} abandon --switch-id {switch_id}" in detail
    _assert_no_new_writes(database, event_count_before=before)
    assert store.read(seat_dir) == login
    assert store.restore_calls == []
    assert open_switch_for_cell(database, LIVE_CELL_ID) == switch_id


# --------------------------------------------------------------------------
# Correction 0aff0246
# --------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["2.1.281", "2.1.283"])
async def test_an_admitted_older_or_newer_turn_proves_adoption_through_resume(
    tmp_path: Path, database: Database, registry: ProfileRegistry, version: str
) -> None:
    """Packet 1: the live seats max-a/b/c/e run client 2.1.281, whose
    bundle holds the same 30 s keychain read cache as 2.1.282, so its
    turns prove adoption too. INFRA-587: 2.1.283's bundle holds the same
    30 s cache and 1 s failure backoff, so it is admitted as well."""

    switch, switch_id, store, _identity, _accounts = await _uncertain_switch(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    adopted_at = _store_adopted_at(database, switch_id)
    switch._barrier = _unavailable_barrier()
    _write_transcript(
        seat_dir,
        LIVE_SESSION_ID,
        _turn(
            LIVE_SESSION_ID,
            prompt_at=adopted_at + timedelta(seconds=90),
            answered_at=adopted_at + timedelta(seconds=95),
            version=version,
        ),
    )

    outcome = await switch.resume(switch_id)

    assert outcome.ok is True and outcome.phase == "completed"
    [adopted] = _payloads(database, switch_id, "account_switch.adopted")
    assert adopted["proof"] == "running_process_turn_after_store_ttl"
    assert adopted["running_process_client_version"] == version
    assert open_switch_for_cell(database, LIVE_CELL_ID) is None
    assert store.restore_calls == []


async def _unverifiable_login_state(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> tuple[AccountSwitch, str, FakeCredentialStore, dict[str, Any]]:
    """The state of
    ``test_an_unverifiable_login_refuses_with_zero_writes_and_stays_open``:
    a store-adopted switch whose seat holds a complete credential the
    seat probe cannot verify; resume refused it and the switch is open."""

    switch, switch_id, store, identity, _accounts = await _uncertain_switch(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    login = _log_in(store, seat_dir, LOGIN_A_TOKEN, LOGIN_A_REFRESH, CANON_A_UUID)
    identity._refresh_login_artifact = False
    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.resume(switch_id)
    assert excinfo.value.reason == "seat_store_changed"
    assert open_switch_for_cell(database, LIVE_CELL_ID) == switch_id
    return switch, switch_id, store, login


def _store_writes(store: FakeCredentialStore) -> tuple[int, ...]:
    return (
        len(store.write_calls),
        len(store.preserve_calls),
        len(store.restore_calls),
        len(store.delete_preserved_calls),
    )


@pytest.mark.asyncio
async def test_abandon_closes_a_switch_over_an_unverifiable_login(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Packet 3: the refusal names abandon, and abandon does clear it --
    journaled ``abandoned`` (the operator's, ``closed_over:
    unverified_login``), nothing restored, nothing rebound, no store
    written, the dispatch fence lifted. A replayed abandon writes
    nothing."""

    switch, switch_id, store, login = await _unverifiable_login_state(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    stores_before = {k: dict(v) for k, v in store._stores.items()}
    preserved_before = {k: dict(v) for k, v in store._preserved.items()}
    writes_before = _store_writes(store)
    bindings_before = _alias_bindings(database, "seat", "max-a")
    cell_state_before = _cell_state(database, LIVE_CELL_ID)
    before = _event_count(database)

    outcome = await switch.abandon(
        switch_id, by="test-operator", reason="login cannot be verified"
    )

    assert outcome.ok is True and outcome.phase == "abandoned"
    assert outcome.replay is False
    assert _event_count(database) == before + 1
    types = _switch_event_types(database, switch_id)
    assert types[-1] == "account_switch.abandoned"
    assert "account_switch.rollback_intended" not in types
    assert "account_switch.superseded_by_login" not in types
    [abandoned] = _payloads(database, switch_id, "account_switch.abandoned")
    assert abandoned["by"] == "test-operator"
    assert abandoned["reason"] == "login cannot be verified"
    assert abandoned["closed_over"] == "unverified_login"
    assert abandoned["unverified_login_probe_reason"] == "account_identity_unverified"
    assert abandoned["live_credential_version"] == _credential_version(LOGIN_A_TOKEN)
    # Nothing restored, written or rebound; the login is kept as found.
    assert store.read(seat_dir) == login
    assert store._stores == stores_before
    assert store._preserved == preserved_before
    assert _store_writes(store) == writes_before
    assert _alias_bindings(database, "seat", "max-a") == bindings_before
    assert _cell_state(database, LIVE_CELL_ID) == cell_state_before
    assert open_switch_for_cell(database, LIVE_CELL_ID) is None
    _assert_no_live_secret_in_journal(database)

    before = _event_count(database)
    replay = await switch.abandon(
        switch_id, by="test-operator", reason="login cannot be verified"
    )
    assert replay.ok is True and replay.phase == "abandoned"
    assert replay.replay is True
    resumed = await switch.resume(switch_id)
    assert resumed.phase == "abandoned" and resumed.replay is True
    _assert_no_new_writes(database, event_count_before=before)
    assert _store_writes(store) == writes_before


@pytest.mark.asyncio
async def test_abandon_over_an_unverifiable_login_refuses_when_the_store_moves(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """The in-transaction re-read: a store that changed after the login
    was detected refuses ``seat_store_changed`` with zero writes and
    names abandon again; the switch stays open."""

    switch, switch_id, store, _login = await _unverifiable_login_state(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    original_close = switch._abandon_over_unverified_login

    async def _moved(*args: Any, **kwargs: Any) -> Any:
        store._stores[str(seat_dir)] = _credential(
            LOGIN_OTHER_TOKEN, LOGIN_OTHER_REFRESH
        )
        return await original_close(*args, **kwargs)

    switch._abandon_over_unverified_login = _moved  # type: ignore[method-assign]
    writes_before = _store_writes(store)
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.abandon(switch_id, by="test-operator", reason="gone")

    assert excinfo.value.reason == "seat_store_changed"
    assert (
        f"hermes-orchestrator account-switch abandon --switch-id {switch_id}"
        in str(excinfo.value)
    )
    _assert_no_new_writes(database, event_count_before=before)
    assert _store_writes(store) == writes_before
    assert open_switch_for_cell(database, LIVE_CELL_ID) == switch_id


@pytest.mark.asyncio
async def test_a_competing_settle_during_the_login_completion_writes_nothing(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Packet 5: a terminal transition that lands after the login settle
    read the switch but before its transaction wins the revision CAS;
    the settle (``_SwitchSettled``) returns that settled outcome and
    writes nothing of its own."""

    switch, switch_id, store, _identity, _accounts = await _uncertain_switch(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    login = _log_in(store, seat_dir, LOGIN_A_TOKEN, LOGIN_A_REFRESH, CANON_A_UUID)
    identity = switch._identity_from_events(switch._switch_events(switch_id))
    original = switch._frozen_destination_login

    def _racing(events: Any) -> Any:
        # Runs after the settle read the switch's events: a competing
        # abandon commits first.
        with database.transaction() as connection:
            switch._journal_abandoned(
                connection, switch_id, identity, by="racer", reason="race"
            )
        return original(events)

    switch._frozen_destination_login = _racing  # type: ignore[method-assign]
    writes_before = _store_writes(store)
    bindings_before = _alias_bindings(database, "seat", "max-a")
    cell_state_before = _cell_state(database, LIVE_CELL_ID)
    queue_before = _queue_rows(database, LIVE_CELL_ID)
    before = _event_count(database)

    outcome = await switch.resume(switch_id)

    assert outcome.phase == "abandoned" and outcome.replay is True
    # Only the racer's own row landed.
    assert _event_count(database) == before + 1
    types = _switch_event_types(database, switch_id)
    assert types[-1] == "account_switch.abandoned"
    assert "account_switch.superseded_by_login" not in types
    assert "account_switch.completed" not in types
    assert _alias_bindings(database, "seat", "max-a") == bindings_before
    assert _cell_state(database, LIVE_CELL_ID) == cell_state_before
    assert _queue_rows(database, LIVE_CELL_ID) == queue_before
    assert store.read(seat_dir) == login
    assert _store_writes(store) == writes_before


@pytest.mark.asyncio
async def test_a_login_changing_inside_the_completion_transaction_writes_nothing(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Packet 5: another login lands between the two in-transaction
    reads of the login settle (after its rows are staged, before they
    commit): ``credential_changed_since_probe``, zero rows, the switch
    stays open for the next resume to re-detect."""

    switch, switch_id, store, _identity, _accounts = await _uncertain_switch(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    _log_in(store, seat_dir, LOGIN_A_TOKEN, LOGIN_A_REFRESH, CANON_A_UUID)
    original_queue = switch._rotation_queue

    def _queue_then_login(connection: Any, cell_id: str) -> Any:
        result = original_queue(connection, cell_id)
        store._stores[str(seat_dir)] = _credential(
            LOGIN_OTHER_TOKEN, LOGIN_OTHER_REFRESH
        )
        return result

    switch._rotation_queue = _queue_then_login
    writes_before = _store_writes(store)
    bindings_before = _alias_bindings(database, "seat", "max-a")
    cell_state_before = _cell_state(database, LIVE_CELL_ID)
    queue_before = _queue_rows(database, LIVE_CELL_ID)
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as excinfo:
        await switch.resume(switch_id)

    assert excinfo.value.reason == "credential_changed_since_probe"
    _assert_no_new_writes(database, event_count_before=before)
    assert _alias_bindings(database, "seat", "max-a") == bindings_before
    assert _cell_state(database, LIVE_CELL_ID) == cell_state_before
    assert _queue_rows(database, LIVE_CELL_ID) == queue_before
    assert open_switch_for_cell(database, LIVE_CELL_ID) == switch_id
    assert _store_writes(store) == writes_before


@pytest.mark.asyncio
async def test_a_destination_login_on_a_completed_switch_replays_with_no_writes(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Packet 5: once a login settled the switch as completed, the same
    destination login found again by resume, abandon or refresh_mirror
    is a zero-write replay."""

    switch, switch_id, store, _identity, _accounts = await _uncertain_switch(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    login = _log_in(store, seat_dir, LOGIN_A_TOKEN, LOGIN_A_REFRESH, CANON_A_UUID)
    first = await switch.resume(switch_id)
    assert first.phase == "completed" and first.replay is False
    writes_before = _store_writes(store)
    before = _event_count(database)

    replay = await switch.resume(switch_id)
    assert replay.phase == "completed" and replay.replay is True
    with pytest.raises(AccountSwitchRefused) as abandoned:
        await switch.abandon(switch_id, by="test-operator", reason="late")
    assert abandoned.value.reason == "already_completed"
    with pytest.raises(AccountSwitchRefused) as refreshed:
        await switch.refresh_mirror(switch_id)
    assert refreshed.value.reason == "not_adopted"

    _assert_no_new_writes(database, event_count_before=before)
    assert _store_writes(store) == writes_before
    assert store.read(seat_dir) == login


@pytest.mark.asyncio
async def test_a_destination_login_after_a_mirror_completion_replays_with_no_writes(
    tmp_path: Path, database: Database, registry: ProfileRegistry
) -> None:
    """Packet 5: a switch completed by its mirror (bound), then the
    operator logs the seat into that same destination account. The
    login-settle path finds the switch already completed and the seat
    already bound to that account: a zero-write replay through
    refresh_mirror, resume and abandon."""

    switch, switch_id, store, _identity, accounts = await _uncertain_switch(
        tmp_path, database, registry
    )
    seat_dir = registry.get("max-a").config_dir
    adopted_at = _store_adopted_at(database, switch_id)
    switch._barrier = _unavailable_barrier()
    _write_transcript(
        seat_dir,
        LIVE_SESSION_ID,
        _turn(
            LIVE_SESSION_ID,
            prompt_at=adopted_at + timedelta(seconds=90),
            answered_at=adopted_at + timedelta(seconds=95),
            version="2.1.281",
        ),
    )
    first = await switch.resume(switch_id)
    assert first.phase == "completed"
    assert "account_switch.bound" in _switch_event_types(database, switch_id)
    login = _log_in(store, seat_dir, LOGIN_A_TOKEN, LOGIN_A_REFRESH, CANON_A_UUID)
    # The destination renewed since, so refresh_mirror reads the seat.
    a_dir = accounts.config_dir("canonical", "a")
    store._stores[str(a_dir)] = _credential(
        "canonical-a-renewed-access-FAKE", CANON_A_REFRESH
    )
    writes_before = _store_writes(store)
    before = _event_count(database)

    with pytest.raises(AccountSwitchRefused) as refreshed:
        await switch.refresh_mirror(switch_id)
    assert refreshed.value.reason == "seat_store_changed_by_login"
    assert refreshed.value.terminal == "completed"
    assert "already completed; nothing was written" in str(refreshed.value)
    replay = await switch.resume(switch_id)
    assert replay.phase == "completed" and replay.replay is True
    with pytest.raises(AccountSwitchRefused) as abandoned:
        await switch.abandon(switch_id, by="test-operator", reason="late")
    assert abandoned.value.reason == "already_completed"

    _assert_no_new_writes(database, event_count_before=before)
    assert _store_writes(store) == writes_before
    assert store.read(seat_dir) == login
